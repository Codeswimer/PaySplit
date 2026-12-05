from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import logger
from ..db import new_uuid
from ..enums import EntryDirection, TxStatus, UserRole
from ..models import Account, LedgerEntry, LedgerTransaction, User
from ..providers.paystack import get_payment_provider
from ..schemas import MAX_AMOUNT_KOBO, SimulatePayinRequest
from ..security import get_db, require_verified_email
from ..services.execution import process_incoming_salary_payin
from ..services.ledger import kobo_to_naira_str, post_double_entry_transaction

router = APIRouter()


@router.post("/api/v1/sandbox/simulate-salary-payin", tags=["Sandbox & Webhooks"])
async def simulate_salary_payin(
    payload: SimulatePayinRequest,
    current_user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    target_user_id = payload.user_id or current_user.id
    if target_user_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot simulate pay-in for another user.")

    target_user = (await session.execute(select(User).where(User.id == target_user_id))).scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target user not found.")

    payin_tx, split_run = await process_incoming_salary_payin(
        session,
        user=target_user,
        amount_kobo=payload.amount_kobo,
        idempotency_key=f"{target_user.id}:{payload.idempotency_key}",
        provider_reference=f"sim_payin_{uuid.uuid4().hex[:12]}",
        auto_split=payload.auto_split,
    )
    await session.commit()

    return {
        "payin_transaction_id": payin_tx.id,
        "amount_kobo": payin_tx.amount_kobo,
        "amount_formatted": kobo_to_naira_str(payin_tx.amount_kobo),
        "split_executed": split_run is not None,
        "split_run": (
            {
                "run_id": split_run.id,
                "total_allocated_kobo": split_run.total_allocated_kobo,
                "remainder_kobo": split_run.remainder_kobo,
                "allocations": json.loads(split_run.summary_json),
            }
            if split_run
            else None
        ),
    }


@router.post("/api/v1/webhooks/paystack", tags=["Sandbox & Webhooks"])
async def paystack_webhook(
    request: Request,
    x_paystack_signature: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, str]:
    raw_body = await request.body()
    pay_provider = get_payment_provider()
    if not pay_provider.verify_webhook_signature(raw_body, x_paystack_signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Paystack webhook signature.")

    try:
        event_payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed webhook body.")
    if not isinstance(event_payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed webhook body.")

    event_type = str(event_payload.get("event") or "")
    data = event_payload.get("data") or {}

    if event_type == "charge.success":
        reference = str(data.get("reference") or new_uuid())
        try:
            amount_kobo = int(data.get("amount") or 0)
        except (TypeError, ValueError):
            logger.warning("Ignoring charge.success with non-numeric amount: %r", data.get("amount"))
            return {"status": "ignored"}
        if amount_kobo > MAX_AMOUNT_KOBO:
            logger.warning("Ignoring charge.success with oversized amount: %r", data.get("amount"))
            return {"status": "ignored"}
        metadata = data.get("metadata") or {}
        receiver_acct_num = metadata.get("receiver_account_number") or (data.get("authorization") or {}).get(
            "receiver_bank_account_number"
        )
        customer_email = (data.get("customer") or {}).get("email")

        user: Optional[User] = None
        if receiver_acct_num:
            acct = (
                await session.execute(
                    select(Account).where(Account.virtual_account_number == str(receiver_acct_num))
                )
            ).scalar_one_or_none()
            if acct and acct.user_id:
                user = (await session.execute(select(User).where(User.id == acct.user_id))).scalar_one_or_none()

        if not user and customer_email:
            user = (await session.execute(select(User).where(User.email == customer_email.lower()))).scalar_one_or_none()

        if user and amount_kobo > 0:
            await process_incoming_salary_payin(
                session,
                user=user,
                amount_kobo=amount_kobo,
                idempotency_key=f"paystack_wh:{reference}",
                provider_reference=reference,
                auto_split=True,
            )
            await session.commit()

    elif event_type in ("transfer.success", "transfer.failed"):
        reference = str(data.get("reference") or "")
        if not reference:
            return {"status": "ignored"}
        tx = (
            await session.execute(select(LedgerTransaction).where(LedgerTransaction.provider_reference == reference))
        ).scalar_one_or_none()
        if not tx or tx.status == TxStatus.FAILED:
            return {"status": "acknowledged"}

        if event_type == "transfer.success":
            tx.status = TxStatus.SUCCESS
        else:
            # The payout was booked as pending/success when we sent it, so a
            # later failure needs compensating entries or the salary account
            # keeps a debit for money that never left.
            entries = list(
                (await session.execute(select(LedgerEntry).where(LedgerEntry.transaction_id == tx.id)))
                .scalars()
                .all()
            )
            debit = next((e for e in entries if e.direction == EntryDirection.DEBIT), None)
            credit = next((e for e in entries if e.direction == EntryDirection.CREDIT), None)
            if debit and credit:
                await post_double_entry_transaction(
                    session,
                    user_id=tx.user_id,
                    idempotency_key=f"reversal:{tx.id}",
                    tx_type=tx.tx_type,
                    status_val=TxStatus.SUCCESS,
                    amount_kobo=tx.amount_kobo,
                    debit_account_id=credit.account_id,
                    credit_account_id=debit.account_id,
                    description=f"Reversal of failed payout {reference}",
                    split_run_id=tx.split_run_id,
                    split_rule_id=tx.split_rule_id,
                    provider_reference=reference,
                    metadata={"reversal_of": tx.id},
                )
            tx.status = TxStatus.FAILED
            tx.failure_reason = str(data.get("reason") or "Transfer failed asynchronously at provider.")
        await session.commit()

    return {"status": "acknowledged"}
