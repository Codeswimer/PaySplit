from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import pwd_context, settings
from ..db import as_utc, utcnow
from ..enums import UserRole
from ..models import User
from ..providers.email import email_provider
from ..schemas import (
    LoginRequest,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RegisterRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from ..security import auth_rate_limiter, create_access_token, get_current_user, get_db
from ..services.ledger import record_audit

router = APIRouter()


@router.post("/api/v1/auth/register", status_code=status.HTTP_201_CREATED, tags=["Auth"])
async def register(
    payload: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    auth_rate_limiter.check(f"register:{request.client.host if request.client else 'unknown'}")

    existing = (await session.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account with this email already exists.")

    otp = f"{secrets.randbelow(900000) + 100000}"
    user = User(
        first_name=payload.first_name.strip(),
        last_name=payload.last_name.strip(),
        email=payload.email.lower(),
        password_hash=pwd_context.hash(payload.password),
        # Role is never taken from the request body; promote admins out of band.
        role=UserRole.USER,
        is_email_verified=False,
        email_verification_code=otp,
        email_verification_expires_at=utcnow() + timedelta(minutes=30),
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError:
        # Two simultaneous signups with the same email: the unique index wins.
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    await record_audit(
        session,
        actor_user_id=user.id,
        action="auth.register",
        resource_type="user",
        resource_id=user.id,
        ip_address=request.client.host if request.client else None,
    )
    await session.commit()

    await email_provider.send_email(
        user.email,
        "Verify your PaySplit email",
        f"Welcome to PaySplit, {user.first_name}! Your verification code is: {otp}",
    )

    return {
        "message": "Registration successful. Please verify your email using the OTP sent.",
        "user_id": user.id,
        "email": user.email,
        "sandbox_verification_otp": otp if settings.ENVIRONMENT == "sandbox" else None,
    }


@router.post("/api/v1/auth/verify-email", tags=["Auth"])
async def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    auth_rate_limiter.check(f"verify:{payload.email.lower()}")
    user = (await session.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")

    if user.is_email_verified:
        return {"message": "Email is already verified.", "is_email_verified": True}

    if (
        not user.email_verification_code
        or user.email_verification_code != payload.code.strip()
        or (user.email_verification_expires_at and as_utc(user.email_verification_expires_at) < utcnow())
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired verification code.")

    user.is_email_verified = True
    user.email_verification_code = None
    user.email_verification_expires_at = None

    await record_audit(
        session,
        actor_user_id=user.id,
        action="auth.email_verified",
        resource_type="user",
        resource_id=user.id,
        ip_address=request.client.host if request.client else None,
    )
    await session.commit()
    return {"message": "Email verified successfully. You may now complete your profile and KYC.", "is_email_verified": True}


@router.post("/api/v1/auth/login", response_model=TokenResponse, tags=["Auth"])
async def login(
    payload: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> TokenResponse:
    auth_rate_limiter.check(f"login:{request.client.host if request.client else 'unknown'}")
    user = (await session.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    if not user or not pwd_context.verify(payload.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")

    token = create_access_token(user.id, user.role.value, user.token_version)
    await record_audit(
        session,
        actor_user_id=user.id,
        action="auth.login",
        resource_type="user",
        resource_id=user.id,
        ip_address=request.client.host if request.client else None,
    )
    await session.commit()

    return TokenResponse(
        access_token=token,
        expires_in_minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES,
        user_id=user.id,
        email=user.email,
        role=user.role,
        is_email_verified=user.is_email_verified,
        kyc_status=user.kyc_status,
    )


@router.post("/api/v1/auth/logout", tags=["Auth"])
async def logout(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    # Bumping the version invalidates every token issued so far, this one included.
    user.token_version += 1
    await record_audit(
        session,
        actor_user_id=user.id,
        action="auth.logout",
        resource_type="user",
        resource_id=user.id,
    )
    await session.commit()
    return {"message": "Signed out."}


@router.post("/api/v1/auth/password-reset/request", tags=["Auth"])
async def request_password_reset(
    payload: PasswordResetRequest,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    reset_email = payload.email.lower()
    auth_rate_limiter.check(f"reset-request:{reset_email}")
    user = (await session.execute(select(User).where(User.email == reset_email))).scalar_one_or_none()
    if user:
        code = f"{secrets.randbelow(900000) + 100000}"
        user.password_reset_code = code
        user.password_reset_expires_at = utcnow() + timedelta(minutes=15)
        await session.commit()
        await email_provider.send_email(user.email, "PaySplit Password Reset", f"Your reset code is: {code}")
        return {
            "message": "If the email exists, a password reset code has been sent.",
            "sandbox_reset_code": code if settings.ENVIRONMENT == "sandbox" else None,
        }
    return {"message": "If the email exists, a password reset code has been sent."}


@router.post("/api/v1/auth/password-reset/confirm", tags=["Auth"])
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    auth_rate_limiter.check(f"reset-confirm:{payload.email.lower()}")
    user = (await session.execute(select(User).where(User.email == payload.email.lower()))).scalar_one_or_none()
    if (
        not user
        or not user.password_reset_code
        or user.password_reset_code != payload.code.strip()
        or not user.password_reset_expires_at
        or as_utc(user.password_reset_expires_at) < utcnow()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired password reset code."
        )

    user.password_hash = pwd_context.hash(payload.new_password)
    user.password_reset_code = None
    user.password_reset_expires_at = None
    # Log out every device holding a token issued before this reset.
    user.token_version += 1
    await session.commit()
    return {"message": "Password reset successful."}
