from __future__ import annotations

import csv
import io
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import AccountType, EntryDirection, TxStatus, TxType
from ..models import Account, LedgerEntry, LedgerTransaction, User
from ..security import get_current_user, get_db, require_verified_email
from ..services.ledger import (
    get_account_balance_kobo,
    get_user_salary_account,
    kobo_to_naira_str,
)

router = APIRouter()


@router.get("/api/v1/dashboard", tags=["Dashboard & Ledger"])
async def get_dashboard(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    salary_acct = await get_user_salary_account(session, user.id)
    salary_bal = await get_account_balance_kobo(session, salary_acct.id) if salary_acct else 0

    wallets_stmt = select(Account).where(
        Account.user_id == user.id,
        Account.account_type == AccountType.SAVINGS_WALLET,
        Account.is_active.is_(True),
    )
    wallets = list((await session.execute(wallets_stmt)).scalars().all())
    wallet_summaries = []
    total_wallet_kobo = 0
    for w in wallets:
        b = await get_account_balance_kobo(session, w.id)
        total_wallet_kobo += b
        wallet_summaries.append({"id": w.id, "name": w.name, "balance_kobo": b, "target_kobo": w.target_amount_kobo})

    tx_stmt = (
        select(LedgerTransaction)
        .where(LedgerTransaction.user_id == user.id)
        .order_by(LedgerTransaction.created_at.desc())
        .limit(10)
    )
    recent_txs = list((await session.execute(tx_stmt)).scalars().all())

    return {
        "user": {
            "id": user.id,
            "full_name": f"{user.first_name} {user.last_name}",
            "email": user.email,
            "is_email_verified": user.is_email_verified,
            "kyc_status": user.kyc_status,
            "expected_salary_day": user.expected_salary_day,
        },
        "salary_account": {
            "provisioned": salary_acct is not None,
            "account_number": salary_acct.virtual_account_number if salary_acct else None,
            "bank_name": salary_acct.virtual_bank_name if salary_acct else None,
            "balance_kobo": salary_bal,
            "balance_formatted": kobo_to_naira_str(salary_bal),
        },
        "total_wallets_balance_kobo": total_wallet_kobo,
        "wallets": wallet_summaries,
        "recent_transactions": [
            {
                "id": t.id,
                "type": t.tx_type,
                "status": t.status,
                "amount_kobo": t.amount_kobo,
                "amount_formatted": kobo_to_naira_str(t.amount_kobo),
                "description": t.description,
                "created_at": t.created_at.isoformat(),
            }
            for t in recent_txs
        ],
    }


@router.get("/api/v1/transactions", tags=["Dashboard & Ledger"])
async def list_transactions(
    tx_type: Optional[TxType] = Query(default=None),
    tx_status: Optional[TxStatus] = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    stmt = select(LedgerTransaction).where(LedgerTransaction.user_id == user.id)
    if tx_type:
        stmt = stmt.where(LedgerTransaction.tx_type == tx_type)
    if tx_status:
        stmt = stmt.where(LedgerTransaction.status == tx_status)

    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    items = list(
        (await session.execute(stmt.order_by(LedgerTransaction.created_at.desc()).offset(offset).limit(limit)))
        .scalars()
        .all()
    )

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": t.id,
                "tx_type": t.tx_type,
                "status": t.status,
                "amount_kobo": t.amount_kobo,
                "amount_formatted": kobo_to_naira_str(t.amount_kobo),
                "description": t.description,
                "provider_reference": t.provider_reference,
                "created_at": t.created_at.isoformat(),
            }
            for t in items
        ],
    }


@router.get("/api/v1/transactions/{tx_id}/receipt", tags=["Dashboard & Ledger"])
async def get_transaction_receipt(
    tx_id: str,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tx = (
        await session.execute(
            select(LedgerTransaction).where(LedgerTransaction.id == tx_id, LedgerTransaction.user_id == user.id)
        )
    ).scalar_one_or_none()
    if not tx:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")

    entries = list(
        (await session.execute(select(LedgerEntry).where(LedgerEntry.transaction_id == tx.id))).scalars().all()
    )
    return {
        "receipt_number": f"RCPT-{tx.id[:8].upper()}",
        "account_holder": f"{user.first_name} {user.last_name}",
        "transaction_id": tx.id,
        "type": tx.tx_type,
        "status": tx.status,
        "amount_kobo": tx.amount_kobo,
        "amount_formatted": kobo_to_naira_str(tx.amount_kobo),
        "currency": tx.currency,
        "description": tx.description,
        "provider_reference": tx.provider_reference,
        "timestamp": tx.created_at.isoformat(),
        "double_entry_legs": [
            {"account_id": e.account_id, "direction": e.direction, "amount_kobo": e.amount_kobo} for e in entries
        ],
    }


def csv_safe_cell(value: Any) -> Any:
    """Stop spreadsheet apps evaluating a cell as a formula (CSV injection)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{value}"
    return value


@router.get("/api/v1/statements/export", tags=["Dashboard & Ledger"])
async def export_statement(
    export_format: str = Query(default="csv", alias="format", pattern="^(csv|json)$"),
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Response:
    txs = list(
        (
            await session.execute(
                select(LedgerTransaction)
                .where(LedgerTransaction.user_id == user.id)
                .order_by(LedgerTransaction.created_at.desc())
            )
        )
        .scalars()
        .all()
    )

    if export_format == "json":
        return Response(
            content=json.dumps(
                [
                    {
                        "id": t.id,
                        "date": t.created_at.isoformat(),
                        "type": t.tx_type.value,
                        "status": t.status.value,
                        "amount_kobo": t.amount_kobo,
                        "description": t.description,
                    }
                    for t in txs
                ],
                indent=2,
            ),
            media_type="application/json",
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Transaction ID", "Timestamp (UTC)", "Type", "Status", "Amount (Kobo)", "Amount (NGN)", "Description"])
    for t in txs:
        writer.writerow(
            csv_safe_cell(cell)
            for cell in (
                t.id,
                t.created_at.isoformat(),
                t.tx_type.value,
                t.status.value,
                t.amount_kobo,
                kobo_to_naira_str(t.amount_kobo),
                t.description,
            )
        )

    return StreamingResponse(
        iter([buf.getvalue().encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=paysplit_statement_{user.id[:8]}.csv"},
    )


@router.get("/api/v1/ledger/reconcile", tags=["Dashboard & Ledger"])
async def reconcile_user_ledger(
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tx_ids_stmt = select(LedgerTransaction.id).where(LedgerTransaction.user_id == user.id)
    tx_ids = list((await session.execute(tx_ids_stmt)).scalars().all())
    if not tx_ids:
        return {"balanced": True, "total_debits_kobo": 0, "total_credits_kobo": 0, "discrepancy_kobo": 0}

    debits = (
        await session.execute(
            select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
                LedgerEntry.transaction_id.in_(tx_ids),
                LedgerEntry.direction == EntryDirection.DEBIT,
            )
        )
    ).scalar_one()

    credits = (
        await session.execute(
            select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
                LedgerEntry.transaction_id.in_(tx_ids),
                LedgerEntry.direction == EntryDirection.CREDIT,
            )
        )
    ).scalar_one()

    discrepancy = int(credits) - int(debits)
    return {
        "balanced": discrepancy == 0,
        "total_debits_kobo": int(debits),
        "total_credits_kobo": int(credits),
        "discrepancy_kobo": discrepancy,
    }
