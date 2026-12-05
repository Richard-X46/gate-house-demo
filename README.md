# Gatehouse — multi-tenant event ticketing API

FastAPI + Postgres (raw `psycopg`, single `db/schema.sql`, no ORM). Two containers:
`api` on `http://localhost:8080`, `db` Postgres 16.

## Quickstart

```bash
docker compose up --build -d   # ready <60s; persists across restart; down -v wipes
uv run pytest tests/ -q        # live-API suite (needs the compose stack up)
```

Base path is `/api` (e.g. `GET http://localhost:8080/api/health` → `{"status":"ok"}`).
Errors are `{"error":{"code","message"}}`; precedence `401 > 404 > 403 > 400 > 409`;
cross-tenant reads are always `404`. Lists are `{items, next_cursor}` with
`?limit` (default 50, cap 100) + opaque `?cursor`; money is integer cents;
times are UTC `Z`.

## Layout

- `src/gatehouse/` — routes per milestone (`routes_auth/orgs/events/orders/refunds/…`),
  shared `core_*` helpers, `db.py` pool, `main.py` lifespan (pool + webhook dispatcher).
- `db/schema.sql` — whole schema, applied on boot (`CREATE TABLE IF NOT EXISTS`).
- `tests/test_m*.py` — live-API suites, one per milestone; `tests/wh_receiver.py` helper.
- `docs/` — `BUILD_FLOW.md` (milestone plan), `ENDPOINTS.md` (route table),
  `SCHEMA.md`, `CALL_GRAPH.md`, `issues.md` + `patch_sec.md` (audits, all cleared).
- `spec/` — the frozen spec inputs (`Build spec.md`, Addenda A/B).

Env knobs: `ORDER_HOLD_SECONDS` (default 600), `WEBHOOK_RETRY_BASE_SECONDS` (2),
`WEBHOOK_ALLOWED_HOSTS` (SSRF allowlist, empty default).
Credentials come from the environment: `POSTGRES_PASSWORD` (dev fallback
`gatehouse` when unset — override it in production, and `DATABASE_URL` follows
the same password). Plain `docker compose up` works with the dev fallback.

## Limits (by design)

- Passwords 10–1024 chars (bcrypt truncates past 72 bytes — accepted, documented).
- Imports: ≤1MB / ≤1000 rows; covers: PNG/JPEG sniffed by magic bytes, ≤5MB.
- Teams nest ≤5 levels; tickets transfer ≤3 times; idempotency keys kept 24h in spirit
  (rows never cleaned); `expired` orders enforced lazily on touch, no sweeper.
- Auth tokens opaque (SHA-256 stored), 24h expiry, revoked on logout.
