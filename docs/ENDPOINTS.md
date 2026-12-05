# Gatehouse — Endpoints

Precedence on multi-errors: `401 > 404 > 403 > 400 > 409`. Cross-tenant is always `404`, never `403`.
Errors: `{"error": {"code": "...", "message": "..."}}`. Lists: `?limit` (default 50, cap 100) + `?cursor` → `{items, next_cursor}`, oldest-first; bad limit/cursor → `400`.

## Auth, orgs, members

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/auth/register` | Anyone | Create user + token → `201` | Pwd 10–1024 else `400`; dup email (case-insensitive) → `409 email_taken`; user never includes hash/token |
| `POST /api/auth/login` | Anyone | Credentials → token → `200` | Wrong either way → `401 unauthenticated` same message; >10 fails/email/60s → `429 rate_limited` even if password right |
| `POST /api/auth/logout` | Auth | Revoke token → `204` | Reuse → `401` |
| `GET /api/me` | Auth | Current user → `200` | Bad/expired token → `401` |
| `POST /api/orgs` | Auth | Create org, caller = owner → `201` | Slug `^[a-z0-9-]{3,40}$` else `400`; dup → `409 slug_taken` |
| `GET /api/orgs` | Auth | Own orgs + caller `role`, paginated | — |
| `GET /api/orgs/{orgId}` | Member | Org detail → `200` | Non-member/unknown → `404` |
| `GET /api/orgs/{orgId}/members` | Member | Roster paginated `{user, role}` | Non-member → `404` |
| `POST /api/orgs/{orgId}/members` | Owner | Add existing user by email+role → `201` | Non-member → `404`; staff → `403`; unknown email → `404`; dup → `409 already_member`; bad role → `400` |
| `PATCH /api/orgs/{orgId}/members/{userId}` | Owner | Change role → `200` | Non-member target → `404`; staff → `403`; demote last owner → `409 last_owner` (incl. concurrent) |
| `DELETE /api/orgs/{orgId}/members/{userId}` | Owner | Remove → `204` | Same as above; remove last owner → `409 last_owner` |

## Events, ticket types

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/events` | Owner, staff | Create `draft` → `201` | Unknown IANA zone → `400`; DST gap (e.g. Toronto `02:30`) → `400 invalid_local_time`; DST fold → earlier; `ends ≤ starts` → `400` |
| `GET /api/orgs/{orgId}/events` | Member | All statuses, paginated | Non-member → `404` |
| `GET /api/orgs/{orgId}/events/{eventId}` | Member | Detail + types, any status | Wrong org → `404` |
| `PATCH /api/orgs/{orgId}/events/{eventId}` | Owner, staff | Partial update → `200` | Cancelled → `409 event_cancelled` |
| `POST .../events/{eventId}/publish` | Owner, staff | Draft → published → `200` | No types → `409 no_ticket_types`; already published → 200 no-op; cancelled → `409 event_cancelled` |
| `POST .../events/{eventId}/cancel` | Owner | Permanent cancel → `200` | Staff → `403`; voids non-void (incl. checked-in), refunds paid (ledger + webhooks), cancels pendings, clears waitlist, fires `event.cancelled` |
| `POST .../ticket-types` | Owner, staff | Add type → `201` | price 0–100M, qty 1–1M, max/order 1–1000 default 10 else `400`; cancelled event → `409` |
| `PATCH .../ticket-types/{ttId}` | Owner, staff | Partial update → `200` | Qty below sold+held → `409 quantity_below_sold`; cancelled → `409` |
| `GET /api/events` | Anyone | Published only, paginated; `?org=slug` | Unknown slug → empty list, not 404 |
| `GET /api/events/{eventId}` | Anyone | Published detail + types | Draft/cancelled → `404`; includes `remaining`, `cover_url` |

## Orders, payments

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/events/{eventId}/orders` | Auth | Hold inventory → `201 {order, tickets}`, `expires_at` | Draft/cancelled → `404`; short line → all-or-nothing `409 sold_out`; foreign type → `400`; merged qty > max → `400 max_per_order_exceeded`; outside window/after start → `409 sales_closed`; total 0 → immediate `paid`, no ledger; key required 1–255 ASCII else `400`; same key+same body → replay; diff body → `409 idempotency_conflict`; fail doesn't burn key; concurrent same key → one order |
| `POST /api/orders/{orderId}/pay` | Buyer (own) | Mock pay → `200` | `4242…` ok; `4000…0002` → `402 payment_declined` stays pending; else `400 invalid_card`; not pending → `409 invalid_order_state`; double-pay safe (one ledger/tickets); after expiry → `409`; other's (same org) → `403`, else `404`; never store/log PAN |
| `POST /api/orders/{orderId}/cancel` | Buyer (own) | Release hold → `200` | Not pending → `409`; after expiry → `409`; other's → `403`/`404`; freed → waitlist first |
| `GET /api/orders/{orderId}` | Buyer or org owner/staff | Detail → `200` | Other → `403`/`404` |
| `GET /api/me/orders` | Auth | Own orders, paginated | — |
| `GET /api/me/tickets` | Auth | Tickets where holder = me, paginated | — |
| `GET /api/orgs/{orgId}/orders` | Owner, staff | Org-event orders, paginated | Non-member → `404` |

Ticket codes ≥128-bit random, unguessable; holder defaults to buyer.

## Refunds, ledger, waitlist

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/orders/{orderId}/refunds` | Owner | Void `ticket_ids`, refund sum → `201 {refund, order}` | Not paid/partial → `409 invalid_order_state`; foreign ticket → `400`; void → `409 already_refunded`; checked-in → `409 ticket_checked_in`; atomic; all-void → `refunded` else `partially_refunded`; idempotent; one `refund` ledger + webhook |
| `GET /api/orgs/{orgId}/ledger` | Owner | Entries paginated + whole-org `summary{gross, refunded, net}` | Append-only; invariant `gross` = ever-paid, `refunded` = voided-by-refund/cancel |
| `POST /api/events/{eventId}/ticket-types/{ttId}/waitlist` | Auth | Join FIFO → `201 {position}` from 1 | Unpublished/started → `404`/`409 sales_closed`; `remaining` > 0 → `409 not_sold_out`; dup → `409 already_on_waitlist` |
| `DELETE .../waitlist` | Auth | Leave → `204`, shift up | Not on list → `404` |
| `GET .../waitlist/me` | Auth | Position → `200` | Off list → `404` |

Promotion: each freed unit → head gets 1-ticket `pending` (or `paid` if free), `waitlist.promoted` fires; chain on expire/cancel; public sale only when empty.

## Check-in, attendees, CSV, covers

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST .../events/{eventId}/check-in` | Owner, staff | `code` → checked-in + ts → `200` | Double → `409 already_checked_in` (concurrent = one 200); void → `409 ticket_void`; unknown/other-event → `404` |
| `GET .../attendees` | Owner, staff | Tickets paginated, `?q=` | `q` = case-insensitive name/email substring; `%`/`_` literal |
| `POST .../attendees/import` | Owner, staff | Multipart `file` CSV `email,name,ticket_type` → `200 {imported, errors}` | Row errors skipped (`row` from 1); needs > `remaining` → whole `409 sold_out`; >1MB or >1000 rows → `413 payload_too_large`; comp tickets (no order/ledger) |
| `GET .../attendees.csv` | Owner, staff | `ticket_id,email,name,ticket_type,status,checked_in_at` as CSV | Excel-safe escaping |
| `PUT .../cover` | Owner, staff | Multipart image → `200 {cover_url}` | Magic bytes PNG/JPEG only else `400 unsupported_media_type`; >5MB → `413`; replaces old |
| `GET /api/events/{eventId}/cover` | Anyone | Image bytes, correct type | Draft/cancelled → `404` |

## Webhooks

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/webhooks` | Owner | Subscribe url+events → `201 {webhook, secret}` once | Non-http(s) → `400`; private/loopback/link-local/meta host → `400` unless in `WEBHOOK_ALLOWED_HOSTS` |
| `GET .../webhooks` | Owner | List, paginated, no secrets | — |
| `DELETE .../webhooks/{id}` | Owner | Remove → `204` | — |
| `GET .../webhooks/{id}/deliveries` | Owner | Attempts paginated (`status_code` null if none) | — |

Events: `order.paid, order.refunded, ticket.checked_in, waitlist.promoted, event.cancelled`. Delivery async, `POST {id, type, created_at, data}` (stable id, no ticket codes), headers `X-Gatehouse-Timestamp` + `X-Gatehouse-Signature: sha256=HMAC(ts.body)`; non-2xx/redirect/>5s = fail, no redirect follow; 5 tries, wait `BASE*2^(n-1)`; exactly-once logical, survives restart.

## Health

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `GET /api/health` | Anyone | `200 {"status":"ok"}` <60s after up | Persist across `restart`; `down -v` resets |
