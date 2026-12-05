# Call graph (M0–M4 + M3B as built)

```
uvicorn gatehouse.main:app
└── lifespan
    ├── open_pool()            [db.py] → AsyncConnectionPool → _apply_schema() → db/schema.sql
    └── close_pool()           [db.py]
└── GET /api/health → {"status":"ok"}
└── RequestValidationError → 400 validation_error     [core_errors.py]
└── Exception → 400 validation_error                  [core_errors.py]
└── 404 on /api/* → 404 not_found                     [main.py]
└── routes_auth.py ────┐
└── routes_orgs.py ────┤── get_pool() [db.py]
└── routes_events.py ──┤         │
└── routes_orders.py ──┤         ├── auth_user() ── get_user_by_token() ── sha256_hex()   [core_auth.py]
└── routes_refunds.py ─┤         ├── membership() / org_exists()                          [core_auth.py]
└── routes_waitlist.py ─┘         ├── create_token() / hash+verify (via asyncio.to_thread) [core_auth.py, auth only]
                                 ├── public_user() / public_org() / valid_slug()          [core_auth.py]
                                 ├── ensure_zone() → parse_wall_to_utc() / parse_utc_nullable() [core_time.py, events]
                                 ├── _remaining() / _sold_held() ── _seat_sets() / _all_labels() [routes_events.py]
                                 ├── _tt_with_remaining() / _types_for() / _event_dict()  [routes_events.py]
                                 ├── cancel cascade (void + B-math refunds + promo release) [routes_events.py]
                                 ├── _order_bundle() / _items_for() / _tickets_for() (+code masking) [routes_orders.py]
                                 ├── _issue_tickets() / _expire_touch() / _release_promo() [routes_orders.py]
                                 ├── promote_if_any() / promote_for_order()               [routes_waitlist.py]
                                 │    ↑ called from cancel, _expire_touch, refund (release paths)
                                 ├── _replay_or_conflict() (async sleep poll)             [routes_orders.py, scope='order']
                                 │                                                        [routes_refunds.py, scope='refund']
                                 ├── parse_limit() / encode_cursor() / decode_cursor()    [core_pagination.py, lists]
                                 └── err()                                                [core_errors.py]
└── config: DATABASE_URL / ORDER_HOLD_* / WEBHOOK_* / JWT_SECRET  [core_config.py]
```

Write path per route: `get_pool()` → `auth_user()` (401) → visibility (404) →
role (403) → input validation (400) → conflict (409) → single tx with
`FOR UPDATE` locks → `commit()` (or `rollback()` on guarded error).
Release paths (order cancel/expire, refund void, event cancel) also release
promo redemptions and call `promote_for_order()` before commit.

## Files in `src/gatehouse/`

| File | Does |
|---|---|
| `main.py` | App factory, lifespan (pool open/close), `/api/health`, exception handlers, mounts the 6 routers |
| `core_config.py` | Env reads with defaults (`DATABASE_URL`, `ORDER_HOLD_SECONDS`, `WEBHOOK_*`, `JWT_SECRET`) |
| `core_errors.py` | `err(status, code, message)` envelope + validation/catch-all handlers (never 500) |
| `core_pagination.py` | `parse_limit` (default 50, cap 100), `encode_cursor`/`decode_cursor` (base64 `{created_at, id}`) |
| `core_auth.py` | IDs, bcrypt hash/verify (called via `to_thread`), opaque token create/lookup (SHA-256 stored, 24h), `auth_user`, `membership`, `org_exists`, `public_user`/`public_org` sanitizers, slug regex |
| `core_time.py` | `ensure_zone` (IANA), `parse_wall_to_utc` (gap → `InvalidLocalTime`, fold → earlier), `parse_utc_nullable`, `utc_z` formatter |
| `db.py` | `AsyncConnectionPool` singleton, `open_pool`/`close_pool`/`get_pool`, `_apply_schema` (`IF NOT EXISTS` + `ADD COLUMN IF NOT EXISTS`), `db_ready` |
| `routes_auth.py` | `POST /api/auth/register\|login\|logout`, `GET /api/me` (throttle → `429`, `email_taken`/`unauthenticated`) |
| `routes_orgs.py` | `POST/GET /api/orgs`, `GET/PATCH/DELETE .../members` (`slug_taken`/`already_member`/`last_owner` under `FOR UPDATE`, 404-vs-403 matrix) |
| `routes_events.py` | 8 org-scoped event/ticket-type routes + 2 public + 3 promo CRUD + public seat map; `remaining`/sold-held (seated-aware); cancel cascade (B-math refunds, promo release, waitlist clear) |
| `routes_orders.py` | 7 order endpoints; normalized idempotency (pre-check + race insert), `FOR UPDATE` availability, frozen price snapshots, promo validation/redemption, seated lines, lazy expiry + promo release + waitlist promotion hooks, code masking |
| `routes_refunds.py` | `POST .../refunds` (atomic void, B math, idempotent, promotes waitlist) + `GET .../ledger` (paginated entries + whole-org `summary{gross,refunded,net,fees,tax}`) |
| `routes_waitlist.py` | Join/leave/position + `promote_if_any`/`promote_for_order` (head-of-line auto-orders, seated-aware, free→`paid`) |
