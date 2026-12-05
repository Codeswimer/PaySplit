# PaySplit — Automated Salary-Splitting Backend API

PaySplit is a FastAPI service. When a KYC-verified user receives salary into a dedicated virtual
collection account, PaySplit evaluates their priority-ordered fixed and percentage rules, moves funds
into savings wallets, pays saved beneficiaries, and records every movement in a double-entry ledger.

## Quick start

Prerequisites: Python 3.11+. PostgreSQL is optional — the default `DATABASE_URL` is a local SQLite
file (`paysplit.db`), and any PostgreSQL DSN works via the same setting.

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 2. Install runtime dependencies
pip install -r requirements.txt

#    For tests and security audits (pytest, coverage, bandit, pip-audit):
pip install -r requirements-dev.txt

# 3. Create .env.local in the project root and fill in whatever you have
#    (see "Configuration" below; everything is optional in sandbox)

# 4. Run the API server
uvicorn main:app --reload --port 8000
```

Docs are served at `/docs` and the OpenAPI spec at `/openapi.json`.

## Configuration

Settings are read from the environment, falling back to `.env.local` in the working directory
(`.env` is the virtualenv directory in this checkout, so it cannot hold secrets).

| Variable | Default | Notes |
| --- | --- | --- |
| `ENVIRONMENT` | `sandbox` | Anything other than `sandbox` disables provider mocks. |
| `SECRET_KEY` | built-in dev key | Must be set outside sandbox, otherwise startup fails. |
| `DATABASE_URL` | `sqlite+aiosqlite:///./paysplit.db` | Any `postgresql+asyncpg://` DSN works. |
| `PAYSTACK_PUBLIC_KEY` | empty | Publishable key served to clients for Inline checkout. |
| `PAYSTACK_SECRET_KEY` | empty | Needed for virtual accounts, bank resolve and transfers. |
| `PAYSTACK_PREFERRED_BANK` | `test-bank` | Bank used for dedicated virtual accounts. |
| `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` | empty | Needed for NIN/BVN plus liveness checks. |
| `RESEND_API_KEY`, `EMAIL_FROM` | empty | Without a key, email is written to the log outbox. |
| `ALLOW_PROVIDER_MOCKS` | `true` | With `ENVIRONMENT=sandbox`, lets providers answer without credentials. |
| `VERIFIED_SINGLE_SPLIT_LIMIT_KOBO` | `1_000_000_000` | Upper bound for one split cycle. |

In sandbox with no vendor keys, the adapters answer locally and log that they did so. Set
`ALLOW_PROVIDER_MOCKS=false` (or run outside sandbox) and every provider call either reaches the
vendor or fails with a 5xx — nothing is invented.

## Layout

- `main.py` builds the FastAPI app and mounts the routers; run it with `uvicorn main:app`.
- `paysplit/config.py`, `enums.py`, `db.py`, `models.py`, `schemas.py` — settings, domain enums,
  engine/session/`Base`, ORM models, request and response models.
- `paysplit/split_engine.py` — the pure split planner.
- `paysplit/providers/` — Dojah, Paystack and email adapters.
- `paysplit/services/` — double-entry ledger posting and split execution.
- `paysplit/security.py` — password hashing, JWTs and the current-user dependencies.
- `paysplit/scheduler.py` — the APScheduler job and the app lifespan.
- `paysplit/routers/` — one module per API area (auth, kyc, wallets, …).

## Design notes

- **Integer kobo.** All amounts are integer kobo; percentages are basis points (`10% == 1000`) and
  computed as `(gross_salary_kobo * bps) // 10_000`, so no float math touches money.
- **Double-entry ledger.** Every movement writes balanced `DEBIT`/`CREDIT` rows in `ledger_entries`.
  Balances are `SUM(CREDIT) - SUM(DEBIT)`, never a stored, mutable counter.
- **Deterministic split engine.** `compute_split_plan` is a pure function: rules run in ascending
  priority (1 highest) with `created_at` breaking ties, percentage rules apply to the confirmed gross
  salary, and anything unaffordable is skipped rather than overdrawn.
- **Idempotency and locking.** Pay-ins, manual runs, scheduled cycles and payouts each key off a unique
  `idempotency_key`; the salary account is read with `SELECT ... FOR UPDATE` before splitting.
- **Provider ports.** Domain code depends on `VerificationProvider` and `PaymentProvider` abstractions,
  not vendor SDKs. `TRANSFER_STATUS_MAP` maps Paystack transfer states onto `TxStatus`.
- **Failed payouts.** A payout rejected after we booked it (async `transfer.failed` webhook) posts
  compensating entries so the salary account does not keep a debit for money that never moved.

## End-to-end demo (600,000 NGN)

```bash
# 1. Register
curl -X POST http://127.0.0.1:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"first_name":"Adedapo","last_name":"Oluwaseun","email":"adedapo@example.com",
       "password":"Password123!","confirm_password":"Password123!"}'

# 2. Verify email (sandbox responses include sandbox_verification_otp)
curl -X POST http://127.0.0.1:8000/api/v1/auth/verify-email \
  -H "Content-Type: application/json" \
  -d '{"email":"adedapo@example.com","code":"<OTP_CODE>"}'

# 3. Login and capture the JWT
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"adedapo@example.com","password":"Password123!"}' \
  | python -c "import sys, json; print(json.load(sys.stdin)['access_token'])")

# 4. Complete profile, then submit NIN + liveness (provisions the virtual account)
curl -X PATCH http://127.0.0.1:8000/api/v1/profile \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"country":"NG","phone_number":"+2348012345678","expected_salary_day":25}'

curl -X POST http://127.0.0.1:8000/api/v1/kyc/verify \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"id_type":"nin","id_number":"12345678901",
       "selfie_base64":"data:image/jpeg;base64,/9j/4AAQSkZJRgABAQEASABIAAD"}'

# 5. Create a savings wallet, then simulate the salary pay-in
curl -X POST http://127.0.0.1:8000/api/v1/wallets \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"House Rent & Savings","category":"Savings","target_amount_kobo":200000000}'

curl -X POST http://127.0.0.1:8000/api/v1/sandbox/simulate-salary-payin \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"amount_kobo":60000000,"idempotency_key":"dec-2026-salary","auto_split":true}'

curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/v1/ledger/reconcile
```

`PaySplit.postman_collection.json` runs the same flow end to end.

## Tests

Install `requirements-dev.txt` first, then:

```bash
pytest -v

# Statement coverage for the core modules
pytest -q --cov=paysplit --cov=main --cov-report=term-missing
```

The suite covers the split engine (priority ordering, tie-breaks, basis-point rounding, insufficient
funds), the double-entry ledger (mirrored entries, idempotency, failed transactions), token revocation,
the scheduler pay cycle, the split-rule API, and a full API flow: KYC gate, split execution,
idempotent pay-ins, reconciliation.

## Deployment (Render)

1. Push this repository to GitHub.
2. In Render, create a **Web Service** from the repo (Python). `render.yaml` already sets
   the build (`pip install -r requirements.txt`) and start (`uvicorn main:app --host 0.0.0.0 --port $PORT`)
   commands.
3. Fill in the sync-disabled env vars in the Render dashboard: `PAYSTACK_PUBLIC_KEY`,
   `PAYSTACK_SECRET_KEY`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`, `RESEND_API_KEY`,
   `DATABASE_URL` (Postgres recommended). `SECRET_KEY` and `ALLOW_PROVIDER_MOCKS=false`
   are already configured by `render.yaml`.
4. The API is then live at `https://<service>.onrender.com`; `/docs` and `/openapi.json`
   are served there, and `/health` is the health check.

## Demo (3-5 minutes)

A runnable end-to-end script is provided as `demo.sh` (expects the API on
`http://127.0.0.1:8000`). Record your screen while running it:

```bash
uvicorn main:app --port 8000 &
bash demo.sh
```

The script walks through registration, email verification, login, profile, KYC,
wallet creation, split rule creation, a simulated salary pay-in with auto-split,
transaction history, a receipt, a statement export, and ledger reconciliation.

## Tool choices

| Layer | Choice | Why |
| --- | --- | --- |
| Web framework | FastAPI (Python 3.11+) | Async I/O for provider calls; Pydantic v2 validation and generated OpenAPI. |
| ORM & database | SQLAlchemy 2.0 async, SQLite or PostgreSQL | Transactions, row locking, unique idempotency keys and `BIGINT` kobo. |
| KYC | Dojah sandbox | Nigerian NIN/BVN lookup plus liveness, hidden behind `VerificationProvider`. |
| Payments | Paystack test mode | Dedicated virtual accounts, bank resolve, NUBAN transfers, HMAC-SHA512 webhooks. |
| Scheduling | APScheduler in the app lifespan | No extra worker or queue needed; guarded by monthly idempotency keys. |
| Hosting | Render / Railway free tier | Git deploy, managed environment variables, HTTPS for webhooks. |
| API exercising | Postman collection (`PaySplit.postman_collection.json`) | 16 requests covering the full flow; newman-runnable. |
| Testing | pytest + pytest-asyncio + pytest-cov + httpx | In-process ASGI tests, sandbox providers, coverage on core modules. |
| Security audit | bandit + pip-audit | SAST and dependency vulnerability scanning. |
| Sandboxes | Dojah (NIN/BVN + liveness), Paystack test mode (DVA, resolve, transfers, webhooks) | Region-appropriate, free, real provider sandboxes. |
| Email | Resend (free tier) with log outbox fallback | Transactional OTP + notification emails; falls back to logs when unconfigured. |
