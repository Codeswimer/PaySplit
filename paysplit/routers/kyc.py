from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import AccountType, KycStatus
from ..models import Account, User
from ..providers.kyc import get_verification_provider
from ..providers.paystack import get_payment_provider
from ..schemas import KycSubmitRequest, ProfileUpdateRequest
from ..security import get_db, require_verified_email
from ..services.ledger import create_notification, get_user_salary_account, record_audit

router = APIRouter()


@router.patch("/api/v1/profile", tags=["Onboarding & KYC"])
async def update_profile(
    payload: ProfileUpdateRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    user.country = payload.country.upper()
    user.phone_number = payload.phone_number.strip()
    if payload.expected_salary_day is not None:
        user.expected_salary_day = payload.expected_salary_day
    await session.commit()
    return {
        "user_id": user.id,
        "country": user.country,
        "phone_number": user.phone_number,
        "expected_salary_day": user.expected_salary_day,
        "kyc_status": user.kyc_status,
    }


@router.post("/api/v1/kyc/verify", tags=["Onboarding & KYC"])
async def submit_kyc(
    payload: KycSubmitRequest,
    request: Request,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    provider = get_verification_provider(user.country)
    outcome = await provider.verify_identity_and_liveness(
        user=user,
        id_type=payload.id_type,
        id_number=payload.id_number.strip(),
        selfie_base64=payload.selfie_base64,
    )

    user.kyc_status = outcome.status
    user.kyc_id_type = payload.id_type
    user.kyc_id_masked = outcome.masked_id
    user.kyc_reference = outcome.reference
    user.kyc_rejection_reason = None if outcome.status == KycStatus.APPROVED else outcome.message

    virtual_account_info = None
    if outcome.status == KycStatus.APPROVED:
        salary_acct = await get_user_salary_account(session, user.id)
        if not salary_acct:
            pay_provider = get_payment_provider()
            dva = await pay_provider.provision_virtual_account(user)
            salary_acct = Account(
                user_id=user.id,
                account_type=AccountType.SALARY_COLLECTION,
                currency="NGN",
                name="Primary Salary Collection Account",
                virtual_account_number=dva.account_number,
                virtual_account_name=dva.account_name,
                virtual_bank_name=dva.bank_name,
                provider_customer_code=dva.customer_code,
                provider_account_id=dva.provider_account_id,
            )
            session.add(salary_acct)
            await session.flush()

        virtual_account_info = {
            "account_id": salary_acct.id,
            "account_number": salary_acct.virtual_account_number,
            "account_name": salary_acct.virtual_account_name,
            "bank_name": salary_acct.virtual_bank_name,
        }

    await record_audit(
        session,
        actor_user_id=user.id,
        action="kyc.submitted",
        resource_type="user",
        resource_id=user.id,
        ip_address=request.client.host if request.client else None,
        details={"status": outcome.status.value, "reference": outcome.reference},
    )
    await create_notification(
        session,
        user=user,
        event_type=f"kyc_{outcome.status.value}",
        title=f"Identity Verification {outcome.status.value.replace('_', ' ').title()}",
        message=outcome.message,
    )
    await session.commit()

    return {
        "kyc_status": user.kyc_status,
        "reference": user.kyc_reference,
        "masked_id": user.kyc_id_masked,
        "message": outcome.message,
        "salary_collection_account": virtual_account_info,
    }
