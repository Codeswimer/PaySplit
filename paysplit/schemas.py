from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, EmailStr, Field, field_validator

from .enums import (
    AllocationMethod,
    BeneficiaryCategory,
    DestinationType,
    KycIdType,
    KycStatus,
    RuleStatus,
    UserRole,
    WalletCategory,
)

# Largest single amount in kobo (NGN 10bn). A signed 64-bit column overflows far
# above this, and rejecting it here turns an OverflowError 500 into a 422.
MAX_AMOUNT_KOBO = 1_000_000_000_000

class RegisterRequest(BaseModel):
    first_name: str = Field(..., min_length=1, max_length=100, examples=["Adedapo"])
    last_name: str = Field(..., min_length=1, max_length=100, examples=["Oluwaseun"])
    email: EmailStr = Field(..., examples=["adedapo@example.com"])
    password: str = Field(..., min_length=8, max_length=128, examples=["StrongPass123!"])
    confirm_password: str = Field(..., min_length=8, max_length=128, examples=["StrongPass123!"])

    @field_validator("confirm_password")
    @classmethod
    def passwords_match(cls, v: str, info) -> str:
        if "password" in info.data and v != info.data["password"]:
            raise ValueError("Password and confirm_password do not match.")
        return v


class VerifyEmailRequest(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=4, max_length=12, examples=["123456"])


class LoginRequest(BaseModel):
    email: EmailStr = Field(..., examples=["adedapo@example.com"])
    password: str = Field(..., examples=["StrongPass123!"])


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    email: EmailStr
    code: str
    new_password: str = Field(..., min_length=8, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_minutes: int
    user_id: str
    email: str
    role: UserRole
    is_email_verified: bool
    kyc_status: KycStatus


class ProfileUpdateRequest(BaseModel):
    country: str = Field(..., min_length=2, max_length=10, examples=["NG"])
    phone_number: str = Field(..., min_length=7, max_length=25, examples=["+2348012345678"])
    expected_salary_day: Optional[int] = Field(default=25, ge=1, le=31, examples=[25])


class KycSubmitRequest(BaseModel):
    id_type: KycIdType = Field(..., examples=["nin"])
    id_number: str = Field(..., min_length=6, max_length=32, examples=["12345678901"])
    selfie_base64: str = Field(
        ...,
        min_length=10,
        examples=["data:image/jpeg;base64,/9j/4AAQSkZJRgABAQEASABIAAD..."],
    )


class WalletCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, examples=["Emergency & Savings"])
    category: WalletCategory = Field(default=WalletCategory.SAVINGS)
    target_amount_kobo: Optional[int] = Field(
        default=None, gt=0, le=MAX_AMOUNT_KOBO, examples=[20000000]
    )
    description: Optional[str] = Field(default=None, max_length=255)


class WalletUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    category: Optional[WalletCategory] = None
    target_amount_kobo: Optional[int] = Field(default=None, gt=0, le=MAX_AMOUNT_KOBO)
    description: Optional[str] = Field(default=None, max_length=255)


class WalletMoveToSalaryRequest(BaseModel):
    amount_kobo: int = Field(..., gt=0, le=MAX_AMOUNT_KOBO, examples=[5000000])
    idempotency_key: str = Field(..., min_length=6, max_length=120, examples=["move-wallet-001"])


class BeneficiaryCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, examples=["Mother"])
    category: BeneficiaryCategory = Field(default=BeneficiaryCategory.FAMILY)
    bank_code: str = Field(..., min_length=3, max_length=20, examples=["058"])
    bank_name: str = Field(..., min_length=2, max_length=120, examples=["GTBank"])
    account_number: str = Field(..., min_length=10, max_length=10, examples=["0123456789"])
    narration: Optional[str] = Field(default=None, max_length=140, examples=["Monthly upkeep"])


class BeneficiaryUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    narration: Optional[str] = Field(default=None, max_length=140)


class SplitRuleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, examples=["Tithe 10%"])
    destination_type: DestinationType = Field(..., examples=["beneficiary"])
    destination_id: str = Field(..., examples=["uuid-of-wallet-or-beneficiary"])
    allocation_method: AllocationMethod = Field(..., examples=["percentage"])
    allocation_value: int = Field(
        ...,
        gt=0,
        le=MAX_AMOUNT_KOBO,
        description="Amount in kobo if method=fixed; Basis Points (e.g., 10% = 1000, max 10000) if method=percentage.",
        examples=[1000],
    )
    priority: int = Field(default=5, ge=1, le=10, examples=[1])
    activate_immediately: bool = Field(default=True)


class SplitRuleUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    allocation_method: Optional[AllocationMethod] = None
    allocation_value: Optional[int] = Field(
        default=None, gt=0, le=MAX_AMOUNT_KOBO
    )
    priority: Optional[int] = Field(default=None, ge=1, le=10)
    status: Optional[RuleStatus] = None


class ManualRunSplitRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=6, max_length=120, examples=["manual-split-dec-2026"])
    gross_salary_kobo: Optional[int] = Field(
        default=None,
        gt=0,
        le=MAX_AMOUNT_KOBO,
        description="Optional gross salary reference in kobo; defaults to current salary account balance.",
        examples=[60000000],
    )


class SimulatePayinRequest(BaseModel):
    user_id: Optional[str] = Field(default=None, description="Target user ID (defaults to authenticated user if self-testing).")
    amount_kobo: int = Field(..., gt=0, le=MAX_AMOUNT_KOBO, examples=[60000000])
    idempotency_key: str = Field(..., min_length=6, max_length=120, examples=["salary-payin-2026-12"])
    auto_split: bool = Field(default=True)
