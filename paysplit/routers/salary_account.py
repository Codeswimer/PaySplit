from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import User
from ..security import get_db, require_verified_email
from ..services.ledger import (
    get_account_balance_kobo,
    get_user_salary_account,
    kobo_to_naira_str,
)

router = APIRouter()


@router.get("/api/v1/salary-account", tags=["Salary Account"])
async def get_salary_account_details(
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    salary_acct = await get_user_salary_account(session, user.id)
    if not salary_acct:
        return {
            "provisioned": False,
            "kyc_status": user.kyc_status,
            "message": "Complete KYC verification to unlock your dedicated salary collection account.",
        }
    balance_kobo = await get_account_balance_kobo(session, salary_acct.id)
    return {
        "provisioned": True,
        "account_id": salary_acct.id,
        "account_number": salary_acct.virtual_account_number,
        "account_name": salary_acct.virtual_account_name,
        "bank_name": salary_acct.virtual_bank_name,
        "currency": salary_acct.currency,
        "available_balance_kobo": balance_kobo,
        "available_balance_formatted": kobo_to_naira_str(balance_kobo),
        "expected_salary_day": user.expected_salary_day,
    }
