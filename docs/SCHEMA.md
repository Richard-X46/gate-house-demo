# Gatehouse — Schema (M0–M4 + M3B done, 45 tests green)

`db/schema.sql` applied on boot (`IF NOT EXISTS` + `ADD COLUMN IF NOT EXISTS`). Data lives in the `pgdata` volume.
Promo/seat/pricing/waitlist/refund tables live; webhooks + teams land with M6/M7.

```mermaid
erDiagram
    users ||--o{ auth_tokens : has
    users ||--o{ memberships : has
    orgs ||--o{ memberships : has
    orgs ||--o{ events : has
    events ||--o{ ticket_types : has
    events ||--o{ promo_codes : has
    events ||--o{ orders : has
    ticket_types ||--o{ seats : has
    ticket_types ||--o{ order_items : has
    orders ||--o{ order_items : has
    orders ||--o{ tickets : has
    orders ||--o{ promo_redemptions : has
    orders ||--o{ refunds : has
    ticket_types ||--o{ tickets : has
    ticket_types ||--o{ waitlist : has

    users {
        text id PK
        text email
        citext email_lower UK
        text name
        text pw_hash
        timestamptz created_at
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
    events {
        text id PK
        text org_id FK
        text title
        text timezone
        timestamptz starts_at
        timestamptz ends_at
        text status
        int tax_rate_bps
        text team_id
        timestamptz created_at
    }
    ticket_types {
        text id PK
        text event_id FK
        text name
        int price_cents
        int quantity
        int max_per_order
        int fee_cents
        bool seated
        timestamptz created_at
    }
    seats {
        text ticket_type_id PK
        text label
        text label_lower PK
    }
    promo_codes {
        text id PK
        text event_id FK
        text code UK
        text discount_type
        int discount_value
        int max_redemptions
        jsonb ticket_type_ids
        bool active
    }
    promo_redemptions {
        text promo_id PK
        text user_id PK
        text order_id UK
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
        timestamptz created_at
    }
    order_items {
        text order_id PK
        text ticket_type_id PK
        int quantity
        int price_paid_cents
        int fee_cents
        int tax_cents
    }
    order_items_seats {
        text order_id PK
        text ticket_type_id PK
        text seat_label
    }
    refunds {
        text id PK
        text order_id FK
        text org_id FK
        int amount_cents
    }
    waitlist {
        text ticket_type_id PK
        text user_id PK
        timestamptz created_at
    }
    tickets {
        text id PK
        text order_id FK
        text ticket_type_id FK
        text holder_email
        text code UK
        int price_paid_cents
        int fee_cents
        int tax_cents
        text seat
        text status
        int refunded_cents
        int transfer_count
    }
    ledger {
        text id PK
        text org_id FK
        text order_id FK
        text type
        int amount_cents
    }
    idempotency_keys {
        text user_id PK
        text scope PK
        text "key" PK
        text order_id FK
        int status_code
        text body_hash
    }
```

Notes:
- `email_lower` is `CITEXT UNIQUE` → case-insensitive dup check (`409 email_taken`).
- `auth_tokens` stores SHA-256 of the opaque token, 24h expiry; logout deletes the row.
- `login_attempts` counts rows per email in last 60s → >10 gives `429 rate_limited`.
- `memberships.role ∈ {owner, staff}`, PK `(org_id, user_id)`; `last_owner` guarded with `SELECT ... FOR UPDATE`.
- `ticket_types.seated` ↔ `seats` rows (`quantity` = seat count, immutable after create); `ticket.price_cents` snapshot dropped in favour of `price_paid_cents`.
- `promo_codes.code` uppercased, unique per event; `promo_redemptions` PK `(promo_id, user_id)` enforces once-per-user among live redemptions (rows deleted on expiry/cancel, never on refund).
- `tickets.order_id` nullable (M5 comp tickets); `code` unique; `seat` null for unseated.
- `refunds` rows are per idempotent request; `waitlist` PK `(ticket_type_id, user_id)` enforces once-per-type; promotion deletes head + creates the 1-ticket order in the same release transaction.
- `_migrations` stub table only; wiped by `down -v`.

Pending: `webhooks` (+ deliveries/outbox), `teams`, `team_memberships` (M6/M7). Ticket transfers (Addendum B, M9) reuse `tickets` (`transfer_count`, holder/code rotation) with no new tables planned.
