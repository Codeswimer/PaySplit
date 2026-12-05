from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from sqlalchemy import select

from .config import DEFAULT_SECRET_KEY, logger, provider_mocks_allowed, settings
from .db import AsyncSessionLocal, Base, engine
from .enums import KycStatus
from .models import SplitExecutionRun, User
from .services.execution import execute_split_for_user
from .services.ledger import get_account_balance_kobo, get_user_salary_account

scheduler = AsyncIOScheduler(timezone="UTC")


async def scheduled_pay_cycle_check() -> None:
    """Run each user's split on their configured pay day, once per month.

    Without a pay-in event we only know the salary account balance, so that
    becomes the gross reference for percentage rules.
    """
    today = datetime.now(timezone.utc)
    cycle_tag = today.strftime("%Y-%m")
    next_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    days_in_month = (next_month - timedelta(days=1)).day

    async with AsyncSessionLocal() as session:
        stmt = select(User.id).where(
            User.kyc_status == KycStatus.APPROVED,
            User.expected_salary_day.is_not(None),
        )
        user_ids = list((await session.execute(stmt)).scalars().all())

    for user_id in user_ids:
        # One session per user: a single failure must not roll back the batch.
        async with AsyncSessionLocal() as session:
            try:
                user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
                if not user:
                    continue

                effective_day = min(user.expected_salary_day or 28, days_in_month)
                if today.day != effective_day:
                    continue

                salary_acct = await get_user_salary_account(session, user.id)
                if not salary_acct:
                    continue
                balance_kobo = await get_account_balance_kobo(session, salary_acct.id)
                if balance_kobo <= 0:
                    continue

                idem_key = f"cycle:{cycle_tag}:{user.id}"
                existing = (
                    await session.execute(
                        select(SplitExecutionRun).where(SplitExecutionRun.idempotency_key == idem_key)
                    )
                ).scalar_one_or_none()
                if existing:
                    continue

                await execute_split_for_user(
                    session,
                    user=user,
                    idempotency_key=idem_key,
                    trigger_source="scheduler",
                    gross_salary_kobo=balance_kobo,
                )
                await session.commit()
            except Exception:
                await session.rollback()
                logger.exception("Scheduled pay-cycle split failed for user %s", user_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.SECRET_KEY == DEFAULT_SECRET_KEY and not provider_mocks_allowed():
        raise RuntimeError(
            "SECRET_KEY must be configured outside sandbox; refusing to sign tokens with the default key."
        )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    scheduler.add_job(scheduled_pay_cycle_check, "interval", hours=6, id="paysplit_cycle_watcher", replace_existing=True)
    scheduler.start()
    logger.info("PaySplit database initialized and APScheduler started.")
    yield
    scheduler.shutdown(wait=False)
    await engine.dispose()
