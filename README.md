# Gatehouse — multi-tenant event ticketing API

Orgs sell tickets to events: ticket types with pricing/fees/seats, promo codes,
orders (hold → pay/cancel/expire), refunds + ledger, waitlist auto-promotion,
door check-in with attendees/CSV/covers, webhooks for every trigger, and ticket
transfers. Teams (nested ≤5) scope staff to covered events. 57 endpoints.

FastAPI + Postgres (raw `psycopg`, single `db/schema.sql`, no ORM). Two containers:
`api` on `http://localhost:8080`, `db` Postgres 16.

## Spin up

```bash
docker compose up --build -d   # ready <60s; persists across restart; down -v wipes
curl http://localhost:8080/api/health   # {"status":"ok"}
uv run pytest tests/ -q        # live-API suite, 73 tests (~3 min; needs the stack up)
```

Base path `/api`. Errors are `{"error":{"code","message"}}`;
precedence `401 > 404 > 403 > 400 > 409`; cross-tenant reads are always `404`.
Lists are `{items, next_cursor}` with `?limit` (default 50, cap 100).

## Layout

- `src/gatehouse/` — routes, shared `core_*` helpers, `db.py` pool, `main.py`.
- `db/schema.sql` — whole schema, applied on boot.
- `tests/test_m*.py` — live-API suites, one per milestone.
- `docs/` — plan, endpoints, schema, call graph, audits. `spec/` — frozen spec inputs.

Env knobs: `ORDER_HOLD_SECONDS` (600), `WEBHOOK_RETRY_BASE_SECONDS` (2),
`WEBHOOK_ALLOWED_HOSTS` (SSRF allowlist, empty default).
Credentials: `POSTGRES_PASSWORD` (dev fallback `gatehouse` — override in prod;
`DATABASE_URL` follows it). Plain `docker compose up` works with the fallback.

## Limits (by design)

- Passwords 10–1024 chars (bcrypt truncates past 72 bytes — accepted).
- Imports ≤1MB/≤1000 rows; covers PNG/JPEG ≤5MB; JSON bodies ≤1MB.
- Teams ≤5 levels; transfers ≤3 per ticket; idempotency keys 24h;
  expiry enforced lazily on touch; tokens opaque, 24h, revoked on logout.
