import csv
import io

from fastapi import APIRouter, Request
from fastapi.responses import Response

from .core_auth import auth_user, membership, new_id, org_exists, utc_z
from .core_teams import covers_event
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .db import get_pool
from .routes_events import _event_dict, _has_table, _remaining
from .routes_orders import TICKET_COLS, _ticket_dict

router = APIRouter()

EVENT_COLS = "id, org_id, title, description, timezone, starts_at_local, ends_at_local, starts_at, ends_at, status, (cover_mime IS NOT NULL), team_id, created_at, tax_rate_bps"
TT_COLS = "id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, created_at, fee_cents, seated"


async def _member_role(conn, org_id: str, user_id: str):
    if not await org_exists(conn, org_id):
        return None
    return await membership(conn, org_id, user_id)


async def _get_event(conn, org_id: str, event_id: str):
    return await (
        await conn.execute(
            f"SELECT {EVENT_COLS} FROM events WHERE id=%s AND org_id=%s", (event_id, org_id)
        )
    ).fetchone()


@router.post("/api/orgs/{org_id}/events/{event_id}/check-in")
async def check_in(org_id: str, event_id: str, request: Request):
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
        if role == "staff" and not await covers_event(conn, user[0], org_id, row[11]):
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        code = body.get("code")
        if not isinstance(code, str) or not code:
            return err(404, "not_found", "Not found")
        t = await (
            await conn.execute(
                f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                    JOIN ticket_types tt ON tt.id = t.ticket_type_id
                    WHERE t.code=%s FOR UPDATE""",
                (code,),
            )
        ).fetchone()
        if not t or t[3] != event_id:
            return err(404, "not_found", "Not found")
        if t[9] == "void":
            await conn.rollback()
            return err(409, "ticket_void", "Void")
        if t[9] == "checked_in":
            await conn.rollback()
            return err(409, "already_checked_in", "Already checked in")
        await conn.execute(
            "UPDATE tickets SET status='checked_in', checked_in_at=now() WHERE id=%s", (t[0],)
        )
        await conn.commit()
        t2 = await (
            await conn.execute(
                f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                    JOIN ticket_types tt ON tt.id = t.ticket_type_id WHERE t.id=%s""",
                (t[0],),
            )
        ).fetchone()
        full = _ticket_dict(t2[:16], t2[16])
        try:
            from .routes_webhooks import enqueue_event as _enqueue

            nosafe = {k: v for k, v in full.items() if k != "code"}
            await _enqueue(conn, org_id, "ticket.checked_in", {"ticket": nosafe},
                           f"ticket.checked_in:{t[0]}", event_id)
            await conn.commit()
        except Exception:
            pass
        return {"ticket": full}


@router.get("/api/orgs/{org_id}/events/{event_id}/attendees")
async def attendees(org_id: str, event_id: str, request: Request):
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
        if role == "staff" and not await covers_event(conn, user[0], org_id, row[11]):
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
        q = (request.query_params.get("q") or "").strip()
        sql = f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                  JOIN ticket_types tt ON tt.id = t.ticket_type_id
                  WHERE t.event_id=%s"""
        args: list = [event_id]
        if q:
            esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " AND (t.holder_email ILIKE %s ESCAPE '\\' OR t.holder_name ILIKE %s ESCAPE '\\')"
            args += [f"%{esc}%", f"%{esc}%"]
        if cur_c:
            sql += " AND (t.created_at, t.id) > (%s, %s)"
            args += [cur_c, cur_i]
        sql += " ORDER BY t.created_at ASC, t.id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(sql, tuple(args))).fetchall()
        items = [_ticket_dict(r[:16], r[16]) for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][11].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


def _excel_safe(v) -> str:
    s = "" if v is None else str(v)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@router.post("/api/orgs/{org_id}/events/{event_id}/attendees/import")
async def attendees_import(org_id: str, event_id: str, request: Request):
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
        if role == "staff" and not await covers_event(conn, user[0], org_id, row[11]):
            return err(404, "not_found", "Not found")
        try:
            form = await request.form()
        except Exception:
            return err(400, "validation_error", "Invalid form")
        up = form.get("file")
        if up is None:
            return err(400, "validation_error", "file required")
        raw = await up.read()
        if len(raw) > 1_048_576:
            return err(413, "payload_too_large", "File too large")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return err(400, "validation_error", "UTF-8 required")
        reader = list(csv.reader(io.StringIO(text)))
        if not reader or [c.strip() for c in reader[0]] != ["email", "name", "ticket_type"]:
            return err(400, "validation_error", "Bad header")
        data_rows = reader[1:]
        if len(data_rows) > 1000:
            return err(413, "payload_too_large", "Too many rows")
        tts = await (
            await conn.execute(
                f"SELECT {TT_COLS} FROM ticket_types WHERE event_id=%s", (event_id,)
            )
        ).fetchall()
        by_name = {r[2].lower(): r for r in tts}
        need: dict = {}
        parsed = []
        errors = []
        for i, r in enumerate(data_rows, start=1):
            if len(r) != 3:
                errors.append({"row": i, "reason": "wrong column count"})
                continue
            email, name, tname = (c.strip() for c in r)
            if not email or "@" not in email or not name:
                errors.append({"row": i, "reason": "bad email/name"})
                continue
            tt = by_name.get(tname.lower())
            if not tt:
                errors.append({"row": i, "reason": "unknown ticket type"})
                continue
            if tt[10]:
                errors.append({"row": i, "reason": "seated type"})
                continue
            parsed.append((i, email, name, tt))
            need[tt[0]] = need.get(tt[0], 0) + 1
        for ttid, n in need.items():
            tt = next(r for r in tts if r[0] == ttid)
            if await _remaining(conn, tt) < n:
                return err(409, "sold_out", "Not enough tickets")
        import secrets as _secrets

        for _i, email, name, tt in parsed:
            tid = new_id()
            await conn.execute(
                """INSERT INTO tickets (id, order_id, ticket_type_id, event_id, org_id,
                   holder_email, holder_name, code, price_cents, price_paid_cents,
                   fee_cents, tax_cents, seat)
                   VALUES (%s,NULL,%s,%s,%s,%s,%s,%s,0,0,0,0,NULL)""",
                (tid, tt[0], event_id, org_id, email, name, _secrets.token_hex(24)),
            )
        await conn.commit()
        return {"imported": len(parsed), "errors": errors}


@router.get("/api/orgs/{org_id}/events/{event_id}/attendees.csv")
async def attendees_csv(org_id: str, event_id: str, request: Request):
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
        if role == "staff" and not await covers_event(conn, user[0], org_id, row[11]):
            return err(404, "not_found", "Not found")
        rows = await (
            await conn.execute(
                f"""SELECT {TICKET_COLS}, tt.name FROM tickets t
                    JOIN ticket_types tt ON tt.id = t.ticket_type_id
                    WHERE t.event_id=%s ORDER BY t.created_at ASC, t.id ASC""",
                (event_id,),
            )
        ).fetchall()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["ticket_id", "email", "name", "ticket_type", "seat", "status", "checked_in_at"])
        for r in rows:
            t = _ticket_dict(r[:16], r[16])
            w.writerow([
                _excel_safe(t["id"]), _excel_safe(t["holder_email"]), _excel_safe(t["holder_name"]),
                _excel_safe(r[16]), _excel_safe(t["seat"]), t["status"],
                t["checked_in_at"] or "",
            ])
        return Response(content=buf.getvalue(), media_type="text/csv")
