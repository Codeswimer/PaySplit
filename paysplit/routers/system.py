from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import utcnow
from ..security import get_db

router = APIRouter()


@router.get("/health", tags=["System"])
async def health_check(session: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    await session.execute(select(1))
    return {
        "status": "healthy",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
        "timestamp": utcnow().isoformat(),
    }


@router.get("/api/v1/payments/config", tags=["System"])
async def payment_client_config() -> Dict[str, Any]:
    """Publishable Paystack key for client-side Inline checkout.

    Unauthenticated by design: the public key is not a secret. The secret key
    and webhook signing stay server-side.
    """
    return {
        "provider": "paystack",
        "environment": settings.ENVIRONMENT,
        "public_key": settings.PAYSTACK_PUBLIC_KEY or None,
    }
