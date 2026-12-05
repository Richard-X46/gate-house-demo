# Gatehouse — Security Patch Plan

Audit scope: full build (M0–M10, incl. M3B Addendum B, M9 transfers), read
against `spec/Build spec.md`, `spec/Addendum A - Teams.md`, and
`spec/Addendum B - Promo codes, transfers, seats and fees.md`. All 66 tests are
green; this is a final spec check + security/stress hardening pass. It
complements `docs/issues.md` (functional/correctness bugs).

The app is scored on: hidden tests (40), **security (25)**, **correctness under
load (15)**, architecture/docs (10), speed (10). Sections 5–6 below scope the
stress and security evaluations the app will face and flag what is still missing.

---

## 0. Already secure (do not regress)

Confirmed clean — keep these as-is so later edits don't break them:

- **SQL injection** — every query uses `%s` parameters; the only f-string SQL is
  constant column lists / static fragments (`EVENT_COLS`, `TT_COLS`,
  `TICKET_COLS`). The attendee search escapes `\ % _` and uses
  `ILIKE %s ESCAPE '\'` (`routes_door.py`).
- **Card PAN** — only `card_last4` is persisted (`routes_orders.py`); full number
  is compared then dropped, never logged.
- **Webhook signature** — `HMAC-SHA256(secret, timestamp + "." + raw_body)` with
  `sha256=` prefix (`routes_webhooks.py`) matches the spec exactly.
- **Ticket codes excluded from webhooks** — `ticket.checked_in` and
  `ticket.transferred` strip `code` from their payloads; `order.paid`/
  `order.refunded` carry no tickets.
- **Tokens** — opaque 256-bit (`secrets.token_urlsafe(32)`), stored as SHA-256,
  24h expiry, revoked on logout.
- **Cover upload** — magic-byte sniffing only (`\x89PNG…`, `\xff\xd8\xff`),
  5 MB cap, correct `Content-Type` on serve (`routes_events.py`).
- **CSV export** — formula-injection escaping via `_excel_safe`
  (`routes_door.py`); import caps 1 MB / 1000 rows and rejects seated types.
- **IDs** — opaque `uuid4().hex`; no sequential/guessable IDs.
- **Redirects never followed** — `follow_redirects=False` (`routes_webhooks.py`).
- **Transfer race guards** — `FOR UPDATE` + `UPDATE … WHERE status='valid'`
  gives exactly-one-winner for transfer×check-in/refund/transfer
  (`routes_transfers.py`).

---

## 1. Critical / High

### 1.1 Hardcoded database credentials
- **Files:** `src/gatehouse/core_config.py:11`, `docker-compose.yml:10,20-21`
- **Spec:** "No hardcoded credentials in the repo" (NFR).
- **What:** `DATABASE_URL` default embeds `gatehouse:gatehouse`, and compose
  hardcodes `POSTGRES_USER/PASSWORD=gatehouse`. A committed, greppable credential
  pair is what the automated scanner and agent review flag first.
- **Fix:** remove the credential fallback from code (`DATABASE_URL` required via
  env, no default creds) and pull the DB password from the environment:
  `POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?set a password}` (or an env file /
  `.env` that is gitignored). Keep dev convenience via an explicit
  `docker-compose.override.yml` example, not the committed default.

### 1.2 Login timing side-channel (account enumeration)
- **File:** `src/gatehouse/routes_auth.py:85`
- **Spec:** "Login failure returns 401 … same message whether the email exists
  or not" — the intent is no user enumeration.
- **What:** `verify_password` is only run when the email exists:
  `ok = await asyncio.to_thread(verify_password, password, row[4]) if row else False`.
  A non-existent email returns ~instantly; an existing email incurs the bcrypt
  cost. An attacker distinguishes "account exists" by timing, defeating the
  same-message rule.
- **Fix:** always run one bcrypt comparison. For a missing email, compare against
  a fixed dummy hash so the cost is identical:
  ```python
  dummy = "$2b$12$C6UzMDM.H6dfI/f/IKcEeO..."   # precomputed bcrypt of a throwaway
  ok = await asyncio.to_thread(verify_password, password, row[4] if row else dummy)
  ```

### 1.3 Webhook SSRF — DNS rebinding (TOCTOU) + incomplete blocklist
- **File:** `src/gatehouse/routes_webhooks.py:34-59, 110-119`
- **Spec:** URLs whose host resolves to loopback/private/link-local/metadata must
  be rejected at register and delivery.
- **What (two gaps):**
  1. `url_acceptable` resolves the hostname with `socket.getaddrinfo`, but
     `httpx.post(url)` resolves again when it connects. Between the check and the
     connect, a rebinding DNS can swap a safe IP for a private one (TOCTOU).
  2. The blocklist uses `is_private/is_loopback/is_link_local/is_multicast/
     is_reserved/is_unspecified`, which misses non-global-but-not-private ranges
     such as `100.64.0.0/10` (CGNAT), `192.0.0.0/24`, `198.18.0.0/15`,
     `2001:db8::/32`. The metadata IP `169.254.169.254` is covered (link-local).
- **Fix:**
  - Replace the flag blocklist with a single allowlist check: `if not
    ipaddress.ip_address(s).is_global: reject` (still honoring
    `WEBHOOK_ALLOWED_HOSTS` first). `is_global` returns `False` for every
    non-public range, closing the CGNAT/docs gaps.
  - For the TOCTOU, resolve once and connect to the validated IP with an explicit
    `Host` header (and SNI for TLS), so the connection cannot be redirected by a
    second resolution. At minimum, re-resolve inside the delivery transport so the
    check and connect use the same answer.

---

## 2. Medium

### 2.1 No request-body size limit on JSON endpoints
- **Files:** all `request.json()` call sites (`routes_*.py`)
- **Spec:** "survive … huge strings … with a 4xx, never a 500 or a crash" (NFR).
- **What:** `await request.json()` buffers the entire body with no cap. A large
  *valid* JSON payload (huge string field, or many array elements) is fully
  parsed into memory — a cheap memory-exhaustion / DoS primitive. CSV (1 MB) and
  cover (5 MB) uploads are already capped; JSON is not.
- **Fix:** add a tiny ASGI/route middleware that rejects bodies over a cap
  (e.g. 1 MB) with `413 payload_too_large` *before* parsing, applied to all
  `/api/*` non-upload routes. Enforce `Content-Length` and, for chunked bodies,
  read with a bounded limit.

### 2.2 Webhook enqueue is not atomic with its trigger
- **Files:** `routes_door.py:73-93` (check-in), `routes_waitlist.py:87-96`,
  `routes_events.py` (cancel); `routes_webhooks.py:62-86`
- **Spec:** "Every triggering action produces exactly one logical delivery per
  subscribed webhook … across a restart" (Webhooks).
- **What:** `check_in` commits the ticket update at line 76, then enqueues the
  outbox row in a *separate* transaction wrapped in `try/except: pass`. A crash
  between the two commits (or an enqueue exception) silently drops the
  `ticket.checked_in` webhook. Same pattern for `waitlist.promoted` and
  `event.cancelled`.
- **Fix:** enqueue in the **same transaction** as the triggering write (as
  `pay_order` and `create_refund` already do), and drop the `except: pass` so a
  failure aborts the transaction instead of losing the event.

### 2.3 Login throttle is racy and is a lockout primitive
- **File:** `src/gatehouse/routes_auth.py:74-90`
- **Spec:** ">10 failed logins for one email within 60s → 429" (required), but
  this is also a DoS surface.
- **What:** the check-then-insert is not atomic (`SELECT count(*)` then a later
  `INSERT`), so concurrent failures can exceed the window; and any caller can
  lock out an arbitrary email for 60 s by submitting 10 bad passwords.
- **Fix (best-effort):** make the count+insert atomic (e.g. `INSERT …
  RETURNING` then a single `count(*)` in the same transaction). The lockout
  behavior is mandated by the spec, so this is about making the counter exact,
  not removing the limit. (Low-medium; document as accepted risk if left.)

### 2.4 Catch-all handler swallows everything and logs nothing
- **File:** `src/gatehouse/core_errors.py:13-15`
- **Spec:** "No secrets … appear in logs" (NFR) — logging must not leak; but a
  silent catch-all hides security-relevant failures (e.g. the uncaught
  `UniqueViolation` in refund idempotency, `docs/issues.md` #3).
- **Fix:** keep the client-facing 400, but log the exception server-side
  (`logger.exception(...)` with the route/path only, never headers or bodies).

---

## 3. Low / hygiene

- **3.1 Duplicate router registration** — ✅ fixed (`main.py` registers
  `webhooks_router` once).
- **3.2 bcrypt 72-byte truncation** — ✅ documented in `DECISIONS.md` (permitted
  KDF, bounds enforced).
- **3.3 Redundant secret in webhook create** — ✅ fixed (create returns `secret`
  once; list/detail omit it).
- **3.4 `price_cents`/`price_paid_cents`** — ✅ resolved, not a vuln.
  `_issue_tickets` (`routes_orders.py:223-237`) stores `price_cents` = base and
  `price_paid_cents` = discounted, distinct by design. Leave as-is.

---

## 4. Compartmentalization

Everything currently lives flat in `src/gatehouse/` (19 files; `routes_events.py`
≈1100 lines, `routes_orders.py` ≈750 lines). Functionally fine, but for security
auditing isolate by *trust boundary* rather than by size:

| Boundary | Why isolate | Move |
|---|---|---|
| **Outbound network** | Only SSRF surface in the app | Extract `sign`, `url_acceptable`, `deliver_one`, `dispatcher` from `routes_webhooks.py` into `webhooks.py` (client), leaving a thin `routes_webhooks.py` (HTTP only). |
| **Authorization model** | IDOR / privilege-escalation surface (teams) | Keep `core_teams.py` as the *single* source of truth (`covers_event`, `leads_event`, `subtree_ids`); no route should reimplement role/cover logic inline. |
| **Secret handling** | Webhook secret gen + HMAC | Co-locate `secrets.token_urlsafe` + `sign()` in the webhook client module. |
| **File parsing** | Upload/export injection (CSV formula, magic bytes) | Centralize `_excel_safe` + the magic-byte sniff (currently split across `routes_door.py` and `routes_events.py`) into one `files.py`. |
| **Monolith routes** | Maintainability only | Split `routes_events.py` into `events` + `promo_codes` + `covers`. |

Process-level: the dispatcher runs in-process (`main.py:26`) sharing the
20-connection pool. Correct and restart-safe via `FOR UPDATE SKIP LOCKED` (keeps
the 2-container contract), but under the 50-client stress test consider a
separate `AsyncConnectionPool` for the dispatcher so delivery I/O (5 s timeout ×
retries) can't exhaust the API's pool.

Minimum viable step (low risk, do now): extract the webhook client and the file
helpers; leave the package layout otherwise untouched.

---

## 5. Stress & security eval surface (what the app will face)

### 5.1 Correctness under load (15 pts) — concurrency invariants

| Invariant | Guard | Status |
|---|---|---|
| No oversell (order creation) | `SELECT … FOR UPDATE` on `ticket_types`, sorted lock order | ✅ ready |
| No double payment | `FOR UPDATE` + status check → `invalid_order_state` | ✅ ready |
| No double check-in | `FOR UPDATE` on ticket by code → exactly one 200 | ✅ ready |
| No double seat sale | `FOR UPDATE` + `_seat_sets` | ✅ ready |
| Ledger balance (buy+refund+cancel) | refund/cancel write correct `amount_cents` | ✅ ready |
| Promo cap / per-user once | `FOR UPDATE` on `promo_codes` | ✅ ready |
| Waitlist promotion (single head per unit) | `FOR UPDATE` on `ticket_types` + `DELETE … RETURNING` | ✅ fixed |
| Transfer × check-in/refund/transfer | `FOR UPDATE` + `WHERE status='valid'` | ✅ ready |

### 5.2 NFR latency (p95 < 500 ms @ 50 clients, 100 events / 10k tickets / 5k ledger)

| Route | Risk | Note |
|---|---|---|
| Public event list | ✅ fixed | no longer embeds `ticket_types` (N+1 removed) |
| Public event detail | low | one event + its types |
| Order detail | low | `_order_bundle` = a few queries |
| Org order list | ✅ fixed | `_page_bundles` batches the page (one `IN` query per relation) |
| Attendee list | low | single query + `ILIKE` |
| Ledger | low | one page + one org-wide aggregate |
| Order creation | ⚠ benchmark | heaviest path (locks, promo resolve, seat sets) |

Action: profile order creation under load (heaviest path: locks, promo resolve,
seat sets). Order-list batching done (`_page_bundles`).

### 5.3 Security eval (25 pts) — automated attacks + agent review

| Attack | Status |
|---|---|
| SQL injection | ✅ clean (parameterized) |
| Cross-tenant / IDOR | ✅ clean (404 not 403; teams filtered) |
| SSRF (webhook register/deliver) | ⚠ **1.3** (blocklist gaps + TOCTOU) |
| Hardcoded secrets | ⚠ **1.1** |
| Account enumeration (timing) | ⚠ **1.2** |
| Sensitive data exposure (PAN, hashes, secrets, ticket codes) | ⚠ **6.1** (transfer response leaks new code) |
| File upload (cover/CSV) | ✅ clean (magic bytes, size caps) |
| CSV formula injection | ✅ clean (`_excel_safe`) |
| Rate limiting | ⚠ login only; throttle racy (**2.3**) |
| DoS / huge bodies | ⚠ **2.1** (no JSON size cap) |
| Mass assignment | ✅ clean (explicit field reads, unexpected fields ignored) |
| Malformed input → 4xx | ✅ clean, but masks real errors without logs (**2.4**) |

---

## 6. Final spec check — missed / gaps ⚠

Block of items found in the final pass that the code does **not** yet satisfy.

### 6.1 [Security + spec] Transfer response leaks the new ticket code to the former holder
- **File:** `src/gatehouse/routes_transfers.py:116-131`
- **Spec:** Addendum B "Who sees the code" — *"after a transfer only the new
  holder and the org's owners and staff may see the new code."*
- **What:** `transfer_ticket` returns `{"ticket": full}` where
  `full = _ticket_dict(row[:16], row[17])` includes the **new** `code`. The
  caller is the *former* holder (they just gave the ticket away), so the
  response hands them a code they are no longer allowed to see. This is both a
  hidden-test risk and a privacy/authorization leak.
- **Fix:** mask the code in the transfer response — the caller is no longer the
  holder: `full = _ticket_dict(row[:16], row[17], mask_code=True)`. (The
  `ticket.transferred` webhook already strips `code` separately, so it is
  unaffected.)

### 6.2 [Low] `to_email` validation is weaker than "valid email"
- **File:** `src/gatehouse/routes_transfers.py:60`
- **Spec:** "`to_email` must be a valid email" (Addendum B §4).
- **What:** the check is only `"@" not in to_email`, accepting `"a@"`, `"@b"`,
  etc. Consistent with register's lenient check, but below the spec wording.
- **Fix:** use a stricter pattern (e.g. `^[^@\s]+@[^@\s]+\.[^@\s]+$`) for the
  transfer `to_email` at minimum.

### 6.3 [Perf/NFR] Order-list routes still N+1
- **Files:** `src/gatehouse/routes_orders.py:688` (`my_orders`), `:755`
  (`org_orders`)
- **Spec:** NFR p95 < 500 ms on the org order list.
- **What:** each listed order triggers `_order_bundle` (items + tickets + promo
  query). At default `limit=50` this is ~150 queries per request.
- **Fix:** batch lookups for the page (single `IN` query per relation), or
  reduce the per-order payload for list views.

---

## Checklist

- [x] **1.1** De-hardcode DB credentials: no code fallback (`db.open_pool` fails fast); compose builds `DATABASE_URL` from `POSTGRES_PASSWORD` (dev fallback `gatehouse`, override in prod).
- [x] **1.2** Make login timing constant: run bcrypt against a dummy hash for unknown emails.
- [x] **1.3a** Replace SSRF blocklist with `not ip.is_global → reject`.
- [x] **1.3b** Close the DNS-rebinding gap (resolve once, connect to validated IP with `Host` header / re-check at connect).
- [x] **2.1** Add a JSON body-size limit (413) before `request.json()`.
- [x] **2.2** Enqueue webhooks in the same transaction as the trigger (fix check-in/waitlist/cancel); drop `except: pass`.
- [x] **2.3** Make the login-throttle count atomic (or document as accepted risk).
- [x] **2.4** Log server-side exceptions (path only) without leaking headers/bodies/secrets.
- [x] **3.1** Remove the duplicate `include_router(webhooks_router)`.
- [x] **3.2** bcrypt 72-byte: document as accepted limitation.
- [x] **3.3** Return the webhook secret once in `create_wh`.
- [x] **3.4** `tickets.price_cents` = base vs `price_paid_cents` = paid (distinct by design).
- [x] **4** Extract webhook client + file helpers into isolated modules (min. viable split).
- [x] **6.1** Mask the ticket `code` in the transfer response (`mask_code=True`).
- [x] **6.2** Tighten `to_email` validation to a real email pattern.
- [x] **6.3** Batch `_order_bundle` lookups in `my_orders`/`org_orders`.
- [x] **waitlist race** (`docs/issues.md` #1) — `FOR UPDATE` + `DELETE … RETURNING` in `promote_if_any`.
- [x] **E1** org-remove clears team memberships (code fix + regression test).
- [x] **E2** concurrent last-owner demote test.
- [x] **E3** `ticket.transferred` live-delivery test.
- [x] **E4** expiry-timeout promotion test.
- [x] **E5** webhook robustness tests (redirect/timeout/null-status/restart).
- [x] **E6** `transfer_closed` on started event.
- [x] **E7** promo double-use after refund stays blocked.

---

## 8. Edge-case coverage audit (spec → suite, 2026-12-05)

Full read of all three spec files against the 66-test suite (2,384 lines).
Functional coverage ≈95%; the holes found, with disposition:

| # | Spec edge case | Status |
|---|---|---|
| E1 | Org removal clears teams (Addendum A: *"removing a user from the org removes them from all its teams"*) | **Fixed**: `routes_orgs.py` now deletes `team_memberships` for the org's teams on member removal; `test_org_remove_clears_teams_no_resurrection` (lead → remove → re-add → refund 403 + roster clean) |
| E2 | Concurrent cross-demote of last owners (spec: *"even when two owners demote each other at the same moment"*) | **Tested**: `test_concurrent_cross_demote_last_owner` → exactly one 200 + one 409, one owner remains (guard was already `FOR UPDATE`-locked) |
| E3 | `ticket.transferred` webhook delivery (Addendum B §4: sans-code ticket + `from/to_email`) | **Tested**: `test_transfer_webhook_fires_sans_code` via live receiver (stable id asserted) |
| E4 | Waitlist promotion on order-expiry timeout (spec waitlist chain) | **Tested**: `test_expiry_promotes_head` with `ORDER_HOLD_SECONDS=2` (refund/cancel paths were already covered) |
| E5 | Webhook robustness: redirect never followed, 5s timeout → null `status_code`, refused → null, restart-safe outbox | **Tested**: `test_delivery_redirect_dead_timeout_restart` (302 recorded not followed; sleep7 → null; `:9` refused → null; `restart api` mid-retry → all 5 attempts complete) |
| E6 | `transfer_closed` on started event | **Tested**: `test_transfer_closed_after_start` (event PATCHed into the past; same status check as draft) |
| E7 | Promo redemption held across refund (refunds never release) | **Tested**: `test_promo_double_use_after_refund_stays_blocked` |
| — | Token 24h expiry, idempotency 24h memory | Still open — needs clock control (accepted, in DECISIONS) |
| — | Seated transfer keeps seat | Unasserted; `UPDATE` doesn't touch `seat` (trivially true) |
| — | Team-delete membership cascade | Schema `ON DELETE CASCADE`; unasserted |
| — | Import at exactly `remaining` | Over-`remaining` only tested |

## 7. Verdict reconciliation & remaining work (instructions)

Two lines above were corrected after independent verification:

- **Waitlist race** was **already fixed** — `promote_if_any`
  (`routes_waitlist.py:35,47-52`) takes `SELECT 1 FROM ticket_types … FOR UPDATE`
  and uses `DELETE … RETURNING user_id` + `if not gone: return`. Not an open item.
- **3.4 `price_cents`** is **resolved by design** — `_issue_tickets` stores the
  base in `price_cents` and the discounted value in `price_paid_cents`; they are
  distinct, not a redundancy, and dropping a column is a migration with no
  security payoff. Not an open item.

Everything else in the checklist stands. Fix in this order:

**Tier 1 — spec-explicit, costs hidden-test points (do these):**

1. **6.1** Mask the ticket `code` in the transfer response. One line:
   `full = _ticket_dict(row[:16], row[17], mask_code=True)` in
   `routes_transfers.py:119`. The caller is the former holder and must not see
   the new code (Addendum B "Who sees the code").
2. **1.3a** Replace the SSRF blocklist with `if not ipaddress.ip_address(s).is_global:
   reject` (keep the `WEBHOOK_ALLOWED_HOSTS` bypass first) in
   `routes_webhooks.py:56-58`. Closes CGNAT/`100.64/10`/docs-range gaps.
3. **2.2** Make webhook enqueue atomic with its trigger and drop the
   `except: pass` that swallows failures. Affected: `routes_door.py:85-93`
   (check-in commits before enqueue), `routes_waitlist.py:87-96`,
   `routes_events.py` cancel, and `routes_transfers.py:120-129`. Enqueue in the
   same transaction as the triggering write, as `pay_order`/`create_refund`
   already do.

**Tier 2 — cheap, defense-in-depth (worth doing, no test risk):**

- **1.2** dummy-hash bcrypt for unknown emails (`routes_auth.py:85`) — kills the
  account-enumeration timing channel.
- **6.2** tighten `to_email` to `^[^@\s]+@[^@\s]+\.[^@\s]+$` (`routes_transfers.py:60`).
- **2.4** log exceptions path-only in `core_errors.py:13-15` (never headers/bodies).
- **2.3** make the login-throttle count atomic (or document as accepted risk).
- **2.1** add a JSON body-size cap (413) before `request.json()`.

**Tier 3 — lower priority / no direct scoring:**

- **1.1** de-hardcode DB creds. Note: the compose defaults are permitted by the
  spec's env-var table, but the greppable `gatehouse:gatehouse` pair is still a
  review flag — move to a gitignored env file if time allows.
- **1.3b** DNS-rebinding pinning (resolve once, connect to validated IP).
- **4** compartmentalization (extract webhook client + `files.py`).
- **6.3** order-list N+1 — measured p95 428 ms, so theoretical unless the load
  profile changes; skip unless time remains.

---

## 9. Final scope-check (spec → code) — verification & remaining gaps

Verified implemented and committed (hardening commit `1029e93` + follow-ups):

- **E1** org-removal clears team memberships — `routes_orgs.py:286-290` deletes
  `team_memberships` for the org's teams. ✅
- **Lead refund + filtered ledger** — `routes_refunds.py:94-106` (lead allowed;
  covering staff 403; non-covering 404) and `:217-228` (ledger filtered to led
  teams, `summary` scoped to the same). ✅
- **`team_id` validation + move rules** — `routes_events.py:243-246` (create:
  same-org else 404; teamed staff only covered teams) and `:372-382` (move:
  owner, or lead of current **and** new team; lead can't move to no-team). ✅
- **Team visibility on event-scoped routes** — `_hidden`/`_team_filter` applied
  to get/patch/publish, ticket-types, promo codes, covers, order lists, and the
  ledger. ✅

**New gap found (spec miss, not previously in this doc):**

- **9.1 `cancel_event` skips team-visibility → 403 instead of 404.**
  `routes_events.py:465-466` returns `403 forbidden` for any non-owner member
  *before* checking the event exists or whether a teamed staff member covers it.
  Per Addendum A rule 8 ("events a staff member can't see are 404, not 403, on
  every route that takes an event") and the error precedence (404 before 403), a
  teamed staff member canceling an uncovered event — or any staff canceling a
  non-existent event — must get **404**, not 403. `publish_event` already does
  this correctly (`_hidden` at line 432); cancel should resolve the event, apply
  `_hidden`, then enforce owner-only.

**Implemented in the current working tree (verified 2026-12-05, per-file suite green):**

- **E1** org-removal clears team memberships — `routes_orgs.py` deletes
  `team_memberships` for the org's teams. ✅
- **Lead refund + filtered ledger** — `routes_refunds.py` (lead allowed;
  covering staff 403; non-covering 404) and ledger filtered to led
  teams, `summary` scoped to the same. ✅
- **`team_id` validation + move rules** — `routes_events.py` (create:
  same-org else 404; teamed staff only covered teams) and move:
  owner, or lead of current **and** new team; lead can't move to no-team. ✅
- **Team visibility on event-scoped routes** — `_hidden`/`_team_filter` applied
  to get/patch/publish, ticket-types, promo codes, covers, order lists, and the
  ledger. ✅
- **9.1 `cancel_event` team-visibility** — resolves the event + applies
  `_hidden` before the owner-only 403, so non-covering staff / non-existent
  events return 404. ✅
- **§1–§6 patches** — 1.1, 1.2, 1.3a/b, 2.1, 2.2, 2.3, 2.4, 6.1, 6.2, 6.3 and
  §4 (webhook_client.py + files.py split) all implemented; see checklist. ✅
