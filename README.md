# Sayyara API

**Sayyara** (سيارة, "car") is a multi-vendor car rental marketplace for the UAE. Rental companies list
their fleets, customers search by hub and dates, pay, and pick up. This repository is the Python
backend; the Next.js frontend lives in
[car-rental-marketplace-fe](https://github.com/vaseem148/car-rental-marketplace-fe).

What makes it more than CRUD:

| Feature | How |
| --- | --- |
| **Double booking is impossible** | A PostgreSQL exclusion constraint on `tstzrange` periods (with a 2-hour cleaning buffer) rejects overlaps, even under 30 simultaneous requests. |
| **AI driving-licence scan** | Claude vision reads the licence into a typed schema; a rules engine checks age, years held, expiry, vehicle class and country (home licence / IDP). The image stays in memory and only the last four digits are stored. |
| **AI damage check** | Claude compares pickup and return photos and suggests new damage with a repair-cost band; the vendor confirms or dismisses each item before the deposit is settled. |
| **Dynamic pricing** | A demand forecast (seasonality, weekday pattern, UAE events such as GITEX, Eid, DSF) suggests rates inside vendor guardrails, each with a plain explanation: `+18%: GITEX Global, 87% forecast utilisation`. |
| **Security deposits and a ledger** | The rental is captured, the deposit is held on the card (Stripe manual capture or a mock gateway), deductions for Salik tolls, fines, fuel, extra km or damage are captured, the rest released; automatic release after 21 days. Every money movement is a balanced double-entry transaction, enforced by a database trigger. |

## Stack

Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2 (async, asyncpg) · Alembic · PostgreSQL 16 ·
Anthropic SDK (Claude) · Stripe · structlog · Prometheus · pytest + Hypothesis · Ruff · mypy --strict · uv

## Architecture

```mermaid
flowchart LR
    web["Next.js web (port 3004)"] -- "/api/* (rewrite)" --> api
    subgraph api["FastAPI (port 4004)"]
      routers["routers"] --> services["services (pure policies + SQL)"]
      services --> jobs["job runner (in-process)"]
    end
    services --> pg[("PostgreSQL 16<br/>exclusion constraint · ledger trigger · job queue")]
    jobs --> pg
    services -. "licence + damage photos" .-> claude["Claude vision<br/>(claude-opus-5-5)"]
    services -. "charge · hold · capture · release" .-> stripe["Stripe (or mock)"]
```

```
app/
  main.py            app factory, lifespan (migrate -> background seed -> job runner), health, metrics
  core/              config, db, errors, logging, middleware (request ids, rate limit), security,
                     money (integer fils), jobs (Postgres queue), idempotency, embedded dev database
  modules/
    auth/            Argon2id, 15-min JWT access tokens, rotating refresh tokens with reuse detection
    catalog/         hubs, fleet search, quotes, availability calendar
    pricing/         pure pricing engine (tiers, insurance, extras, delivery, 5% VAT)
    bookings/        holds, payment, cancellation policy, timelines
    deposits/        pickup / return inspections, charges, settlement policy
    damage/          AI damage check and vendor decisions
    licence/         AI licence scan, eligibility rules engine, country rules
    dynamic_pricing/ forecasts, suggestions, UAE events calendar
    ledger/          double-entry postings
    payments/        Stripe and mock gateways behind one protocol
    vendor/, admin/  dashboards, fleet, operations, analytics, approvals, settings
  ai/                Claude client (structured outputs, circuit breaker), image preparation, samples
  ml/demand.py       demand model + rate suggestion + explanation (pure, tested)
  seed/              demo data: 5 companies, 42 cars, ~3,000 rentals over 18 months
migrations/          Alembic (async); the initial revision adds the constraint and the trigger
scripts/concurrency.py   double-booking stress test against a running API
tests/               pytest against a real PostgreSQL
```

## No double booking: the database decides

Every booking (and every vendor maintenance window) owns one row in `car_blocks`:

```sql
ALTER TABLE car_blocks
ADD CONSTRAINT ex_car_blocks_no_overlap
EXCLUDE USING gist (int8range(car_id, car_id, '[]') WITH &&, period WITH &&)
WHERE (status IN ('hold', 'booked', 'maintenance'));
```

- A booking's `period` is `[pickup, return + 2 h)`, so the cleaning buffer is part of the guarantee.
- `int8range(car_id, car_id, '[]')` lets a plain GiST index cover the car id (no `btree_gist`).
- The service checks availability first for a friendly answer, but correctness never depends on it:
  two transactions that both pass the check still cannot both insert. SQLSTATE `23P01` becomes
  `409 CAR_UNAVAILABLE` with `details.guard = "exclusion_constraint"`.
- Unpaid holds expire after 15 minutes (a scheduled job, plus lazy expiry before each new hold), which
  sets the block to `released`, so it no longer counts.

`uv run python scripts/concurrency.py` (API on port 4004) fires 30 identical requests at once:

```
1) 30 parallel requests for the same car and dates (1.23 s)
     1 x 201 created
    10 x 409 CAR_UNAVAILABLE (availability_check)
    19 x 409 CAR_UNAVAILABLE (exclusion_constraint)

2) Back-to-back with a 120-minute cleaning buffer
   next pickup at return + 120 min -> 201
   next pickup at return + 90 min -> 409

RESULT: PASS (2 test holds cancelled)
```

The same scenario runs in the test suite (`tests/test_bookings.py::test_thirty_parallel_requests_one_winner`).

## Booking lifecycle

```mermaid
stateDiagram-v2
    [*] --> pending: hold (15 min)
    pending --> confirmed: pay (capture rental + hold deposit)
    pending --> expired: hold timeout (job)
    confirmed --> cancelled: cancel (free until 48 h, then 1 day)
    confirmed --> picked_up: vendor pickup inspection + agreement
    picked_up --> returned: return inspection (auto charges: km, fuel, late)
    returned --> settled: vendor settles, or automatically after 21 days
```

- `POST /api/bookings` and `POST /api/bookings/{id}/pay` require an `Idempotency-Key` header. A replay
  returns the stored response with `Idempotent-Replayed: true`; reusing a key for a different body is
  `422 IDEMPOTENCY_KEY_REUSED`.
- Cancellation and settlement are pure functions (`bookings/policy.py`, `deposits/policy.py`) with
  Hypothesis properties: the fee never exceeds what was paid, capture + release always equals the hold,
  damage above the excess is waived (zero with full CDW).

## Money

All amounts are integer **fils** (AED 1 = 100 fils); no floats touch money. VAT is 5%, rounded half up.
The ledger has four accounts: `gateway_clearing`, `vendor_payable` (per vendor), `platform_commission`
(12% by default, admin-configurable, per vendor override) and `vat_payable`.

| Event | Postings |
| --- | --- |
| Rental paid | Dr gateway (total) · Cr vendor (subtotal − commission) · Cr commission · Cr VAT |
| Cancellation refund | the same split, reversed pro rata |
| Deposit deductions | Dr gateway (captured) · Cr VAT · Cr vendor (no commission on pass-through costs) |

A `DEFERRABLE INITIALLY DEFERRED` constraint trigger rejects, at COMMIT, any transaction whose entries do
not sum to zero, so no code path can post an unbalanced entry.

## AI with Claude

Both features call `client.beta.messages.parse(...)` with model `claude-opus-5-5`, images first (JPEG,
long edge at most 1568 px, EXIF removed), then the instructions, and a Pydantic schema as the structured
output. Requests set `output_config={"effort": "low"}` and the server-side refusal fallback
(`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`); the installed SDK (2.22.0) accepts
both parameters. Every response carries `source: "claude" | "demo"`.

- **No credentials?** The API reports `ai: "no_credentials"`, the UI offers manual entry and the
  "Try the sample licence" button, which returns a watermarked, obviously fictional licence and
  `source: "demo"`. The damage check has a demo pair of illustrated photos.
- **Failures** map to clear errors: `AI_UNAVAILABLE` (503), `AI_TIMEOUT`, `AI_REFUSED`, `AI_UNREADABLE`
  (502). An authentication error opens a circuit breaker for 5 minutes. Tests use a fake client; no
  test or script calls the real API.
- **Privacy:** licence images are read from the request body in memory, never written to disk or the
  database; the licence number is stored masked (`••••4821`).

## Dynamic pricing

`app/ml/demand.py` fits, per category, a level from the last 6 weeks, month-of-year seasonality blended
with a UAE prior (winter peak, summer low), a weekday pattern, and event uplifts from the admin-managed
calendar. For each upcoming week or event stretch it forecasts utilisation (never below what is already
on the books) and suggests `+0.9 × (forecast − 70%)`, capped at +35% / −20%, rounded to AED 5 and held
inside the vendor's floor and ceiling. Suggestions under 5% are dropped. A daily job refreshes them; the
vendor accepts (writing per-day rate overrides used by quotes) or rejects.

## Running locally

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/). No Docker or PostgreSQL install needed:
without `DATABASE_URL`, the API starts an embedded PostgreSQL 16 (via `pgserver`) in `./.pgdata`.

```bash
uv sync
uv run uvicorn app.main:app --port 4004 --reload
```

On first start the API migrates the database, then seeds demo data in the background (about 30 s
locally; `/api/health` shows `"seeding": true` until it is done). API docs: http://localhost:4004/api/docs

Demo accounts (password `Demo@123`): `customer@sayyara.demo`, `vendor@sayyara.demo` (Falcon Drive
Rentals), `admin@sayyara.demo`.

Copy `.env.example` to `.env` to configure Claude (`ANTHROPIC_API_KEY`), Stripe test mode
(`STRIPE_SECRET_KEY`) or an external database.

## Quality checks

```bash
uv run ruff check            # lint
uv run ruff format --check   # formatting
uv run mypy app              # strict typing
uv run pytest                # 42 tests on a real PostgreSQL (embedded locally, postgres:16 in CI)
```

Tests create a fresh `sayyara_test` database (embedded in `./.pgdata-test`, or on the server in
`TEST_DATABASE_URL` / `DATABASE_URL`). Hypothesis covers pricing, cancellation, settlement, ledger
balance and the rate guardrails; integration tests cover idempotency, the exclusion constraint and the
cleaning buffer, 30 parallel requests, hold expiry through the job queue, pickup/return charges,
settlement, automatic release, AI flows with a fake Claude, refresh-token reuse detection, dynamic
pricing and the error format.

## Operations

- Errors: `{"error": {"code", "message", "details"}}` everywhere; every response has `X-Request-ID`.
- Logs: structlog, JSON in production. Metrics: Prometheus at `/metrics` (requests, latency,
  booking holds/conflicts, AI calls, job runs, deposit settlements). Health: `/api/health`.
- Rate limiting per client IP (stricter on auth routes). CORS from `WEB_ORIGIN`.
- Background jobs: a PostgreSQL table claimed with `FOR UPDATE SKIP LOCKED`, enqueued in the same
  transaction as the change that needs it, retried with exponential backoff; periodic tasks (hold
  sweep, deposit release, pricing refresh, cleanup) are scheduled with dedupe keys, so several API
  instances can run them safely. No Redis needed.

## Deployment (Render)

`render.yaml` defines a free web service (Frankfurt). Create a free Render PostgreSQL, set
`DATABASE_URL` and `WEB_ORIGIN`; `JWT_SECRET` is generated. Docker users can build the `Dockerfile`
(python:3.12-slim + uv, non-root).

The free plan has **512 MB RAM and an ephemeral disk**, and the code is written for that: uploads
(car and inspection photos) are stored in PostgreSQL, licence images are never stored, nothing relies on
local files surviving a restart, the pool is small (`DB_POOL_SIZE=5`, one job worker) and the first-start
seed runs in the background so the health check passes immediately. A free instance sleeps when idle;
the first request after that takes a while.

## Interview talking points

- Why an exclusion constraint instead of `SELECT ... FOR UPDATE`: locks protect rows that exist, but
  the conflict here is between rows that do not exist yet. The constraint is checked by the database for
  every writer, including the vendor's maintenance blocks.
- Idempotency keys make payment retries safe; the key row is written in the same transaction as the
  booking, so a crash cannot leave a key without its result.
- Card holds expire (Stripe authorisations last about 7 days), so a real launch would authorise the
  deposit close to pickup, or re-authorise, for bookings made far ahead. Here the hold is placed at
  payment to keep the demo flow short.
- The rate limiter is in-process; behind several instances it would move to the database or Redis.
- The job queue polls; `LISTEN/NOTIFY` would cut latency if needed.

## Limitations

- Stripe runs in test mode only, and webhooks are not implemented (the API drives every step itself).
- No e-mail or SMS notifications; booking events are visible in the timeline instead.
- The demand model is deliberately simple and explainable; it is not trained on real market data.
- Car photos are Unsplash photos of the same model where available, otherwise a similar car
  (labelled "representative photo"), or a placeholder.

## License

MIT
