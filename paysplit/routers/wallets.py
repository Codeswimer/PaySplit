from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import AccountType, KycStatus, TxStatus, TxType
from ..models import Account, User
from ..schemas import WalletCreateRequest, WalletMoveToSalaryRequest, WalletUpdateRequest
from ..security import get_db, require_verified_email
from ..services.ledger import (
    get_account_balance_kobo,
    get_user_salary_account,
    kobo_to_naira_str,
    post_double_entry_transaction,
)

router = APIRouter()


@router.post("/api/v1/wallets", status_code=status.HTTP_201_CREATED, tags=["Wallets"])
async def create_wallet(
    payload: WalletCreateRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    wallet = Account(
        user_id=user.id,
        account_type=AccountType.SAVINGS_WALLET,
        currency="NGN",
        name=payload.name.strip(),
        category=payload.category.value,
        description=payload.description,
        target_amount_kobo=payload.target_amount_kobo,
    )
    session.add(wallet)
    await session.commit()
    return {
        "id": wallet.id,
        "name": wallet.name,
        "category": wallet.category,
        "target_amount_kobo": wallet.target_amount_kobo,
        "balance_kobo": 0,
        "created_at": wallet.created_at.isoformat(),
    }


@router.get("/api/v1/wallets", tags=["Wallets"])
async def list_wallets(
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    stmt = select(Account).where(
        Account.user_id == user.id,
        Account.account_type == AccountType.SAVINGS_WALLET,
        Account.is_active.is_(True),
    )
    wallets = list((await session.execute(stmt)).scalars().all())
    results = []
    for w in wallets:
        bal = await get_account_balance_kobo(session, w.id)
        progress_pct = round((bal / w.target_amount_kobo) * 100, 2) if w.target_amount_kobo else None
        results.append(
            {
                "id": w.id,
                "name": w.name,
                "category": w.category,
                "description": w.description,
                "balance_kobo": bal,
                "balance_formatted": kobo_to_naira_str(bal),
                "target_amount_kobo": w.target_amount_kobo,
                "target_progress_percent": progress_pct,
                "created_at": w.created_at.isoformat(),
            }
        )
    return results


@router.patch("/api/v1/wallets/{wallet_id}", tags=["Wallets"])
async def update_wallet(
    wallet_id: str,
    payload: WalletUpdateRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    wallet_stmt = select(Account).where(
        Account.id == wallet_id,
        Account.user_id == user.id,
        Account.account_type == AccountType.SAVINGS_WALLET,
    )
    wallet = (await session.execute(wallet_stmt)).scalar_one_or_none()
    if not wallet or not wallet.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found.")

    if payload.name is not None:
        wallet.name = payload.name.strip()
    if payload.category is not None:
        wallet.category = payload.category.value
    if payload.target_amount_kobo is not None:
        wallet.target_amount_kobo = payload.target_amount_kobo
    if payload.description is not None:
        wallet.description = payload.description
    await session.commit()
    bal = await get_account_balance_kobo(session, wallet.id)
    return {
        "id": wallet.id,
        "name": wallet.name,
        "category": wallet.category,
        "target_amount_kobo": wallet.target_amount_kobo,
        "balance_kobo": bal,
        "updated_at": wallet.created_at.isoformat(),
    }


@router.delete("/api/v1/wallets/{wallet_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Wallets"])
async def delete_wallet(
    wallet_id: str,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> None:
    wallet_stmt = select(Account).where(
        Account.id == wallet_id,
        Account.user_id == user.id,
        Account.account_type == AccountType.SAVINGS_WALLET,
    )
    wallet = (await session.execute(wallet_stmt)).scalar_one_or_none()
    if not wallet:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found.")
    if await get_account_balance_kobo(session, wallet.id) != 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Wallet must have a zero balance before it can be deleted.",
        )
    wallet.is_active = False
    await session.commit()


@router.post("/api/v1/wallets/{wallet_id}/move-to-salary", tags=["Wallets"])
async def move_wallet_to_salary(
    wallet_id: str,
    payload: WalletMoveToSalaryRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    if user.kyc_status != KycStatus.APPROVED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="KYC approval required for fund movements.")

    wallet_stmt = (
        select(Account)
        .where(
            Account.id == wallet_id,
            Account.user_id == user.id,
            Account.account_type == AccountType.SAVINGS_WALLET,
        )
        .with_for_update()
    )
    wallet = (await session.execute(wallet_stmt)).scalar_one_or_none()
    if not wallet:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found.")

    salary_acct = await get_user_salary_account(session, user.id)
    if not salary_acct:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Salary collection account not found.")

    wallet_bal = await get_account_balance_kobo(session, wallet.id)
    if payload.amount_kobo > wallet_bal:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Requested amount ({payload.amount_kobo} kobo) exceeds available wallet balance ({wallet_bal} kobo).",
        )

    tx = await post_double_entry_transaction(
        session,
        user_id=user.id,
        idempotency_key=f"wallet_move:{user.id}:{payload.idempotency_key}",
        tx_type=TxType.WALLET_TO_SALARY_MOVE,
        status_val=TxStatus.SUCCESS,
        amount_kobo=payload.amount_kobo,
        debit_account_id=wallet.id,
        credit_account_id=salary_acct.id,
        description=f"Moved funds from wallet '{wallet.name}' back to salary account",
    )
    await session.commit()

    return {
        "transaction_id": tx.id,
        "status": tx.status,
        "moved_amount_kobo": tx.amount_kobo,
        "new_wallet_balance_kobo": await get_account_balance_kobo(session, wallet.id),
        "new_salary_balance_kobo": await get_account_balance_kobo(session, salary_acct.id),
    }
