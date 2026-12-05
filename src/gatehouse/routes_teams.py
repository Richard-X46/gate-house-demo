from fastapi import APIRouter, Request
from fastapi.responses import Response

from .core_auth import auth_user, membership, new_id, org_exists
from .core_errors import err
from .core_pagination import decode_cursor, encode_cursor, parse_limit
from .core_teams import ancestor_ids, depth_of, subtree_ids, team_in_org, user_org_teams
from .db import get_pool

router = APIRouter()


def _team_dict(r) -> dict:
    return {"id": r[0], "org_id": r[1], "name": r[2], "parent_team_id": r[3],
            "created_at": r[4].isoformat().replace("+00:00", "Z")}


async def _member_role(conn, org_id: str, user_id: str):
    if not await org_exists(conn, org_id):
        return None
    return await membership(conn, org_id, user_id)


async def _can_manage(conn, org_id: str, team_id: str, user_id: str, is_owner: bool) -> bool:
    """Owner: anywhere. Lead: team or any ancestor."""
    if is_owner:
        return True
    mine = await user_org_teams(conn, org_id, user_id)
    if team_id in mine:
        r = await (
            await conn.execute(
                "SELECT role FROM team_memberships WHERE team_id=%s AND user_id=%s", (team_id, user_id)
            )
        ).fetchone()
        if r and r[0] == "lead":
            return True
    for anc in await ancestor_ids(conn, team_id):
        if anc in mine:
            r = await (
                await conn.execute(
                    "SELECT role FROM team_memberships WHERE team_id=%s AND user_id=%s", (anc, user_id)
                )
            ).fetchone()
            if r and r[0] == "lead":
                return True
    return False


@router.post("/api/orgs/{org_id}/teams", status_code=201)
async def create_team(org_id: str, request: Request):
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
        name = (body.get("name") or "").strip() if isinstance(body.get("name"), str) else ""
        parent = body.get("parent_team_id")
        if not name:
            return err(400, "validation_error", "Name required")
        if parent is not None and not isinstance(parent, str):
            return err(400, "validation_error", "Invalid parent")
        if parent:
            prow = await team_in_org(conn, org_id, parent)
            if not prow:
                return err(404, "not_found", "Not found")
            if role != "owner" and not await _can_manage(conn, org_id, parent, user[0], False):
                return err(403, "forbidden", "Forbidden")
            if await depth_of(conn, parent) + 1 > 5:
                return err(400, "team_too_deep", "Too deep")
        elif role != "owner":
            return err(403, "forbidden", "Forbidden")
        tid = new_id()
        await conn.execute(
            "INSERT INTO teams (id, org_id, name, parent_team_id) VALUES (%s,%s,%s,%s)",
            (tid, org_id, name, parent),
        )
        await conn.commit()
        row = await (
            await conn.execute("SELECT id, org_id, name, parent_team_id, created_at FROM teams WHERE id=%s", (tid,))
        ).fetchone()
        return {"team": _team_dict(row)}


@router.get("/api/orgs/{org_id}/teams")
async def list_teams(org_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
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
        q = "SELECT id, org_id, name, parent_team_id, created_at FROM teams WHERE org_id=%s"
        args: list = [org_id]
        if cur_c:
            q += " AND (created_at, id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY created_at ASC, id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [{"id": r[0], "name": r[2], "parent_team_id": r[3]} for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][4].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.patch("/api/orgs/{org_id}/teams/{team_id}")
async def patch_team(org_id: str, team_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        if role != "owner":
            return err(403, "forbidden", "Forbidden")
        row = await team_in_org(conn, org_id, team_id)
        if not row:
            return err(404, "not_found", "Not found")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        name = row[2]
        parent = row[3]
        if "name" in body:
            if not isinstance(body["name"], str) or not body["name"].strip():
                return err(400, "validation_error", "Invalid name")
            name = body["name"].strip()
        if "parent_team_id" in body:
            parent = body["parent_team_id"]
            if parent is not None and not isinstance(parent, str):
                return err(400, "validation_error", "Invalid parent")
            if parent:
                prow = await team_in_org(conn, org_id, parent)
                if not prow:
                    return err(404, "not_found", "Not found")
                if team_id == parent or parent in await subtree_ids(conn, team_id):
                    return err(400, "team_cycle", "Cycle")
                # max depth over moved subtree
                kids = await subtree_ids(conn, team_id)
                max_rel = 0
                for k in kids:
                    rel = len(await ancestor_ids(conn, k)) - len(await ancestor_ids(conn, team_id))
                    max_rel = max(max_rel, rel)
                if await depth_of(conn, parent) + 1 + max_rel > 5:
                    return err(400, "team_too_deep", "Too deep")
        await conn.execute(
            "UPDATE teams SET name=%s, parent_team_id=%s WHERE id=%s", (name, parent, team_id)
        )
        await conn.commit()
        row = await (
            await conn.execute("SELECT id, org_id, name, parent_team_id, created_at FROM teams WHERE id=%s", (team_id,))
        ).fetchone()
        return {"team": _team_dict(row)}


@router.delete("/api/orgs/{org_id}/teams/{team_id}", status_code=204)
async def delete_team(org_id: str, team_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        if role != "owner":
            return err(403, "forbidden", "Forbidden")
        row = await team_in_org(conn, org_id, team_id)
        if not row:
            return err(404, "not_found", "Not found")
        kids = await (
            await conn.execute("SELECT count(*) FROM teams WHERE parent_team_id=%s", (team_id,))
        ).fetchone()
        evs = await (
            await conn.execute("SELECT count(*) FROM events WHERE team_id=%s", (team_id,))
        ).fetchone()
        if kids[0] > 0 or evs[0] > 0:
            return err(409, "team_not_empty", "Not empty")
        await conn.execute("DELETE FROM teams WHERE id=%s", (team_id,))
        await conn.commit()
        return Response(status_code=204)


def _pub_user(r) -> dict:
    return {"id": r[0], "email": r[1], "name": r[2],
            "created_at": r[3].isoformat().replace("+00:00", "Z")}


@router.get("/api/orgs/{org_id}/teams/{team_id}/members")
async def team_members(org_id: str, team_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        if await _member_role(conn, org_id, user[0]) is None:
            return err(404, "not_found", "Not found")
        if not await team_in_org(conn, org_id, team_id):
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
        q = """SELECT u.id, u.email, u.name, u.created_at, m.role, m.created_at
               FROM team_memberships m JOIN users u ON u.id = m.user_id
               WHERE m.team_id=%s"""
        args: list = [team_id]
        if cur_c:
            q += " AND (m.created_at, u.id) > (%s, %s)"
            args += [cur_c, cur_i]
        q += " ORDER BY m.created_at ASC, u.id ASC LIMIT %s"
        args.append(limit + 1)
        rows = await (await conn.execute(q, tuple(args))).fetchall()
        items = [{"user": _pub_user(r), "role": r[4]} for r in rows[:limit]]
        nxt = encode_cursor(rows[limit][5].isoformat(), rows[limit][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}


@router.post("/api/orgs/{org_id}/teams/{team_id}/members", status_code=201)
async def team_add(org_id: str, team_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, user[0])
        if role is None:
            return err(404, "not_found", "Not found")
        if not await team_in_org(conn, org_id, team_id):
            return err(404, "not_found", "Not found")
        if role != "owner" and not await _can_manage(conn, org_id, team_id, user[0], False):
            return err(403, "forbidden", "Forbidden")
        try:
            body = await request.json()
        except Exception:
            return err(400, "validation_error", "Invalid JSON")
        uid, nrole = body.get("user_id"), body.get("role")
        if not isinstance(uid, str) or nrole not in ("lead", "member"):
            return err(400, "validation_error", "Invalid member")
        trow = await (
            await conn.execute("SELECT id, email, name, created_at FROM users WHERE id=%s", (uid,))
        ).fetchone()
        if not trow:
            return err(404, "not_found", "Not found")
        if await membership(conn, org_id, uid) is None:
            return err(404, "not_found", "Not an org member")
        dup = await (
            await conn.execute(
                "SELECT 1 FROM team_memberships WHERE team_id=%s AND user_id=%s", (team_id, uid)
            )
        ).fetchone()
        if dup:
            return err(409, "already_member", "Already in team")
        if role != "owner":
            # lead may only add users already in this subtree
            sub = await subtree_ids(conn, team_id)
            inside = False
            for t in await user_org_teams(conn, org_id, uid):
                if t in sub:
                    inside = True
                    break
            if not inside:
                await conn.rollback()
                return err(403, "forbidden", "First team needs an owner")
        await conn.execute(
            "INSERT INTO team_memberships (team_id, user_id, role) VALUES (%s,%s,%s)",
            (team_id, uid, nrole),
        )
        await conn.commit()
        return {"team_id": team_id, "user": _pub_user(trow), "role": nrole}


@router.delete("/api/orgs/{org_id}/teams/{team_id}/members/{user_id}", status_code=204)
async def team_remove(org_id: str, team_id: str, user_id: str, request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        me = await auth_user(conn, request.headers.get("authorization"))
        if not me:
            return err(401, "unauthenticated", "Invalid token")
        role = await _member_role(conn, org_id, me[0])
        if role is None:
            return err(404, "not_found", "Not found")
        if not await team_in_org(conn, org_id, team_id):
            return err(404, "not_found", "Not found")
        if role != "owner" and not await _can_manage(conn, org_id, team_id, me[0], False):
            return err(403, "forbidden", "Forbidden")
        cur = await (
            await conn.execute(
                "SELECT role FROM team_memberships WHERE team_id=%s AND user_id=%s", (team_id, user_id)
            )
        ).fetchone()
        if not cur:
            return err(404, "not_found", "Not found")
        if role != "owner":
            # lead cannot remove a user's last team (incl. self)
            rest = await user_org_teams(conn, org_id, user_id)
            rest.discard(team_id)
            if not rest:
                await conn.rollback()
                return err(403, "forbidden", "Last team needs an owner")
        await conn.execute(
            "DELETE FROM team_memberships WHERE team_id=%s AND user_id=%s", (team_id, user_id)
        )
        await conn.commit()
        return Response(status_code=204)
