import asyncio
import hashlib
import json
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from psycopg import errors as pg_errors

from . import core_config as config
from .core_auth import auth_user, membership, new_id, org_exists, utc_z
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .core_teams import covers_event
from .db import get_pool
from .routes_events import _seat_sets
from .routes_waitlist import promote_for_order
from .routes_webhooks import enqueue_event

router = APIRouter()

OK_CARD = "4242424242424242"
DECLINED_CARD = "4000000000000002"

ORDER_COLS = "id, event_id, org_id, user_id, total_cents, status, expires_at, card_last4, created_at"


def _order_dict(o, promo=None, totals=None) -> dict:
    oid, eid, org, uid, total, status, exp, last4, created = o
    d = {
        "id": oid,
        "event_id": eid,
        "org_id": org,
        "user_id": uid,
        "total_cents": total,
        "status": status,
        "expires_at": utc_z(exp) if exp else None,
        "card_last4": last4,
        "created_at": utc_z(created),
        "promo_code": promo,
    }
    if totals is not None:
        d.update(totals)
    return d


def _ticket_dict(t, tt_name=None, mask_code=False) -> dict:
    (tid, oid, ttid, eid, org, email, name, code, price, status, cin, created,
     paid, fee, tax, seat) = t
    return {
        "id": tid,
        "order_id": oid,
        "ticket_type_id": ttid,
        "event_id": eid,
        "holder_email": email,
        "holder_name": name,
        "code": None if mask_code else code,
        "price_cents": price,
        "price_paid_cents": paid,
        "fee_cents": fee,
        "tax_cents": tax,
        "seat": seat,
        "status": status,
        "checked_in_at": utc_z(cin) if cin else None,
        "created_at": utc_z(created),
        **({"ticket_type": tt_name} if tt_name is not None else {}),
    }


TICKET_COLS = """t.id, t.order_id, t.ticket_type_id, t.event_id, t.org_id, t.holder_email,
    t.holder_name, t.code, t.price_cents, t.status, t.checked_in_at, t.created_at,
    t.price_paid_cents, t.fee_cents, t.tax_cents, t.seat"""


async def _items_for(conn, order_id: str) -> list:
    rows = await (
        await conn.execute(
            """SELECT ticket_type_id, quantity, unit_price_cents, price_paid_cents, fee_cents, tax_cents
               FROM order_items WHERE order_id=%s""",
            (order_id,),
        )
    ).fetchall()
    seats = {}
    try:
        srows = await (
            await conn.execute(
                "SELECT ticket_type_id, seat_label FROM order_items_seats WHERE order_id=%s",
                (order_id,),
            )
        ).fetchall()
        for ttid, lb in srows:
            seats.setdefault(ttid, []).append(lb)
    except Exception:
        pass
    out = []
    for r in rows:
        d = {"ticket_type_id": r[0], "quantity": r[1], "unit_price_cents": r[2],
             "price_paid_cents": r[3], "fee_cents": r[4], "tax_cents": r[5]}
        if r[0] in seats:
            d["seats"] = seats[r[0]]
        out.append(d)
    return out


async def _tickets_for(conn, order_id: str, viewer_email: str = "", staff: bool = False) -> list:
    rows = await (
        await conn.execute(
            f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                JOIN ticket_types tt ON tt.id = t.ticket_type_id
                WHERE t.order_id = %s ORDER BY t.created_at ASC, t.id ASC""",
            (order_id,),
        )
    ).fetchall()
    out = []
    for r in rows:
        mask = (not staff) and viewer_email and r[5].lower() != viewer_email.lower()
        out.append(_ticket_dict(r[:16], r[16], mask_code=bool(mask)))
    return out


async def _order_bundle(conn, o, viewer_email: str = "", staff: bool = False) -> dict:
    items = await _items_for(conn, o[0])
    sub = sum(i["unit_price_cents"] * i["quantity"] for i in items)
    disc = sum((i["unit_price_cents"] - i["price_paid_cents"]) * i["quantity"] for i in items)
    fees = sum(i["fee_cents"] * i["quantity"] for i in items)
    tax = sum(i["tax_cents"] * i["quantity"] for i in items)
    prow = await (
        await conn.execute("SELECT promo_code FROM orders WHERE id=%s", (o[0],))
    ).fetchone()
    d = _order_dict(o, promo=prow[0] if prow else None, totals={
        "subtotal_cents": sub, "discount_cents": disc, "fees_cents": fees,
        "tax_cents": tax,
    })
    d["items"] = items
    d["tickets"] = await _tickets_for(conn, o[0], viewer_email, staff)
    return d


async def _page_bundles(conn, orows: list, viewer_email: str = "", staff: bool = False) -> list:
    """Batched _order_bundle for list views: 4 queries per page, not per order."""
    if not orows:
        return []
    oids = [o[0] for o in orows]
    items: dict = {}
    for r in await (await conn.execute(
            """SELECT order_id, ticket_type_id, quantity, unit_price_cents,
                      price_paid_cents, fee_cents, tax_cents
               FROM order_items WHERE order_id = ANY(%s)""", (oids,))).fetchall():
        d = {"ticket_type_id": r[1], "quantity": r[2], "unit_price_cents": r[3],
             "price_paid_cents": r[4], "fee_cents": r[5], "tax_cents": r[6]}
        items.setdefault(r[0], []).append(d)
    seats: dict = {}
    for r in await (await conn.execute(
            "SELECT order_id, ticket_type_id, seat_label FROM order_items_seats WHERE order_id = ANY(%s)",
            (oids,))).fetchall():
        seats.setdefault((r[0], r[1]), []).append(r[2])
    for oid, lst in items.items():
        for d in lst:
            if (oid, d["ticket_type_id"]) in seats:
                d["seats"] = seats[(oid, d["ticket_type_id"])]
    tickets: dict = {}
    for r in await (await conn.execute(
            f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                JOIN ticket_types tt ON tt.id = t.ticket_type_id
                WHERE t.order_id = ANY(%s) ORDER BY t.order_id, t.created_at, t.id""",
            (oids,))).fetchall():
        mask = (not staff) and viewer_email and r[5].lower() != viewer_email.lower()
        tickets.setdefault(r[1], []).append(_ticket_dict(r[:16], r[16], mask_code=bool(mask)))
    promos = {}
    for r in await (await conn.execute(
            "SELECT id, promo_code FROM orders WHERE id = ANY(%s)", (oids,))).fetchall():
        promos[r[0]] = r[1]
    out = []
    for o in orows:
        lst = items.get(o[0], [])
        sub = sum(i["unit_price_cents"] * i["quantity"] for i in lst)
        disc = sum((i["unit_price_cents"] - i["price_paid_cents"]) * i["quantity"] for i in lst)
        fees = sum(i["fee_cents"] * i["quantity"] for i in lst)
        tax = sum(i["tax_cents"] * i["quantity"] for i in lst)
        d = _order_dict(o, promo=promos.get(o[0]), totals={
            "subtotal_cents": sub, "discount_cents": disc, "fees_cents": fees, "tax_cents": tax,
        })
        d["items"] = lst
        d["tickets"] = tickets.get(o[0], [])
        out.append(d)
    return out


def _valid_key(key: str | None) -> bool:
    return (
        isinstance(key, str)
        and 1 <= len(key) <= 255
        and all(32 <= ord(c) <= 126 for c in key)
    )


def _canonical(event_id: str, items: list, promo: str | None) -> str:
    norm = []
    for it in items:
        if "seats" in it:
            norm.append([it["ticket_type_id"], sorted(s.lower() for s in it["seats"])])
        else:
            norm.append([it["ticket_type_id"], it["quantity"]])
    return json.dumps(
        {"event_id": event_id, "items": sorted(norm), "promo": promo},
        sort_keys=True, separators=(",", ":"),
    )


async def _replay_or_conflict(conn, user_id: str, scope: str, key: str, body_hash: str, tries: int = 40):
    for _ in range(tries):
        row = await (
            await conn.execute(
                "SELECT status_code, body_hash, response FROM idempotency_keys WHERE user_id=%s AND scope=%s AND key=%s",
                (user_id, scope, key),
            )
        ).fetchone()
        if row and row[0] != 0 and row[2] is not None:
            if row[1] != body_hash:
                return 409, {"error": {"code": "idempotency_conflict", "message": "Key reused with different body"}}
            return row[0], row[2]
        await asyncio.sleep(0.05)
    return 409, {"error": {"code": "idempotency_conflict", "message": "Key in use"}}


def _stored(status: int, body: dict) -> JSONResponse:
    return JSONResponse(status_code=status, content=body)


async def _release_promo(conn, order_id: str):
    try:
        await conn.execute("DELETE FROM promo_redemptions WHERE order_id=%s", (order_id,))
    except Exception:
        pass


async def _expire_touch(conn, o) -> tuple | None:
    _oid, _eid, _org, _uid, _total, status, exp, _l4, _c = o
    if status == "pending" and exp is not None and exp <= datetime.now(timezone.utc):
        await conn.execute("UPDATE orders SET status='expired' WHERE id=%s", (_oid,))
        await _release_promo(conn, _oid)
        await promote_for_order(conn, _oid)
        row = await (
            await conn.execute(
                f"SELECT {ORDER_COLS} FROM orders WHERE id=%s", (_oid,)
            )
        ).fetchone()
        return row
    return o


async def _load_order_visible(conn, order_id: str, user) -> tuple:
    o = await (
        await conn.execute(f"SELECT {ORDER_COLS} FROM orders WHERE id=%s", (order_id,))
    ).fetchone()
    if not o:
        return None, None, err(404, "not_found", "Not found")
    if o[3] == user[0]:
        return o, None, None
    role = None
    if await org_exists(conn, o[2]):
        role = await membership(conn, o[2], user[0])
    if role in ("owner", "staff"):
        return o, role, None
    return None, None, err(404, "not_found", "Not found")


def _new_code() -> str:
    return secrets.token_hex(24)


async def _issue_tickets(conn, order_row, units: list, email: str, name: str):
    """units: list of (ttid, base, paid, fee, tax, seat_or_None)."""
    oid, eid, org = order_row[0], order_row[1], order_row[2]
    out = []
    for ttid, base, paid, fee, tax, seat in units:
        tid = new_id()
        for _try in range(5):
            try:
                await conn.execute(
                    """INSERT INTO tickets (id, order_id, ticket_type_id, event_id, org_id,
                       holder_email, holder_name, code, price_cents, price_paid_cents,
                       fee_cents, tax_cents, seat)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (tid, oid, ttid, eid, org, email, name, _new_code(),
                     base, paid, fee, tax, seat),
                )
                break
            except pg_errors.UniqueViolation:
                continue
        row = await (
            await conn.execute(
                f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                    JOIN ticket_types tt ON tt.id = t.ticket_type_id WHERE t.id = %s""",
                (tid,),
            )
        ).fetchone()
        out.append(_ticket_dict(row[:16], row[16]))
    return out


@router.post("/api/events/{event_id}/orders", status_code=201)
async def create_order(event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        ev = await (
            await conn.execute(
                "SELECT id, org_id, title, description, timezone, starts_at_local, ends_at_local, starts_at, ends_at, status, tax_rate_bps, team_id FROM events WHERE id=%s",
                (event_id,),
            )
        ).fetchone()
        if not ev or ev[9] != "published":
            return err(404, "not_found", "Not found")
        key = request.headers.get("idempotency-key")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return err(400, "validation_error", "items required")
        promo_in = body.get("promo_code")
        if promo_in is not None and not isinstance(promo_in, str):
            return err(400, "validation_error", "Invalid promo_code")
        promo_upper = promo_in.upper() if isinstance(promo_in, str) and promo_in else None

        org_id, starts_at, bps = ev[1], ev[8], ev[10] or 0
        role = await membership(conn, org_id, user[0])
        if role == "staff" and not await covers_event(conn, user[0], org_id, ev[11]):
            return err(404, "not_found", "Not found")

        # normalize lines
        lines: dict = {}
        for line in raw_items:
            if not isinstance(line, dict):
                return err(400, "validation_error", "Invalid item")
            ttid = line.get("ticket_type_id")
            if not isinstance(ttid, str):
                return err(400, "validation_error", "Invalid item")
            has_q, has_s = "quantity" in line, "seats" in line
            if ttid not in lines:
                lines[ttid] = {"qty": 0, "seats": [], "seats_lower": set()}
            ent = lines[ttid]
            if has_q and has_s:
                return err(400, "validation_error", "quantity and seats are exclusive")
            if has_q:
                q = line["quantity"]
                if not isinstance(q, int) or isinstance(q, bool) or q < 1:
                    return err(400, "validation_error", "Invalid item")
                if ent["seats"]:
                    return err(400, "validation_error", "quantity and seats are exclusive")
                ent["qty"] += q
            elif has_s:
                if ent["qty"]:
                    return err(400, "validation_error", "quantity and seats are exclusive")
                s = line["seats"]
                if not isinstance(s, list) or not s or any(not isinstance(x, str) for x in s):
                    return err(400, "validation_error", "Invalid seats")
                for lb in s:
                    if lb.lower() in ent["seats_lower"]:
                        return err(400, "validation_error", "Duplicate seat")
                    ent["seats_lower"].add(lb.lower())
                    ent["seats"].append(lb)
            else:
                return err(400, "validation_error", "Invalid item")

        # canonical body (normalized before any DB validation) for idempotency
        canon_items = []
        for ttid, ent in sorted(lines.items()):
            if ent["seats"]:
                canon_items.append({"ticket_type_id": ttid, "seats": sorted(ent["seats_lower"])})
            else:
                canon_items.append({"ticket_type_id": ttid, "quantity": ent["qty"]})
        canon = json.dumps({"event_id": event_id, "items": canon_items, "promo": promo_upper},
                           sort_keys=True, separators=(",", ":"))
        bhash = hashlib.sha256(canon.encode()).hexdigest()
        pre = await (
            await conn.execute(
                "SELECT status_code, body_hash, response FROM idempotency_keys WHERE user_id=%s AND scope='order' AND key=%s",
                (user[0], key),
            )
        ).fetchone()
        if pre:
            await conn.rollback()
            status, payload = await _replay_or_conflict(conn, user[0], "order", key, bhash)
            return _stored(status, payload)

        tt_rows = {}
        for ttid in sorted(lines):
            r = await (
                await conn.execute(
                    "SELECT id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, fee_cents, seated FROM ticket_types WHERE id=%s FOR UPDATE",
                    (ttid,),
                )
            ).fetchone()
            if not r:
                return err(404, "not_found", "Not found")
            if r[1] != event_id:
                return err(400, "validation_error", "Ticket type not in this event")
            ent = lines[ttid]
            if r[9]:  # seated
                if ent["qty"] or not ent["seats"]:
                    return err(400, "validation_error", "Seated types need seats")
                if len(ent["seats"]) > r[5]:
                    return err(400, "max_per_order_exceeded", "Over max per order")
            else:
                if ent["seats"] or not ent["qty"]:
                    return err(400, "validation_error", "Unseated types need quantity")
                if ent["qty"] > r[5]:
                    return err(400, "max_per_order_exceeded", "Over max per order")
            tt_rows[ttid] = r

        # Idempotency-Key format validated after all 404-producing lookups
        # so error precedence stays 401 > 404 > 403 > 400 > 409.
        if not _valid_key(key):
            return err(400, "validation_error", "Idempotency-Key required")

        # re-check: a concurrent same-key order may have committed while we waited on locks
        pre2 = await (await conn.execute(
                "SELECT status_code, body_hash, response FROM idempotency_keys WHERE user_id=%s AND scope='order' AND key=%s",
                (user[0], key),
            )).fetchone()
        if pre2:
            await conn.rollback()
            status, payload = await _replay_or_conflict(conn, user[0], "order", key, bhash)
            return _stored(status, payload)

        # promo resolve (locked row for race-safe cap counting)
        promo = None
        eligible = set(lines)
        if promo_upper:
            promo = await (
                await conn.execute(
                    "SELECT id, event_id, code, discount_type, discount_value, max_redemptions, ticket_type_ids, starts_at, ends_at, active FROM promo_codes WHERE event_id=%s AND code=%s FOR UPDATE",
                    (event_id, promo_upper),
                )
            ).fetchone()
            msg = {"error": {"code": "invalid_promo_code", "message": "Promo code not usable"}}
            if not promo:
                return _stored(400, msg)
            _pid, _eid, _code, _dt, _dv, _mx, _ttids, _ss, _se, _active = promo
            import json as _json
            allowed = set(_json.loads(_ttids) if isinstance(_ttids, str) else (_ttids or []))
            now = datetime.now(timezone.utc)
            if (not _active or (_ss and now < _ss) or (_se and now > _se)
                    or (allowed and not (allowed & set(lines)))):
                return _stored(400, msg)
            if allowed:
                eligible = allowed & set(lines)
            n = (await (
                await conn.execute("SELECT count(*) FROM promo_redemptions WHERE promo_id=%s", (_pid,))
            ).fetchone())[0]
            mine = (await (
                await conn.execute(
                    "SELECT 1 FROM promo_redemptions WHERE promo_id=%s AND user_id=%s", (_pid, user[0])
                )
            ).fetchone())
            if mine:
                return err(409, "promo_code_already_used", "Code already used")
            if _mx is not None and n >= _mx:
                return err(409, "promo_code_exhausted", "Code exhausted")

        now = datetime.now(timezone.utc)
        if now >= starts_at:
            return err(409, "sales_closed", "Sales closed")
        for ttid, r in tt_rows.items():
            ss, se = r[6], r[7]
            if (ss is not None and now < ss) or (se is not None and now > se):
                return err(409, "sales_closed", "Sales closed")

        # availability, all-or-nothing, under lock
        units = []  # (ttid, paid, fee, tax, seat)
        for ttid in sorted(lines):
            r = tt_rows[ttid]
            ent = lines[ttid]
            base, fee = r[3], r[8]
            disc_each = 0
            if promo and ttid in eligible:
                _dt, _dv = promo[3], promo[4]
                disc_each = (base * _dv) // 100 if _dt == "percent" else min(_dv, base)
            paid = base - disc_each
            tax = ((paid + fee) * bps + 5000) // 10000
            if r[9]:  # seated
                labels = await (
                    await conn.execute(
                        "SELECT label, label_lower FROM seats WHERE ticket_type_id=%s", (ttid,)
                    )
                ).fetchall()
                by_lower = {x[1]: x[0] for x in labels}
                held, sold = await _seat_sets(conn, ttid)
                for lb in ent["seats"]:
                    low = lb.lower()
                    if low not in by_lower:
                        return err(400, "validation_error", "Unknown seat")
                    if low in held or low in sold:
                        return err(409, "seat_unavailable", "Seat unavailable")
                    held.add(low)
                    units.append((ttid, tt_rows[ttid][3], paid, fee, tax, by_lower[low]))
            else:
                sold = (await (
                    await conn.execute(
                        "SELECT count(*) FROM tickets WHERE ticket_type_id=%s AND status != 'void'",
                        (ttid,),
                    )
                ).fetchone())[0]
                held = (await (
                    await conn.execute(
                        """SELECT coalesce(sum(oi.quantity),0) FROM order_items oi
                           JOIN orders o ON o.id = oi.order_id
                           WHERE oi.ticket_type_id=%s AND o.status='pending'""",
                        (ttid,),
                    )
                ).fetchone())[0]
                if r[4] - sold - held < ent["qty"]:
                    return err(409, "sold_out", "Not enough tickets")
                units.extend([(ttid, tt_rows[ttid][3], paid, fee, tax, None)] * ent["qty"])

        won = await (
            await conn.execute(
                "INSERT INTO idempotency_keys (user_id, scope, key, body_hash) VALUES (%s,'order',%s,%s) ON CONFLICT (user_id, scope, key) DO NOTHING RETURNING key",
                (user[0], key, bhash),
            )
        ).fetchone()
        if not won:
            await conn.rollback()
            status, payload = await _replay_or_conflict(conn, user[0], "order", key, bhash)
            return _stored(status, payload)

        subtotal = sum(u[1] for u in units)
        discount = sum((u[1] - u[2]) for u in units)
        fees = sum(u[3] for u in units)
        tax = sum(u[4] for u in units)
        total = subtotal - discount + fees + tax
        oid = new_id()
        if total == 0:
            expires = None
            status = "paid"
        else:
            expires = now + __import__("datetime").timedelta(seconds=config.ORDER_HOLD_SECONDS)
            status = "pending"
        await conn.execute(
            "INSERT INTO orders (id, event_id, org_id, user_id, total_cents, status, expires_at, promo_code) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (oid, event_id, org_id, user[0], total, status, expires, promo_upper),
        )
        by_type: dict = {}
        for (ttid, base, paid, fee, tx, _seat) in units:
            by_type.setdefault(ttid, []).append((paid, fee, tx))
        for ttid, lst in by_type.items():
            base = tt_rows[ttid][3]
            await conn.execute(
                """INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents,
                   price_paid_cents, fee_cents, tax_cents)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (oid, ttid, len(lst), base, lst[0][0], lst[0][1], lst[0][2]),
            )
        # seats per line
        for ttid in sorted(lines):
            ent = lines[ttid]
            if ent["seats"]:
                labels = await (
                    await conn.execute(
                        "SELECT label, label_lower FROM seats WHERE ticket_type_id=%s", (ttid,)
                    )
                ).fetchall()
                by_lower = {x[1]: x[0] for x in labels}
                for lb in ent["seats"]:
                    await conn.execute(
                        "INSERT INTO order_items_seats (order_id, ticket_type_id, seat_label, seat_lower) VALUES (%s,%s,%s,%s)",
                        (oid, ttid, by_lower[lb.lower()], lb.lower()),
                    )
        tickets = []
        if status == "paid":
            tickets = await _issue_tickets(
                conn, (oid, event_id, org_id, user[0], total, status, expires, None, now),
                units, user[1], user[2],
            )
        if promo:
            try:
                await conn.execute(
                    "INSERT INTO promo_redemptions (promo_id, user_id, order_id) VALUES (%s,%s,%s)",
                    (promo[0], user[0], oid),
                )
            except pg_errors.UniqueViolation:
                await conn.rollback()
                return err(409, "promo_code_already_used", "Code already used")
        o = await (
            await conn.execute(f"SELECT {ORDER_COLS} FROM orders WHERE id=%s", (oid,))
        ).fetchone()
        bundle = await _order_bundle(conn, o, user[1], False)
        resp_body = {"order": {k: v for k, v in bundle.items() if k != "tickets"}, "tickets": bundle["tickets"]}
        await conn.execute(
            "UPDATE idempotency_keys SET order_id=%s, status_code=201, response=%s WHERE user_id=%s AND scope='order' AND key=%s",
            (oid, json.dumps(resp_body), user[0], key),
        )
        await conn.commit()
        return _stored(201, resp_body)


@router.post("/api/orders/{order_id}/pay")
async def pay_order(order_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        o, role, e = await _load_order_visible(conn, order_id, user)
        if e:
            return e
        if o[3] != user[0]:
            return err(403, "forbidden", "Forbidden")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        card = body.get("card_number")
        if not isinstance(card, str) or (card != OK_CARD and card != DECLINED_CARD):
            return err(400, "invalid_card", "Bad card")
        o = await (
            await conn.execute(f"SELECT {ORDER_COLS} FROM orders WHERE id=%s FOR UPDATE", (order_id,))
        ).fetchone()
        o = await _expire_touch(conn, o)
        if o[5] != "pending":
            await conn.commit()
            return err(409, "invalid_order_state", "Not pending")
        if card == DECLINED_CARD:
            await conn.commit()
            return err(402, "payment_declined", "Declined")
        items = await _items_for(conn, order_id)
        units = []
        for it in items:
            ttid = it["ticket_type_id"]
            if "seats" in it:
                for lb in it["seats"]:
                    units.append((ttid, it["unit_price_cents"], it["price_paid_cents"], it["fee_cents"], it["tax_cents"], lb))
            else:
                units.extend([(ttid, it["unit_price_cents"], it["price_paid_cents"], it["fee_cents"], it["tax_cents"], None)] * it["quantity"])
        tickets = await _issue_tickets(conn, o, units, user[1], user[2])
        await conn.execute(
            "INSERT INTO ledger (id, org_id, order_id, type, amount_cents) VALUES (%s,%s,%s,'payment',%s)",
            (new_id(), o[2], order_id, o[4]),
        )
        await conn.execute("UPDATE orders SET status='paid', card_last4=%s WHERE id=%s", (card[-4:], order_id))
        o = await (
            await conn.execute(f"SELECT {ORDER_COLS} FROM orders WHERE id=%s", (order_id,))
        ).fetchone()
        bundle = await _order_bundle(conn, o, user[1], False)
        await enqueue_event(conn, o[2], "order.paid",
                            {"order": {k: v for k, v in bundle.items() if k != "tickets"}},
                            f"order.paid:{order_id}", o[1])
        await conn.commit()
        return {"order": {k: v for k, v in bundle.items() if k != "tickets"}, "tickets": bundle["tickets"]}


@router.post("/api/orders/{order_id}/cancel")
async def cancel_order(order_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        o, role, e = await _load_order_visible(conn, order_id, user)
        if e:
            return e
        if o[3] != user[0]:
            return err(403, "forbidden", "Forbidden")
        o = await (
            await conn.execute(f"SELECT {ORDER_COLS} FROM orders WHERE id=%s FOR UPDATE", (order_id,))
        ).fetchone()
        o = await _expire_touch(conn, o)
        if o[5] != "pending":
            await conn.commit()
            return err(409, "invalid_order_state", "Not pending")
        await conn.execute("UPDATE orders SET status='cancelled' WHERE id=%s", (order_id,))
        await _release_promo(conn, order_id)
        await promote_for_order(conn, order_id)
        await conn.commit()
        o = await (
            await conn.execute(f"SELECT {ORDER_COLS} FROM orders WHERE id=%s", (order_id,))
        ).fetchone()
        return {"order": await _order_bundle(conn, o, user[1], False)}


@router.get("/api/orders/{order_id}")
async def get_order(order_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        o, role, e = await _load_order_visible(conn, order_id, user)
        if e:
            return e
        if role == "staff":
            t = await (
                await conn.execute("SELECT team_id FROM events WHERE id=%s", (o[1],))
            ).fetchone()
            if t and not await covers_event(conn, user[0], o[2], t[0]):
                return err(404, "not_found", "Not found")
        o = await _expire_touch(conn, o)
        await conn.commit()
        staff = role is not None
        bundle = await _order_bundle(conn, o, user[1], staff)
        return {"order": {k: v for k, v in bundle.items() if k != "tickets"}, "tickets": bundle["tickets"]}


def _page_params(params) -> tuple | JSONResponse:
    try:
        limit = parse_limit(int(params["limit"]) if "limit" in params else None)
    except (ValueError, TypeError):
        return err(400, "validation_error", "Invalid limit")
    try:
        cur = decode_cursor(params["cursor"]) if "cursor" in params else (None, None)
    except ValueError:
        return err(400, "validation_error", "Invalid cursor")
    return limit, cur


@router.get("/api/me/orders")
async def my_orders(request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        p = _page_params(request.query_params)
        if not isinstance(p, tuple):
            return p
        limit, (cur_c, cur_i) = p
        q = f"SELECT {ORDER_COLS} FROM orders WHERE user_id=%s"
        args: list = [user[0]]
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = await _page_bundles(conn, [r for r in rows[:limit]], user[1], False)
        nxt = encode_cursor(rows[limit][8].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.get("/api/me/tickets")
async def my_tickets(request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        p = _page_params(request.query_params)
        if not isinstance(p, tuple):
            return p
        limit, (cur_c, cur_i) = p
        q = f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                JOIN ticket_types tt ON tt.id = t.ticket_type_id
                WHERE lower(t.holder_email) = lower(%s)"""
        args: list = [user[1]]
        if cur_c:
            q += " AND (t.created_at, t.id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY t.created_at ASC, t.id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [_ticket_dict(r[:16], r[16]) for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][11].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.get("/api/orgs/{org_id}/orders")
async def org_orders(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if not await org_exists(conn, org_id):
            return err(404, "not_found", "Not found")
        my_role = await membership(conn, org_id, user[0])
        if my_role is None:
            return err(404, "not_found", "Not found")
        p = _page_params(request.query_params)
        if not isinstance(p, tuple):
            return p
        limit, (cur_c, cur_i) = p
        team_filter, targs = "", []
        if my_role == "staff":
            from .core_teams import subtree_ids as _sub, user_teams as _ut

            covered: set = set()
            for tid, _r in await _ut(conn, org_id, user[0]):
                covered |= await _sub(conn, tid)
            if covered:
                team_filter = " AND (e.team_id IS NULL OR e.team_id = ANY(%s))"
                targs.append(list(covered))
        q = f"""SELECT {', '.join('o.' + c for c in ORDER_COLS.split(', '))}
                FROM orders o JOIN events e ON e.id = o.event_id
                WHERE o.org_id=%s{team_filter}"""
        args: list = [org_id] + targs
        if cur_c:
            q += " AND (o.created_at, o.id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY o.created_at ASC, o.id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = await _page_bundles(conn, [r[:9] for r in rows[:limit]], user[1], True)
        nxt = encode_cursor(rows[limit][8].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}
