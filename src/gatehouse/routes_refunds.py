import hashlib
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .core_auth import auth_user, membership, new_id, org_exists, utc_z
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .db import get_pool
from .routes_waitlist import promote_if_any

router = APIRouter()

TT_COLS = "id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, created_at, fee_cents, seated"


def _valid_key(key: str | None) -> bool:
    return (
        isinstance(key, str)
        and 1 <= len(key) <= 255
        and all(32 <= ord(c) <= 126 for c in key)
    )


async def _replay_or_conflict(conn, user_id: str, key: str, body_hash: str, tries: int = 40):
    import asyncio as _aio

    for _ in range(tries):
        row = await (await conn.execute(
                "SELECT status_code, body_hash, response FROM idempotency_keys WHERE user_id=%s AND scope='refund' AND key=%s",
                (user_id, key),
            )).fetchone()
        if row and row[0] != 0 and row[2] is not None:
            if row[1] != body_hash:
                return 409, {"error": {"code": "idempotency_conflict", "message": "Key reused with different body"}}
            return row[0], row[2]
        await _aio.sleep(0.05)
    return 409, {"error": {"code": "idempotency_conflict", "message": "Key in use"}}


@router.post("/api/orgs/{org_id}/orders/{order_id}/refunds", status_code=201)
async def create_refund(org_id: str, order_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if not await org_exists(conn, org_id):
            return err(404, "not_found", "Not found")
        role = await membership(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        key = request.headers.get("idempotency-key")
        if not _valid_key(key):
            return err(400, "validation_error", "Idempotency-Key required")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        ticket_ids = body.get("ticket_ids")
        if not isinstance(ticket_ids, list) or not ticket_ids or any(not isinstance(t, str) for t in ticket_ids):
            return err(400, "validation_error", "ticket_ids required")
        if len(set(ticket_ids)) != len(ticket_ids):
            return err(400, "validation_error", "Duplicate ticket")

        canon = json.dumps({"org": org_id, "order": order_id, "tickets": sorted(ticket_ids)},
                           sort_keys=True, separators=(",", ":"))
        bhash = hashlib.sha256(canon.encode()).hexdigest()
        pre = await (await conn.execute(
                "SELECT status_code, body_hash, response FROM idempotency_keys WHERE user_id=%s AND scope='refund' AND key=%s",
                (user[0], key),
            )).fetchone()
        if pre:
            await conn.rollback()
            status, payload = await _replay_or_conflict(conn, user[0], key, bhash)
            return JSONResponse(status_code=status, content=payload)

        o = await (await conn.execute(
                "SELECT id, event_id, org_id, user_id, total_cents, status, expires_at, card_last4, created_at FROM orders WHERE id=%s AND org_id=%s FOR UPDATE",
                (order_id, org_id),
            )).fetchone()
        if not o:
            return err(404, "not_found", "Not found")
        # re-check: a concurrent same-key refund may have committed while we waited on the lock
        pre2 = await (await conn.execute(
                "SELECT status_code, body_hash, response FROM idempotency_keys WHERE user_id=%s AND scope='refund' AND key=%s",
                (user[0], key),
            )).fetchone()
        if pre2:
            await conn.rollback()
            status, payload = await _replay_or_conflict(conn, user[0], key, bhash)
            return JSONResponse(status_code=status, content=payload)
        if role != "owner":
            from .core_teams import covers_event as _covers, leads_event as _leads

            ev_team = await (
                await conn.execute("SELECT team_id FROM events WHERE id=%s", (o[1],))
            ).fetchone()
            team_id = ev_team[0] if ev_team else None
            if not await _leads(conn, user[0], org_id, team_id):
                if not await _covers(conn, user[0], org_id, team_id):
                    await conn.rollback()
                    return err(404, "not_found", "Not found")
                await conn.rollback()
                return err(403, "forbidden", "Forbidden")
        if o[5] not in ("paid", "partially_refunded"):
            return err(409, "invalid_order_state", "Not refundable")

        # validate all tickets under lock before touching anything
        trows = []
        for tid in ticket_ids:
            t = await (await conn.execute(
                    "SELECT id, order_id, ticket_type_id, price_paid_cents, fee_cents, tax_cents, status, seat FROM tickets WHERE id=%s FOR UPDATE",
                    (tid,),
                )).fetchone()
            if not t:
                await conn.rollback()
                return err(404, "not_found", "Not found")
            if t[1] != order_id:
                await conn.rollback()
                return err(400, "validation_error", "Ticket not in this order")
            if t[6] == "void":
                await conn.rollback()
                return err(409, "already_refunded", "Already refunded")
            if t[6] == "checked_in":
                await conn.rollback()
                return err(409, "ticket_checked_in", "Checked in")
            trows.append(t)

        won = await (await conn.execute(
                "INSERT INTO idempotency_keys (user_id, scope, key, body_hash) VALUES (%s,'refund',%s,%s) ON CONFLICT (user_id, scope, key) DO NOTHING RETURNING key",
                (user[0], key, bhash),
            )).fetchone()
        if not won:
            await conn.rollback()
            status, payload = await _replay_or_conflict(conn, user[0], key, bhash)
            return JSONResponse(status_code=status, content=payload)

        amount = 0
        for t in trows:
            back = t[3] + t[5]  # price_paid + tax; fees kept
            amount += back
            await conn.execute(
                "UPDATE tickets SET status='void', refunded_cents=%s WHERE id=%s", (back, t[0])
            )
        rid = new_id()
        await conn.execute(
            "INSERT INTO refunds (id, order_id, org_id, ticket_ids, amount_cents) VALUES (%s,%s,%s,%s,%s)",
            (rid, order_id, org_id, json.dumps(sorted(ticket_ids)), amount),
        )
        await conn.execute(
            "INSERT INTO ledger (id, org_id, order_id, type, amount_cents) VALUES (%s,%s,%s,'refund',%s)",
            (new_id(), org_id, order_id, amount),
        )
        left = await (await conn.execute(
                "SELECT count(*) FROM tickets WHERE order_id=%s AND status != 'void'", (order_id,)
            )).fetchone()
        new_status = "refunded" if left[0] == 0 else "partially_refunded"
        await conn.execute("UPDATE orders SET status=%s WHERE id=%s", (new_status, order_id))
        # release goes to waitlist first
        tt_seen = {}
        for t in trows:
            tt_seen.setdefault(t[2], None)
        for ttid in tt_seen:
            tt = await (await conn.execute(f"SELECT {TT_COLS} FROM ticket_types WHERE id=%s", (ttid,))).fetchone()
            ev = await (await conn.execute(
                    "SELECT id, org_id, title, description, timezone, starts_at_local, ends_at_local, starts_at, ends_at, status, tax_rate_bps FROM events WHERE id=%s",
                    (o[1],),
                )).fetchone()
            await promote_if_any(conn, tt, ev[0], ev[1], ev[7], ev[10])
        await conn.execute(
            "UPDATE idempotency_keys SET order_id=%s, status_code=201 WHERE user_id=%s AND scope='refund' AND key=%s",
            (order_id, user[0], key),
        )
        o2 = await (await conn.execute(
                "SELECT id, event_id, org_id, user_id, total_cents, status, expires_at, card_last4, created_at FROM orders WHERE id=%s",
                (order_id,),
            )).fetchone()
        from .routes_orders import _order_bundle

        bundle = await _order_bundle(conn, o2, None, True)
        resp_body = {
            "refund": {"id": rid, "order_id": order_id, "org_id": org_id,
                       "ticket_ids": sorted(ticket_ids), "amount_cents": amount},
            "order": {k: v for k, v in bundle.items() if k != "tickets"},
        }
        await conn.execute(
            "UPDATE idempotency_keys SET response=%s WHERE user_id=%s AND scope='refund' AND key=%s",
            (json.dumps(resp_body), user[0], key),
        )
        try:
            from .routes_webhooks import enqueue_event as _enqueue

            await _enqueue(conn, org_id, "order.refunded",
                           {"order": resp_body["order"], "refund": resp_body["refund"]},
                           f"order.refunded:{order_id}:{rid}", o[1])
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        return JSONResponse(status_code=201, content=resp_body)


@router.get("/api/orgs/{org_id}/ledger")
async def get_ledger(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if not await org_exists(conn, org_id):
            return err(404, "not_found", "Not found")
        role = await membership(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        led_teams: set = set()
        if role != "owner":
            from .core_teams import subtree_ids as _sub, user_teams as _ut

            _all = await _ut(conn, org_id, user[0])
            if not any(r == "lead" for _t, r in _all):
                return err(403, "forbidden", "Forbidden")
            for tid, r in _all:
                if r == "lead":
                    led_teams |= await _sub(conn, tid)
        team_filter = "" if role == "owner" else " AND (e.team_id IS NOT NULL AND e.team_id = ANY(%s))"
        targs = [] if role == "owner" else [list(led_teams)]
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
        q = """SELECT l.id, l.org_id, l.order_id, l.type, l.amount_cents, l.created_at
               FROM ledger l JOIN orders o ON o.id = l.order_id
               JOIN events e ON e.id = o.event_id
               WHERE l.org_id=%s""" + team_filter
        args: list = [org_id] + targs
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [
            {"id": r[0], "org_id": r[1], "order_id": r[2], "type": r[3],
             "amount_cents": r[4], "created_at": r[5].isoformat().replace("+00:00", "Z")}
            for r in rows[:limit]
        ]
        nxt = encode_cursor(rows[limit][5].isoformat(), rows[limit][0]) if len(rows) > limit else None
        sums = await (await conn.execute(
                """SELECT coalesce(sum(l.amount_cents) FILTER (WHERE l.type='payment'),0),
                          coalesce(sum(l.amount_cents) FILTER (WHERE l.type='refund'),0)
                   FROM ledger l JOIN orders o ON o.id = l.order_id
                   JOIN events e ON e.id = o.event_id
                   WHERE l.org_id=%s""" + team_filter,
                (org_id,) + tuple(targs),
            )).fetchone()
        gross, refunded = sums[0], sums[1]
        fees = (await (await conn.execute(
                """SELECT coalesce(sum(t.fee_cents),0) FROM tickets t
                   JOIN ticket_types tt ON tt.id = t.ticket_type_id
                   JOIN events e ON e.id = tt.event_id
                   WHERE e.org_id=%s""" + team_filter + """ AND (t.status != 'void'
                     OR t.refunded_cents = t.price_paid_cents + t.tax_cents)""",
                (org_id,) + tuple(targs),
            )).fetchone())[0]
        tax = (await (await conn.execute(
                """SELECT coalesce(sum(t.tax_cents),0) FROM tickets t
                   JOIN events e ON e.id = t.event_id
                   WHERE t.org_id=%s""" + team_filter + " AND t.status != 'void'",
                (org_id,) + tuple(targs),
            )).fetchone())[0]
        return {"items": items, "next_cursor": nxt,
                "summary": {"gross_cents": gross, "refunded_cents": refunded,
                            "net_cents": gross - refunded, "fees_cents": fees, "tax_cents": tax}}
