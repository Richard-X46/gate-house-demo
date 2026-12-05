"""Waitlist routes + auto-promotion used by release paths (cancel/expiry/refund)."""
from datetime import datetime, timezone

from fastapi import APIRouter, Request

from . import core_config as config
from .core_auth import auth_user, membership, new_id, org_exists
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .core_teams import covers_event
from .db import get_pool
from .routes_events import _all_labels, _has_table, _remaining, _seat_sets
from .routes_webhooks import enqueue_event as _enqueue

router = APIRouter()

TT_COLS = "id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, created_at, fee_cents, seated"


async def _team_gate(conn, event_id: str, user_id: str):
    """404 for teamed staff on uncovered events; None otherwise. Attendees pass."""
    ev = await (
        await conn.execute("SELECT org_id, team_id FROM events WHERE id=%s", (event_id,))
    ).fetchone()
    if not ev:
        return None
    role = await membership(conn, ev[0], user_id)
    if role == "staff" and not await _covers(conn, user_id, ev[0], ev[1]):
        return err(404, "not_found", "Not found")
    return None


async def promote_if_any(conn, tt_row, event_id: str, org_id: str, starts_at, bps: int = 0) -> None:
    """Promote head-of-line while inventory is free. No-op when tables/code missing."""
    ttid = tt_row[0]
    await conn.execute("SELECT 1 FROM ticket_types WHERE id=%s FOR UPDATE", (ttid,))
    for _ in range(1000):  # bounded; one pop per iteration
        if datetime.now(timezone.utc) >= starts_at:
            return
        head = await (await conn.execute(
                "SELECT user_id, created_at FROM waitlist WHERE ticket_type_id=%s ORDER BY created_at ASC, user_id ASC LIMIT 1",
                (ttid,),
            )).fetchone()
        if not head:
            return
        if await _remaining(conn, tt_row) <= 0:
            return
        gone = await (await conn.execute(
                "DELETE FROM waitlist WHERE ticket_type_id=%s AND user_id=%s RETURNING user_id",
                (ttid, head[0]),
            )).fetchone()
        if not gone:
            return  # lost a race for the head; stop, don't double-promote
        # build the 1-ticket order (total 0 -> paid, like any free order)
        price, fee = tt_row[3], tt_row[9]
        tax = ((price + fee) * bps + 5000) // 10000
        total = price + fee + tax
        oid = new_id()
        status = "paid" if total == 0 else "pending"
        expires = None
        if status == "pending":
            expires = datetime.now(timezone.utc) + __import__("datetime").timedelta(
                seconds=config.ORDER_HOLD_SECONDS
            )
        await conn.execute(
            "INSERT INTO orders (id, event_id, org_id, user_id, total_cents, status, expires_at, promo_code) VALUES (%s,%s,%s,%s,%s,%s,%s,NULL)",
            (oid, event_id, org_id, head[0], total, status, expires),
        )
        seat_label = None
        if tt_row[10]:  # seated: take first free seat
            labels = await _all_labels(conn, ttid)
            held, sold = await _seat_sets(conn, ttid)
            for lb in labels:
                if lb.lower() not in held and lb.lower() not in sold:
                    seat_label = lb
                    break
            if seat_label is None:
                return  # no free seat right now; skip promotion without touching caller tx
            await conn.execute(
                "INSERT INTO order_items_seats (order_id, ticket_type_id, seat_label, seat_lower) VALUES (%s,%s,%s,%s)",
                (oid, ttid, seat_label, seat_label.lower()),
            )
        await conn.execute(
            """INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents,
               price_paid_cents, fee_cents, tax_cents) VALUES (%s,%s,1,%s,%s,%s,%s)""",
            (oid, ttid, price, price, fee, tax),
        )
        try:
            await _enqueue(conn, org_id, "waitlist.promoted",
                           {"order": {"id": oid, "event_id": event_id, "org_id": org_id,
                                      "user_id": head[0], "total_cents": total, "status": status,
                                      "expires_at": expires.isoformat().replace("+00:00", "Z") if expires else None}},
                           f"waitlist.promoted:{oid}", event_id)
        except Exception:
            await conn.rollback()
            raise
        if status == "paid":
            urow = await (await conn.execute(
                    "SELECT id, email, name, created_at FROM users WHERE id=%s", (head[0],)
                )).fetchone()
            email = urow[1] if urow else ""
            name = urow[2] if urow else ""
            import secrets as _secrets

            tid = new_id()
            await conn.execute(
                """INSERT INTO tickets (id, order_id, ticket_type_id, event_id, org_id,
                   holder_email, holder_name, code, price_cents, price_paid_cents,
                   fee_cents, tax_cents, seat)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (tid, oid, ttid, event_id, org_id, email, name, _secrets.token_hex(24),
                 price, price, fee, tax, seat_label),
            )
        # loop: next head only if inventory still free (pending holds consume it)


async def promote_for_order(conn, order_id: str) -> None:
    """Release hook: promote waitlist heads for every type in a freed order."""
    o = await (await conn.execute("SELECT event_id, org_id FROM orders WHERE id=%s", (order_id,))).fetchone()
    if not o:
        return
    ev = await (await conn.execute(
            "SELECT id, org_id, starts_at, tax_rate_bps FROM events WHERE id=%s", (o[0],)
        )).fetchone()
    if not ev:
        return
    tts = await (await conn.execute(
            "SELECT DISTINCT ticket_type_id FROM order_items WHERE order_id=%s", (order_id,)
        )).fetchall()
    for (ttid,) in tts:
        tt = await (await conn.execute(
                f"SELECT {TT_COLS} FROM ticket_types WHERE id=%s", (ttid,)
            )).fetchone()
        if tt:
            await promote_if_any(conn, tt, ev[0], ev[1], ev[2], ev[3] or 0)


async def _position(conn, tt_id: str, user_id: str) -> int | None:
    mine = await (await conn.execute(
            "SELECT created_at FROM waitlist WHERE ticket_type_id=%s AND user_id=%s",
            (tt_id, user_id),
        )).fetchone()
    if not mine:
        return None
    n = await (await conn.execute(
            "SELECT count(*) FROM waitlist WHERE ticket_type_id=%s AND (created_at, user_id) <= (%s, %s)",
            (tt_id, mine[0], user_id),
        )).fetchone()
    return n[0]


@router.post("/api/events/{event_id}/ticket-types/{tt_id}/waitlist", status_code=201)
async def join(event_id: str, tt_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        ev = await (await conn.execute(
                "SELECT id, org_id, title, description, timezone, starts_at_local, ends_at_local, starts_at, ends_at, status FROM events WHERE id=%s",
                (event_id,),
            )).fetchone()
        if not ev or ev[9] != "published":
            return err(404, "not_found", "Not found")
        g = await _team_gate(conn, event_id, user[0])
        if g:
            return g
        if datetime.now(timezone.utc) >= ev[8]:
            return err(409, "sales_closed", "Sales closed")
        tt = await (await conn.execute(
                f"SELECT {TT_COLS} FROM ticket_types WHERE id=%s AND event_id=%s", (tt_id, event_id)
            )).fetchone()
        if not tt:
            return err(404, "not_found", "Not found")
        if await _remaining(conn, tt) > 0:
            return err(409, "not_sold_out", "Tickets available")
        dup = await (await conn.execute(
                "SELECT 1 FROM waitlist WHERE ticket_type_id=%s AND user_id=%s", (tt_id, user[0])
            )).fetchone()
        if dup:
            return err(409, "already_on_waitlist", "Already on waitlist")
        await conn.execute(
            "INSERT INTO waitlist (ticket_type_id, user_id) VALUES (%s,%s)", (tt_id, user[0])
        )
        await conn.commit()
        return {"position": await _position(conn, tt_id, user[0])}


@router.delete("/api/events/{event_id}/ticket-types/{tt_id}/waitlist", status_code=204)
async def leave(event_id: str, tt_id: str, request: Request):
    from fastapi.responses import Response

    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        g = await _team_gate(conn, event_id, user[0])
        if g:
            return g
        n = await (await conn.execute(
                "DELETE FROM waitlist WHERE ticket_type_id=%s AND user_id=%s RETURNING 1",
                (tt_id, user[0]),
            )).fetchone()
        # verify event/type exist for correct 404s
        ev = await (await conn.execute("SELECT 1 FROM events WHERE id=%s", (event_id,))).fetchone()
        tt = await (await conn.execute(
                "SELECT 1 FROM ticket_types WHERE id=%s AND event_id=%s", (tt_id, event_id)
            )).fetchone()
        if not ev or not tt:
            await conn.rollback()
            return err(404, "not_found", "Not found")
        if not n:
            await conn.rollback()
            return err(404, "not_found", "Not found")
        await conn.commit()
        return Response(status_code=204)


@router.get("/api/events/{event_id}/ticket-types/{tt_id}/waitlist/me")
async def my_position(event_id: str, tt_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        ev = await (await conn.execute("SELECT 1 FROM events WHERE id=%s", (event_id,))).fetchone()
        tt = await (await conn.execute(
                "SELECT 1 FROM ticket_types WHERE id=%s AND event_id=%s", (tt_id, event_id)
            )).fetchone()
        if not ev or not tt:
            return err(404, "not_found", "Not found")
        g = await _team_gate(conn, event_id, user[0])
        if g:
            return g
        pos = await _position(conn, tt_id, user[0])
        if pos is None:
            return err(404, "not_found", "Not found")
        return {"position": pos}
