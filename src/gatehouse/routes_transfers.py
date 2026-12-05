import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from psycopg import errors as pg_errors

from .core_auth import auth_user, utc_z
from .core_errors import err
from .db import get_pool
from .routes_orders import TICKET_COLS, _ticket_dict

router = APIRouter()

TICKET_SEL = f"{TICKET_COLS}, t.transfer_count, tt.name FROM tickets t JOIN ticket_types tt ON tt.id = t.ticket_type_id"


async def _holder_ticket(conn, ticket_id: str, user):
    """Ticket row + type name if caller is the current holder, else None."""
    t = await (
        await conn.execute(f"SELECT {TICKET_SEL} WHERE t.id=%s", (ticket_id,))
    ).fetchone()
    if not t:
        return None
    if (t[5] or "").lower() != (user[1] or "").lower():
        return None
    return t


@router.get("/api/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        t = await _holder_ticket(conn, ticket_id, user)
        if not t:
            return err(404, "not_found", "Not found")
        return {"ticket": _ticket_dict(t[:16], t[17])}


@router.post("/api/tickets/{ticket_id}/transfer")
async def transfer_ticket(ticket_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        t = await _holder_ticket(conn, ticket_id, user)
        if not t:
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        to_email = body.get("to_email")
        if not isinstance(body, dict) or not isinstance(to_email, str):
            return err(400, "validation_error", "to_email required")
        to_email = to_email.strip()
        import re as _re

        if not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", to_email):
            return err(400, "validation_error", "Invalid to_email")
        if to_email.lower() == (t[5] or "").lower():
            return err(400, "validation_error", "to_email must differ")

        # lock the ticket; re-check holder so exactly one concurrent transfer wins
        locked = await (
            await conn.execute(
                f"SELECT {TICKET_SEL} WHERE t.id=%s FOR UPDATE", (ticket_id,)
            )
        ).fetchone()
        if not locked or (locked[5] or "").lower() != (user[1] or "").lower():
            await conn.rollback()
            return err(404, "not_found", "Not found")
        if locked[9] == "void":
            await conn.rollback()
            return err(409, "ticket_void", "Void")
        if locked[9] == "checked_in":
            await conn.rollback()
            return err(409, "ticket_checked_in", "Checked in")
        if (locked[16] or 0) >= 3:
            await conn.rollback()
            return err(409, "transfer_limit_reached", "Transfer limit reached")
        ev = await (
            await conn.execute(
                "SELECT status, starts_at FROM events WHERE id=%s", (locked[3],)
            )
        ).fetchone()
        if not ev or ev[0] != "published" or ev[1] <= datetime.now(timezone.utc):
            await conn.rollback()
            return err(409, "transfer_closed", "Transfers closed")

        new_code = secrets.token_hex(24)
        for _try in range(5):
            try:
                cur = await conn.execute(
                    """UPDATE tickets SET holder_email=%s, code=%s, transfer_count=transfer_count+1
                       WHERE id=%s AND status='valid'""",
                    (to_email, new_code, ticket_id),
                )
                break
            except pg_errors.UniqueViolation:
                new_code = secrets.token_hex(24)
                continue
        if cur.rowcount == 0:
            # lost a race (checked-in or voided while we waited on the lock)
            await conn.rollback()
            cur_t = await (
                await conn.execute("SELECT status FROM tickets WHERE id=%s", (ticket_id,))
            ).fetchone()
            if not cur_t:
                return err(404, "not_found", "Not found")
            if cur_t[0] == "checked_in":
                return err(409, "ticket_checked_in", "Checked in")
            return err(409, "ticket_void", "Void")

        row = await (
            await conn.execute(f"SELECT {TICKET_SEL} WHERE t.id=%s", (ticket_id,))
        ).fetchone()
        full = _ticket_dict(row[:16], row[17], mask_code=True)  # caller is the ex-holder
        from .routes_webhooks import enqueue_event as _enqueue

        data = {k: v for k, v in full.items() if k != "code"}
        data["from_email"] = locked[5]
        data["to_email"] = to_email
        try:
            await _enqueue(conn, row[4], "ticket.transferred", data,
                           f"ticket.transferred:{ticket_id}:{row[16]}", row[3])
        except Exception:
            await conn.rollback()
            raise
        await conn.commit()
        return {"ticket": full}
