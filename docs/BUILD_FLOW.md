# Gatehouse — Build Flow

Entry: FastAPI server (`src/gatehouse/main.py`) + Postgres. 2 containers only: `api:8080`, `db:postgres:16`.
Stack constraint: raw `psycopg` + single `db/schema.sql`, no SQLAlchemy/Alembic.

Rule: finish a milestone, run its tests, then move on. No skipping M0–M3.
Specs live in `spec/`: `Build spec.md` (original, 44 endpoints) + `Addendum A - Teams.md` (scored, +7 endpoints = 51 total).

---

## M0 — Shell + Runtime contract
**Goal:** `docker compose up` works, ready <60s, persist across `restart`, wipe on `down -v`.

Build:
- `docker-compose.yml` (api, db, `ORDER_HOLD_SECONDS=600`, `WEBHOOK_RETRY_BASE_SECONDS=2`, `WEBHOOK_ALLOWED_HOSTS=`), `Dockerfile`, `db/schema.sql` stub
- `GET /api/health` → `200 {"status":"ok"}`
- Shared helpers: error envelope `{"error":{"code","message"}}`, precedence `401>404>403>400>409`, pagination `?limit(capped 100)/cursor → {items,next_cursor}` oldest-first, opaque UUID IDs, money=int cents, times UTC `Z`, `Bearer` auth middleware

Tests:
- `curl localhost:8080/api/health`
- Bad JSON / wrong types / huge strings → 4xx never 500
- `limit=0` / bad cursor → `400`; cross-tenant → `404` not `403`
Done when: compose up/down-v cycle passes.

## M1 — Auth, Orgs, Members (11 endpoints)
**Goal:** identity + permission primitive every later route reuses.

Endpoints in order:
1. `POST /api/auth/register` (`email,password,name`) → `201 {user,token}` — pwd 10–1024 chars, bcrypt, email case-insensitive, dup → `409 email_taken`
2. `POST /api/auth/login` → `200 {user,token}` / fail `401 unauthenticated` same message; >10 fails/email/60s → `429 rate_limited`
3. `GET /api/me` / `POST /api/auth/logout` (→ `204`, token revoked, 24h expiry)
4. `POST /api/orgs` (`name,slug`) → creator=owner; slug `[a-z0-9-]{3,40}`, dup → `409 slug_taken`
5. `GET /api/orgs` (own orgs + `role`) / `GET /api/orgs/{id}` (member else 404)
6. `GET /api/orgs/{id}/members` / `POST .../members` (`email,role`, needs existing user else 404, dup → `409 already_member`) / `PATCH .../{uid}` / `DELETE ...` — last-owner guard incl. concurrent demote → `409 last_owner`; non-member → 404, staff-forbidden → `403 forbidden`; `user` never leaks hash/token

Tables: `users, tokens_revoked, orgs, memberships, login_attempts`
Tests: `tests/test_m1_auth_orgs.py` — register/login/logout/expiry, slug dup, member add/dup, demote-last-owner x2 concurrent.
Done when: owner/staff/attendee matrix returns correct 404 vs 403.

## M2 — Events + Ticket-Types (10 endpoints)
**Goal:** sellable inventory exists.

Endpoints:
1. `POST /api/orgs/{id}/events` (`title,description,timezone,starts_at_local,ends_at_local`) → `draft`
2. `GET .../events` / `GET .../events/{eid}` / `PATCH ...` (partial only)
3. `POST .../publish` (needs ≥1 ticket-type else `409 no_ticket_types`, re-publish=200) / `POST .../cancel` (owner only)
4. `POST .../ticket-types` / `PATCH .../{ttId}` (`price 0–100M, qty 1–1M, max_per_order 1–1000 default 10`)
5. Public `GET /api/events (?org=slug, unknown slug=[])` / `GET /api/events/{eid}` (published only, else 404)

Rules: IANA tz else `400`; DST gap → `400 invalid_local_time`, fold → earlier; `ends>starts`; `remaining = qty - sold - held`; lower qty below sold+held → `409 quantity_below_sold`; any edit on `cancelled` → `409 event_cancelled`; cancel voids non-void (incl checked-in), refunds paid + ledger + `order.refunded`, cancels pendings, clears waitlist, fires `event.cancelled`. Addendum A: events carry optional `team_id` (see M7) — null = no team.

Tables: `events, ticket_types` (+ `events.team_id` nullable FK in M7)
Tests: `test_m2_events.py` — DST Toronto `2027-03-14T02:30` → 400, fold earlier, publish-no-types 409, remaining math.
Done when: draft → add-type → publish → public-visible flow works.

## M3 — Orders + Payments (7 endpoints) — HIGHEST RISK
**Goal:** never oversell. Most expensive bug.

Endpoints:
1. `POST /api/events/{eid}/orders` (`items`, `Idempotency-Key` 1–255 printable ASCII else 400) → `201 {order,tickets}`
2. `POST /api/orders/{oid}/pay` (`card_number`) / `POST .../cancel` / `GET ...`
3. `GET /api/me/orders` / `GET /api/me/tickets` / `GET /api/orgs/{id}/orders`

Rules: published-only else 404; all-or-nothing else `409 sold_out`; wrong event type → 400; merge same-type lines, over `max_per_order` → `400 max_per_order_exceeded`; outside window / after start → `409 sales_closed`; hold `ORDER_HOLD_SECONDS` → `expires_at`; total 0 → immediate `paid` no ledger; idempotency per-user 24h, same key+same normalized body=replay same status, diff body → `409 idempotency_conflict`, failed req doesn't burn key, concurrent same key → 1 order; cards `4242`=ok / `4000..0002`=`402 payment_declined` stay pending / else `400 invalid_card`; non-pending pay → `409 invalid_order_state`, double-pay safe (1 ledger + 1 ticket-set); never store/log full PAN; success → 1 `payment` ledger + 1 ticket/unit (128-bit `code`, `holder_email`=buyer); past `expires_at` → `expired`, pay/cancel after → 409; release → waitlist first.

Tables: `orders, order_items, tickets, ledger, idempotency_keys`
Concurrency: single tx + `SELECT ... FOR UPDATE` on ticket-types; unique `(user_id,key)`.
Tests: `test_m3_orders.py` + `test_m3_concurrent.py` — 50 threads x last-unit race → sold count == qty; double-pay → 1 payment; same-key race → 1 order.
Done when: concurrent suite passes 20 runs zero oversell.

## M3B — Addendum B retrofit (M2/M3)
**Goal:** bring built M2/M3 onto Addendum B shapes before M5 is built on top. No M4/M5 code yet — this only patches what exists.

M2 deltas:
- `ticket_types.fee_cents` (0–100M, default 0) on create + PATCH, exposed publicly.
- `events.tax_rate_bps` (0–2500, default 0) on create + PATCH, exposed publicly.
- Seated types: `seats[1..5000]` instead of `quantity` (both/neither → `400`); labels 1–10 chars `[A-Za-z0-9-]`, unique per type, matched case-insensitively, returned as created; `seated` flag; `remaining` = free seats; `quantity`/`seats` immutable after create (`PATCH` with them → `400`).
- Promo-code CRUD: `POST/GET/PATCH .../promo-codes` (code 4–32 `[A-Za-z0-9-]`, uppercased, unique per event else `409 promo_code_taken`; `percent 1–100` | `amount ≥1`; optional `max_redemptions ≥1`/null, `ticket_type_ids` same-event else `400`, `starts_at/ends_at` window with `ends>starts`, `active` default true). Edit: only `max_redemptions/ends_at/active` else `400`; lowering below `redemptions` → `409 max_redemptions_below_used`; no delete (deactivate).

M3 deltas:
- Pricing frozen per ticket: `price_paid_cents` (price − discount: `floor(p%×v/100)` percent, `min(v,price)` amount, eligible types only), `fee_cents` (never discounted), `tax_cents = round_half_up((paid+fee)×bps/10000)`; order returns `subtotal/discount/fees/tax/total`; free iff `total==0` (price-0-with-fee is NOT free); price/fee/tax changes never touch existing orders; CSV comps stay all-0.
- `promo_code` in order body (one per order): unknown/inactive/out-of-window/inapplicable → `400 invalid_promo_code` (same message); exhausted → `409 promo_code_exhausted`; second use by same user while first is `pending|paid` → `409 promo_code_already_used`; one redemption per order counted at creation, released on expiry/cancel, never on refund; per-user + cap race-safe; part of idempotency body (diff → `409`); replays add no redemption; waitlist promotions never use codes.
- Seated lines: `seats[]` instead of `quantity` (mixed/unknown/dup → `400`); clash → all-or-nothing `409 seat_unavailable`; `max_per_order` counts seats; seat order irrelevant to idempotency; tickets carry `seat` (null unseated); one seat never held+sold twice under concurrency.
- Ticket/order responses: include `seat`, `price_paid_cents`, `fee_cents`, `tax_cents`; buyer order views hide `code` for transferred tickets (forward-compat for transfers milestone).

Tests: extend `test_m2_events.py` (fees/tax/seated/promo CRUD) + new `test_m3b_promo_seats.py` (discount math incl. half-up tax, redemption cap/double-use races, seat-clash races, free-boundary) — rerun full suite, zero M2/M3 regressions.
Done when: patched suites green and M4/M5 can build B-aware from scratch.

## M4 — Refunds + Ledger + Waitlist (5 endpoints)
**Goal:** money invariant holds under concurrency.

Endpoints:
1. `POST /api/orgs/{id}/orders/{oid}/refunds` (`ticket_ids` + `Idempotency-Key`) → `201 {refund,order}` — only `paid|partially_refunded` else `409 invalid_order_state`; cross-order ticket 400; void → `409 already_refunded`; checked-in → `409 ticket_checked_in`; atomic all-or-fail; all-void=`refunded` else `partially_refunded`; 1 `refund` ledger + `order.refunded`
2. `GET .../ledger` → `{items,next_cursor,summary{gross,refunded,net}}` append-only; `gross==ever-paid`, `refunded==voided-by-refund/cancel`
3. `POST /api/events/{eid}/ticket-types/{ttId}/waitlist` → `201 {position}` (published+not-started + `remaining==0` else `409 not_sold_out/sales_closed`, dup → `409 already_on_waitlist`) / `DELETE ...` (not-on → 404) / `GET .../me` (off-list → 404)

Promotion: each released unit → head gets `pending` (or `paid` if price 0) hold + `waitlist.promoted`, removed from list; chain on expire/cancel; public sale only when empty.

Tests: `test_m4_refund_ledger.py` — concurrent buy+refund → `summary` matches; waitlist FIFO + promote-on-refund.
Done when: ledger invariant holds after hammer.

## M5 — Check-in, Attendees, CSV, Covers (6 endpoints)
**Goal:** door ops.

Endpoints:
1. `POST /api/orgs/{id}/events/{eid}/check-in` (`code`) — `valid→checked_in+ts`; double → `409 already_checked_in` (concurrent = exactly one 200 via `UPDATE ... WHERE status='valid'`); void → `409 ticket_void`; unknown/other-event → 404
2. `GET .../attendees?q=` — case-insensitive name/email, `%_` literal
3. `POST .../attendees/import` (multipart `file`, UTF-8 `email,name,ticket_type` + header; per-row comp ticket price 0 no order/ledger; bad rows → `errors:[{row,reason}]` row 1-indexed, good rows kept; pre-check `remaining` else whole `409 sold_out`; >1MB or >1000 rows → `413`)
4. `GET ..****./attendees.csv` (`ticket_id,email,name,ticket_type,status,checked_in_at`, Excel-safe escaping)
5. `PUT .../cover` (sniff magic PNG/JPEG only else `400 unsupported_media_type`, >5MB → 413, replace old) + `GET /api/events/{eid}/cover` (correct Content-Type); `event.cover_url` null when none

Tests: `test_m5_door.py` — double-scan race, CSV partial-error import, `=cmd` escaping, fake-PNG rejection.
Done when: door + CSV round-trip passes.

## M6 — Webhooks (4 endpoints + dispatcher)
**Goal:** exactly-once logical delivery, never blocks API.

Endpoints: `POST /api/orgs/{id}/webhooks` (`url,events`) → `201 {webhook,secret}` (secret once) / `GET ...` (no secrets) / `DELETE .../{wid}` / `GET .../{wid}/deliveries` (`status_code` null on no-response)

Types: `order.paid, order.refunded, ticket.checked_in, waitlist.promoted, event.cancelled`.
Delivery: `POST {id,type,created_at,data}` (`id` stable across retries, no ticket codes), headers `X-Gatehouse-Timestamp` + `X-Gatehouse-Signature: sha256=HMAC(ts.body)`; async; non-2xx/redirect/>5s = fail, never follow redirects; 5 attempts `BASE*2^(n-1)`; DB outbox so restart-safe; SSRF: http/https only, reject loopback/private/link-local/metadata at register + delivery except exact-insensitive `WEBHOOK_ALLOWED_HOSTS`.

Tests: `test_m6_webhooks.py` with local receiver — signature verify, retry count, restart recovery.
Done when: kill -9 mid-retry still delivers once logically.

## M7 — Teams, Addendum A (7 endpoints)
**Goal:** nested-team scoping. Everything in M0–M6 still applies unless this changes it.

Endpoints:
1. `POST /api/orgs/{id}/teams` (`name`, optional `parent_team_id`) → `201 {team}` — root create owner-only; child create by team/ancestor lead
2. `GET .../teams` (any org member) → paginated `{id, name, parent_team_id}`
3. `PATCH .../teams/{tid}` (org owner) → `200` (`name` and/or `parent_team_id`)
4. `DELETE .../teams/{tid}` (org owner) → `204`
5. `GET .../teams/{tid}/members` (any org member) → paginated `{user, role}`
6. `POST .../teams/{tid}/members` (`user_id`, `lead|member`) → `201` — owner anywhere; lead manages subtree but only users already in that subtree; lead adding first-team user or removing last-team user (incl. self) → `403`; dup in team → `409 already_member`
7. `DELETE .../teams/{tid}/members/{uid}` → `204` — same rights; not-in-team → `404`; org removal removes all teams; team delete removes memberships; leaving last team restores full staff access (intended, owner-only path)

Vocab: subtree = team + descendants; covers = no-team event OR event team in subtree of any user team; leads = team in subtree of a lead-team (no-team events have no lead).

Permissions: owners full (team membership changes nothing); teamless staff full; teamed staff only covered events; lead additionally refunds/views-ledger/manages-webhooks for led events only; no up/sideways (`Toronto > Music` can't see `Toronto` or `Toronto > Sports`); invisible events = `404` on every event-scoped route (orders, tickets, check-in, attendees, CSV, covers) and filtered lists/ledger/exports; public routes + buyer own orders/tickets unaffected.

Events: `team_id` must be same-org else `404`. Create: teamed staff → no-team or covered team; teamless staff → any. Move: owner, or lead-current AND lead-new (leads can't move to no-team); else `403` if visible.

Leads: refund via existing route (led events only); ledger filtered to led events with scoped `summary`; webhooks via existing routes — lead webhooks only fire for led events and lead sees/deletes only own; owner webhooks get everything; webhooks survive losing lead (silent until leading again).

Constraints: max 5 levels → `400 team_too_deep` on create/move; self/descendant parent → `400 team_cycle`; delete team with children or events → `409 team_not_empty`.

Tables: `teams(id, org_id, name, parent_team_id)`, `team_memberships(team_id, user_id, role lead|member)`, `events.team_id` nullable FK
Tests: `test_m7_teams.py` — depth/cycle/not-empty codes, cover matrix (teamed vs teamless, up/sideways 404), move rules, first/last-team lead 403s, lead-scoped ledger summary + webhooks, leaving-last-team restores access.
Done when: permission matrix + scoping + constraints all green.

## M9 — Transfers (Addendum B, 2 endpoints)
**Goal:** holder-owned ticket passing with exactly-one-winner races.

Endpoints: `POST /api/tickets/{id}/transfer` (`to_email` → new holder + new code, `transfer_count+1`) and `GET /api/tickets/{id}` (holder-only; non-holder incl. ex-holder → `404`).
Rules: `valid`-only (`void` → `409 ticket_void`, checked-in → `409 ticket_checked_in`); published + unstarted else `409 transfer_closed`; valid different `to_email` else `400`; max 3 per ticket (4th → `409 transfer_limit_reached`); old code dies at once (check-in → `404`); new holder in `me/tickets`, old holder out; refunds still go to buyer; fires `ticket.transferred` (ticket sans code + `from/to_email`).
Races: transfer×check-in, transfer×refund, transfer×transfer — atomic `WHERE` guards so exactly one wins.
Tests: `test_m9_transfers.py` — holder matrix, 3-transfer cap, old-code death, refund-after-transfer, all three race pairs.
Done when: race suite green with no double-wins.

## M10 — NFR + Submission
- Indexes on all list filters; 50-conc p95 <500ms on public list/detail, order detail, org orders, attendees, ledger, order-create (100 events/10k tickets/5k ledger)
- No secrets in logs/responses, no hardcoded creds, malformed input → 4xx
- Write `README.md` (arch + test cmds + limits), `HARNESS.md` (agent + `harness/` files), `DECISIONS.md`
- Final: `docker compose down -v && up` from clean clone, run full suite, push before 19:00, email link

---

## Ticket checklist
- [x] M0 shell (done, committed)
- [x] M1 auth/orgs (done, committed)
- [x] M2 events (done, 5 tests green)
- [x] M3 orders (done: 6 functional + 3 concurrent + 5 edge, green)
- [x] M3B Addendum B retrofit (done: 7 promo/seat tests green; 40/40 total)
- [x] M4 refunds/ledger/waitlist (done: 5 tests green, B math)
- [x] M5 door/CSV/covers (done: 4 tests green, B-aware; verified 2026-12-05 in 59-test full run, uncommitted)
- [x] M6 webhooks (done: green incl. live delivery/signature/retry test; verified 2026-12-05, uncommitted)
- [x] M7 teams (done: Addendum A matrix green; verified 2026-12-05, uncommitted)
- [x] M9 transfers (done: 7 tests green incl. 3 race pairs ×10; verified 2026-12-05, uncommitted)
- [x] M10 NFR + docs + submit (perf p95s all <500ms, malformed sweep 4xx-only, README/HARNESS/DECISIONS/ENDPOINTS updated; 66-test full suite green on clean down -v slate)
