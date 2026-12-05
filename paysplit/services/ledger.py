from __future__ import annotations

import json
from typing import Any, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import (
    AccountType,
    AllocationMethod,
    EntryDirection,
    RuleStatus,
    TxStatus,
    TxType,
)
from ..models import (
    Account,
    AuditLog,
    LedgerEntry,
    LedgerTransaction,
    Notification,
    SplitRule,
    User,
)
from ..providers.email import email_provider

def kobo_to_naira_str(amount_kobo: int) -> str:
    sign = "-" if amount_kobo < 0 else ""
    abs_val = abs(amount_kobo)
    return f"{sign}NGN {abs_val // 100:,}.{abs_val % 100:02d}"


async def get_account_balance_kobo(session: AsyncSession, account_id: str) -> int:
    credit_stmt = select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
        LedgerEntry.account_id == account_id,
        LedgerEntry.direction == EntryDirection.CREDIT,
    )
    debit_stmt = select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
        LedgerEntry.account_id == account_id,
        LedgerEntry.direction == EntryDirection.DEBIT,
    )
    credits = (await session.execute(credit_stmt)).scalar_one()
    debits = (await session.execute(debit_stmt)).scalar_one()
    return int(credits) - int(debits)


async def get_or_create_system_account(session: AsyncSession, acct_type: AccountType, name: str) -> Account:
    # No unique constraint guards system accounts, so take the oldest row rather
    # than blowing up if a race ever inserts a duplicate.
    stmt = (
        select(Account)
        .where(Account.user_id.is_(None), Account.account_type == acct_type)
        .order_by(Account.created_at.asc())
        .limit(1)
    )
    acct = (await session.execute(stmt)).scalar_one_or_none()
    if acct:
        return acct
    acct = Account(
        user_id=None,
        account_type=acct_type,
        name=name,
        currency="NGN",
    )
    session.add(acct)
    await session.flush()
    return acct


async def post_double_entry_transaction(
    session: AsyncSession,
    *,
    user_id: str,
    idempotency_key: str,
    tx_type: TxType,
    status_val: TxStatus,
    amount_kobo: int,
    debit_account_id: str,
    credit_account_id: str,
    description: str,
    split_run_id: Optional[str] = None,
    split_rule_id: Optional[str] = None,
    provider_reference: Optional[str] = None,
    failure_reason: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> LedgerTransaction:
    if amount_kobo <= 0:
        raise ValueError("Transaction amount in kobo must be strictly positive.")

    existing_stmt = select(LedgerTransaction).where(LedgerTransaction.idempotency_key == idempotency_key)
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing:
        return existing

    tx = LedgerTransaction(
        user_id=user_id,
        split_run_id=split_run_id,
        split_rule_id=split_rule_id,
        idempotency_key=idempotency_key,
        tx_type=tx_type,
        status=status_val,
        amount_kobo=amount_kobo,
        currency="NGN",
        description=description,
        provider_reference=provider_reference,
        failure_reason=failure_reason,
        metadata_json=json.dumps(metadata or {}),
    )
    session.add(tx)
    await session.flush()

    if status_val != TxStatus.FAILED:
        session.add_all(
            [
                LedgerEntry(
                    transaction_id=tx.id,
                    account_id=debit_account_id,
                    direction=EntryDirection.DEBIT,
                    amount_kobo=amount_kobo,
                    currency="NGN",
                ),
                LedgerEntry(
                    transaction_id=tx.id,
                    account_id=credit_account_id,
                    direction=EntryDirection.CREDIT,
                    amount_kobo=amount_kobo,
                    currency="NGN",
                ),
            ]
        )
        await session.flush()

    return tx


async def record_audit(
    session: AsyncSession,
    *,
    actor_user_id: Optional[str],
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    session.add(
        AuditLog(
            actor_user_id=actor_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            ip_address=ip_address,
            details_json=json.dumps(details or {}),
        )
    )


async def create_notification(
    session: AsyncSession,
    *,
    user: User,
    event_type: str,
    title: str,
    message: str,
    send_email_alert: bool = True,
) -> None:
    session.add(
        Notification(
            user_id=user.id,
            event_type=event_type,
            title=title,
            message=message,
        )
    )
    if send_email_alert:
        await email_provider.send_email(user.email, f"PaySplit: {title}", message)


async def get_user_salary_account(session: AsyncSession, user_id: str) -> Optional[Account]:
    stmt = (
        select(Account)
        .where(Account.user_id == user_id, Account.account_type == AccountType.SALARY_COLLECTION)
        .order_by(Account.created_at.asc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def ensure_percentage_budget(
    session: AsyncSession,
    *,
    user_id: str,
    added_bps: int,
    exclude_rule_id: Optional[str],
) -> None:
    """Reject a percentage rule that would push ACTIVE allocations above 100%.

    Only active rules consume the budget, since only those run during a split.
    """
    stmt = select(SplitRule).where(
        SplitRule.user_id == user_id,
        SplitRule.status == RuleStatus.ACTIVE,
        SplitRule.allocation_method == AllocationMethod.PERCENTAGE,
    )
    if exclude_rule_id:
        stmt = stmt.where(SplitRule.id != exclude_rule_id)
    others = list((await session.execute(stmt)).scalars().all())
    used_bps = sum(r.allocation_value for r in others)
    if used_bps + added_bps > 10_000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Active percentage allocations would total {(used_bps + added_bps) / 100:.2f}%; "
                "100% is the maximum."
            ),
        )
