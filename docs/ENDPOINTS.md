# Gatehouse — Endpoints (57 total; ✅ built, ⏳ pending per section: 44 base + 7 teams + 6 addendum B)

Precedence on multi-errors: `401 > 404 > 403 > 400 > 409`. Cross-tenant is always `404`, never `403`.
Errors: `{"error": {"code": "...", "message": "..."}}`. Lists: `?limit` (default 50, cap 100) + `?cursor` → `{items, next_cursor}`, oldest-first; bad limit/cursor → `400`.

## Auth, orgs, members ✅

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/auth/register` | Anyone | Create user + token → `201` | Pwd 10–1024 else `400`; dup email (case-insensitive) → `409 email_taken`; user never includes hash/token |
| `POST /api/auth/login` | Anyone | Credentials → token → `200` | Wrong either way → `401 unauthenticated` same message; >10 fails/email/60s → `429 rate_limited` even if password right |
| `POST /api/auth/logout` | Auth | Revoke token → `204` | Reuse → `401` |
| `GET /api/me` | Auth | Current user → `200` | Bad/expired token → `401` |
| `POST /api/orgs` | Auth | Create org, caller = owner → `201` | Slug `^[a-z0-9-]{3,40}$` else `400`; dup → `409 slug_taken` |
| `GET /api/orgs` | Auth | Own orgs + caller `role`, paginated | — |
| `GET /api/orgs/{orgId}` | Member | Org detail → `200` | Non-member → `404` |
| `GET /api/orgs/{orgId}/members` | Member | Roster paginated `{user, role}` | Non-member → `404` |
| `POST /api/orgs/{orgId}/members` | Owner | Add existing user by email+role → `201` | Non-member → `404`; staff → `403`; unknown email → `404`; dup → `409 already_member`; bad role → `400` |
| `PATCH /api/orgs/{orgId}/members/{userId}` | Owner | Change role → `200` | Non-member target → `404`; staff → `403`; demote last owner → `409 last_owner` (incl. concurrent) |
| `DELETE /api/orgs/{orgId}/members/{userId}` | Owner | Remove → `204` | Same as above; remove last owner → `409 last_owner` |

## Teams (Addendum A) ⏳ M7

Teams nest to 5 levels; permissions flow down only. Teamed staff see only covered events (`404` elsewhere); leads additionally refund/view-ledger/manage-webhooks for led events.

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/teams` | Owner (roots) / lead of team-or-ancestor (children) | Create team → `201 {team}` | `parent_team_id` same-org else `404`; deeper than 5 → `400 team_too_deep`; self/descendant parent → `400 team_cycle` |
| `GET /api/orgs/{orgId}/teams` | Any org member | Paginated `{id, name, parent_team_id}` | Other org → `404` |
| `PATCH /api/orgs/{orgId}/teams/{teamId}` | Org owner | Rename / reparent → `200` | Same depth/cycle checks; other org → `404` |
| `DELETE /api/orgs/{orgId}/teams/{teamId}` | Org owner | Remove → `204` | Children or events → `409 team_not_empty` |
| `GET .../teams/{teamId}/members` | Any org member | Paginated `{user, role}` | — |
| `POST .../teams/{teamId}/members` | Owner anywhere / lead in subtree | Add `user_id` as `lead|member` → `201` | Must be org member else `404`; lead can only add users already in subtree; first-team add → lead gets `403`; dup → `409 already_member` |
| `DELETE .../teams/{teamId}/members/{userId}` | Same as above | Remove → `204` | Not-in-team → `404`; last-team removal → lead gets `403` (owner-only); leaving last team restores full staff access |

Events carry optional `team_id` (null = no team). Create: teamed staff → no-team or covered team; move needs owner or lead-current-AND-lead-new (never to no-team). Leads see filtered ledger (`summary` scoped) and own webhooks only.

## Events, ticket types ✅ (+ promo/seats ✅ M3B)

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/events` | Owner, staff | Create `draft` → `201` | Unknown IANA zone → `400`; DST gap (e.g. Toronto `02:30`) → `400 invalid_local_time`; DST fold → earlier; `ends ≤ starts` → `400`; `tax_rate_bps` 0–2500 default 0 (B) |
| `GET /api/orgs/{orgId}/events` | Member | All statuses, paginated | Non-member → `404` |
| `GET /api/orgs/{orgId}/events/{eventId}` | Member | Detail + types, any status | Wrong org → `404` |
| `PATCH /api/orgs/{orgId}/events/{eventId}` | Owner, staff | Partial update → `200` | Cancelled → `409 event_cancelled`; `tax_rate_bps` changeable; price/fee/tax changes never touch existing orders (B) |
| `POST .../events/{eventId}/publish` | Owner, staff | Draft → published → `200` | No types → `409 no_ticket_types`; already published → 200 no-op; cancelled → `409 event_cancelled` |
| `POST .../events/{eventId}/cancel` | Owner | Permanent cancel → `200` | Staff → `403`; voids non-void (incl. checked-in), refunds paid per B math (fees included on cancel), cancels pendings, clears waitlist, fires `event.cancelled` |
| `POST .../ticket-types` | Owner, staff | Add type → `201` | price 0–100M, qty 1–1M, max/order 1–1000 default 10, `fee_cents` 0–100M default 0 (B) else `400`; seated via `seats[1..5000]` instead of `quantity` — both/neither → `400`; labels 1–10 `[A-Za-z0-9-]`, unique per type; cancelled event → `409` |
| `PATCH .../ticket-types/{ttId}` | Owner, staff | Partial update → `200` | Qty below sold+held → `409 quantity_below_sold`; `seats`/`quantity` on seated → `400`; cancelled → `409` |
| `GET /api/events` | Anyone | Published only, paginated; `?org=slug` | Unknown slug → empty list, not 404 |
| `GET /api/events/{eventId}` | Anyone | Published detail + types | Draft/cancelled → `404`; includes `remaining`, `cover_url`, `fee_cents`, `seated`, event `tax_rate_bps` (B) |
| `GET /api/events/{eventId}/ticket-types/{ttId}/seats` (B) | Anyone, published | Paginated `{label, status}` in creation order | `available` / `held` (pending) / `sold`; 404 unless published |

## Orders, payments ✅ (+ pricing/promo/seats ✅ M3B)

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/events/{eventId}/orders` | Auth | Hold inventory → `201 {order, tickets}`, `expires_at` | Draft/cancelled → `404`; short line → all-or-nothing `409 sold_out` (seats: clash → `409 seat_unavailable`); foreign type → `400`; seated line must use `seats[]` (mixed/unknown/dup → `400`), unseated must use `quantity`; merged qty/seats > max → `400 max_per_order_exceeded`; outside window/after start → `409 sales_closed`; `promo_code` optional → unknown/inactive/window/mismatch → `400 invalid_promo_code`, exhausted → `409 promo_code_exhausted`, reuse → `409 promo_code_already_used`; key required 1–255 ASCII else `400`; same key+same normalized body (seat order irrelevant) → replay; diff body/code → `409 idempotency_conflict`; fail doesn't burn key; concurrent same key → one order; waitlist promotions never use codes |
| `POST /api/orders/{orderId}/pay` | Buyer (own) | Mock pay → `200` | `4242…` ok; `4000…0002` → `402 payment_declined` stays pending; else `400 invalid_card`; not pending → `409 invalid_order_state`; double-pay safe (one `payment` ledger of `total_cents`); after expiry → `409`; other's (same org) → `403`, else `404`; never store/log PAN |
| `POST /api/orders/{orderId}/cancel` | Buyer (own) | Release hold → `200` | Not pending → `409`; after expiry → `409`; other's → `403`/`404`; freed → waitlist first; releases promo redemption |
| `GET /api/orders/{orderId}` | Buyer or org owner/staff | Detail → `200` | Other → `403`/`404`; buyer view hides `code` for transferred tickets (B) |
| `GET /api/me/orders` | Auth | Own orders, paginated | Codes hidden for transferred tickets (B) |
| `GET /api/me/tickets` | Auth | Tickets where holder = me, paginated | Follows transfers (B) |
| `GET /api/orgs/{orgId}/orders` | Owner, staff | Org-event orders, paginated | Non-member → `404` |

Order math (B): per ticket `price_paid` (price − discount: `floor(p·v/100)` percent, `min(v,price)` amount, eligible types only) + `fee` (never discounted) + `tax = round_half_up((paid+fee)·bps/10000)`; order `subtotal/discount/fees/tax/total`, `total = subtotal − discount + fees + tax`; free iff `total==0`. Ticket codes ≥128-bit random, unguessable; holder defaults to buyer.

## Promo codes (Addendum B) ✅

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST .../events/{eventId}/promo-codes` | Owner, staff (team-covered) | Create → `201 {promo_code}` | `code` 4–32 `[A-Za-z0-9-]`, uppercased, unique per event else `409 promo_code_taken`; `percent 1–100` / `amount ≥1`; `max_redemptions ≥1`/null; `ticket_type_ids` same-event else `400`; `ends_at` after `starts_at`; `active` default true |
| `GET .../promo-codes` | Owner, staff | Paginated incl. `redemptions` | — |
| `PATCH .../promo-codes/{promoId}` | Owner, staff | Edit `max_redemptions/ends_at/active` → `200` | Any other field → `400`; lowering below `redemptions` → `409 max_redemptions_below_used`; no delete (deactivate) |

## Refunds, ledger, waitlist ✅ M4

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/orders/{orderId}/refunds` | Owner (+ leads for led events) | Void `ticket_ids`, refund sum → `201 {refund, order}` | Not paid/partial → `409 invalid_order_state`; foreign ticket → `400`; void → `409 already_refunded`; checked-in → `409 ticket_checked_in`; atomic; all-void → `refunded` else `partially_refunded`; idempotent; B: returns `price_paid + tax` per ticket (no fees), records `refunded_cents`; transferred tickets refundable to buyer |
| `GET /api/orgs/{orgId}/ledger` | Owner (+ leads, filtered) | Entries paginated + whole-org `summary{gross, refunded, net, fees_cents, tax_cents}` (B) | Append-only; `gross` = ever-paid totals, `refunded` = sum of `refunded_cents` over void tickets |
| `POST /api/events/{eventId}/ticket-types/{ttId}/waitlist` | Auth | Join FIFO → `201 {position}` from 1 | Unpublished/started → `404`/`409 sales_closed`; `remaining` > 0 → `409 not_sold_out`; dup → `409 already_on_waitlist` |
| `DELETE .../waitlist` | Auth | Leave → `204`, shift up | Not on list → `404` |
| `GET .../waitlist/me` | Auth | Position → `200` | Off list → `404` |

Promotion: each freed unit/seat → head gets 1-ticket `pending` (or `paid` if free) order, `waitlist.promoted` fires; chain on expire/cancel; public sale only when empty.

## Ticket transfers (Addendum B) ⏳ M9

Holder = authenticated user whose email matches `holder_email` (case-insensitive). Non-holder → `404` on both routes (incl. ex-holder after passing on).

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/tickets/{ticketId}/transfer` | Current holder | Pass to `to_email` → `200 {ticket}` | Only `valid` (void → `409 ticket_void`, checked-in → `409 ticket_checked_in`); only while event published + unstarted → else `409 transfer_closed`; `to_email` valid + different → else `400`; max 3 per ticket → 4th `409 transfer_limit_reached`; sets new holder + **new code** + `transfer_count+1` (id/order/seat/cost kept); old code dies at once (check-in → `404`); fires `ticket.transferred` (`data` = ticket sans code + `from/to_email`); refund still goes to buyer |
| `GET /api/tickets/{ticketId}` | Current holder | Ticket → `200` | Else `404` |

Races (exactly one winner): transfer+check-in → checked-in + `409` **or** transferred + old-code `404`; transfer+refund → void + `409` **or** transferred-then-refunded; two transfers → one wins, loser `404`. Refund of transferred ticket voids it for the new holder.

## Check-in, attendees, CSV, covers ⏳ M5

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST .../events/{eventId}/check-in` | Owner, staff | `code` → checked-in + ts → `200` | Double → `409 already_checked_in` (concurrent = one 200); void → `409 ticket_void`; unknown/other-event (incl. pre-transfer codes, B) → `404`; shows `seat` (B) |
| `GET .../attendees` | Owner, staff | Tickets paginated, `?q` | `q` = case-insensitive name/email substring; `%`/`_` literal; shows current holder + `seat` (B) |
| `POST .../attendees/import` | Owner, staff | Multipart `file` CSV `email,name,ticket_type` → `200 {imported, errors}` | Rows for seated types invalid (B); bad rows skipped (`row` from 1); needs > `remaining` → whole `409 sold_out`; >1MB or >1000 rows → `413`; comp tickets cost 0/0/0, no order/ledger |
| `GET .../attendees.csv` | Owner, staff | `ticket_id,email,name,ticket_type,seat,status,checked_in_at` (B adds `seat`) | Excel-safe escaping |
| `PUT .../cover` | Owner, staff | Multipart image → `200 {cover_url}` | Magic bytes PNG/JPEG only else `400 unsupported_media_type`; >5MB → `413`; replaces old |
| `GET /api/events/{eventId}/cover` | Anyone | Image bytes, correct type | Draft/cancelled → `404` |

## Webhooks ⏳ M6

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `POST /api/orgs/{orgId}/webhooks` | Owner (+ leads: own only) | Subscribe url+events → `201 {webhook, secret}` once | Non-http(s) → `400`; private/loopback/link-local/meta host → `400` unless in `WEBHOOK_ALLOWED_HOSTS`; lead webhooks fire only for led events |
| `GET .../webhooks` | Owner (+ leads: own only) | List, paginated, no secrets | Lead sees only own; owner sees all (incl. lead ones) |
| `DELETE .../webhooks/{id}` | Owner (+ leads: own only) | Remove → `204` | Lead deleting owner's → `404` |
| `GET .../webhooks/{id}/deliveries` | Owner (+ leads: own only) | Attempts paginated (`status_code` null if none) | — |

Events: `order.paid, order.refunded, ticket.checked_in, waitlist.promoted, event.cancelled, ticket.transferred` (B). Delivery async, `POST {id, type, created_at, data}` (stable id, no ticket codes), headers `X-Gatehouse-Timestamp` + `X-Gatehouse-Signature: sha256=HMAC(ts.body)`; non-2xx/redirect/>5s = fail, no redirect follow; 5 tries, wait `BASE*2^(n-1)`; exactly-once logical, survives restart.

## Health

| Method & path | Who | Does | Edge cases |
|---|---|---|---|
| `GET /api/health` | Anyone | `200 {"status":"ok"}` <60s after up | Persist across `restart`; `down -v` resets |

## New error codes (addenda) — ✅ those under M0–M4+M3B; ⏳ rest

| Status | Codes |
|---|---|
| 400 | `team_too_deep`, `team_cycle`, `invalid_promo_code` |
| 409 | `team_not_empty`, `already_member` (teams), `promo_code_taken`, `promo_code_exhausted`, `promo_code_already_used`, `max_redemptions_below_used`, `seat_unavailable`, `transfer_closed`, `transfer_limit_reached` |
