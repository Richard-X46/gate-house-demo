# Call graph (M0–M10 as built, 73 tests green)

```
uvicorn gatehouse.main:app
└── lifespan
    ├── open_pool()            [db.py] → AsyncConnectionPool → _apply_schema() → db/schema.sql
    ├── asyncio.create_task(webhook_dispatcher(pool))  [webhook_client.py]
    └── shutdown: cancel dispatcher → close_pool()    [db.py]
└── body_size_cap middleware   [main.py] → /api/* non-multipart over 1 MB → 413 payload_too_large
└── GET /api/health → {"status":"ok"}
└── RequestValidationError → 400 validation_error     [core_errors.validation_handler]
└── Exception → log path-only + 400 validation_error  [core_errors.unhandled_handler, logging]
└── 404 on /api/* → 404 not_found                     [main.py]
└── routes_auth.py ────┐
└── routes_orgs.py ────┤
└── routes_events.py ──┤
└── routes_orders.py ──┤── get_pool() [db.py]
└── routes_refunds.py ─┤         │
└── routes_waitlist.py ─┤        ├── auth_user() ── get_user_by_token() ── sha256_hex()   [core_auth.py]
└── routes_door.py ────┤         │    (opaque 24h tokens; no bcrypt on this path)
└── routes_webhooks.py ─┤        ├── membership() / org_exists()                          [core_auth.py]
└── routes_teams.py ───┤         ├── create_token()                                        [core_auth.py]
└── routes_transfers.py ┘        ├── hash/verify via asyncio.to_thread + _DUMMY_HASH      [routes_auth.py, auth only]
                                 │    + pg_advisory_xact_lock(email) throttle (429)
                                 ├── public_user() / public_org() / valid_slug()          [core_auth.py]
                                 ├── covers_event() / leads_event() / subtree_ids()       [core_teams.py, teams]
                                 ├── _hidden() / _team_filter() (404-before-403)          [routes_events.py]
                                 ├── ensure_zone() → parse_wall_to_utc() / parse_utc_nullable() [core_time.py]
                                 ├── _remaining() / _seat_sets()                          [routes_events.py]
                                 ├── cancel cascade (void + fee-included refunds + same-tx
                                 │    event.cancelled enqueue + waitlist clear)            [routes_events.py]
                                 ├── _order_bundle() (single) / _page_bundles() (batched
                                 │    IN-queries for my_orders/org_orders) / _tickets_for()
                                 │    (+code masking for non-holders)                     [routes_orders.py]
                                 ├── _issue_tickets() / _expire_touch() / _release_promo() [routes_orders.py]
                                 ├── _canonical() + _replay_or_conflict() (per-user keys) [routes_orders.py scope='order']
                                 │                                                        [routes_refunds.py scope='refund']
                                 ├── promote_if_any() / promote_for_order()               [routes_waitlist.py]
                                 │    ↑ called from cancel, _expire_touch, refund (same-tx enqueue)
                                 ├── enqueue_event() (same transaction as trigger;       [routes_webhooks.py]
                                 │    rollback+raise on failure, never except-pass)
                                 ├── sign() / url_acceptable() (is_global + allowlist) /
                                 │    _deliver_pinned() (DNS-pinned Host/SNI, no redirects) /
                                 │    deliver_one() / dispatcher() (SKIP LOCKED, 5 tries) [webhook_client.py]
                                 ├── sniff_cover() (magic bytes) / excel_safe() (CSV)    [files.py]
                                 ├── parse_limit() / encode_cursor() / decode_cursor()   [core_pagination.py, lists]
                                 └── err()                                                [core_errors.py]
└── config: DATABASE_URL (required, fail-fast) / ORDER_HOLD_SECONDS /
         WEBHOOK_RETRY_BASE_SECONDS / WEBHOOK_ALLOWED_HOSTS               [core_config.py]
         (compose builds DATABASE_URL from POSTGRES_PASSWORD, dev fallback)
```

Write path per route: `get_pool()` → `auth_user()` (401) → org membership /
event visibility (404) → role (403) → input validation (400) → conflict (409)
→ single tx with `FOR UPDATE` locks (+ same-tx `enqueue_event`) → `commit()`
(or `rollback()` on guarded error). Error precedence: 401 > 404 > 403 > 400 > 409;
cross-tenant access is always 404.
Release paths (order cancel/expire, refund void, event cancel) also release
promo redemptions and call waitlist promotion before commit.

## Files in `src/gatehouse/`

| File | Does |
|---|---|
| `main.py` | App factory, lifespan (pool open/close + dispatcher task), 1 MB JSON body-cap middleware (multipart exempt), `/api/health`, exception handlers, mounts the 10 routers |
| `core_config.py` | Env reads (`DATABASE_URL` required — fail-fast, no code fallback; `ORDER_HOLD_SECONDS`, `WEBHOOK_RETRY_BASE_SECONDS`, `WEBHOOK_ALLOWED_HOSTS`) |
| `core_errors.py` | `err(status, code, message)` envelope + validation/catch-all handlers (never 500; server side logs path-only via `logging`) |
| `core_pagination.py` | `parse_limit` (default 50, cap 100), `encode_cursor`/`decode_cursor` (base64 `{created_at, id}`) |
| `core_auth.py` | IDs, bcrypt hash/verify, opaque token create/lookup (SHA-256 stored, 24h), `auth_user`, `membership`, `org_exists`, `public_user`/`public_org` sanitizers, slug regex |
| `core_teams.py` | Single source of truth for teams auth: `covers_event`, `leads_event`, `subtree_ids`, `ancestor_ids`, `staff_covers` |
| `core_time.py` | `ensure_zone` (IANA), `parse_wall_to_utc` (gap → `InvalidLocalTime`, fold → earlier), `parse_utc_nullable`, `utc_z` formatter |
| `db.py` | `AsyncConnectionPool` singleton, `open_pool` (fail-fast without `DATABASE_URL`)/`close_pool`/`get_pool`, `_apply_schema` (`IF NOT EXISTS` + `ADD COLUMN IF NOT EXISTS`), `db_ready` |
| `webhook_client.py` | Outbound trust boundary: `sign` (HMAC-SHA256), `url_acceptable`/`host_allowed` (SSRF `is_global`), DNS-pinned delivery (`_deliver_pinned`, never follows redirects), `deliver_one`, `dispatcher` |
| `files.py` | Upload/export helpers: magic-byte `sniff_cover` (PNG/JPEG, 5 MB cap), `excel_safe` formula escaping |
| `routes_auth.py` | `POST /api/auth/register\|login\|logout`, `GET /api/me` (dummy-hash constant-time login, advisory-locked throttle → `429`, `email_taken`/`unauthenticated`) |
| `routes_orgs.py` | `POST/GET /api/orgs`, `GET/PATCH/DELETE .../members` (`slug_taken`/`already_member`/`last_owner` under `FOR UPDATE`, 404-vs-403 matrix, member removal purges org team memberships) |
| `routes_events.py` | Org-scoped event/ticket-type/promo/cover routes + public list/detail; `remaining`/sold-held (seated-aware); `_hidden`/`_team_filter` on every event route (cancel fixed: 404 before 403); cancel cascade |
| `routes_orders.py` | Order create/pay/cancel/get + my/org lists (`_page_bundles` batched) + my tickets; normalized idempotency (`_canonical`), `FOR UPDATE` availability, frozen price snapshots, promo validation/redemption, seated lines, lazy expiry + promo release + waitlist hooks, code masking |
| `routes_refunds.py` | `POST .../refunds` (atomic void, Addendum-B math, idempotent, same-tx waitlist promotion) + `GET .../ledger` (lead-filtered paginated entries + whole-scope `summary{gross,refunded,net,fees,tax}`) |
| `routes_waitlist.py` | Join/leave/position + `promote_if_any`/`promote_for_order` (head-of-line auto-orders, seated-aware, same-tx enqueue) |
| `routes_door.py` | Check-in (single-tx `ticket.checked_in` enqueue), attendee search (escaped `ILIKE`), attendee import (1 MB/1000-row caps, seated reject), CSV export (`excel_safe`) |
| `routes_webhooks.py` | Thin HTTP layer: CRUD + deliveries list; `enqueue_event` (same-tx outbox, `UNIQUE (webhook_id, trigger_key)`); owner-or-lead management |
| `routes_teams.py` | Team CRUD + memberships (lead/member, last-lead guard) + event team moves (owner or lead of both teams) |
| `routes_transfers.py` | `GET /api/tickets/{id}` (holder/owner/staff see code, others masked) + `POST .../transfer` (strict email, `FOR UPDATE` + `WHERE status='valid'` race guards, masked response, same-tx `ticket.transferred` enqueue) |
