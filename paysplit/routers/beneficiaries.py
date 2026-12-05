from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Beneficiary, User
from ..providers.paystack import get_payment_provider
from ..schemas import BeneficiaryCreateRequest, BeneficiaryUpdateRequest
from ..security import get_db, require_verified_email

router = APIRouter()


@router.post("/api/v1/beneficiaries", status_code=status.HTTP_201_CREATED, tags=["Beneficiaries"])
async def create_beneficiary(
    payload: BeneficiaryCreateRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    pay_provider = get_payment_provider()
    resolved = await pay_provider.resolve_bank_account(payload.account_number, payload.bank_code)

    ben = Beneficiary(
        user_id=user.id,
        name=payload.name.strip(),
        category=payload.category,
        bank_code=payload.bank_code.strip(),
        bank_name=payload.bank_name.strip(),
        account_number=resolved.account_number,
        account_name=resolved.account_name,
        narration=payload.narration,
    )
    session.add(ben)
    await session.commit()

    return {
        "id": ben.id,
        "name": ben.name,
        "category": ben.category,
        "bank_name": ben.bank_name,
        "bank_code": ben.bank_code,
        "account_number_masked": f"******{ben.account_number[-4:]}",
        "resolved_account_name": ben.account_name,
        "narration": ben.narration,
    }


@router.get("/api/v1/beneficiaries", tags=["Beneficiaries"])
async def list_beneficiaries(
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    stmt = select(Beneficiary).where(Beneficiary.user_id == user.id, Beneficiary.is_active.is_(True))
    items = list((await session.execute(stmt)).scalars().all())
    return [
        {
            "id": b.id,
            "name": b.name,
            "category": b.category,
            "bank_name": b.bank_name,
            "bank_code": b.bank_code,
            "account_number_masked": f"******{b.account_number[-4:]}",
            "account_name": b.account_name,
            "narration": b.narration,
            "created_at": b.created_at.isoformat(),
        }
        for b in items
    ]


@router.patch("/api/v1/beneficiaries/{beneficiary_id}", tags=["Beneficiaries"])
async def update_beneficiary(
    beneficiary_id: str,
    payload: BeneficiaryUpdateRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    stmt = select(Beneficiary).where(
        Beneficiary.id == beneficiary_id,
        Beneficiary.user_id == user.id,
        Beneficiary.is_active.is_(True),
    )
    ben = (await session.execute(stmt)).scalar_one_or_none()
    if not ben:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Beneficiary not found.")

    if payload.name is not None:
        ben.name = payload.name.strip()
    if payload.narration is not None:
        ben.narration = payload.narration
    await session.commit()
    return {
        "id": ben.id,
        "name": ben.name,
        "category": ben.category,
        "bank_name": ben.bank_name,
        "bank_code": ben.bank_code,
        "account_number_masked": f"******{ben.account_number[-4:]}",
        "resolved_account_name": ben.account_name,
        "narration": ben.narration,
    }


@router.delete("/api/v1/beneficiaries/{beneficiary_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Beneficiaries"])
async def delete_beneficiary(
    beneficiary_id: str,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> None:
    stmt = select(Beneficiary).where(
        Beneficiary.id == beneficiary_id,
        Beneficiary.user_id == user.id,
        Beneficiary.is_active.is_(True),
    )
    ben = (await session.execute(stmt)).scalar_one_or_none()
    if not ben:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Beneficiary not found.")
    ben.is_active = False
    await session.commit()
