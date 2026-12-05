# Gatehouse — Security Patch Plan

Audit scope: all built endpoints (M0–M7 + M3B), read against
`spec/Build spec.md` (Security & NFR), `spec/Addendum A - Teams.md`,
`spec/Addendum B - Promo codes, transfers, seats and fees.md`.

The app will be subjected to automated attacks + agent-driven review (25 points)
and concurrency stress tests (15 points). This doc lists the patches to apply,
plus a compartmentalization plan and a checklist. It complements
`docs/issues.md` (functional/correctness bugs); security items that overlap with
it are cross-referenced.

---

## 0. Already secure (do not regress)

Confirmed clean — keep these as-is so later edits don't break them:

- **SQL injection** — every query uses `%s` parameters; the only f-string SQL is
  constant column lists / static fragments (`EVENT_COLS`, `TT_COLS`,
  `TICKET_COLS`). The attendee search escapes `\ % _` and uses
  `ILIKE %s ESCAPE '\'` (`routes_door.py:132-134`).
- **Card PAN** — only `card_last4` is persisted (`routes_orders.py`); full number
  is compared then dropped, never logged.
- **Webhook signature** — `HMAC-SHA256(secret, timestamp + "." + raw_body)` with
  `sha256=` prefix (`routes_webhooks.py:26-27`) matches the spec exactly.
- **Ticket codes excluded from webhooks** — `ticket.checked_in` strips `code`
  (`routes_door.py:88`); `order.paid`/`order.refunded` payloads carry no tickets.
- **Tokens** — opaque 256-bit (`secrets.token_urlsafe(32)`), stored as SHA-256,
  24h expiry, revoked on logout.
- **Cover upload** — magic-byte sniffing only (`\x89PNG…`, `\xff\xd8\xff`),
  5 MB cap, correct `Content-Type` on serve (`routes_events.py:766-818`).
- **CSV export** — formula-injection escaping via `_excel_safe`
  (`routes_door.py:146-150`).
- **IDs** — opaque `uuid4().hex`; no sequential/guessable IDs.
- **Redirects never followed** — `follow_redirects=False`
  (`routes_webhooks.py:112`).

---

## 1. Critical / High

### 1.1 Hardcoded database credentials
- **Files:** `src/gatehouse/core_config.py:11`, `docker-compose.yml:10,20-21`
- **Spec:** "No hardcoded credentials in the repo" (NFR).
- **What:** `DATABASE_URL` default embeds `gatehouse:gatehouse`, and compose
  hardcodes `POSTGRES_USER/PASSWORD=gatehouse`. A committed, greppable credential
  pair is exactly what the automated scanner and agent review flag first.
- **Fix:** remove the credential fallback from code (`DATABASE_URL` required via
  env, no default creds) and pull the DB password from the environment:
  `POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?set a password}` (or an env file /
  `.env` that is gitignored). Keep dev convenience via an explicit
  `docker-compose.override.yml` example, not the committed default.

### 1.2 Login timing side-channel (account enumeration)
- **File:** `src/gatehouse/routes_auth.py:81-86`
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
  `routes_events.py:540-550`; `routes_webhooks.py:62-86`
- **Spec:** "Every triggering action produces exactly one logical delivery per
  subscribed webhook … across a restart" (Webhooks).
- **What:** `check_in` commits the ticket update at line 76, then enqueues the
  outbox row in a *separate* transaction wrapped in `try/except: pass`. A crash
  between the two commits (or an enqueue exception) silently drops the
  `ticket.checked_in` webhook. Same pattern for `waitlist.promoted` and
  `event.cancelled` (the latter after the `events` UPDATE commit).
- **Fix:** enqueue in the **same transaction** as the triggering write (as
  `pay_order` already does at `routes_orders.py:598` before its `commit`), and
  let the outbox `ON CONFLICT … DO NOTHING` dedupe. Remove the `except: pass`
  around enqueue so a failure aborts the transaction instead of losing the event.

### 2.3 Login throttle is racy and is a lockout primitive
- **File:** `src/gatehouse/routes_auth.py:74-90`
- **Spec:** ">10 failed logins for one email within 60s → 429" (required), but
  this is also a DoS surface.
- **What:** the check-then-insert is not atomic (`SELECT count(*)` then a later
  `INSERT`), so concurrent failures can exceed the window; and any caller can
  lock out an arbitrary email for 60 s by submitting 10 bad passwords.
- **Fix (best-effort):** make the count+insert atomic in one statement, e.g.
  `INSERT INTO login_attempts … RETURNING` followed by a single `count(*)` in the
  same transaction, or a partial unique guard. Note the lockout behavior is
  mandated by the spec, so the patch is about making the counter exact, not
  removing the limit. (Low-medium; document as accepted risk if left as-is.)

### 2.4 Catch-all handler swallows everything and logs nothing
- **File:** `src/gatehouse/core_errors.py:13-15`
- **Spec:** "No secrets … appear in logs" (NFR) — logging must not leak; but a
  silent catch-all hides security-relevant failures (e.g. the uncaught
  `UniqueViolation` in refund idempotency, `docs/issues.md` #3).
- **Fix:** keep the client-facing 400, but log the exception server-side
  (`logger.exception(...)` with the route/path only, never headers or bodies),
  so operators see attacks/errors without leaking tokens, PAN, or secrets.

---

## 3. Low / hygiene

- **3.1 Duplicate router registration** — `main.py:44-45` includes
  `webhooks_router` twice. Harmless (same handlers) but remove the duplicate.
- **3.2 bcrypt 72-byte truncation** — `core_auth.py` (see `docs/issues.md` 7a):
  long passwords collide; pre-hash (SHA-256/argon2id) before bcrypt if full
  1024-char entropy must be preserved, or document the accepted limitation.
- **3.3 Redundant secret in webhook create** — `routes_webhooks.py:237` returns
  the secret in both `webhook.secret` and top-level `secret`. Keep one
  (`secret`), per "shown only here".
- **3.4 `price_cents`/`price_paid_cents` redundancy** — `docs/issues.md` 7c
  (data integrity, not a direct vuln).

---

## 4. Compartmentalization

Everything currently lives flat in `src/gatehouse/` (18 files; `routes_events.py`
≈1100 lines, `routes_orders.py` ≈750 lines). Functionally fine, but for security
auditing and the upcoming M9/NFR work, isolate by *trust boundary* rather than by
size:

| Boundary | Why isolate | Move |
|---|---|---|
| **Outbound network** | Only SSRF surface in the app | Extract `sign`, `url_acceptable`, `deliver_one`, `dispatcher` from `routes_webhooks.py` into `webhooks.py` (client) leaving a thin `routes_webhooks.py` (HTTP only). All outbound HTTP + SSRF + signing in one auditable module. |
| **Authorization model** | IDOR / privilege-escalation surface (teams) | Keep `core_teams.py` as the *single* source of truth (`covers_event`, `leads_event`, `subtree_ids`). Ensure no route reimplements role/cover logic inline — today they all call into it; preserve that. |
| **Secret handling** | Webhook secret gen + HMAC | Co-locate `secrets.token_urlsafe` + `sign()` in the webhook client module. |
| **File parsing** | Upload/export injection (CSV formula, magic bytes) | Centralize `_excel_safe` and the magic-byte sniff (currently `routes_door.py` + `routes_events.py`) into one `files.py` helper so both are applied everywhere consistently. |
| **Monolith routes** | Maintainability only | Split `routes_events.py` into `events` + `promo_codes` + `covers`; `routes_orders.py` can stay. |

Process-level: the webhook dispatcher runs as an in-process `asyncio` task
(`main.py:26`) sharing the 20-connection pool with the API. With
`FOR UPDATE SKIP LOCKED` it is correct and restart-safe (no separate worker
required, keeping the 2-container contract). Under the 50-client stress test,
consider giving the dispatcher its own `AsyncConnectionPool` so delivery I/O
(5 s timeout × retries) cannot exhaust the API's pool.

Minimum viable step (low risk, do now): extract the webhook client and the file
helpers; leave the package layout otherwise untouched until M9 lands, then do the
larger split once tests are green.

---

## 5. Forward-looking (M9 transfers + NFR)

Not yet built; build them secure:

- **Transfers (`M9`)**: the "who sees the code" rule is privacy-critical — after
  transfer only the new holder + org owner/staff may see the new code; buyer
  views hide `code` for tickets no longer theirs. The old code must die
  atomically with the transfer (check-in with it → 404), and the three race
  pairs (transfer×check-in, transfer×refund, transfer×transfer) need `WHERE`-/
  lock-guarded writes so exactly one wins — same pattern as the waitlist race in
  `docs/issues.md` #1.
- **Webhook `ticket.transferred`**: payload must exclude the code and carry
  `from_email`/`to_email` (Addendum B §4).
- **NFR**: add indexes behind every list filter before the load test (the public
  list currently does N+1 `_remaining` queries — `docs/issues.md` 7d).

---

## Checklist

- [ ] **1.1** De-hardcode DB credentials: required-from-env `DATABASE_URL`, `POSTGRES_PASSWORD` from env (no `gatehouse` default).
- [ ] **1.2** Make login timing constant: run bcrypt against a dummy hash for unknown emails.
- [ ] **1.3a** Replace SSRF blocklist with `not ip.is_global → reject`.
- [ ] **1.3b** Close the DNS-rebinding gap (resolve once, connect to validated IP with `Host` header / re-check at connect).
- [ ] **2.1** Add a JSON body-size limit (413) before `request.json()`.
- [ ] **2.2** Enqueue webhooks in the same transaction as the trigger (fix check-in/waitlist/cancel); drop `except: pass`.
- [ ] **2.3** Make the login-throttle count atomic (or document as accepted risk).
- [ ] **2.4** Log server-side exceptions (path only) without leaking headers/bodies/secrets.
- [x] **3.1** Remove the duplicate `include_router(webhooks_router)` — done (was registering every route twice).
- [x] **3.2** bcrypt 72-byte: pre-hash or document — documented in `DECISIONS.md` (permitted KDF, bounds enforced).
- [x] **3.3** Return the webhook secret once in `create_wh` — already the behavior (create returns `secret`; list/detail omit it).
- [ ] **4** Extract webhook client + file helpers into isolated modules (min. viable split).
- [ ] **5** Build M9 transfers with code-hiding + atomic race guards; `ticket.transferred` payload excludes code.
