from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..enums import (
    AccountType,
    DestinationType,
    KycStatus,
    RuleStatus,
    TxStatus,
    TxType,
)
from ..models import (
    Account,
    Beneficiary,
    LedgerTransaction,
    SplitExecutionRun,
    SplitRule,
    User,
)
from ..providers.paystack import get_payment_provider
from ..split_engine import RuleInput, compute_split_plan
from .ledger import (
    create_notification,
    get_account_balance_kobo,
    get_or_create_system_account,
    get_user_salary_account,
    kobo_to_naira_str,
    post_double_entry_transaction,
    record_audit,
)

async def execute_split_for_user(
    session: AsyncSession,
    *,
    user: User,
    idempotency_key: str,
    trigger_source: str,
    gross_salary_kobo: Optional[int] = None,
) -> SplitExecutionRun:
    existing_run_stmt = select(SplitExecutionRun).where(SplitExecutionRun.idempotency_key == idempotency_key)
    existing_run = (await session.execute(existing_run_stmt)).scalar_one_or_none()
    if existing_run:
        return existing_run

    if user.kyc_status != KycStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Identity verification (KYC) must be approved before executing salary splits.",
        )

    salary_acct_stmt = (
        select(Account)
        .where(Account.user_id == user.id, Account.account_type == AccountType.SALARY_COLLECTION)
        .with_for_update()
    )
    salary_acct = (await session.execute(salary_acct_stmt)).scalar_one_or_none()
    if not salary_acct:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dedicated salary collection account has not been provisioned yet.",
        )

    available_kobo = await get_account_balance_kobo(session, salary_acct.id)
    if available_kobo <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Insufficient available balance in salary collection account to execute split.",
        )

    base_salary = gross_salary_kobo if (gross_salary_kobo and gross_salary_kobo > 0) else available_kobo
    if base_salary > settings.VERIFIED_SINGLE_SPLIT_LIMIT_KOBO:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Split amount exceeds verified single-cycle transaction limit.",
        )

    rules_stmt = select(SplitRule).where(
        SplitRule.user_id == user.id,
        SplitRule.status == RuleStatus.ACTIVE,
    )
    active_rules = list((await session.execute(rules_stmt)).scalars().all())
    if not active_rules:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active split rules configured. Activate at least one rule before running a split.",
        )

    rule_inputs = [
        RuleInput(
            rule_id=r.id,
            rule_name=r.name,
            destination_type=r.destination_type,
            destination_id=r.destination_id,
            allocation_method=r.allocation_method,
            allocation_value=r.allocation_value,
            priority=r.priority,
            created_at=r.created_at,
        )
        for r in active_rules
    ]

    plan = compute_split_plan(
        gross_salary_kobo=base_salary,
        available_balance_kobo=available_kobo,
        rules=rule_inputs,
    )

    run = SplitExecutionRun(
        user_id=user.id,
        idempotency_key=idempotency_key,
        trigger_source=trigger_source,
        gross_salary_kobo=base_salary,
        total_allocated_kobo=0,
        remainder_kobo=available_kobo,
        status="processing",
    )
    session.add(run)
    await session.flush()

    clearing_acct = await get_or_create_system_account(
        session, AccountType.EXTERNAL_CLEARING, "External Beneficiary Payout Clearing"
    )
    pay_provider = get_payment_provider()

    actual_allocated_kobo = 0
    outcome_items: List[Dict[str, Any]] = []

    for alloc in plan.allocations:
        if not alloc.executed or alloc.allocated_kobo <= 0:
            outcome_items.append(
                {
                    "rule_id": alloc.rule_id,
                    "rule_name": alloc.rule_name,
                    "destination_type": alloc.destination_type.value,
                    "destination_id": alloc.destination_id,
                    "requested_kobo": alloc.requested_kobo,
                    "allocated_kobo": 0,
                    "status": "skipped",
                    "reason": alloc.skip_reason,
                }
            )
            continue

        item_idem_key = f"{idempotency_key}:rule:{alloc.rule_id}"

        if alloc.destination_type == DestinationType.WALLET:
            wallet_stmt = select(Account).where(
                Account.id == alloc.destination_id,
                Account.user_id == user.id,
                Account.account_type == AccountType.SAVINGS_WALLET,
            )
            wallet = (await session.execute(wallet_stmt)).scalar_one_or_none()
            if not wallet:
                outcome_items.append(
                    {
                        "rule_id": alloc.rule_id,
                        "rule_name": alloc.rule_name,
                        "status": "failed",
                        "reason": "wallet_not_found",
                    }
                )
                continue

            tx = await post_double_entry_transaction(
                session,
                user_id=user.id,
                idempotency_key=item_idem_key,
                tx_type=TxType.SPLIT_WALLET_ALLOCATION,
                status_val=TxStatus.SUCCESS,
                amount_kobo=alloc.allocated_kobo,
                debit_account_id=salary_acct.id,
                credit_account_id=wallet.id,
                description=f"Split allocation to wallet '{wallet.name}' ({alloc.rule_name})",
                split_run_id=run.id,
                split_rule_id=alloc.rule_id,
                metadata={"wallet_name": wallet.name},
            )
            actual_allocated_kobo += alloc.allocated_kobo
            outcome_items.append(
                {
                    "rule_id": alloc.rule_id,
                    "rule_name": alloc.rule_name,
                    "destination_type": "wallet",
                    "destination_name": wallet.name,
                    "allocated_kobo": alloc.allocated_kobo,
                    "transaction_id": tx.id,
                    "status": tx.status.value,
                }
            )

        elif alloc.destination_type == DestinationType.BENEFICIARY:
            ben_stmt = select(Beneficiary).where(
                Beneficiary.id == alloc.destination_id,
                Beneficiary.user_id == user.id,
            )
            ben = (await session.execute(ben_stmt)).scalar_one_or_none()
            if not ben:
                outcome_items.append(
                    {
                        "rule_id": alloc.rule_id,
                        "rule_name": alloc.rule_name,
                        "status": "failed",
                        "reason": "beneficiary_not_found",
                    }
                )
                continue

            # Deterministic reference so a retried allocation never creates a
            # second provider payout for the same rule in the same run.
            transfer_ref = item_idem_key

            # If a previous attempt already posted this allocation, do not pay again.
            existing_item_tx = (
                await session.execute(
                    select(LedgerTransaction).where(LedgerTransaction.idempotency_key == item_idem_key)
                )
            ).scalar_one_or_none()
            if existing_item_tx:
                if existing_item_tx.status != TxStatus.FAILED:
                    actual_allocated_kobo += alloc.allocated_kobo
                outcome_items.append(
                    {
                        "rule_id": alloc.rule_id,
                        "rule_name": alloc.rule_name,
                        "destination_type": "beneficiary",
                        "destination_name": ben.name,
                        "allocated_kobo": alloc.allocated_kobo if existing_item_tx.status != TxStatus.FAILED else 0,
                        "transaction_id": existing_item_tx.id,
                        "provider_reference": existing_item_tx.provider_reference,
                        "status": existing_item_tx.status.value,
                        "replayed": True,
                    }
                )
                continue

            trf_result = await pay_provider.initiate_transfer(
                amount_kobo=alloc.allocated_kobo,
                recipient_name=ben.account_name,
                account_number=ben.account_number,
                bank_code=ben.bank_code,
                reason=ben.narration or f"PaySplit: {alloc.rule_name}",
                reference=transfer_ref,
                existing_recipient_code=ben.provider_recipient_code,
            )
            if trf_result.recipient_code and not ben.provider_recipient_code:
                ben.provider_recipient_code = trf_result.recipient_code

            tx = await post_double_entry_transaction(
                session,
                user_id=user.id,
                idempotency_key=item_idem_key,
                tx_type=TxType.SPLIT_BENEFICIARY_PAYOUT,
                status_val=trf_result.status,
                amount_kobo=alloc.allocated_kobo,
                debit_account_id=salary_acct.id,
                credit_account_id=clearing_acct.id,
                description=f"Beneficiary payout to {ben.name} ({ben.bank_name})",
                split_run_id=run.id,
                split_rule_id=alloc.rule_id,
                provider_reference=trf_result.reference,
                failure_reason=None if trf_result.status != TxStatus.FAILED else trf_result.message,
                metadata={"beneficiary_name": ben.name, "bank_name": ben.bank_name},
            )
            if trf_result.status != TxStatus.FAILED:
                actual_allocated_kobo += alloc.allocated_kobo
            else:
                await create_notification(
                    session,
                    user=user,
                    event_type="transfer_failed",
                    title="Beneficiary Transfer Failed",
                    message=f"Transfer of {kobo_to_naira_str(alloc.allocated_kobo)} to {ben.name} failed: {trf_result.message}",
                )

            outcome_items.append(
                {
                    "rule_id": alloc.rule_id,
                    "rule_name": alloc.rule_name,
                    "destination_type": "beneficiary",
                    "destination_name": ben.name,
                    "allocated_kobo": alloc.allocated_kobo if trf_result.status != TxStatus.FAILED else 0,
                    "transaction_id": tx.id,
                    "provider_reference": trf_result.reference,
                    "status": tx.status.value,
                }
            )

    final_salary_balance = await get_account_balance_kobo(session, salary_acct.id)
    run.total_allocated_kobo = actual_allocated_kobo
    run.remainder_kobo = final_salary_balance
    run.status = "completed"
    run.summary_json = json.dumps(outcome_items)

    await record_audit(
        session,
        actor_user_id=user.id,
        action="split.executed",
        resource_type="split_execution_run",
        resource_id=run.id,
        details={
            "trigger": trigger_source,
            "gross_salary_kobo": base_salary,
            "allocated_kobo": actual_allocated_kobo,
            "remainder_kobo": final_salary_balance,
        },
    )

    await create_notification(
        session,
        user=user,
        event_type="split_executed",
        title="Salary Split Executed",
        message=(
            f"Your split run ({trigger_source}) allocated {kobo_to_naira_str(actual_allocated_kobo)}. "
            f"Remaining salary account balance: {kobo_to_naira_str(final_salary_balance)}."
        ),
    )

    return run


async def process_incoming_salary_payin(
    session: AsyncSession,
    *,
    user: User,
    amount_kobo: int,
    idempotency_key: str,
    provider_reference: str,
    auto_split: bool = True,
) -> Tuple[LedgerTransaction, Optional[SplitExecutionRun]]:
    if amount_kobo <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Pay-in amount must be > 0 kobo.")

    from ..config import settings as _settings

    if user.kyc_status != KycStatus.APPROVED:
        if amount_kobo > _settings.UNVERIFIED_PAYIN_LIMIT_KOBO:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Unverified accounts may only receive up to "
                    f"{_settings.UNVERIFIED_PAYIN_LIMIT_KOBO} kobo per pay-in; complete KYC for higher limits."
                ),
            )

    salary_acct = await get_user_salary_account(session, user.id)
    if not salary_acct:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User does not have a provisioned virtual collection account.",
        )

    funding_acct = await get_or_create_system_account(
        session, AccountType.SYSTEM_FUNDING, "External Salary Pay-In Settlement"
    )

    payin_tx = await post_double_entry_transaction(
        session,
        user_id=user.id,
        idempotency_key=f"payin:{idempotency_key}",
        tx_type=TxType.SALARY_PAYIN,
        status_val=TxStatus.SUCCESS,
        amount_kobo=amount_kobo,
        debit_account_id=funding_acct.id,
        credit_account_id=salary_acct.id,
        description=f"Salary deposit received into {salary_acct.virtual_account_number}",
        provider_reference=provider_reference,
    )

    split_run: Optional[SplitExecutionRun] = None
    if auto_split:
        active_count_stmt = select(func.count(SplitRule.id)).where(
            SplitRule.user_id == user.id,
            SplitRule.status == RuleStatus.ACTIVE,
        )
        active_count = (await session.execute(active_count_stmt)).scalar_one()
        if active_count > 0:
            split_run = await execute_split_for_user(
                session,
                user=user,
                idempotency_key=f"autosplit:{idempotency_key}",
                trigger_source="salary_payin",
                gross_salary_kobo=amount_kobo,
            )

    return payin_tx, split_run
