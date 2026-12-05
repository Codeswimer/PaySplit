from __future__ import annotations

import logging
from typing import Any, Dict

import httpx
from fastapi.security import HTTPBearer
from passlib.context import CryptContext
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


logger = logging.getLogger("paysplit")


DEFAULT_SECRET_KEY = "change-me-in-production-super-secret-jwt-key-2026"


class Settings(BaseSettings):
    # `.env` is the virtualenv directory here, so secrets live in `.env.local`.
    model_config = SettingsConfigDict(
        env_file=".env.local", env_file_encoding="utf-8", extra="ignore"
    )

    APP_NAME: str = "PaySplit API"
    APP_VERSION: str = "1.2.0"
    ENVIRONMENT: str = "sandbox"
    SECRET_KEY: str = Field(default=DEFAULT_SECRET_KEY)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 120

    # Sandbox can run without live vendor credentials. Outside sandbox, every
    # provider call must fail loudly instead of inventing a result.
    ALLOW_PROVIDER_MOCKS: bool = True

    DATABASE_URL: str = "sqlite+aiosqlite:///./paysplit.db"

    PAYSTACK_BASE_URL: str = "https://api.paystack.co"
    # Publishable key, safe to hand to browsers for Inline checkout.
    PAYSTACK_PUBLIC_KEY: str = ""
    PAYSTACK_SECRET_KEY: str = ""
    PAYSTACK_PREFERRED_BANK: str = "test-bank"

    DOJAH_BASE_URL: str = "https://sandbox.dojah.io"
    DOJAH_APP_ID: str = ""
    DOJAH_SECRET_KEY: str = ""

    RESEND_API_KEY: str = ""
    EMAIL_FROM: str = "noreply@paysplit.app"

    VERIFIED_SINGLE_SPLIT_LIMIT_KOBO: int = 1_000_000_000
    # Tiered cap for users who have not completed KYC (NGN 100,000).
    UNVERIFIED_PAYIN_LIMIT_KOBO: int = 10_000_000


settings = Settings()


pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


bearer_scheme = HTTPBearer(auto_error=False)


def provider_mocks_allowed() -> bool:
    """True when sandbox may synthesise provider results instead of calling out."""
    return settings.ALLOW_PROVIDER_MOCKS and settings.ENVIRONMENT == "sandbox"


def mask_id_number(id_number: str) -> str:
    return f"{'*' * max(0, len(id_number) - 4)}{id_number[-4:]}"


def strip_data_uri(image_payload: str) -> str:
    """Drop a `data:image/...;base64,` prefix; providers want bare base64."""
    return image_payload.split(",", 1)[1] if image_payload.startswith("data:") else image_payload


def _json_or_empty(response: httpx.Response) -> Dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}
