from fastapi import APIRouter, Request
from fastapi.responses import Response

from .core_auth import (
    auth_user,
    membership,
    new_id,
    org_exists,
    public_org,
    public_user,
    utc_z,
    valid_slug,
)
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .db import get_pool

router = APIRouter()


def _org_with_role(org_row, role: str) -> dict:
    d = public_org(org_row)
    d["role"] = role
    return d


@router.post("/api/orgs", status_code=201)
async def create_org(request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        name = (body.get("name") or "").strip()
        slug = (body.get("slug") or "").strip()
        if not name:
            return err(400, "validation_error", "Name required")
        if not valid_slug(slug):
            # duplicate check comes after format per spec? format invalid -> 400
            return err(400, "validation_error", "Invalid slug")
        dup = await (await conn.execute("SELECT 1 FROM orgs WHERE slug = %s", (slug,))).fetchone()
        if dup:
            return err(409, "slug_taken", "Slug taken")
        oid = new_id()
        await conn.execute(
            "INSERT INTO orgs (id, name, slug) VALUES (%s, %s, %s)", (oid, name, slug)
        )
        await conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, 'owner')",
            (oid, user[0]),
        )
        await conn.commit()
        row = await (await conn.execute("SELECT id, name, slug, created_at FROM orgs WHERE id = %s", (oid,))).fetchone()
        return {"org": public_org(row)}


@router.get("/api/orgs")
async def list_orgs(request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        cursor = request.query_params.get("cursor")
        try:
            cur_c, cur_i = decode_cursor(cursor) if cursor else (None, None)
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")

        q = """SELECT o.id, o.name, o.slug, o.created_at, m.role, m.created_at
               FROM memberships m JOIN orgs o ON o.id = m.org_id
               WHERE m.user_id = %s"""
        args: list = [user[0]]
        if cur_c:
            q += " AND (m.created_at, o.id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY m.created_at ASC, o.id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [_org_with_role((r[0], r[1], r[2], r[3]), r[4]) for r in rows[:limit]]
        nxt = (
            encode_cursor(rows[limit][5].isoformat(), rows[limit][0])
            if len(rows) > limit
            else None
        )
        return {"items": items, "next_cursor": nxt}


async def _member_or_404(conn, org_id: str, user_id: str):
    if not await org_exists(conn, org_id):
        return None, err(404, "not_found", "Not found")
    role = await membership(conn, org_id, user_id)
    if not role:
        return None, err(404, "not_found", "Not found")
    return role, None


@router.get("/api/orgs/{org_id}")
async def get_org(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role, e = await _member_or_404(conn, org_id, user[0])
        if e:
            return e
        row = await (await conn.execute(
                "SELECT id, name, slug, created_at FROM orgs WHERE id = %s", (org_id,)
            )).fetchone()
        return {"org": public_org(row)}


@router.get("/api/orgs/{org_id}/members")
async def list_members(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role, e = await _member_or_404(conn, org_id, user[0])
        if e:
            return e
        try:
            limit = parse_limit(
                int(request.query_params["limit"]) if "limit" in request.query_params else None
            )
        except (ValueError, TypeError):
            return err(400, "validation_error", "Invalid limit")
        cursor = request.query_params.get("cursor")
        try:
            cur_c, cur_i = decode_cursor(cursor) if cursor else (None, None)
        except ValueError:
            return err(400, "validation_error", "Invalid cursor")
        q = """SELECT u.id, u.email, u.name, u.created_at, m.role, m.created_at
               FROM memberships m JOIN users u ON u.id = m.user_id
               WHERE m.org_id = %s"""
        args: list = [org_id]
        if cur_c:
            q += " AND (m.created_at, u.id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY m.created_at ASC, u.id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [{"user": public_user(r), "role": r[4]} for r in rows[:limit]]
        nxt = (
            encode_cursor(rows[limit][5].isoformat(), rows[limit][0])
            if len(rows) > limit
            else None
        )
        return {"items": items, "next_cursor": nxt}


@router.post("/api/orgs/{org_id}/members", status_code=201)
async def add_member(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role, e = await _member_or_404(conn, org_id, user[0])
        if e:
            return e
        if role != "owner":
            return err(403, "forbidden", "Forbidden")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        email = (body.get("email") or "").strip()
        new_role = (body.get("role") or "").strip()
        if not email or new_role not in ("owner", "staff"):
            return err(400, "validation_error", "Invalid member")
        target = await (await conn.execute(
                "SELECT id, email, name, created_at FROM users WHERE email_lower = %s",
                (email.lower(),),
            )).fetchone()
        if not target:
            return err(404, "not_found", "Not found")
        exists = await (await conn.execute(
                "SELECT 1 FROM memberships WHERE org_id = %s AND user_id = %s",
                (org_id, target[0]),
            )).fetchone()
        if exists:
            return err(409, "already_member", "Already a member")
        await conn.execute(
            "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, %s)",
            (org_id, target[0], new_role),
        )
        await conn.commit()
        return {"user": public_user(target), "role": new_role}


@router.patch("/api/orgs/{org_id}/members/{user_id}")
async def patch_member(org_id: str, user_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        me = await auth_user(conn, request.headers.get("authorization"))
        if not me:
            return err(401, "unauthenticated", "Invalid token")
        role, e = await _member_or_404(conn, org_id, me[0])
        if e:
            return e
        if role != "owner":
            return err(403, "forbidden", "Forbidden")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        new_role = (body.get("role") or "").strip()
        if new_role not in ("owner", "staff"):
            return err(400, "validation_error", "Invalid role")
        cur = await (await conn.execute(
                "SELECT role FROM memberships WHERE org_id = %s AND user_id = %s",
                (org_id, user_id),
            )).fetchone()
        if not cur:
            return err(404, "not_found", "Not found")
        if cur[0] == "owner" and new_role != "owner":
            # last-owner guard under lock
            await conn.execute(
                "SELECT 1 FROM memberships WHERE org_id = %s AND role = 'owner' FOR UPDATE",
                (org_id,),
            )
            n = (await (await conn.execute(
                    "SELECT count(*) FROM memberships WHERE org_id = %s AND role = 'owner'",
                    (org_id,),
                )).fetchone())[0]
            if n <= 1:
                await conn.rollback()
                return err(409, "last_owner", "Org must have an owner")
        await conn.execute(
            "UPDATE memberships SET role = %s WHERE org_id = %s AND user_id = %s",
            (new_role, org_id, user_id),
        )
        await conn.commit()
        target = await (await conn.execute(
                "SELECT id, email, name, created_at FROM users WHERE id = %s", (user_id,)
            )).fetchone()
        return {"user": public_user(target), "role": new_role}


@router.delete("/api/orgs/{org_id}/members/{user_id}", status_code=204)
async def remove_member(org_id: str, user_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        me = await auth_user(conn, request.headers.get("authorization"))
        if not me:
            return err(401, "unauthenticated", "Invalid token")
        role, e = await _member_or_404(conn, org_id, me[0])
        if e:
            return e
        if role != "owner":
            return err(403, "forbidden", "Forbidden")
        cur = await (await conn.execute(
                "SELECT role FROM memberships WHERE org_id = %s AND user_id = %s",
                (org_id, user_id),
            )).fetchone()
        if not cur:
            return err(404, "not_found", "Not found")
        if cur[0] == "owner":
            await conn.execute(
                "SELECT 1 FROM memberships WHERE org_id = %s AND role = 'owner' FOR UPDATE",
                (org_id,),
            )
            n = (await (await conn.execute(
                    "SELECT count(*) FROM memberships WHERE org_id = %s AND role = 'owner'",
                    (org_id,),
                )).fetchone())[0]
            if n <= 1:
                await conn.rollback()
                return err(409, "last_owner", "Org must have an owner")
        await conn.execute(
            "DELETE FROM memberships WHERE org_id = %s AND user_id = %s", (org_id, user_id)
        )
        await conn.execute(
            """DELETE FROM team_memberships WHERE user_id = %s AND team_id IN
               (SELECT id FROM teams WHERE org_id = %s)""",
            (user_id, org_id),
        )
        await conn.commit()
        return Response(status_code=204)
