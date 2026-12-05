from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import (
    AccountType,
    AllocationMethod,
    DestinationType,
    KycStatus,
    RuleStatus,
)
from ..models import Account, Beneficiary, SplitRule, User
from ..schemas import SplitRuleCreateRequest, SplitRuleUpdateRequest
from ..security import get_db, require_verified_email
from ..services.ledger import ensure_percentage_budget, kobo_to_naira_str, record_audit

router = APIRouter()


@router.post("/api/v1/split-rules", status_code=status.HTTP_201_CREATED, tags=["Split Rules"])
async def create_split_rule(
    payload: SplitRuleCreateRequest,
    request: Request,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    if payload.allocation_method == AllocationMethod.PERCENTAGE and payload.allocation_value > 10_000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Percentage allocation cannot exceed 100% (10,000 basis points).",
        )

    if payload.destination_type == DestinationType.WALLET:
        dest = (
            await session.execute(
                select(Account).where(
                    Account.id == payload.destination_id,
                    Account.user_id == user.id,
                    Account.account_type == AccountType.SAVINGS_WALLET,
                )
            )
        ).scalar_one_or_none()
    else:
        dest = (
            await session.execute(
                select(Beneficiary).where(
                    Beneficiary.id == payload.destination_id,
                    Beneficiary.user_id == user.id,
                )
            )
        ).scalar_one_or_none()

    if not dest:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Selected destination was not found.")

    dup_stmt = select(SplitRule).where(
        SplitRule.user_id == user.id,
        SplitRule.destination_type == payload.destination_type,
        SplitRule.destination_id == payload.destination_id,
    )
    if (await session.execute(dup_stmt)).scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This destination already has a split rule. Update or delete the existing rule instead.",
        )

    desired_status = RuleStatus.ACTIVE if payload.activate_immediately else RuleStatus.DRAFT
    if payload.allocation_method == AllocationMethod.PERCENTAGE and desired_status == RuleStatus.ACTIVE:
        await ensure_percentage_budget(
            session,
            user_id=user.id,
            added_bps=payload.allocation_value,
            exclude_rule_id=None,
        )
    rule = SplitRule(
        user_id=user.id,
        name=payload.name.strip(),
        destination_type=payload.destination_type,
        destination_id=payload.destination_id,
        allocation_method=payload.allocation_method,
        allocation_value=payload.allocation_value,
        priority=payload.priority,
        status=desired_status,
    )
    session.add(rule)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This destination already has a split rule. Update or delete the existing rule instead.",
        )

    await record_audit(
        session,
        actor_user_id=user.id,
        action="split_rule.created",
        resource_type="split_rule",
        resource_id=rule.id,
        ip_address=request.client.host if request.client else None,
        details={"method": rule.allocation_method.value, "value": rule.allocation_value, "priority": rule.priority},
    )
    await session.commit()

    return {
        "id": rule.id,
        "name": rule.name,
        "destination_type": rule.destination_type,
        "destination_id": rule.destination_id,
        "allocation_method": rule.allocation_method,
        "allocation_value": rule.allocation_value,
        "priority": rule.priority,
        "status": rule.status,
        "kyc_ready_to_execute": user.kyc_status == KycStatus.APPROVED,
    }


@router.get("/api/v1/split-rules", tags=["Split Rules"])
async def list_split_rules(
    rule_status: Optional[RuleStatus] = Query(default=None),
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    stmt = select(SplitRule).where(SplitRule.user_id == user.id)
    if rule_status:
        stmt = stmt.where(SplitRule.status == rule_status)
    stmt = stmt.order_by(SplitRule.priority.asc(), SplitRule.created_at.asc())
    rules = list((await session.execute(stmt)).scalars().all())

    return [
        {
            "id": r.id,
            "name": r.name,
            "destination_type": r.destination_type,
            "destination_id": r.destination_id,
            "allocation_method": r.allocation_method,
            "allocation_value": r.allocation_value,
            "display_value": (
                f"{r.allocation_value / 100:.2f}%"
                if r.allocation_method == AllocationMethod.PERCENTAGE
                else kobo_to_naira_str(r.allocation_value)
            ),
            "priority": r.priority,
            "status": r.status,
            "created_at": r.created_at.isoformat(),
        }
        for r in rules
    ]


@router.patch("/api/v1/split-rules/{rule_id}", tags=["Split Rules"])
async def update_split_rule(
    rule_id: str,
    payload: SplitRuleUpdateRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    rule = (
        await session.execute(select(SplitRule).where(SplitRule.id == rule_id, SplitRule.user_id == user.id))
    ).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Split rule not found.")

    next_method = payload.allocation_method or rule.allocation_method
    next_value = payload.allocation_value if payload.allocation_value is not None else rule.allocation_value
    next_status = payload.status or rule.status

    if next_method == AllocationMethod.PERCENTAGE and next_value > 10_000:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Percentage allocation cannot exceed 100% (10,000 basis points).",
        )
    if next_method == AllocationMethod.PERCENTAGE and next_status == RuleStatus.ACTIVE:
        await ensure_percentage_budget(
            session,
            user_id=user.id,
            added_bps=next_value,
            exclude_rule_id=rule.id,
        )

    if payload.name is not None:
        rule.name = payload.name.strip()
    rule.allocation_method = next_method
    rule.allocation_value = next_value
    if payload.priority is not None:
        rule.priority = payload.priority
    rule.status = next_status

    await session.commit()
    return {
        "id": rule.id,
        "name": rule.name,
        "allocation_method": rule.allocation_method,
        "allocation_value": rule.allocation_value,
        "priority": rule.priority,
        "status": rule.status,
    }


@router.delete("/api/v1/split-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Split Rules"])
async def delete_split_rule(
    rule_id: str,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Response:
    rule = (
        await session.execute(select(SplitRule).where(SplitRule.id == rule_id, SplitRule.user_id == user.id))
    ).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Split rule not found.")
    await session.delete(rule)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
