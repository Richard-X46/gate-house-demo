# Harness (generic, pre-event style)

## Conventions
- Stack: FastAPI + Postgres 16 + raw `psycopg3` (no ORM), `uv` for env/tests.
- All API errors: `{"error": {"code": "...", "message": "..."}}`. Never 500 on bad input.
- `psycopg3` async gotchas: `fetchone()` / `fetchall()` are **coroutines** — always
  `await (await conn.execute(...)).fetchone()`. Never `from .db import pool`
  (freezes `None`); use a `get_pool()` accessor.
- Money in integer cents, times out as UTC `Z`, IDs opaque (`uuid4`).
- Pagination: `?limit` default 50 cap 100 + opaque `?cursor` → `{items, next_cursor}`.
- Tests: `uv run pytest`. Test files hit the live API (`http://localhost:8080`)
  with unique (uuid) fixtures so reruns don't collide; wipe with `down -v` for clean runs.
- Commits: one per milestone on main, push each time.

## Opencode usage
- Stock OpenCode, no `AGENTS.md` in repo root at build start.
- Flow per milestone: walk through logic first, then write schema → helpers →
  routes → tests, run `pytest`, fix, confirm green before next.
