import hashlib
import hmac
import ipaddress
import json
import socket
import time
import urllib.parse
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import Response

from . import core_config as config
from .core_auth import auth_user, membership, new_id, org_exists, utc_z
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .core_teams import leads_event
from .db import get_pool

router = APIRouter()

WEBHOOK_TYPES = {"order.paid", "order.refunded", "ticket.checked_in", "waitlist.promoted", "event.cancelled", "ticket.transferred"}


def sign(secret: str, ts: int, raw: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()


def host_allowed(hostname: str) -> bool:
    return hostname.lower() in config.WEBHOOK_ALLOWED_HOSTS


def url_acceptable(url: str) -> bool:
    """http(s) only; no private/loopback/link-local targets unless allowlisted."""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    if host_allowed(p.hostname):
        return True
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except Exception:
        return False
    ips = {info[4][0] for info in infos}
    if not ips:
        return False
    for s in ips:
        try:
            ip = ipaddress.ip_address(s)
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified):
            return False
    return True


async def enqueue_event(conn, org_id: str, wtype: str, data: dict, trigger: str, event_id: str | None) -> None:
    """Insert one outbox row per subscribed webhook (owner: all; lead: only led events)."""
    rows = await (
        await conn.execute(
            "SELECT id, creator_user_id, creator_is_owner FROM webhooks WHERE org_id=%s", (org_id,)
        )
    ).fetchall()
    for wid, creator, is_owner in rows:
        subs = await (
            await conn.execute("SELECT events FROM webhooks WHERE id=%s", (wid,))
        ).fetchone()
        import json as _json
        evts = _json.loads(subs[0]) if isinstance(subs[0], str) else (subs[0] or [])
        if wtype not in evts:
            continue
        if not is_owner and event_id is not None:
            if not creator or not await leads_event(conn, creator, org_id, await _team_of(conn, event_id)):
                continue
        payload = {"id": new_id(), "type": wtype,
                   "created_at": utc_z(datetime.now(timezone.utc)), "data": data}
        await conn.execute(
            """INSERT INTO webhook_events (id, webhook_id, type, payload, trigger_key)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT (webhook_id, trigger_key) DO NOTHING""",
            (payload["id"], wid, wtype, json.dumps(payload), f"{wid}:{trigger}"),
        )


async def _team_of(conn, event_id: str) -> str | None:
    r = await (
        await conn.execute("SELECT team_id FROM events WHERE id=%s", (event_id,))
    ).fetchone()
    return r[0] if r else None


async def deliver_one(pool, wid: str, evt: tuple) -> None:
    eid, wtype, payload, attempts = evt
    async with pool.connection() as conn:
        w = await (
            await conn.execute("SELECT url, secret FROM webhooks WHERE id=%s", (wid,))
        ).fetchone()
        if not w:
            await conn.execute("UPDATE webhook_events SET done=TRUE WHERE id=%s", (eid,))
            await conn.commit()
            return
        url, secret = w
        raw = json.dumps(payload).encode()
        ts = int(time.time())
        ok, code = False, None
        if url_acceptable(url):
            try:
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as cli:
                    r = await cli.post(
                        url, content=raw,
                        headers={"Content-Type": "application/json",
                                 "X-Gatehouse-Timestamp": str(ts),
                                 "X-Gatehouse-Signature": sign(secret, ts, raw)},
                    )
                    code = r.status_code
                    ok = 200 <= r.status_code < 300
            except Exception:
                code = None
        await conn.execute(
            "INSERT INTO webhook_attempts (webhook_id, event_id, status_code) VALUES (%s,%s,%s)",
            (wid, eid, code),
        )
        n = attempts + 1
        if ok or n >= 5:
            await conn.execute(
                "UPDATE webhook_events SET attempts=%s, done=TRUE WHERE id=%s", (n, eid)
            )
        else:
            import datetime as _dt

            wait = config.WEBHOOK_RETRY_BASE_SECONDS * (2 ** (n - 1))
            nxt = datetime.now(timezone.utc) + _dt.timedelta(seconds=wait)
            await conn.execute(
                "UPDATE webhook_events SET attempts=%s, next_retry_at=%s WHERE id=%s", (n, nxt, eid)
            )
        await conn.commit()


async def dispatcher(pool) -> None:
    import asyncio as _aio

    while True:
        try:
            async with pool.connection() as conn:
                rows = await (
                    await conn.execute(
                        """SELECT id, webhook_id, type, payload, attempts FROM webhook_events
                           WHERE done=FALSE AND attempts < 5 AND next_retry_at <= now()
                           ORDER BY created_at ASC LIMIT 20 FOR UPDATE SKIP LOCKED""",
                    )
                ).fetchall()
                ids = [(r[1], (r[0], r[2], r[3], r[4])) for r in rows]
                await conn.commit()
            for wid, evt in ids:
                try:
                    await deliver_one(pool, wid, evt)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            await _aio.sleep(1)
        except Exception:
            return


def _pub_wh(r, secret: str | None = None) -> dict:
    import json as _json

    d = {"id": r[0], "org_id": r[1], "url": r[2],
         "events": _json.loads(r[3]) if isinstance(r[3], str) else (r[3] or []),
         "created_at": r[6].isoformat().replace("+00:00", "Z")}
    if secret is not None:
        d["secret"] = secret
    return d


async def _owner_or_lead(conn, org_id: str, user_id: str):
    role = None
    if await org_exists(conn, org_id):
        role = await membership(conn, org_id, user_id)
    return role


@router.post("/api/orgs/{org_id}/webhooks", status_code=201)
async def create_wh(org_id: str, request: Request):
    import secrets as _secrets

    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _owner_or_lead(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        url = body.get("url") or ""
        evts = body.get("events")
        if not isinstance(url, str) or not isinstance(evts, list) or not evts or any(
            e not in WEBHOOK_TYPES for e in evts
        ):
            return err(400, "validation_error", "Invalid webhook")
        if not url_acceptable(url):
            return err(400, "validation_error", "URL not allowed")
        is_owner = role == "owner"
        if not is_owner:
            # must be a lead of something to own webhooks; plain member/staff cannot
            from .core_teams import user_teams

            teams = await user_teams(conn, org_id, user[0])
            if not any(r == "lead" for _t, r in teams):
                return err(403, "forbidden", "Forbidden")
        secret = _secrets.token_urlsafe(24)
        import json as _json

        wid = new_id()
        await conn.execute(
            """INSERT INTO webhooks (id, org_id, url, events, secret, creator_user_id, creator_is_owner)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (wid, org_id, url, _json.dumps(evts), secret, user[0], is_owner),
        )
        await conn.commit()
        row = await (
            await conn.execute(
                "SELECT id, org_id, url, events, secret, creator_user_id, created_at FROM webhooks WHERE id=%s",
                (wid,),
            )
        ).fetchone()
        return {"webhook": _pub_wh(row, secret), "secret": secret}


@router.get("/api/orgs/{org_id}/webhooks")
async def list_wh(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _owner_or_lead(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        try:
            cur_c, cur_i = (
                decode_cursor(request.query_params["cursor"]) if "cursor" in request.query_params else (None, None)
            )
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")
        q = "SELECT id, org_id, url, events, secret, creator_user_id, created_at FROM webhooks WHERE org_id=%s"
        args: list = [org_id]
        if role != "owner":
            q += " AND creator_user_id=%s"
            args.append(user[0])
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [_pub_wh(r) for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][6].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.delete("/api/orgs/{org_id}/webhooks/{wid}", status_code=204)
async def delete_wh(org_id: str, wid: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _owner_or_lead(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        w = await (
            await conn.execute(
                "SELECT creator_user_id FROM webhooks WHERE id=%s AND org_id=%s", (wid, org_id)
            )
        ).fetchone()
        if not w:
            return err(404, "not_found", "Not found")
        if role != "owner" and w[0] != user[0]:
            return err(404, "not_found", "Not found")
        await conn.execute("DELETE FROM webhooks WHERE id=%s", (wid,))
        await conn.commit()
        return Response(status_code=204)


@router.get("/api/orgs/{org_id}/webhooks/{wid}/deliveries")
async def wh_deliveries(org_id: str, wid: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _owner_or_lead(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        w = await (
            await conn.execute(
                "SELECT creator_user_id FROM webhooks WHERE id=%s AND org_id=%s", (wid, org_id)
            )
        ).fetchone()
        if not w:
            return err(404, "not_found", "Not found")
        if role != "owner" and w[0] != user[0]:
            return err(404, "not_found", "Not found")
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        try:
            cur = decode_cursor(request.query_params["cursor"]) if "cursor" in request.query_params else (None, None)
            cur_c, cur_i = cur
            if cur_c:
                cur_i = int(cur_i)
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid cursor")
        q = "SELECT id, status_code, created_at FROM webhook_attempts WHERE webhook_id=%s"
        args: list = [wid]
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [{"id": str(r[0]), "status_code": r[1],
                  "created_at": r[2].isoformat().replace("+00:00", "Z")} for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][2].isoformat(), str(rows[limit][0])) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}
