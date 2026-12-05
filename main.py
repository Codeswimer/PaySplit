"""PaySplit API entrypoint: builds the FastAPI app and mounts the routers."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from paysplit.config import settings
from paysplit.routers import (
    system,
    auth,
    kyc,
    salary_account,
    wallets,
    beneficiaries,
    split_rules,
    splits,
    webhooks,
    dashboard,
    notifications,
    admin,
)
from paysplit.scheduler import lifespan


app = FastAPI(
    title="PaySplit API",
    version=settings.APP_VERSION,
    description=(
        "Automated salary-splitting fintech backend featuring double-entry kobo ledgering, "
        "Dojah Nigerian NIN/BVN + liveness verification, Paystack dedicated virtual accounts & transfers, "
        "deterministic priority split rules, idempotent execution, and downloadable statements."
    ),
    lifespan=lifespan,
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-XSS-Protection", "1; mode=block")
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
        return response


app.add_middleware(SecurityHeadersMiddleware)


for router in (
    system.router,
    auth.router,
    kyc.router,
    salary_account.router,
    wallets.router,
    beneficiaries.router,
    split_rules.router,
    splits.router,
    webhooks.router,
    dashboard.router,
    notifications.router,
    admin.router,
):
    app.include_router(router)
