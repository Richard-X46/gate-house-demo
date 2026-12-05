# Gatehouse — Schema (M0–M10 + M3B/M9, 73 tests green)

`db/schema.sql` applied on boot (`IF NOT EXISTS` + `ADD COLUMN IF NOT EXISTS`). Data lives in the `pgdata` volume.

```mermaid
erDiagram
    users ||--o{ auth_tokens : has
    users ||--o{ memberships : has
    orgs ||--o{ memberships : has
    orgs ||--o{ events : has
    orgs ||--o{ teams : has
    orgs ||--o{ webhooks : has
    events ||--o{ ticket_types : has
    events ||--o{ promo_codes : has
    events ||--o{ orders : has
    teams ||--o{ team_memberships : has
    teams ||--o{ events : scopes
    ticket_types ||--o{ seats : has
    ticket_types ||--o{ order_items : has
    ticket_types ||--o{ waitlist : has
    orders ||--o{ order_items : has
    orders ||--o{ order_items_seats : has
    orders ||--o{ tickets : has
    orders ||--o{ promo_redemptions : has
    orders ||--o{ refunds : has
    orders ||--o{ ledger : posts
    ticket_types ||--o{ tickets : has
    webhooks ||--o{ webhook_events : emits
    webhooks ||--o{ webhook_attempts : logs
    webhook_events ||--o{ webhook_attempts : tries

    users {
        text id PK
        text email
        citext email_lower UK
        text name
        text pw_hash
        timestamptz created_at
    }
    _migrations {
        text name PK
        timestamptz applied_at
    }
    auth_tokens {
        text token_hash PK
        text user_id FK
        timestamptz expires_at
        timestamptz created_at
    }
    login_attempts {
        bigserial id PK
        citext email_lower
        timestamptz attempted_at
    }
    orgs {
        text id PK
        text name
        text slug UK
        timestamptz created_at
    }
    memberships {
        text org_id PK
        text user_id PK
        text role
        timestamptz created_at
    }
    teams {
        text id PK
        text org_id FK
        text name
        text parent_team_id FK
        timestamptz created_at
    }
    team_memberships {
        text team_id PK
        text user_id PK
        text role
        timestamptz created_at
    }
    events {
        text id PK
        text org_id FK
        text title
        text description
        text timezone
        text starts_at_local
        text ends_at_local
        timestamptz starts_at
        timestamptz ends_at
        text status
        bytea cover_data
        text cover_mime
        text team_id
        int tax_rate_bps
        timestamptz created_at
    }
    ticket_types {
        text id PK
        text event_id FK
        text name
        int price_cents
        int quantity
        int max_per_order
        timestamptz sales_start
        timestamptz sales_end
        int fee_cents
        bool seated
        timestamptz created_at
    }
    seats {
        text ticket_type_id PK
        text label
        text label_lower PK
        timestamptz created_at
    }
    promo_codes {
        text id PK
        text event_id FK
        text code UK-per-event
        text discount_type
        int discount_value
        int max_redemptions
        jsonb ticket_type_ids
        timestamptz starts_at
        timestamptz ends_at
        bool active
        timestamptz created_at
    }
    promo_redemptions {
        text promo_id PK
        text user_id PK
        text order_id UK
        timestamptz created_at
    }
    orders {
        text id PK
        text event_id FK
        text org_id FK
        text user_id FK
        int total_cents
        text status
        text promo_code
        timestamptz expires_at
        text card_last4
        timestamptz created_at
    }
    order_items {
        text order_id PK
        text ticket_type_id PK
        int quantity
        int unit_price_cents
        int price_paid_cents
        int fee_cents
        int tax_cents
    }
    order_items_seats {
        text order_id PK
        text ticket_type_id PK
        text seat_label
        text seat_lower PK
    }
    refunds {
        text id PK
        text order_id FK
        text org_id FK
        jsonb ticket_ids
        int amount_cents
        timestamptz created_at
    }
    waitlist {
        text ticket_type_id PK
        text user_id PK
        timestamptz created_at
    }
    tickets {
        text id PK
        text order_id FK-nullable
        text ticket_type_id FK
        text event_id FK
        text org_id FK
        text holder_email
        text holder_name
        text code UK
        int price_cents
        int price_paid_cents
        int fee_cents
        int tax_cents
        text seat
        text status
        timestamptz checked_in_at
        int refunded_cents
        int transfer_count
        timestamptz created_at
    }
    ledger {
        text id PK
        text org_id FK
        text order_id FK
        text type
        int amount_cents
        timestamptz created_at
    }
    idempotency_keys {
        text user_id PK
        text scope PK
        text key PK
        text order_id FK
        int status_code
        text body_hash
        jsonb response
        timestamptz created_at
    }
    webhooks {
        text id PK
        text org_id FK
        text url
        jsonb events
        text secret
        text creator_user_id FK-nullable
        bool creator_is_owner
        timestamptz created_at
    }
    webhook_events {
        text id PK
        text webhook_id FK
        text type
        jsonb payload
        int attempts
        timestamptz next_retry_at
        bool done
        text trigger_key
        timestamptz created_at
    }
    webhook_attempts {
        bigserial id PK
        text webhook_id FK
        text event_id FK-nullable
        int status_code-nullable
        timestamptz created_at
    }
```

Notes:
- `email_lower` is `CITEXT UNIQUE` → case-insensitive dup check (`409 email_taken`).
- `auth_tokens` stores SHA-256 of the opaque token, 24h expiry; logout deletes the row.
- `login_attempts` counts rows per email in last 60s → >10 gives `429 rate_limited`; login holds `pg_advisory_xact_lock(hashtext(email))` so the count is exact.
- `memberships.role ∈ {owner, staff}`, PK `(org_id, user_id)`; `last_owner` guarded with `SELECT ... FOR UPDATE`.
- `teams.parent_team_id` references `teams(id) ON DELETE RESTRICT`; `team_memberships.role ∈ {lead, member}`, PK `(team_id, user_id)`. Org-member removal deletes that org's `team_memberships` rows (no resurrection on re-add).
- `events.team_id` is a nullable passthrough (no FK); `tax_rate_bps` added via `ADD COLUMN` (0–2500). `cancel_event` resolves the event + `_hidden` before the owner-only 403 (404 before 403).
- `ticket_types.seated` ↔ `seats` rows (PK `(ticket_type_id, label_lower)`; `quantity` = seat count, immutable after create). `sales_start/sales_end`, `fee_cents`, `max_per_order` live here.
- `tickets` keeps **both** `price_cents` (base) and `price_paid_cents` (discounted); `fee_cents`/`tax_cents` snapshot per ticket; `refunded_cents`, `transfer_count` added via `ADD COLUMN`. `order_id` nullable (`ON DELETE SET NULL`, M5 comp tickets); `code` unique; `seat` null for unseated; `holder_email`/`holder_name` rotate on transfer.
- `order_items` keeps `unit_price_cents` plus `price_paid_cents`/`fee_cents`/`tax_cents` snapshots; `order_items_seats` PK `(order_id, ticket_type_id, seat_lower)`.
- `orders.promo_code` + `card_last4` added via `ADD COLUMN`; `status ∈ {pending, paid, cancelled, expired, partially_refunded, refunded}`.
- `promo_codes.code` is `UNIQUE (event_id, code)`, uppercased; `promo_redemptions` PK `(promo_id, user_id)` enforces once-per-user among live redemptions (rows deleted on expiry/cancel, never on refund). `starts_at/ends_at` bound the window.
- `refunds.ticket_ids` is the refunded ticket set (`JSONB`); rows are per idempotent request. `waitlist` PK `(ticket_type_id, user_id)` enforces once-per-type; promotion deletes head + creates the 1-ticket order in the same transaction.
- `webhooks.secret` returned once at create, never listed; `webhook_events` has `UNIQUE (webhook_id, trigger_key)` so each trigger emits exactly one logical delivery; `attempts`/`next_retry_at`/`done` drive the `FOR UPDATE SKIP LOCKED` dispatcher. `status_code` null = transport failure (timeout/refused), recorded never-followed 302s included.
- `_migrations` stub table only; wiped by `down -v`.

M6/M7/M9 tables (`webhooks`, `webhook_events`, `webhook_attempts`, `teams`, `team_memberships`) are live. No new tables for transfers — they reuse `tickets` (`transfer_count`, holder/code rotation).
