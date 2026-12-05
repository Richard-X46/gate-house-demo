# Gatehouse — Schema (M1, thus far)

`db/schema.sql` applied on boot (`IF NOT EXISTS`). Data lives in the `pgdata` volume.

```mermaid
erDiagram
    users ||--o{ auth_tokens : has
    users ||--o{ memberships : has
    orgs ||--o{ memberships : has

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
```

Notes:
- `email_lower` is `CITEXT UNIQUE` → case-insensitive dup check (`409 email_taken`).
- `auth_tokens` stores SHA-256 of the opaque token, 24h expiry; logout deletes the row.
- `login_attempts` counts rows per email in last 60s → >10 gives `429 rate_limited`.
- `memberships.role ∈ {owner, staff}`, PK `(org_id, user_id)`; `last_owner` guarded with `SELECT ... FOR UPDATE`.
- `_migrations` stub table only; wiped by `down -v`.

Pending (M2+): `events` (+ `team_id` for M7), `ticket_types`, `orders`, `order_items`,
`tickets`, `waitlist`, `ledger`, `webhooks` (+ deliveries/outbox), `teams`, `team_memberships`.
