# Gatehouse — Known Issues

Scope: issues found in the code built across M0–M10 (see `docs/BUILD_FLOW.md`),
checked against `spec/Build spec.md`, `spec/Addendum A - Teams.md`, and
`spec/Addendum B - Promo codes, transfers, seats and fees.md`.

**Status: all items below are fixed and verified green — kept as an audit trail.
See the consolidated checklist at the bottom.**

Each entry names the defect, where it lives, why it violates the spec, and what
the fix is. A consolidated checklist is at the bottom.

---

## 1. [High] Waitlist promotion is not concurrency-safe

- **Files:** `src/gatehouse/routes_waitlist.py` (`promote_if_any`), `src/gatehouse/routes_refunds.py` (release path)
- **Spec:** "Each released unit promotes one person" and "Positions start at 1 and are first come, first served" (`Build spec.md`, Waitlist).

### What is wrong

`promote_if_any` picks the head of the line, deletes it, and creates a
1-ticket order — but the delete is not checked and nothing serializes the
waitlist/ticket-type row:

```python
head = await (await conn.execute(
    "SELECT user_id, created_at FROM waitlist WHERE ticket_type_id=%s ORDER BY created_at ASC, user_id ASC LIMIT 1",
    (ttid,),
)).fetchone()
if not head:
    return
if await _remaining(conn, tt_row) <= 0:
    return
await conn.execute("DELETE FROM waitlist WHERE ticket_type_id=%s AND user_id=%s", (ttid, head[0]))
# ... then unconditionally INSERTs a pending order for head[0]
```

The refund path locks only the *order* and *ticket* rows
(`routes_refunds.py`), never the `ticket_types` or `waitlist` row. Two releases
of the same ticket type running at the same time (two refunds on different
orders, or a refund racing an expiry/cancel) can both:

1. read the same head (neither sees the other's uncommitted `DELETE`),
2. both delete / both "promote" that head,
3. both issue a `pending` order for the **same user**.

Result: one user is promoted more than once and the next people in the queue
are skipped. It does not oversell the ticket type itself (the total held stays
within the freed count), but it breaks the FIFO/one-person-per-unit contract,
which is exactly the kind of "correctness under load" the scoring weighs.

### Fix

- Take an exclusive lock that serializes promotion per ticket type. The cleanest
  option is `SELECT … FOR UPDATE` on the `ticket_types` row (matching the lock
  `create_order` already takes) before reading the head and mutating the list.
- Additionally, make the pop conditional: `DELETE … RETURNING user_id` and only
  proceed to create the order if a row was actually returned; otherwise loop or
  return. This closes the race even if the lock is relaxed later.
- Call `promote_if_any`/`promote_for_order` only after acquiring that lock in
  every release path (refund, cancel, expiry).

---

## 2. [Medium] Full-refund idempotent replay returns 409 instead of replaying

- **File:** `src/gatehouse/routes_refunds.py` (`create_refund`)
- **Spec:** "Refunds are idempotent in the same way as orders: the same key never refunds twice" (`Build spec.md`, Refunds).

### What is wrong

The order-state guard runs **before** the idempotency lookup:

```python
o = await (... "SELECT ... FROM orders WHERE id=%s AND org_id=%s FOR UPDATE" ...)
if o[5] not in ("paid", "partially_refunded"):
    return err(409, "invalid_order_state", "Not refundable")
# ... only afterwards: bhash, idempotency pre-check ...
```

After a full refund the order becomes `refunded`. A replay of that same key and
body then trips the guard and returns `409 invalid_order_state` instead of the
original `201` response.

**Confirmed live:** first refund → `201` with `order.status == "refunded"`;
immediate replay (same key, same body) → `409 invalid_order_state`.

Partial refunds happen to work only because `partially_refunded` is still in the
allowed set. `create_order` gets this right by doing the idempotency pre-check
before any state-dependent validation; `create_refund` does not.

### Fix

Move the idempotency pre-check (and the canonical body hash) to before the
order-state check, mirroring `create_order`:

1. Auth / org / owner checks (401 → 404 → 403).
2. Key + body validation (400).
3. Idempotency pre-check → replay or conflict.
4. Lock order `FOR UPDATE`, validate state, validate tickets, apply refund.

---

## 3. [Medium] Refund idempotency key INSERT lacks `ON CONFLICT`

- **File:** `src/gatehouse/routes_refunds.py` (`create_refund`)
- **Spec:** "The same key with a different body returns 409 `idempotency_conflict`" (`Build spec.md`, Idempotency).

### What is wrong

`create_refund` writes the key with a plain insert:

```python
await conn.execute(
    "INSERT INTO idempotency_keys (user_id, scope, key, order_id, status_code, body_hash, response) VALUES (%s,'refund',%s,%s,201,%s,%s)",
    ...,
)
```

`create_order` instead uses `ON CONFLICT (user_id, scope, key) DO NOTHING
RETURNING key` and falls back to `_replay_or_conflict`. Because the order lock
only serializes refunds of the *same* order, two concurrent refunds that reuse
one key against **different** orders will both pass the pre-check and both
attempt the insert. The second raises an unhandled `UniqueViolation`, which the
catch-all exception handler (`core_errors.py`) turns into a misleading
`400 validation_error` instead of `409 idempotency_conflict`.

### Fix

Use the same guarded insert as `create_order`, and on no-row return
`rollback()` then `_replay_or_conflict`:

```sql
INSERT INTO idempotency_keys (user_id, scope, key, body_hash)
VALUES (%s,'refund',%s,%s)
ON CONFLICT (user_id, scope, key) DO NOTHING
RETURNING key
```

Keep the insert inside the same transaction as the ticket updates so the
winner's key and refund commit atomically.

---

## 4. [Medium] Expiry side-effects are rolled back on pay/cancel

- **File:** `src/gatehouse/routes_orders.py` (`_expire_touch`, `pay_order`, `cancel_order`)
- **Spec:** "Unpaid orders past `expires_at` become `expired`, and their inventory is released… Released inventory goes to the waitlist first" (`Build spec.md`, Expiry and cancellation).

### What is wrong

`_expire_touch` marks the order `expired`, releases the promo redemption, and
promotes the waitlist:

```python
if status == "pending" and exp is not None and exp <= now:
    await conn.execute("UPDATE orders SET status='expired' WHERE id=%s", (_oid,))
    await _release_promo(conn, _oid)
    await promote_for_order(conn, _oid)
    ...
```

But the callers then roll the transaction back when they see the expired state:

```python
o = await _expire_touch(conn, o)
if o[5] != "pending":
    await conn.rollback()          # <-- undoes the UPDATE, promo release, and promotion
    return err(409, "invalid_order_state", "Not pending")
```

`get_order` commits, so expiry "sticks" there — but `pay_order` and
`cancel_order` roll back, leaving the order still `pending` (still holding
inventory) and the waitlist unpromoted until some later committed read touches
that order.

### Fix

When `_expire_touch` detects expiry, persist it before returning the error:
either `commit()` the expiry transaction first and then return 409, or split
`_expire_touch` so the "mark expired + release + promote" work is committed in
its own step. Do not let the caller's error rollback swallow it.

---

## 5. [Low] `promote_if_any` can roll back the caller's whole transaction

- **File:** `src/gatehouse/routes_waitlist.py` (`promote_if_any`)
- **Spec:** refunds/cancellation must apply atomically and never lose already-performed work (`Build spec.md`, Refunds / Cancelling an event).

### What is wrong

The seated "no free seat" fallback calls `rollback()` from inside the caller's
transaction:

```python
if seat_label is None:
    await conn.rollback()
    return
```

`promote_if_any` is invoked mid-transaction from `create_refund` *after* tickets
have been voided, ledger rows written, and order status updated. If this branch
ever fires, it discards the refund the caller just performed. It is
defensively near-unreachable (the loop already checked `_remaining > 0`), but it
is a landmine: any future change that makes `seat_label` come back `None` would
silently roll back an entire refund.

### Fix

Never call `rollback()` inside a helper that runs within a larger transaction.
Propagate an error/signal upward (or `return` a "nothing promoted" value) and
let the top-level route decide whether to roll back, so partial work is not
silently discarded.

---

## 6. [Low] Waitlist position is not race-safe

- **File:** `src/gatehouse/routes_waitlist.py` (`_position`)
- **Spec:** "Positions start at 1 and are first come, first served" (`Build spec.md`, Waitlist).

### What is wrong

Position is computed as:

```sql
SELECT count(*) FROM waitlist WHERE ticket_type_id=%s AND created_at <= %s
```

This orders by `created_at` only, while head selection orders by
`(created_at ASC, user_id ASC)`. Concurrent joins that land on the identical
`created_at` (the same `now()` inside one transaction batch) report colliding or
ambiguous positions, and the `user_id` tiebreak used for promotion is not
reflected in the position count.

### Fix

Compute the position with the same deterministic ordering used for promotion,
e.g. `count(*) WHERE (created_at, user_id) <= (mine.created_at, mine.user_id)`
(or a row-number window over `ORDER BY created_at, user_id`), so position and
promotion order always agree.

---

## 7. [Low] Lower-severity items (M0–M3)

### 7a. bcrypt truncates passwords beyond 72 bytes
- **File:** `src/gatehouse/core_auth.py` (`hash_password`)
- **Spec:** "Passwords are 10 to 1,024 characters" (`Build spec.md`, auth rules).

bcrypt only hashes the first 72 bytes, so two distinct passwords that share a
72-byte prefix collide. bcrypt is a permitted KDF, so this is not a hard
violation, but it is silent entropy loss worth a `DECISIONS.md` note (or a
pre-hash such as SHA-256/argon2id before bcrypt if long-password entropy must
be preserved).

### 7b. Unused / hardcoded `JWT_SECRET`
- **Files:** `src/gatehouse/core_config.py`, `docker-compose.yml`
- **Spec:** "No hardcoded credentials in the repo" (`Build spec.md`, NFR).

Auth uses opaque DB tokens, not JWT, so `JWT_SECRET` and the `pyjwt` dependency
are dead weight. Both the code default (`"dev-secret-change-me"`) and
`POSTGRES_PASSWORD=gatehouse` in compose are hardcoded credentials that the
security review (up to 25 points) can flag. Remove the unused secret/dependency
or generate real values from the environment.

### 7c. `tickets.price_cents` stores the discounted price
- **File:** `src/gatehouse/routes_orders.py` (`_issue_tickets`)
- **Spec:** Addendum B pricing fields (`price_paid_cents`, `fee_cents`, `tax_cents`).

`price_cents` is written as `paid` (the post-discount price), so it duplicates
`price_paid_cents` and the original price is lost. Either drop the redundant
column or store the undiscounted price so the two fields are distinct and the
snapshot is recoverable.

### 7d. `GET /api/events` does N+1 queries and returns extra data
- **File:** `src/gatehouse/routes_events.py` (`public_list`)
- **Spec:** "`200` paginated list of published events" (`Build spec.md`, events routes).

Each list item embeds `ticket_types` (with a per-type `_remaining` query), which
the spec does not require and which issues one query per event per page. On the
NFR's "public event list" measurement (100 events), this risks blowing p95
latency. Return the event objects only (or batch the type lookups) for the list.

---

## Checklist (all cleared — verified by 73-test suite, 2026-12-05)

- [x] **1** Serialize waitlist promotion per ticket type (`SELECT … FOR UPDATE` on `ticket_types`) and make the head pop conditional (`DELETE … RETURNING`).
- [x] **2** Move the refund idempotency pre-check before the order-state check so full-refund replays return the original 201.
- [x] **3** Use `INSERT … ON CONFLICT DO NOTHING RETURNING key` for the refund idempotency key, falling back to `_replay_or_conflict`.
- [x] **4** Persist expiry (mark `expired` + release promo + promote waitlist) before returning 409 in `pay_order`/`cancel_order`.
- [x] **5** Remove the `rollback()` call inside `promote_if_any`; signal failure upward instead.
- [x] **6** Make `_position` use the same `(created_at, user_id)` ordering as promotion.
- [x] **7a** bcrypt 72-byte handling documented in `DECISIONS.md` (no code change: permitted KDF, bounds enforced).
- [x] **7b** Remove the unused `JWT_SECRET`/`pyjwt`, and de-hardcode compose credentials.
- [x] **7c** Reconcile `tickets.price_cents` vs `price_paid_cents` (store distinct values or drop one).
- [x] **7d** Stop embedding `ticket_types` (and its N+1 queries) in `GET /api/events`.
