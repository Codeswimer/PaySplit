"""
Automated Test Suite for PaySplit Core Split Engine & API Flows
Run with: pytest -v
"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json

import jwt
import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from main import app
from paysplit.config import settings
from paysplit.db import AsyncSessionLocal, Base, engine
from paysplit.enums import (
    AccountType,
    AllocationMethod,
    BeneficiaryCategory,
    DestinationType,
    KycStatus,
    RuleStatus,
    TxStatus,
    TxType,
)
from paysplit.models import Account, Beneficiary, LedgerEntry, SplitExecutionRun, SplitRule, User
from paysplit.scheduler import scheduled_pay_cycle_check
from paysplit.schemas import MAX_AMOUNT_KOBO
from paysplit.security import create_access_token, get_current_user
from paysplit.services.ledger import (
    ensure_percentage_budget,
    get_account_balance_kobo,
    get_or_create_system_account,
    post_double_entry_transaction,
)
from paysplit.split_engine import RuleInput, compute_split_plan


def test_split_engine_600k_example():
    now = datetime.now(timezone.utc)
    rules = [
        RuleInput("r4", "Savings", DestinationType.WALLET, "w1", AllocationMethod.FIXED, 20_000_000, 4, now),
        RuleInput("r1", "Tithe 10%", DestinationType.BENEFICIARY, "b1", AllocationMethod.PERCENTAGE, 1_000, 1, now),
        RuleInput("r3", "Brother", DestinationType.BENEFICIARY, "b3", AllocationMethod.FIXED, 5_000_000, 3, now),
        RuleInput("r2", "Mother", DestinationType.BENEFICIARY, "b2", AllocationMethod.FIXED, 10_000_000, 2, now),
    ]

    plan = compute_split_plan(
        gross_salary_kobo=60_000_000,
        available_balance_kobo=60_000_000,
        rules=rules,
    )

    assert [a.rule_id for a in plan.allocations] == ["r1", "r2", "r3", "r4"]
    assert plan.total_allocated_kobo == 41_000_000
    assert plan.remainder_kobo == 19_000_000
    assert all(a.executed for a in plan.allocations)


def test_split_engine_tie_breaking_and_kobo_floor_rounding():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=5)

    rules = [
        RuleInput("later", "Second Created", DestinationType.WALLET, "w2", AllocationMethod.PERCENTAGE, 3333, 1, t1),
        RuleInput("earlier", "First Created", DestinationType.WALLET, "w1", AllocationMethod.PERCENTAGE, 3333, 1, t0),
    ]

    plan = compute_split_plan(
        gross_salary_kobo=10_001,
        available_balance_kobo=10_001,
        rules=rules,
    )

    assert [a.rule_id for a in plan.allocations] == ["earlier", "later"]
    assert plan.allocations[0].allocated_kobo == 3_333
    assert plan.allocations[1].allocated_kobo == 3_333
    assert plan.total_allocated_kobo == 6_666
    assert plan.remainder_kobo == 3_335


def test_split_engine_insufficient_funds_skips_oversized_rule():
    now = datetime.now(timezone.utc)
    rules = [
        RuleInput("big", "Rent 200k", DestinationType.WALLET, "w1", AllocationMethod.FIXED, 20_000_000, 1, now),
        RuleInput("small", "Airtime 10k", DestinationType.BENEFICIARY, "b1", AllocationMethod.FIXED, 1_000_000, 2, now),
    ]

    plan = compute_split_plan(
        gross_salary_kobo=5_000_000,
        available_balance_kobo=5_000_000,
        rules=rules,
    )

    assert plan.allocations[0].executed is False
    assert plan.allocations[0].skip_reason == "insufficient_funds"
    assert plan.allocations[1].executed is True
    assert plan.allocations[1].allocated_kobo == 1_000_000
    assert plan.remainder_kobo == 4_000_000


@pytest_asyncio.fixture(autouse=True)
async def reset_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield


@pytest.mark.asyncio
async def test_end_to_end_kyc_gate_split_and_reconciliation(monkeypatch):
    # The flow asserts sandbox behaviour, so it must not depend on whatever
    # provider credentials happen to sit in `.env.local`.
    monkeypatch.setattr(settings, "ALLOW_PROVIDER_MOCKS", True)
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "")
    monkeypatch.setattr(settings, "DOJAH_APP_ID", "")
    monkeypatch.setattr(settings, "DOJAH_SECRET_KEY", "")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "first_name": "Adedapo",
                "last_name": "Tester",
                "email": "adedapo.test@paysplit.app",
                "password": "Password123!",
                "confirm_password": "Password123!",
            },
        )
        assert reg.status_code == 201
        otp = reg.json()["sandbox_verification_otp"]

        ver = await client.post(
            "/api/v1/auth/verify-email",
            json={"email": "adedapo.test@paysplit.app", "code": otp},
        )
        assert ver.status_code == 200

        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "adedapo.test@paysplit.app", "password": "Password123!"},
        )
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        blocked_payin = await client.post(
            "/api/v1/sandbox/simulate-salary-payin",
            headers=headers,
            json={"amount_kobo": 60_000_000, "idempotency_key": "blocked-try"},
        )
        assert blocked_payin.status_code == 403

        kyc = await client.post(
            "/api/v1/kyc/verify",
            headers=headers,
            json={
                "id_type": "nin",
                "id_number": "12345678901",
                "selfie_base64": "data:image/jpeg;base64,VALID_SELFIE_IMAGE_DATA",
            },
        )
        assert kyc.status_code == 200
        assert kyc.json()["kyc_status"] == "approved"
        assert kyc.json()["salary_collection_account"]["account_number"] is not None

        wallet = await client.post(
            "/api/v1/wallets",
            headers=headers,
            json={"name": "House Savings", "category": "Savings", "target_amount_kobo": 100_000_000},
        )
        wallet_id = wallet.json()["id"]

        rule = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json={
                "name": "Save 200k",
                "destination_type": "wallet",
                "destination_id": wallet_id,
                "allocation_method": "fixed",
                "allocation_value": 20_000_000,
                "priority": 1,
                "activate_immediately": True,
            },
        )
        assert rule.status_code == 201

        for _ in range(2):
            payin = await client.post(
                "/api/v1/sandbox/simulate-salary-payin",
                headers=headers,
                json={"amount_kobo": 60_000_000, "idempotency_key": "dec-2026-payroll", "auto_split": True},
            )
            assert payin.status_code == 200

        dash = await client.get("/api/v1/dashboard", headers=headers)
        assert dash.json()["salary_account"]["balance_kobo"] == 40_000_000
        assert dash.json()["total_wallets_balance_kobo"] == 20_000_000

        recon = await client.get("/api/v1/ledger/reconcile", headers=headers)
        assert recon.status_code == 200
        assert recon.json()["balanced"] is True
        assert recon.json()["discrepancy_kobo"] == 0


@pytest.mark.asyncio
async def test_oversized_amounts_are_rejected_and_webhook_is_ignored(monkeypatch):
    # Sandbox providers answer locally during setup: this test checks request
    # validation, not Dojah or Paystack. A signing key is added only before the
    # webhook, so provisioning never tries to reach the vendor.
    monkeypatch.setattr(settings, "ALLOW_PROVIDER_MOCKS", True)
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "")
    monkeypatch.setattr(settings, "DOJAH_APP_ID", "")
    monkeypatch.setattr(settings, "DOJAH_SECRET_KEY", "")

    huge = 10**30
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        email = "oversized.test@paysplit.app"
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "first_name": "Oversized",
                "last_name": "Tester",
                "email": email,
                "password": "Password123!",
                "confirm_password": "Password123!",
            },
        )
        assert reg.status_code == 201
        await client.post(
            "/api/v1/auth/verify-email",
            json={"email": email, "code": reg.json()["sandbox_verification_otp"]},
        )
        login = await client.post("/api/v1/auth/login", json={"email": email, "password": "Password123!"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        kyc = await client.post(
            "/api/v1/kyc/verify",
            headers=headers,
            json={
                "id_type": "nin",
                "id_number": "12345678901",
                "selfie_base64": "data:image/jpeg;base64,VALID_SELFIE_IMAGE_DATA",
            },
        )
        assert kyc.json()["kyc_status"] == "approved"

        wallet = await client.post("/api/v1/wallets", headers=headers, json={"name": "House"})
        wallet_id = wallet.json()["id"]
        rule = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json={
                "name": "Save",
                "destination_type": "wallet",
                "destination_id": wallet_id,
                "allocation_method": "fixed",
                "allocation_value": 1_000_000,
                "priority": 1,
            },
        )
        assert rule.status_code == 201
        rule_id = rule.json()["id"]

        oversized = {
            "pay-in": (
                "POST",
                "/api/v1/sandbox/simulate-salary-payin",
                {"amount_kobo": huge, "idempotency_key": "huge-payin"},
            ),
            "wallet move": (
                "POST",
                f"/api/v1/wallets/{wallet_id}/move-to-salary",
                {"amount_kobo": huge, "idempotency_key": "huge-move"},
            ),
            "wallet target": (
                "POST",
                "/api/v1/wallets",
                {"name": "Huge target", "target_amount_kobo": MAX_AMOUNT_KOBO + 1},
            ),
            "rule create": (
                "POST",
                "/api/v1/split-rules",
                {
                    "name": "Huge",
                    "destination_type": "wallet",
                    "destination_id": wallet_id,
                    "allocation_method": "fixed",
                    "allocation_value": huge,
                    "priority": 2,
                },
            ),
            "rule update": (
                "PATCH",
                f"/api/v1/split-rules/{rule_id}",
                {"allocation_value": MAX_AMOUNT_KOBO + 1},
            ),
            "manual run": (
                "POST",
                "/api/v1/splits/run-now",
                {"idempotency_key": "huge-run", "gross_salary_kobo": huge},
            ),
        }
        for label, (method, path, payload) in oversized.items():
            resp = await client.request(method, path, headers=headers, json=payload)
            assert resp.status_code == 422, f"{label} accepted an oversized amount ({resp.status_code})"

        account = (await client.get("/api/v1/salary-account", headers=headers)).json()
        balance = account["available_balance_kobo"]

        # Give the verifier a key only after setup, so no vendor was called.
        signing_key = b"sk_test_oversized"
        monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", signing_key.decode())

        async def post_signed(event: dict[str, object]):
            body = json.dumps(event).encode()
            signature = hmac.new(signing_key, body, hashlib.sha512).hexdigest()
            return await client.post(
                "/api/v1/webhooks/paystack",
                content=body,
                headers={"Content-Type": "application/json", "x-paystack-signature": signature},
            )

        def charge(amount_kobo: int, reference: str) -> dict[str, object]:
            return {
                "event": "charge.success",
                "data": {
                    "amount": amount_kobo,
                    "reference": reference,
                    "metadata": {"receiver_account_number": account["account_number"]},
                },
            }

        ignored = await post_signed(charge(huge, "huge-webhook"))
        assert ignored.status_code == 200
        assert ignored.json() == {"status": "ignored"}
        after_huge = (await client.get("/api/v1/salary-account", headers=headers)).json()
        assert after_huge["available_balance_kobo"] == balance

        credited = await post_signed(charge(20_000_000, "normal-webhook"))
        assert credited.status_code == 200
        assert credited.json()["status"] == "acknowledged"
        after_normal = (await client.get("/api/v1/salary-account", headers=headers)).json()
        # The signed charge auto-splits, so the 1,000,000 kobo rule leaves the
        # salary account immediately with the remaining 19,000,000.
        assert after_normal["available_balance_kobo"] == balance + 19_000_000


def test_split_engine_percentage_uses_gross_salary_not_available_balance():
    now = datetime.now(timezone.utc)
    rules = [
        RuleInput("half", "Half of salary", DestinationType.WALLET, "w1", AllocationMethod.PERCENTAGE, 5_000, 1, now),
        RuleInput("too_big", "80% of salary", DestinationType.BENEFICIARY, "b1", AllocationMethod.PERCENTAGE, 8_000, 2, now),
    ]

    plan = compute_split_plan(
        gross_salary_kobo=10_000_000,
        available_balance_kobo=5_000_000,
        rules=rules,
    )

    # 50% of gross (10,000,000) is 5,000,000, not 50% of the available balance.
    assert plan.allocations[0].requested_kobo == 5_000_000
    assert plan.allocations[0].allocated_kobo == 5_000_000
    assert plan.allocations[1].requested_kobo == 8_000_000
    assert plan.allocations[1].executed is False
    assert plan.allocations[1].skip_reason == "insufficient_funds"
    assert plan.total_allocated_kobo == 5_000_000
    assert plan.remainder_kobo == 0


def test_split_engine_orders_priority_then_created_at_then_rule_id():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=5)
    rules = [
        RuleInput("b-rule", "B", DestinationType.WALLET, "w1", AllocationMethod.FIXED, 100, 2, t0),
        RuleInput("z-rule", "Z", DestinationType.WALLET, "w2", AllocationMethod.FIXED, 100, 1, t1),
        RuleInput("a-rule", "A", DestinationType.WALLET, "w3", AllocationMethod.FIXED, 100, 1, t1),
        RuleInput("y-rule", "Y", DestinationType.WALLET, "w4", AllocationMethod.FIXED, 100, 1, t0),
    ]

    plan = compute_split_plan(gross_salary_kobo=10_000, available_balance_kobo=10_000, rules=rules)

    # Priority 1 first, then created_at, then rule_id for identical timestamps.
    assert [a.rule_id for a in plan.allocations] == ["y-rule", "a-rule", "z-rule", "b-rule"]


def test_split_engine_zero_value_rules_are_skipped():
    now = datetime.now(timezone.utc)
    rules = [
        RuleInput("pct-zero", "0%", DestinationType.WALLET, "w1", AllocationMethod.PERCENTAGE, 0, 1, now),
        RuleInput("fixed-zero", "0 kobo", DestinationType.WALLET, "w2", AllocationMethod.FIXED, 0, 2, now),
    ]

    plan = compute_split_plan(gross_salary_kobo=10_000, available_balance_kobo=10_000, rules=rules)

    assert [a.skip_reason for a in plan.allocations] == ["computed_zero_amount", "computed_zero_amount"]
    assert plan.total_allocated_kobo == 0
    assert plan.remainder_kobo == 10_000


def test_split_engine_returns_empty_plan_without_gross_or_available_funds():
    now = datetime.now(timezone.utc)
    rules = [RuleInput("r1", "Save", DestinationType.WALLET, "w1", AllocationMethod.FIXED, 1_000, 1, now)]

    no_gross = compute_split_plan(gross_salary_kobo=0, available_balance_kobo=5_000, rules=rules)
    no_balance = compute_split_plan(gross_salary_kobo=5_000, available_balance_kobo=0, rules=rules)
    no_rules = compute_split_plan(gross_salary_kobo=5_000, available_balance_kobo=5_000, rules=[])

    assert no_gross.allocations == []
    assert no_gross.remainder_kobo == 5_000
    assert no_balance.allocations == []
    assert no_balance.remainder_kobo == 0
    assert no_rules.allocations == []
    assert no_rules.remainder_kobo == 5_000


@pytest.mark.asyncio
async def test_ledger_posts_mirrored_entries_and_is_idempotent():
    async with AsyncSessionLocal() as session:
        user = User(first_name="Ledger", last_name="Tester", email="ledger@paysplit.app", password_hash="x")
        session.add(user)
        await session.flush()
        funding = await get_or_create_system_account(session, AccountType.SYSTEM_FUNDING, "Funding")
        wallet = Account(user_id=user.id, account_type=AccountType.SAVINGS_WALLET, name="Wallet")
        session.add(wallet)
        await session.flush()

        kwargs = dict(
            user_id=user.id,
            idempotency_key="ledger-key-1",
            tx_type=TxType.SALARY_PAYIN,
            status_val=TxStatus.SUCCESS,
            amount_kobo=25_000,
            debit_account_id=funding.id,
            credit_account_id=wallet.id,
            description="Salary pay-in",
        )
        tx = await post_double_entry_transaction(session, **kwargs)
        replay = await post_double_entry_transaction(session, **kwargs)

        assert replay.id == tx.id
        assert await get_account_balance_kobo(session, funding.id) == -25_000
        assert await get_account_balance_kobo(session, wallet.id) == 25_000
        entry_count = await session.scalar(
            select(func.count(LedgerEntry.id)).where(LedgerEntry.transaction_id == tx.id)
        )
        assert entry_count == 2
        await session.commit()


@pytest.mark.asyncio
async def test_ledger_failed_transaction_posts_no_entries_and_rejects_non_positive():
    async with AsyncSessionLocal() as session:
        user = User(first_name="Failed", last_name="Tester", email="failed@paysplit.app", password_hash="x")
        session.add(user)
        await session.flush()
        funding = await get_or_create_system_account(session, AccountType.SYSTEM_FUNDING, "Funding")
        clearing = await get_or_create_system_account(session, AccountType.EXTERNAL_CLEARING, "Clearing")

        failed = await post_double_entry_transaction(
            session,
            user_id=user.id,
            idempotency_key="failed-1",
            tx_type=TxType.SPLIT_BENEFICIARY_PAYOUT,
            status_val=TxStatus.FAILED,
            amount_kobo=25_000,
            debit_account_id=funding.id,
            credit_account_id=clearing.id,
            description="Failed payout",
            failure_reason="provider_error",
        )

        assert await get_account_balance_kobo(session, funding.id) == 0
        assert await get_account_balance_kobo(session, clearing.id) == 0
        entry_count = await session.scalar(
            select(func.count(LedgerEntry.id)).where(LedgerEntry.transaction_id == failed.id)
        )
        assert entry_count == 0

        with pytest.raises(ValueError):
            await post_double_entry_transaction(
                session,
                user_id=user.id,
                idempotency_key="zero-1",
                tx_type=TxType.SALARY_PAYIN,
                status_val=TxStatus.SUCCESS,
                amount_kobo=0,
                debit_account_id=funding.id,
                credit_account_id=clearing.id,
                description="Zero amount",
            )
        await session.commit()


@pytest.mark.asyncio
async def test_percentage_budget_rejects_over_100_and_counts_only_active_rules():
    async with AsyncSessionLocal() as session:
        user = User(first_name="Budget", last_name="Tester", email="budget@paysplit.app", password_hash="x")
        session.add(user)
        await session.flush()
        rules = [
            SplitRule(
                user_id=user.id,
                name="Active 60%",
                destination_type=DestinationType.WALLET,
                destination_id="w1",
                allocation_method=AllocationMethod.PERCENTAGE,
                allocation_value=6_000,
                priority=1,
                status=RuleStatus.ACTIVE,
            ),
            SplitRule(
                user_id=user.id,
                name="Active 30%",
                destination_type=DestinationType.WALLET,
                destination_id="w2",
                allocation_method=AllocationMethod.PERCENTAGE,
                allocation_value=3_000,
                priority=2,
                status=RuleStatus.ACTIVE,
            ),
            SplitRule(
                user_id=user.id,
                name="Paused 5%",
                destination_type=DestinationType.WALLET,
                destination_id="w3",
                allocation_method=AllocationMethod.PERCENTAGE,
                allocation_value=500,
                priority=3,
                status=RuleStatus.PAUSED,
            ),
        ]
        session.add_all(rules)
        await session.flush()

        with pytest.raises(HTTPException) as over_budget:
            await ensure_percentage_budget(session, user_id=user.id, added_bps=1_001, exclude_rule_id=None)
        assert over_budget.value.status_code == 400
        assert "100.01%" in over_budget.value.detail

        # Exactly 100% is allowed, and paused rules do not consume budget.
        await ensure_percentage_budget(session, user_id=user.id, added_bps=1_000, exclude_rule_id=None)

        # Editing a rule excludes its own current value: 60% -> 70% stays at 100%.
        await ensure_percentage_budget(session, user_id=user.id, added_bps=7_000, exclude_rule_id=rules[0].id)
        await session.commit()


@pytest.mark.asyncio
async def test_token_rejected_after_token_version_is_bumped():
    async with AsyncSessionLocal() as session:
        user = User(
            first_name="Token",
            last_name="Tester",
            email="token@paysplit.app",
            password_hash="x",
            is_email_verified=True,
        )
        session.add(user)
        await session.commit()

        token = create_access_token(user.id, "user", user.token_version)
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert (await get_current_user(creds, session)).id == user.id

        user.token_version += 1
        await session.commit()

        with pytest.raises(HTTPException) as revoked:
            await get_current_user(creds, session)
        assert revoked.value.status_code == 401
        assert "revoked" in revoked.value.detail


@pytest.mark.asyncio
async def test_current_user_rejects_missing_garbage_and_unknown_subject():
    async with AsyncSessionLocal() as session:
        bad_credentials = [
            None,
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="not-a-jwt"),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=create_access_token("missing-user", "user", 0)),
        ]
        for creds in bad_credentials:
            with pytest.raises(HTTPException) as rejected:
                await get_current_user(creds, session)
            assert rejected.value.status_code == 401


@pytest.mark.asyncio
async def test_current_user_rejects_expired_and_subjectless_tokens():
    now = datetime.now(timezone.utc)
    expired = jwt.encode(
        {"sub": "someone", "ver": 0, "exp": now - timedelta(seconds=1)},
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    subjectless = jwt.encode(
        {"ver": 0, "exp": now + timedelta(minutes=1)},
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )

    async with AsyncSessionLocal() as session:
        for token in (expired, subjectless):
            creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
            with pytest.raises(HTTPException) as rejected:
                await get_current_user(creds, session)
            assert rejected.value.status_code == 401


@pytest.mark.asyncio
async def test_logout_revokes_the_issued_token():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        email = "logout.test@paysplit.app"
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "first_name": "Logout",
                "last_name": "Tester",
                "email": email,
                "password": "Password123!",
                "confirm_password": "Password123!",
            },
        )
        await client.post(
            "/api/v1/auth/verify-email",
            json={"email": email, "code": reg.json()["sandbox_verification_otp"]},
        )
        login = await client.post("/api/v1/auth/login", json={"email": email, "password": "Password123!"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        assert (await client.get("/api/v1/dashboard", headers=headers)).status_code == 200
        assert (await client.post("/api/v1/auth/logout", headers=headers)).status_code == 200
        assert (await client.get("/api/v1/dashboard", headers=headers)).status_code == 401


async def _seed_scheduler_user(
    email: str,
    *,
    expected_day: int,
    kyc_status: KycStatus = KycStatus.APPROVED,
    fund_kobo: int = 60_000_000,
    with_rule: bool = True,
    with_salary_account: bool = True,
) -> str:
    async with AsyncSessionLocal() as session:
        user = User(
            first_name="Scheduler",
            last_name="Tester",
            email=email,
            password_hash="x",
            is_email_verified=True,
            kyc_status=kyc_status,
            expected_salary_day=expected_day,
        )
        session.add(user)
        await session.flush()
        user_id = user.id

        if not with_salary_account:
            await session.commit()
            return user_id

        funding = await get_or_create_system_account(session, AccountType.SYSTEM_FUNDING, "Funding")
        salary = Account(user_id=user_id, account_type=AccountType.SALARY_COLLECTION, name="Salary collection")
        wallet = Account(user_id=user_id, account_type=AccountType.SAVINGS_WALLET, name="Savings")
        session.add_all([salary, wallet])
        await session.flush()

        if with_rule:
            session.add(
                SplitRule(
                    user_id=user_id,
                    name="Save 200k",
                    destination_type=DestinationType.WALLET,
                    destination_id=wallet.id,
                    allocation_method=AllocationMethod.FIXED,
                    allocation_value=20_000_000,
                    priority=1,
                    status=RuleStatus.ACTIVE,
                )
            )

        if fund_kobo > 0:
            await post_double_entry_transaction(
                session,
                user_id=user_id,
                idempotency_key=f"seed:{user_id}",
                tx_type=TxType.SALARY_PAYIN,
                status_val=TxStatus.SUCCESS,
                amount_kobo=fund_kobo,
                debit_account_id=funding.id,
                credit_account_id=salary.id,
                description="Seed salary",
            )
        await session.commit()
        return user_id


@pytest.mark.asyncio
async def test_scheduled_pay_cycle_runs_once_per_month_for_due_users():
    today = datetime.now(timezone.utc)
    due_id = await _seed_scheduler_user("cycle.due@paysplit.app", expected_day=today.day)
    off_day_id = await _seed_scheduler_user(
        "cycle.offday@paysplit.app", expected_day=1 if today.day != 1 else 2
    )
    unverified_id = await _seed_scheduler_user(
        "cycle.unverified@paysplit.app",
        expected_day=today.day,
        kyc_status=KycStatus.NOT_STARTED,
    )
    unfunded_id = await _seed_scheduler_user(
        "cycle.unfunded@paysplit.app", expected_day=today.day, fund_kobo=0
    )
    no_account_id = await _seed_scheduler_user(
        "cycle.noaccount@paysplit.app", expected_day=today.day, with_salary_account=False
    )

    await scheduled_pay_cycle_check()
    # A second sweep in the same month must not double-run the cycle.
    await scheduled_pay_cycle_check()

    async with AsyncSessionLocal() as session:
        runs = list((await session.execute(select(SplitExecutionRun))).scalars().all())

    assert len(runs) == 1
    run = runs[0]
    assert run.user_id == due_id
    assert run.trigger_source == "scheduler"
    assert run.idempotency_key == f"cycle:{today.strftime('%Y-%m')}:{due_id}"
    assert run.status == "completed"
    assert run.gross_salary_kobo == 60_000_000
    assert run.total_allocated_kobo == 20_000_000
    assert run.remainder_kobo == 40_000_000

    # Guard against accidental seeding mistakes leaving an extra run around.
    assert off_day_id and unverified_id and unfunded_id and no_account_id


@pytest.mark.asyncio
async def test_scheduled_pay_cycle_swallows_failures_and_leaves_no_run():
    today = datetime.now(timezone.utc)
    await _seed_scheduler_user("cycle.broken@paysplit.app", expected_day=today.day, with_rule=False)

    # A user with a balance but no active rule raises inside execute_split_for_user;
    # the scheduler must log and roll back instead of failing the whole batch.
    await scheduled_pay_cycle_check()

    async with AsyncSessionLocal() as session:
        runs = list((await session.execute(select(SplitExecutionRun))).scalars().all())
    assert runs == []


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 2, 28, 9, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_scheduled_pay_cycle_clamps_day_31_to_last_day_of_month(monkeypatch):
    import paysplit.scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "datetime", _FrozenDateTime)

    user_id = await _seed_scheduler_user("cycle.clamp@paysplit.app", expected_day=31)
    await scheduled_pay_cycle_check()

    async with AsyncSessionLocal() as session:
        runs = list((await session.execute(select(SplitExecutionRun))).scalars().all())

    # February 2026 has 28 days, so a 31st pay day runs on the 28th.
    assert [r.user_id for r in runs] == [user_id]
    assert runs[0].idempotency_key == f"cycle:2026-02:{user_id}"


async def _rule_headers(
    email: str, *, kyc_status: KycStatus = KycStatus.NOT_STARTED
) -> tuple[dict[str, str], str]:
    async with AsyncSessionLocal() as session:
        user = User(
            first_name="Rule",
            last_name="Tester",
            email=email,
            password_hash="x",
            is_email_verified=True,
            kyc_status=kyc_status,
        )
        session.add(user)
        await session.commit()
        user_id = user.id
    return {"Authorization": f"Bearer {create_access_token(user_id, 'user', 0)}"}, user_id


async def _create_wallet(client: AsyncClient, headers: dict[str, str], name: str) -> str:
    resp = await client.post("/api/v1/wallets", headers=headers, json={"name": name})
    assert resp.status_code == 201
    return resp.json()["id"]


@pytest.mark.asyncio
async def test_split_rule_crud_lifecycle():
    headers, _ = await _rule_headers("rules.crud@paysplit.app")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        wallet_id = await _create_wallet(client, headers, "Savings")

        created = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json={
                "name": "Tithe",
                "destination_type": "wallet",
                "destination_id": wallet_id,
                "allocation_method": "percentage",
                "allocation_value": 1_000,
                "priority": 1,
                "activate_immediately": True,
            },
        )
        assert created.status_code == 201
        rule_id = created.json()["id"]
        assert created.json()["status"] == "active"
        assert created.json()["kyc_ready_to_execute"] is False

        listed = await client.get("/api/v1/split-rules", headers=headers)
        assert [r["id"] for r in listed.json()] == [rule_id]
        assert listed.json()[0]["display_value"] == "10.00%"

        active_only = await client.get(
            "/api/v1/split-rules", headers=headers, params={"rule_status": "active"}
        )
        assert [r["id"] for r in active_only.json()] == [rule_id]
        draft_only = await client.get(
            "/api/v1/split-rules", headers=headers, params={"rule_status": "draft"}
        )
        assert draft_only.json() == []

        updated = await client.patch(
            f"/api/v1/split-rules/{rule_id}",
            headers=headers,
            json={"name": "Tithe 12%", "allocation_value": 1_200, "priority": 2, "status": "paused"},
        )
        assert updated.status_code == 200
        assert updated.json()["name"] == "Tithe 12%"
        assert updated.json()["allocation_value"] == 1_200
        assert updated.json()["priority"] == 2
        assert updated.json()["status"] == "paused"

        assert (await client.delete(f"/api/v1/split-rules/{rule_id}", headers=headers)).status_code == 204
        assert (await client.get("/api/v1/split-rules", headers=headers)).json() == []


@pytest.mark.asyncio
async def test_split_rule_create_rejects_invalid_inputs_and_applies_budget():
    headers, user_id = await _rule_headers("rules.invalid@paysplit.app")
    other_headers, _ = await _rule_headers("rules.other@paysplit.app")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        wallet_id = await _create_wallet(client, headers, "Main")
        other_wallet_id = await _create_wallet(client, other_headers, "Other")

        def payload(**overrides):
            body = {
                "name": "Rule",
                "destination_type": "wallet",
                "destination_id": wallet_id,
                "allocation_method": "percentage",
                "allocation_value": 1_000,
                "priority": 1,
                "activate_immediately": True,
            }
            body.update(overrides)
            return body

        over_limit = await client.post(
            "/api/v1/split-rules", headers=headers, json=payload(allocation_value=10_001)
        )
        assert over_limit.status_code == 400

        missing_dest = await client.post(
            "/api/v1/split-rules", headers=headers, json=payload(destination_id="missing")
        )
        assert missing_dest.status_code == 404

        foreign_dest = await client.post(
            "/api/v1/split-rules", headers=headers, json=payload(destination_id=other_wallet_id)
        )
        assert foreign_dest.status_code == 404

        first = await client.post("/api/v1/split-rules", headers=headers, json=payload(name="Tithe"))
        assert first.status_code == 201
        duplicate = await client.post(
            "/api/v1/split-rules", headers=headers, json=payload(name="Duplicate")
        )
        assert duplicate.status_code == 409

        # Beneficiary destinations are resolved from a different table than wallets.
        async with AsyncSessionLocal() as session:
            beneficiary = Beneficiary(
                user_id=user_id,
                name="Mother",
                category=BeneficiaryCategory.FAMILY,
                bank_code="001",
                bank_name="Test Bank",
                account_number="0123456789",
                account_name="TEST ACCOUNT 0123456789",
            )
            session.add(beneficiary)
            await session.commit()
            beneficiary_id = beneficiary.id

        beneficiary_rule = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json={
                "name": "Mother",
                "destination_type": "beneficiary",
                "destination_id": beneficiary_id,
                "allocation_method": "fixed",
                "allocation_value": 5_000_000,
                "priority": 2,
            },
        )
        assert beneficiary_rule.status_code == 201

        sixty = await _create_wallet(client, headers, "Sixty")
        forty = await _create_wallet(client, headers, "Forty")
        fourty_plus = await _create_wallet(client, headers, "Over")
        draft_dest = await _create_wallet(client, headers, "Draft")
        six_percent = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json=payload(name="Percent 60", destination_id=sixty, allocation_value=6_000),
        )
        assert six_percent.status_code == 201
        forty_one = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json=payload(name="Percent 40.01", destination_id=fourty_plus, allocation_value=4_001),
        )
        assert forty_one.status_code == 400
        draft = await client.post(
            "/api/v1/split-rules",
            headers=headers,
            json=payload(
                name="Draft 70",
                destination_id=draft_dest,
                allocation_value=7_000,
                activate_immediately=False,
            ),
        )
        assert draft.status_code == 201
        assert draft.json()["status"] == "draft"

    # KYC approval is reflected in the create response for the client UI.
    approved_headers, _ = await _rule_headers(
        "rules.approved@paysplit.app", kyc_status=KycStatus.APPROVED
    )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        approved_wallet = await _create_wallet(client, approved_headers, "Approved")
        approved_rule = await client.post(
            "/api/v1/split-rules",
            headers=approved_headers,
            json=payload(destination_id=approved_wallet, allocation_value=500),
        )
        assert approved_rule.status_code == 201
        assert approved_rule.json()["kyc_ready_to_execute"] is True


@pytest.mark.asyncio
async def test_split_rule_update_and_delete_enforce_budget_and_ownership():
    headers, _ = await _rule_headers("rules.update@paysplit.app")
    other_headers, _ = await _rule_headers("rules.owner@paysplit.app")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        wallet_a = await _create_wallet(client, headers, "A")
        wallet_b = await _create_wallet(client, headers, "B")

        def payload(destination_id: str, allocation_value: int, name: str = "Rule"):
            return {
                "name": name,
                "destination_type": "wallet",
                "destination_id": destination_id,
                "allocation_method": "percentage",
                "allocation_value": allocation_value,
                "priority": 1,
                "activate_immediately": True,
            }

        rule_a = await client.post("/api/v1/split-rules", headers=headers, json=payload(wallet_a, 6_000))
        assert rule_a.status_code == 201
        rule_b = await client.post("/api/v1/split-rules", headers=headers, json=payload(wallet_b, 1_000))
        assert rule_b.status_code == 201
        rule_b_id = rule_b.json()["id"]

        missing = await client.patch(
            "/api/v1/split-rules/missing", headers=headers, json={"priority": 2}
        )
        assert missing.status_code == 404

        foreign = await client.patch(
            f"/api/v1/split-rules/{rule_b_id}", headers=other_headers, json={"priority": 2}
        )
        assert foreign.status_code == 404

        over_limit = await client.patch(
            f"/api/v1/split-rules/{rule_b_id}", headers=headers, json={"allocation_value": 10_001}
        )
        assert over_limit.status_code == 400

        over_budget = await client.patch(
            f"/api/v1/split-rules/{rule_b_id}", headers=headers, json={"allocation_value": 4_500}
        )
        assert over_budget.status_code == 400

        # Switching to fixed skips the percentage budget entirely.
        to_fixed = await client.patch(
            f"/api/v1/split-rules/{rule_b_id}",
            headers=headers,
            json={"allocation_method": "fixed", "allocation_value": 10_001},
        )
        assert to_fixed.status_code == 200
        assert to_fixed.json()["allocation_method"] == "fixed"

        assert (
            await client.delete(f"/api/v1/split-rules/{rule_b_id}", headers=other_headers)
        ).status_code == 404
        assert (
            await client.delete(f"/api/v1/split-rules/{rule_b_id}", headers=headers)
        ).status_code == 204
        assert (
            await client.delete(f"/api/v1/split-rules/{rule_b_id}", headers=headers)
        ).status_code == 404

        remaining = await client.get("/api/v1/split-rules", headers=headers)
        assert [r["id"] for r in remaining.json()] == [rule_a.json()["id"]]
