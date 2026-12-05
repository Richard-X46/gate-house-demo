# Build chat — condensed flow

What happened in this session, in order. Not verbatim — the raw export
(`session-*.md`, intentionally uncommitted) holds the word-for-word exchange.

## 1. Scoping (spec walkthrough → stack → milestones)
- Walked through the Build spec: Gatehouse, multi-tenant ticketing API, 44 endpoints, hidden tests + security + load scoring.
- Stack decisions: FastAPI, **Postgres 16** (spec-mandated; SQLite can't do the concurrency semantics), **no ORM/Alembic/SQLAlchemy** — raw `psycopg` + single `db/schema.sql`.
- Containers: 2 (`api:8080`, `db:postgres:16`); data persists in `pgdata` volume, `down -v` wipes.
- Wrote `docs/BUILD_FLOW.md`: milestone tickets M0→M10. One commit per milestone on main.
- Harness questions settled: `harness/` holds generic pre-event tooling (allowed by spec, not written for it); kept gitignored during the build, included at submission with an honest use note.

## 2. M0 — shell + contract
- `docker compose up`, `GET /api/health`, error envelope `{"error":{"code","message"}}`, precedence 401>404>403>400>409, pagination (`limit` default 50 cap 100 + opaque cursor), opaque UUID IDs, cents/Z-times.
- Chose pytest hitting the live API (uuid fixtures so reruns don't collide). Explained cursor pagination and pgdata persistence.
- Commit-per-milestone agreed (solo, direct to main).

## 3. M1 — auth, orgs, members
- Register/login/logout/me, bcrypt (salted + slow, ELI5'd), opaque 24h tokens, 429 throttle (>10 fails/email/60s), slug rules, member add/patch/remove, last-owner guard incl. concurrent demotes.
- Added rule coverage into the M1 tests (404-vs-403 matrix). Committed.

## 4. M2 — events + ticket types
- CRUD, draft/publish/cancel, IANA timezones (DST gap → 400, fold → earlier), sales windows, `remaining`, quantity guards.
- Added `docs/CALL_GRAPH.md` and the first schema diagram (mermaid fixed twice).

## 5. M3 — orders, payments, idempotency
- All-or-nothing creates under `FOR UPDATE`, line merging, max_per_order, sales_closed, holds + expiry, idempotency keys (canonical bodies, replay/conflict, concurrent same-key → one order), mock cards, no PAN storage, lazy expiry + waitlist promotion hooks.
- Edge-case + race suites (oversell, double-pay, double-checkin).

## 6. M3B — Addendum B retrofit (patch milestone, not a rewrite)
- Scoped as an insert-patch over M2–M3: promo codes (once-per-user, expiry/cancel release, never refund), fees/tax with frozen per-ticket snapshots, seated types + seat map.
- Debated buy-vs-sell framing; implemented the buy side race-safe, updated ENDPOINTS + SCHEMA, ran suite to the patch.

## 7. M4 → M7, M9, M10
- M4: refunds (Addendum-B math), append-only ledger + whole-org summary, waitlist promotion; M5: door check-in, attendees, CSV import/export, covers.
- M6: webhooks + restart-safe dispatcher (HMAC, SSRF-pinned delivery, 5 tries); M7: nested teams (5-deep, covers/leads, 404-not-403).
- M9: transfers (holder matrix, masked codes, 3-race pairs ×10, sans-code webhook). M10: NFR pass (all p95 <500ms) + docs.

## 8. Hardening (issues.md + patch_sec.md)
- Imported two audit docs from another agent; validated every claim against code (rejected the false ones: refund-fee math is per-B, CSV seat column required by B, CITEXT already gives case-insensitive emails).
- Implemented all 12 patch_sec items + edge fixes E1–E7 (same-tx webhook enqueue, dummy-hash login, `is_global` + DNS-pinned SSRF, 1MB body cap, advisory-lock throttle, path-only logging, masked transfer response, batched order lists, `webhook_client.py` + `files.py` split, 9.1 cancel visibility).

## 9. Test-speed saga
- Timed per-file runs → `docs/test_log.md` (180s wall; m6 89s and m4 26s dominate via container restarts + backoff sleeps, not app code).
- Proved bcrypt (~0.3s) only touches register/login — hot paths use SHA-256 token lookup (order-create p95 193ms).
- Explained every sleep (container readiness, hold expiry, retry backoffs, 5s delivery timeouts) and every restart (import-time env + the restart-recovery test itself); audited for unneeded stops (none).

## 10. Submission
- Destaled all docs (stale ⏳/counts/"uncommitted"), fixed SCHEMA mermaid keys + rewrote CALL_GRAPH, minimal README, pinned `ty` to `.venv`.
- Clean-slate smoke test: `down -v`, deleted images, rebuilt, full suite 72/73 → traced the 1 failure to an orphaned `wh_receiver` from a killed run holding port 18923 (not the app); clean rerun 5/5, log corrected.
- Full 3-spec audit vs code (3 parallel readers): everything covered; 3 real fixes committed (refund rollback+raise, always-write ledger row, key-format precedence); A8/A9 reading + accepted risks recorded in DECISIONS.
- Included `harness/` per spec §4 with honest use note. Tree clean, milestone chain intact.
