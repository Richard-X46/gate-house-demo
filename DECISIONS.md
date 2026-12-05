# Decisions (spec silences + gaps)

## Chosen shapes
- IDs: `uuid4().hex`. Codes: `secrets.token_hex(24)` (192-bit), unique, retried on collision.
- `user` = `{id, email, name, created_at}`; `org` = `{id, name, slug, created_at}` (+ `role` on member lists).
  `event` carries local times + UTC `starts_at/ends_at`, `status`, `cover_url` (null until M5), `team_id` (null until M7 validates it).
- `sales_start/sales_end` accept offset timestamps; naive assumed UTC. Lenient `fromisoformat` for local times (space separator ok, must be naive).
- Cancel cascade groups voided paid tickets by order: one `refund` ledger row per order. Comp tickets (`order_id NULL`) skipped for ledger.
- `expired` orders are terminal and stay listed; sweeper not yet scheduled — expiry enforced lazily on pay/cancel/get (verified live with `ORDER_HOLD_SECONDS=2`: pay → `409 invalid_order_state`, status → `expired`).

## Verified manually (not in suite)
- Expiry timing (2s-hold live check, then restored to 600).
- `pw_hash` rows start with `$2b$` (bcrypt, `SELECT` in psql).

## Addendum B choices (M3B)
- Seat labels matched case-insensitively, stored/returned as created; seat map on unseated types returns empty list (spec silent).
- Promo `code` uppercased at rest; `ticket_type_ids` empty/omitted = all types.
- Per-user redemption check precedes cap check (both 409; caller-specific first).
- Replay requests skip promo validation via pre-check (their own redemption must not trip `already_used`); failures validated before idempotency insert so keys never burn.
- `refunded_cents` set on every void (cancel path includes fees; refund path in M4).
- Buyer order views mask `code` where holder != requester; staff/owner views unmasked.

## M4 choices
- Refund per-ticket failure order: unknown → `404`, void → `409`, checked-in → `409`, foreign-order → `400` (global `400 > 409` precedence governs mixed cases).
- Ledger `fees_cents` = fees on non-void tickets + fees on refund-voided tickets (refunds keep fees); cancel-voided tickets excluded (cancel refunds fees). `tax_cents` = tax on non-void tickets only (refunds return tax).
- Promotion reuses normal order pricing (total 0 → `paid`); seated promotions take the first free label; each freed unit promotes at most the head; chain via release hooks in cancel/expiry/refund.

## M5 choices
- Image type from magic bytes only (PNG `89 50 4E 0D 0A 1A 0A`, JPEG `FF D8 FF`); filename/Content-Type ignored.
- Import header must be exactly `email,name,ticket_type`; non-UTF8 → `400`; empty file (no header) → `400`.
- CSV export escapes leading `=+-@` (and tab/CR) with `'`; comp tickets cost all-zero with `order_id NULL`.
- PUT cover allowed in any event state; public GET requires published + existing cover.
- Checked-in tickets block refunds (`409 ticket_checked_in`, covered from M5 side).

## M9 choices
- Transfer serializes on the ticket row lock (`SELECT … FOR UPDATE` + holder re-check);
  the mutating `UPDATE … WHERE status='valid'` is guarded by `rowcount`, with a
  re-read fallback that maps the lost race to 404/409 exactly like the spec's matrix.
- Holder check (404) precedes all validation; `to_email` 400 precedes both 409s
  (`transfer_closed`, `transfer_limit_reached`, state codes).
- Webhook trigger key `ticket.transferred:{ticket}:{new_count}` — stable per transfer,
  retries share one `id`; payload is the ticket sans code + `from/to_email`.

## Hardening pass (patch_sec, all 12 items)
- `DATABASE_URL` has no code fallback (`db.open_pool` fails fast); compose builds
  it from `POSTGRES_PASSWORD` (dev fallback `gatehouse`, override in prod).
  Plain `up` still works per the submission contract.
- Unknown-email logins run bcrypt against a real import-time dummy hash (same cost).
- SSRF: `is_global` check (closes CGNAT/docs gaps); delivery pins DNS — the check
  and the TCP connect use the same validated IP, Host header keeps the hostname,
  TLS SNI + cert verification still use the hostname. Never follows redirects.
- JSON bodies capped at 1 MB (413; multipart uploads keep their own caps).
- Webhook enqueue is same-transaction everywhere (check-in restructured to one
  commit); failures roll back + raise instead of silent loss.
- Login throttle serialized per email via `pg_advisory_xact_lock`.
- `unhandled_handler` logs path-only via `logging` (never headers/bodies).
- Transfer response masks `code` (ex-holder); `to_email` uses a real pattern.
- Order lists batched (`_page_bundles`: 4 queries/page).
- Split: `webhook_client.py` (sign/SSRF/pinned delivery/dispatcher),
  `files.py` (magic sniff + excel escaping).

## M10 NFR (2026-12-05, 100 events / 10k tickets / 5k ledger, 50-conc, p95)
- public_list 73ms, public_detail 68ms, order_detail 45ms, org_orders 428ms,
  attendees 67ms, ledger 403ms, order_create 193ms — all <500ms.
- Added partial index `idx_events_published (created_at, id) WHERE status='published'`;
  all other list filters already indexed (unique ticket codes index the check-in lookup).
- Malformed sweep: array/scalar/null JSON bodies, bad limit/cursor → 4xx, never 500
  (global `unhandled_handler` nets anything route code misses); webhook secret
  returned only at creation; `GET /api/me` exposes no hash/token.

## Known untested gaps
- Token 24h expiry (needs clock control), idempotency-key 24h memory (rows never cleaned, so memory holds; no test advances the clock).
- bcrypt truncates passwords past 72 bytes (silent entropy loss for very long passwords; accepted — bcrypt is a permitted KDF and length bounds are enforced).

## Full-spec audit (2026-12-05, Build + Addenda A/B vs code, 3-way read)
- Covered: all 28 Build error codes, envelope + precedence (key-format 400 moved
  after 404 lookups), pagination, auth, events, idempotency, payments, expiry,
  refunds, ledger, waitlist, check-in, attendees, CSV, covers, webhooks, NFR caps;
  all 7 team endpoints, covers/leads, move rules, lead refunds/ledger/webhooks
  (fire-time lead check), depth/cycle/not-empty; promo CRUD + once-per-user +
  expiry/cancel release (never refund) + canonical idempotency; fees/tax math +
  frozen snapshots + public fee/tax fields; seats + seat map + seat-aware
  waitlist/CSV/transfers; transfer races + masking + 3-cap.
- Reading of rule A8 vs A9: teamed staff get 404 creating orders / joining
  waitlists on uncovered events (rule 8 lists "orders" explicitly and covers
  every route taking an event); rule 9's buyer carve-out applies to existing own
  orders/tickets (read/pay/cancel have no team gate beyond buyer-ness).
- Accepted risks: no expiry sweeper (lazy-on-touch; nothing observable without a
  request); no DB backstop on `order_items_seats` (overlap-safety via sorted
  `FOR UPDATE` lock order, race-tested); event-cancel releases promo redemptions
  on already-paid orders (no effect — codes are per-event, cancelled events
  take no new orders); promoted-order expiry surfaces on next touch.
