from fastapi import APIRouter, Request

from .core_auth import auth_user, membership, new_id, org_exists, utc_z
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .core_teams import covers_event, leads_event, team_in_org
from .core_time import (
    BadLocalTime,
    BadZone,
    InvalidLocalTime,
    ensure_zone,
    parse_utc_nullable,
    parse_wall_to_utc,
)
from .db import get_pool

router = APIRouter()

STATUSES = ("draft", "published", "cancelled")


async def _has_table(conn, table: str) -> bool:
    row = await (await conn.execute("SELECT to_regclass(%s)", (f"public.{table}",))).fetchone()
    return row[0] is not None


async def _member_role(conn, org_id: str, user_id: str):
    if not await org_exists(conn, org_id):
        return None
    return await membership(conn, org_id, user_id)


async def _team_filter(conn, org_id: str, user_id: str, role: str | None) -> tuple[str, list]:
    """SQL fragment limiting to covered events for teamed staff."""
    if role != "staff":
        return "", []
    from .core_teams import subtree_ids as _sub, user_teams as _ut

    covered: set = set()
    for tid, _r in await _ut(conn, org_id, user_id):
        covered |= await _sub(conn, tid)
    if not covered:
        return "", []
    return " AND (team_id IS NULL OR team_id = ANY(%s))", [list(covered)]


async def _hidden(conn, org_id: str, team_id: str | None, user_id: str, role: str | None) -> bool:
    return role == "staff" and not await covers_event(conn, user_id, org_id, team_id)


async def _seat_sets(conn, tt_id: str) -> tuple[set, set]:
    """(held_lower, sold_lower) labels for a seated type."""
    held, sold = set(), set()
    if await _has_table(conn, "order_items_seats"):
        rows = await (
            await conn.execute(
                """SELECT s.seat_lower FROM order_items_seats s
                   JOIN orders o ON o.id = s.order_id
                   WHERE s.ticket_type_id = %s AND o.status = 'pending'""",
                (tt_id,),
            )
        ).fetchall()
        held = {r[0] for r in rows}
    rows = await (
        await conn.execute(
            "SELECT seat FROM tickets WHERE ticket_type_id = %s AND status != 'void' AND seat IS NOT NULL",
            (tt_id,),
        )
    ).fetchall()
    sold = {r[0].lower() for r in rows}
    return held, sold


async def _all_labels(conn, tt_id: str) -> list:
    rows = await (
        await conn.execute(
            "SELECT label FROM seats WHERE ticket_type_id = %s ORDER BY created_at ASC, label_lower ASC",
            (tt_id,),
        )
    ).fetchall()
    return [r[0] for r in rows]


async def _remaining(conn, tt_row) -> int:
    tt_id, qty, seated = tt_row[0], tt_row[4], tt_row[10]
    if seated:
        labels = await _all_labels(conn, tt_id)
        held, sold = await _seat_sets(conn, tt_id)
        return sum(1 for lb in labels if lb.lower() not in held and lb.lower() not in sold)
    if not await _has_table(conn, "tickets"):
        return qty
    sold = (
        await (
            await conn.execute(
                "SELECT count(*) FROM tickets WHERE ticket_type_id = %s AND status != 'void'",
                (tt_id,),
            )
        ).fetchone()
    )[0]
    held = 0
    if await _has_table(conn, "order_items"):
        r = await (
            await conn.execute(
                """SELECT coalesce(sum(oi.quantity), 0) FROM order_items oi
                   JOIN orders o ON o.id = oi.order_id
                   WHERE oi.ticket_type_id = %s AND o.status = 'pending'""",
                (tt_id,),
            )
        ).fetchone()
        held = r[0] or 0
    return qty - sold - held


async def _sold_held(conn, tt_row) -> int:
    """Tickets sold or held (for quantity_below_sold). 0 when commerce tables absent."""
    tt_id, qty, seated = tt_row[0], tt_row[4], tt_row[10]
    if seated:
        labels = await _all_labels(conn, tt_id)
        held, sold = await _seat_sets(conn, tt_id)
        return sum(1 for lb in labels if lb.lower() in held or lb.lower() in sold)
    if not await _has_table(conn, "tickets"):
        return 0
    sold = (
        await (
            await conn.execute(
                "SELECT count(*) FROM tickets WHERE ticket_type_id = %s AND status != 'void'",
                (tt_id,),
            )
        ).fetchone()
    )[0]
    held = 0
    if await _has_table(conn, "order_items"):
        r = await (
            await conn.execute(
                """SELECT coalesce(sum(oi.quantity), 0) FROM order_items oi
                   JOIN orders o ON o.id = oi.order_id
                   WHERE oi.ticket_type_id = %s AND o.status = 'pending'""",
                (tt_id,),
            )
        ).fetchone()
        held = r[0] or 0
    return sold + held


def _tt_dict(row, remaining: int) -> dict:
    tid, eid, name, price, qty, mx, ss, se, created, fee, seated = row
    return {
        "id": tid,
        "event_id": eid,
        "name": name,
        "price_cents": price,
        "quantity": qty,
        "max_per_order": mx,
        "sales_start": utc_z(ss) if ss else None,
        "sales_end": utc_z(se) if se else None,
        "remaining": remaining,
        "fee_cents": fee,
        "seated": bool(seated),
        "created_at": utc_z(created),
    }


async def _tt_with_remaining(conn, row) -> dict:
    return _tt_dict(row, await _remaining(conn, row))


def _event_dict(row) -> dict:
    (eid, org, title, desc, tz, sl, el, su, eu, status, has_cover, team, created, tax) = row
    return {
        "id": eid,
        "org_id": org,
        "title": title,
        "description": desc,
        "timezone": tz,
        "starts_at_local": sl,
        "ends_at_local": el,
        "starts_at": utc_z(su),
        "ends_at": utc_z(eu),
        "status": status,
        "cover_url": f"/api/events/{eid}/cover" if has_cover else None,
        "team_id": team,
        "tax_rate_bps": tax or 0,
        "created_at": utc_z(created),
    }


EVENT_COLS = "id, org_id, title, description, timezone, starts_at_local, ends_at_local, starts_at, ends_at, status, (cover_mime IS NOT NULL), team_id, created_at, tax_rate_bps"
TT_COLS = "id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, created_at, fee_cents, seated"


async def _get_event(conn, org_id: str, event_id: str):
    return (
        await (
            await conn.execute(
                f"SELECT {EVENT_COLS} FROM events WHERE id = %s AND org_id = %s",
                (event_id, org_id),
            )
        ).fetchone()
    )


async def _types_for(conn, event_id: str) -> list:
    rows = await (
        await conn.execute(
            f"SELECT {TT_COLS} FROM ticket_types WHERE event_id = %s ORDER BY created_at ASC, id ASC",
            (event_id,),
        )
    ).fetchall()
    return [await _tt_with_remaining(conn, r) for r in rows]


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


# ---------- org-scoped ----------


@router.post("/api/orgs/{org_id}/events", status_code=201)
async def create_event(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        title = (body.get("title") or "").strip() if isinstance(body.get("title"), str) else ""
        desc = body.get("description") or ""
        tzname = body.get("timezone") or ""
        sl = body.get("starts_at_local") or ""
        el = body.get("ends_at_local") or ""
        team_id = body.get("team_id")
        if not title or not isinstance(desc, str):
            return err(400, "validation_error", "Title/description required")
        if team_id is not None and not isinstance(team_id, str):
            return err(400, "validation_error", "Invalid team_id")
        if team_id is not None:
            if not await team_in_org(conn, org_id, team_id):
                return err(404, "not_found", "Not found")
            if role == "staff" and not await covers_event(conn, user[0], org_id, team_id):
                return err(403, "forbidden", "Forbidden")
        tax = body.get("tax_rate_bps", 0)
        if not _is_int(tax) or not (0 <= tax <= 2500):
            return err(400, "validation_error", "Invalid tax_rate_bps")
        try:
            tz = ensure_zone(tzname)
        except BadZone:
            return err(400, "validation_error", "Unknown timezone")
        try:
            su = parse_wall_to_utc(tz, sl)
            eu = parse_wall_to_utc(tz, el)
        except InvalidLocalTime:
            return err(400, "invalid_local_time", "Local time does not exist")
        except BadLocalTime:
            return err(400, "validation_error", "Invalid local time")
        if eu <= su:
            return err(400, "validation_error", "ends_at must be after starts_at")
        eid = new_id()
        await conn.execute(
            """INSERT INTO events (id, org_id, title, description, timezone, starts_at_local,
               ends_at_local, starts_at, ends_at, status, team_id, tax_rate_bps)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s, %s)""",
            (eid, org_id, title, desc, tzname, sl, el, su, eu, team_id, tax),
        )
        await conn.commit()
        row = await (
            await conn.execute(f"SELECT {EVENT_COLS} FROM events WHERE id = %s", (eid,))
        ).fetchone()
        return {"event": _event_dict(row)}


@router.get("/api/orgs/{org_id}/events")
async def list_org_events(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        role = await _member_role(conn, org_id, user[0])
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        try:
            cur_c, cur_i = (
                decode_cursor(request.query_params["cursor"])
                if "cursor" in request.query_params
                else (None, None)
            )
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")
        tf, ta = await _team_filter(conn, org_id, user[0], role)
        q = f"SELECT {EVENT_COLS} FROM events WHERE org_id = %s{tf}"
        args: list = [org_id] + ta
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [_event_dict(r) for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][12].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.get("/api/orgs/{org_id}/events/{event_id}")
async def get_org_event(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        return {"event": _event_dict(row), "ticket_types": await _types_for(conn, event_id)}


@router.patch("/api/orgs/{org_id}/events/{event_id}")
async def patch_event(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        title, desc, tzname, sl, el = row[2], row[3], row[4], row[5], row[6]
        if "title" in body:
            if not isinstance(body["title"], str) or not body["title"].strip():
                return err(400, "validation_error", "Invalid title")
            title = body["title"].strip()
        if "description" in body:
            if not isinstance(body["description"], str):
                return err(400, "validation_error", "Invalid description")
            desc = body["description"]
        if "timezone" in body:
            tzname = body["timezone"] or ""
        if "starts_at_local" in body:
            sl = body["starts_at_local"] or ""
        if "ends_at_local" in body:
            el = body["ends_at_local"] or ""
        team_id = row[11]
        if "team_id" in body:
            if body["team_id"] is not None and not isinstance(body["team_id"], str):
                return err(400, "validation_error", "Invalid team_id")
            if body["team_id"] != row[11]:
                if body["team_id"] is not None and not await team_in_org(conn, org_id, body["team_id"]):
                    return err(404, "not_found", "Not found")
                if role != "owner":
                    if body["team_id"] is None:
                        return err(403, "forbidden", "Forbidden")
                    if not await leads_event(conn, user[0], org_id, row[11]):
                        return err(403, "forbidden", "Forbidden")
                    if not await leads_event(conn, user[0], org_id, body["team_id"]):
                        return err(403, "forbidden", "Forbidden")
            team_id = body["team_id"]
        tax = row[13] or 0
        if "tax_rate_bps" in body:
            tax = body["tax_rate_bps"]
            if not _is_int(tax) or not (0 <= tax <= 2500):
                return err(400, "validation_error", "Invalid tax_rate_bps")
        try:
            tz = ensure_zone(tzname)
        except BadZone:
            return err(400, "validation_error", "Unknown timezone")
        try:
            su = parse_wall_to_utc(tz, sl)
            eu = parse_wall_to_utc(tz, el)
        except InvalidLocalTime:
            return err(400, "invalid_local_time", "Local time does not exist")
        except BadLocalTime:
            return err(400, "validation_error", "Invalid local time")
        if eu <= su:
            return err(400, "validation_error", "ends_at must be after starts_at")
        if row[9] == "cancelled":
            return err(409, "event_cancelled", "Event cancelled")
        cur = await conn.execute(
            """UPDATE events SET title=%s, description=%s, timezone=%s, starts_at_local=%s,
               ends_at_local=%s, starts_at=%s, ends_at=%s, team_id=%s, tax_rate_bps=%s
               WHERE id=%s AND status != 'cancelled'""",
            (title, desc, tzname, sl, el, su, eu, team_id, tax, event_id),
        )
        if cur.rowcount == 0:
            await conn.rollback()
            return err(409, "event_cancelled", "Event cancelled")
        await conn.commit()
        row = await (
            await conn.execute(f"SELECT {EVENT_COLS} FROM events WHERE id = %s", (event_id,))
        ).fetchone()
        return {"event": _event_dict(row)}


@router.post("/api/orgs/{org_id}/events/{event_id}/publish")
async def publish_event(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        role = await _member_role(conn, org_id, user[0])
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        if row[9] == "cancelled":
            return err(409, "event_cancelled", "Event cancelled")
        if row[9] == "published":
            return {"event": _event_dict(row)}
        n = (
            await (
                await conn.execute(
                    "SELECT count(*) FROM ticket_types WHERE event_id = %s", (event_id,)
                )
            ).fetchone()
        )[0]
        if n == 0:
            return err(409, "no_ticket_types", "Add a ticket type first")
        await conn.execute("UPDATE events SET status='published' WHERE id=%s", (event_id,))
        await conn.commit()
        row = await (
            await conn.execute(f"SELECT {EVENT_COLS} FROM events WHERE id = %s", (event_id,))
        ).fetchone()
        return {"event": _event_dict(row)}


@router.post("/api/orgs/{org_id}/events/{event_id}/cancel")
async def cancel_event(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        row = await (
            await conn.execute(f"SELECT {EVENT_COLS} FROM events WHERE id=%s AND org_id=%s FOR UPDATE", (event_id, org_id))
        ).fetchone()
        if not row:
            return err(404, "not_found", "Not found")
        if await _hidden(conn, org_id, row[11], user[0], role):
            await conn.rollback()
            return err(404, "not_found", "Not found")
        if role != "owner":
            await conn.rollback()
            return err(403, "forbidden", "Forbidden")
        if row[9] == "cancelled":
            await conn.rollback()
            return err(409, "event_cancelled", "Event cancelled")
        if await _has_table(conn, "tickets"):
            # void every non-void ticket of this event; refund the paid ones (fees included on cancel)
            voided = await (
                await conn.execute(
                    """UPDATE tickets t SET status='void',
                           refunded_cents = t.price_paid_cents + t.fee_cents + t.tax_cents
                       FROM ticket_types tt
                       WHERE t.ticket_type_id = tt.id AND tt.event_id = %s AND t.status != 'void'
                       RETURNING t.order_id, t.price_paid_cents + t.fee_cents + t.tax_cents""",
                    (event_id,),
                )
            ).fetchall()
            if await _has_table(conn, "orders") and voided:
                by_order: dict = {}
                for oid, back in voided:
                    if oid is None:
                        continue  # comp/import tickets: no order, no ledger
                    by_order.setdefault(oid, 0)
                    by_order[oid] += back or 0
                from .routes_webhooks import enqueue_event as _enqueue

                for oid, amount in by_order.items():
                    if amount > 0 and await _has_table(conn, "ledger"):
                        await conn.execute(
                            "INSERT INTO ledger (id, org_id, order_id, type, amount_cents) VALUES (%s, %s, %s, 'refund', %s)",
                            (new_id(), org_id, oid, amount),
                        )
                    await conn.execute(
                        "UPDATE orders SET status='refunded' WHERE id=%s AND status IN ('paid','partially_refunded')",
                        (oid,),
                    )
                    if await _has_table(conn, "promo_redemptions"):
                        await conn.execute("DELETE FROM promo_redemptions WHERE order_id=%s", (oid,))
                    o = await (
                        await conn.execute(
                            "SELECT id, event_id, org_id, user_id, total_cents, status, expires_at, card_last4, created_at FROM orders WHERE id=%s",
                            (oid,),
                        )
                    ).fetchone()
                    if o:
                        from .core_auth import utc_z as _uz

                        await _enqueue(conn, org_id, "order.refunded",
                                       {"order": {"id": o[0], "event_id": o[1], "org_id": o[2],
                                                  "user_id": o[3], "total_cents": o[4], "status": o[5],
                                                  "expires_at": _uz(o[6]) if o[6] else None,
                                                  "card_last4": o[7],
                                                  "created_at": _uz(o[8])}},
                                       f"order.refunded:{oid}:cancel", event_id)
                pend = await (
                    await conn.execute(
                        "UPDATE orders SET status='cancelled' WHERE event_id=%s AND status='pending' RETURNING id",
                        (event_id,),
                    )
                ).fetchall()
                if pend and await _has_table(conn, "promo_redemptions"):
                    for (pid_,) in pend:
                        await conn.execute("DELETE FROM promo_redemptions WHERE order_id=%s", (pid_,))
            if await _has_table(conn, "waitlist"):
                await conn.execute(
                    """DELETE FROM waitlist w USING ticket_types tt
                       WHERE w.ticket_type_id = tt.id AND tt.event_id = %s""",
                    (event_id,),
                )
        await conn.execute("UPDATE events SET status='cancelled' WHERE id=%s", (event_id,))
        from .routes_webhooks import enqueue_event as _enqueue2

        row2 = await (
            await conn.execute(f"SELECT {EVENT_COLS} FROM events WHERE id=%s", (event_id,))
        ).fetchone()
        if row2:
            try:
                await _enqueue2(conn, org_id, "event.cancelled",
                                {"event": _event_dict(row2)}, f"event.cancelled:{event_id}", event_id)
            except Exception:
                await conn.rollback()
                raise
        await conn.commit()
        row = await (
            await conn.execute(f"SELECT {EVENT_COLS} FROM events WHERE id = %s", (event_id,))
        ).fetchone()
        return {"event": _event_dict(row)}


def _validate_tt(body: dict, partial: bool):
    """Returns (fields, error). fields keys: name, price_cents, quantity, max_per_order, sales_start, sales_end."""
    out = {}
    if not partial or "name" in body:
        if not isinstance(body.get("name"), str) or not body["name"].strip():
            return None, err(400, "validation_error", "Invalid name")
        out["name"] = body["name"].strip()
    if not partial or "price_cents" in body:
        if not _is_int(body.get("price_cents")) or not (0 <= body["price_cents"] <= 100_000_000):
            return None, err(400, "validation_error", "Invalid price_cents")
        out["price_cents"] = body["price_cents"]
    if (not partial and "seats" not in body) or "quantity" in body:
        if not _is_int(body.get("quantity")) or not (1 <= body["quantity"] <= 1_000_000):
            return None, err(400, "validation_error", "Invalid quantity")
        out["quantity"] = body["quantity"]
    if "max_per_order" in body or not partial:
        mx = body.get("max_per_order", 10)
        if not _is_int(mx) or not (1 <= mx <= 1000):
            return None, err(400, "validation_error", "Invalid max_per_order")
        out["max_per_order"] = mx
    if "fee_cents" in body or not partial:
        fee = body.get("fee_cents", 0)
        if not _is_int(fee) or not (0 <= fee <= 100_000_000):
            return None, err(400, "validation_error", "Invalid fee_cents")
        out["fee_cents"] = fee
    for key in ("sales_start", "sales_end"):
        if key in body:
            try:
                out[key] = parse_utc_nullable(body[key])
            except BadLocalTime:
                return None, err(400, "validation_error", f"Invalid {key}")
    return out, None


@router.post("/api/orgs/{org_id}/events/{event_id}/ticket-types", status_code=201)
async def create_tt(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        fields, e = _validate_tt(body, partial=False)
        if e:
            return e
        if row[9] == "cancelled":
            return err(409, "event_cancelled", "Event cancelled")
        has_seats = "seats" in body
        has_qty = "quantity" in body
        if (has_seats and has_qty) or (not has_seats and not has_qty):
            return err(400, "validation_error", "Provide seats or quantity, not both/neither")
        seats, seated = None, False
        if has_seats:
            import re as _re
            raw = body["seats"]
            if not isinstance(raw, list) or not (1 <= len(raw) <= 5000):
                return err(400, "validation_error", "Invalid seats")
            seen = set()
            seats = []
            for lb in raw:
                if not isinstance(lb, str) or not _re.match(r"^[A-Za-z0-9-]{1,10}$", lb):
                    return err(400, "validation_error", "Invalid seat label")
                if lb.lower() in seen:
                    return err(400, "validation_error", "Duplicate seat label")
                seen.add(lb.lower())
                seats.append(lb)
            fields["quantity"] = len(seats)
            seated = True
        tid = new_id()
        await conn.execute(
            """INSERT INTO ticket_types (id, event_id, name, price_cents, quantity,
               max_per_order, sales_start, sales_end, fee_cents, seated)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (tid, event_id, fields["name"], fields["price_cents"], fields["quantity"],
             fields["max_per_order"], fields.get("sales_start"), fields.get("sales_end"),
             fields["fee_cents"], seated),
        )
        if seats:
            for lb in seats:
                await conn.execute(
                    "INSERT INTO seats (ticket_type_id, label, label_lower) VALUES (%s, %s, %s)",
                    (tid, lb, lb.lower()),
                )
        await conn.commit()
        trow = await (
            await conn.execute(f"SELECT {TT_COLS} FROM ticket_types WHERE id=%s", (tid,))
        ).fetchone()
        return {"ticket_type": await _tt_with_remaining(conn, trow)}


@router.patch("/api/orgs/{org_id}/events/{event_id}/ticket-types/{tt_id}")
async def patch_tt(org_id: str, event_id: str, tt_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        trow = await (
            await conn.execute(
                f"SELECT {TT_COLS} FROM ticket_types WHERE id=%s AND event_id=%s", (tt_id, event_id)
            )
        ).fetchone()
        if not trow:
            return err(404, "not_found", "Not found")
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        fields, e = _validate_tt(body, partial=True)
        if e:
            return e
        if row[9] == "cancelled":
            return err(409, "event_cancelled", "Event cancelled")
        if trow[10] and ("seats" in body or "quantity" in body):
            return err(400, "validation_error", "Seated types are immutable in size")
        if "quantity" in fields:
            if fields["quantity"] < await _sold_held(conn, trow):
                return err(409, "quantity_below_sold", "Below sold+held")
        sets, args = [], []
        for col in ("name", "price_cents", "quantity", "max_per_order", "sales_start", "sales_end", "fee_cents"):
            if col in fields:
                sets.append(f"{col}=%s")
                args.append(fields[col])
        if sets:
            args.append(tt_id)
            await conn.execute(f"UPDATE ticket_types SET {', '.join(sets)} WHERE id=%s", tuple(args))
            await conn.commit()
        trow = await (
            await conn.execute(f"SELECT {TT_COLS} FROM ticket_types WHERE id=%s", (tt_id,))
        ).fetchone()
        return {"ticket_type": await _tt_with_remaining(conn, trow)}


@router.get("/api/events/{event_id}/ticket-types/{tt_id}/seats")
async def seat_map(event_id: str, tt_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        ev = await (
            await conn.execute(
                "SELECT id FROM events WHERE id=%s AND status='published'", (event_id,)
            )
        ).fetchone()
        if not ev:
            return err(404, "not_found", "Not found")
        tt = await (
            await conn.execute(
                "SELECT id, seated FROM ticket_types WHERE id=%s AND event_id=%s", (tt_id, event_id)
            )
        ).fetchone()
        if not tt:
            return err(404, "not_found", "Not found")
        if not tt[1]:
            return {"items": [], "next_cursor": None}
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        try:
            cur_c, cur_i = (
                decode_cursor(request.query_params["cursor"])
                if "cursor" in request.query_params
                else (None, None)
            )
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")
        labels = await _all_labels(conn, tt_id)
        held, sold = await _seat_sets(conn, tt_id)
        items = [
            {"label": lb, "status": "sold" if lb.lower() in sold else ("held" if lb.lower() in held else "available")}
            for lb in labels
        ]
        start = 0
        if cur_c:
            for i, it in enumerate(items):
                if it["label"] == cur_i:
                    start = i + 1
                    break
            else:
                return err(400, "validation_error", "Invalid cursor")
        page = items[start : start + limit]
        nxt = encode_cursor(items[start + limit - 1]["label"] + "|s", page[-1]["label"]) if len(items) > start + limit and page else None
        return {"items": page, "next_cursor": nxt}


# ---------- covers ----------


@router.put("/api/orgs/{org_id}/events/{event_id}/cover")
async def put_cover(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        role = await _member_role(conn, org_id, user[0])
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        try:
            form = await request.form()
        except Exception:
            return err(400, "validation_error", "Invalid form")
        up = form.get("file")
        if up is None:
            return err(400, "validation_error", "file required")
        raw = await up.read()
        if len(raw) > 5_242_880:
            return err(413, "payload_too_large", "File too large")
        from .files import sniff_cover as _sniff

        mime = _sniff(raw)
        if mime is None:
            return err(400, "unsupported_media_type", "PNG or JPEG only")
        await conn.execute(
            "UPDATE events SET cover_data=%s, cover_mime=%s WHERE id=%s", (raw, mime, event_id)
        )
        await conn.commit()
        return {"cover_url": f"/api/events/{event_id}/cover"}


@router.get("/api/events/{event_id}/cover")
async def get_cover(event_id: str):
    from fastapi.responses import Response as _Response

    pool = await get_pool()
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT cover_data, cover_mime FROM events WHERE id=%s AND status='published'",
                (event_id,),
            )
        ).fetchone()
        if not row or not row[0]:
            return err(404, "not_found", "Not found")
        return _Response(content=bytes(row[0]), media_type=row[1])


# ---------- promo codes ----------


def _promo_dict(conn, row, redemptions: int) -> dict:
    (pid, eid, code, dt, dv, mx, ttids, ss, se, active, created) = row
    import json as _json

    return {
        "id": pid,
        "event_id": eid,
        "code": code,
        "discount_type": dt,
        "discount_value": dv,
        "max_redemptions": mx,
        "ticket_type_ids": _json.loads(ttids) if isinstance(ttids, str) else (ttids or []),
        "starts_at": utc_z(ss) if ss else None,
        "ends_at": utc_z(se) if se else None,
        "active": bool(active),
        "redemptions": redemptions,
        "created_at": utc_z(created),
    }


async def _redemptions(conn, promo_id: str) -> int:
    r = await (
        await conn.execute("SELECT count(*) FROM promo_redemptions WHERE promo_id=%s", (promo_id,))
    ).fetchone()
    return r[0]


@router.post("/api/orgs/{org_id}/events/{event_id}/promo-codes", status_code=201)
async def create_promo(org_id: str, event_id: str, request: Request):
    import re as _re

    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        row = await _get_event(conn, org_id, event_id)
        if not row:
            return err(404, "not_found", "Not found")
        role = await _member_role(conn, org_id, user[0])
        if await _hidden(conn, org_id, row[11], user[0], role):
            return err(404, "not_found", "Not found")
        if row[9] == "cancelled":
            return err(409, "event_cancelled", "Event cancelled")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        code = body.get("code") or ""
        if not isinstance(code, str) or not _re.match(r"^[A-Za-z0-9-]{4,32}$", code):
            return err(400, "validation_error", "Invalid code")
        dtype = body.get("discount_type")
        dval = body.get("discount_value")
        if dtype not in ("percent", "amount") or not _is_int(dval) or dval < 1:
            return err(400, "validation_error", "Invalid discount")
        if dtype == "percent" and dval > 100:
            return err(400, "validation_error", "Invalid discount")
        mx = body.get("max_redemptions")
        if mx is not None and (not _is_int(mx) or mx < 1):
            return err(400, "validation_error", "Invalid max_redemptions")
        ttids = body.get("ticket_type_ids") or []
        if not isinstance(ttids, list) or any(not isinstance(t, str) for t in ttids):
            return err(400, "validation_error", "Invalid ticket_type_ids")
        for t in ttids:
            ok = await (
                await conn.execute(
                    "SELECT 1 FROM ticket_types WHERE id=%s AND event_id=%s", (t, event_id)
                )
            ).fetchone()
            if not ok:
                return err(400, "validation_error", "Ticket type not in this event")
        ss = se = None
        try:
            ss = parse_utc_nullable(body.get("starts_at"))
            se = parse_utc_nullable(body.get("ends_at"))
        except BadLocalTime:
            return err(400, "validation_error", "Invalid window")
        if ss and se and se <= ss:
            return err(400, "validation_error", "ends_at must be after starts_at")
        active = body.get("active", True)
        if not isinstance(active, bool):
            return err(400, "validation_error", "Invalid active")
        import json as _json

        dup = await (
            await conn.execute(
                "SELECT 1 FROM promo_codes WHERE event_id=%s AND code=%s", (event_id, code.upper())
            )
        ).fetchone()
        if dup:
            return err(409, "promo_code_taken", "Code taken")
        pid = new_id()
        await conn.execute(
            """INSERT INTO promo_codes (id, event_id, code, discount_type, discount_value,
               max_redemptions, ticket_type_ids, starts_at, ends_at, active)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (pid, event_id, code.upper(), dtype, dval, mx, _json.dumps(ttids), ss, se, active),
        )
        await conn.commit()
        prow = await (
            await conn.execute("SELECT * FROM promo_codes WHERE id=%s", (pid,))
        ).fetchone()
        return {"promo_code": _promo_dict(conn, prow, 0)}


@router.get("/api/orgs/{org_id}/events/{event_id}/promo-codes")
async def list_promos(org_id: str, event_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        evrow = await _get_event(conn, org_id, event_id)
        if not evrow:
            return err(404, "not_found", "Not found")
        role = await _member_role(conn, org_id, user[0])
        if await _hidden(conn, org_id, evrow[11], user[0], role):
            return err(404, "not_found", "Not found")
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        try:
            cur_c, cur_i = (
                decode_cursor(request.query_params["cursor"])
                if "cursor" in request.query_params
                else (None, None)
            )
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")
        q = "SELECT * FROM promo_codes WHERE event_id=%s"
        args: list = [event_id]
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = []
        for r in rows[:limit]:
            items.append(_promo_dict(conn, r, await _redemptions(conn, r[0])))
        nxt = encode_cursor(rows[limit][10].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.patch("/api/orgs/{org_id}/events/{event_id}/promo-codes/{promo_id}")
async def patch_promo(org_id: str, event_id: str, promo_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        evrow = await _get_event(conn, org_id, event_id)
        if not evrow:
            return err(404, "not_found", "Not found")
        role = await _member_role(conn, org_id, user[0])
        if await _hidden(conn, org_id, evrow[11], user[0], role):
            return err(404, "not_found", "Not found")
        row = await (
            await conn.execute(
                "SELECT * FROM promo_codes WHERE id=%s AND event_id=%s", (promo_id, event_id)
            )
        ).fetchone()
        if not row:
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        allowed = {"max_redemptions", "ends_at", "active"}
        if any(k not in allowed for k in body):
            return err(400, "validation_error", "Only max_redemptions, ends_at, active can change")
        mx, se, active = row[5], row[8], row[9]
        if "max_redemptions" in body:
            mx = body["max_redemptions"]
            if mx is not None and (not _is_int(mx) or mx < 1):
                return err(400, "validation_error", "Invalid max_redemptions")
            if mx is not None and mx < await _redemptions(conn, promo_id):
                return err(409, "max_redemptions_below_used", "Below redemptions")
        if "ends_at" in body:
            try:
                se = parse_utc_nullable(body["ends_at"])
            except BadLocalTime:
                return err(400, "validation_error", "Invalid ends_at")
            if row[7] and se and se <= row[7]:
                return err(400, "validation_error", "ends_at must be after starts_at")
        if "active" in body:
            active = body["active"]
            if not isinstance(active, bool):
                return err(400, "validation_error", "Invalid active")
        await conn.execute(
            "UPDATE promo_codes SET max_redemptions=%s, ends_at=%s, active=%s WHERE id=%s",
            (mx, se, active, promo_id),
        )
        await conn.commit()
        row = await (
            await conn.execute("SELECT * FROM promo_codes WHERE id=%s", (promo_id,))
        ).fetchone()
        return {"promo_code": _promo_dict(conn, row, await _redemptions(conn, promo_id))}


# ---------- public ----------


@router.get("/api/events")
async def public_list(request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        try:
            cur_c, cur_i = (
                decode_cursor(request.query_params["cursor"])
                if "cursor" in request.query_params
                else (None, None)
            )
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")
        org_slug = request.query_params.get("org")
        org_id = None
        if org_slug:
            r = await (
                await conn.execute("SELECT id FROM orgs WHERE slug=%s", (org_slug,))
            ).fetchone()
            if not r:
                return {"items": [], "next_cursor": None}
            org_id = r[0]
        q = f"SELECT {EVENT_COLS} FROM events WHERE status='published'"
        args: list = []
        if org_id:
            q += " AND org_id=%s"
            args.append(org_id)
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        out = [_event_dict(r) for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][12].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": out, "next_cursor": nxt}


@router.get("/api/events/{event_id}")
async def public_get(event_id: str):
    pool = await get_pool()
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                f"SELECT {EVENT_COLS} FROM events WHERE id=%s AND status='published'", (event_id,)
            )
        ).fetchone()
        if not row:
            return err(404, "not_found", "Not found")
        d = _event_dict(row)
        d["ticket_types"] = await _types_for(conn, event_id)
        return {"event": d, "ticket_types": d["ticket_types"]}
