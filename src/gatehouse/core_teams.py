"""Nested-team helpers (Addendum A): subtree, covers, leads, visibility."""


async def user_teams(conn, org_id: str, user_id: str) -> list:
    rows = await (
        await conn.execute(
            """SELECT m.team_id, m.role FROM team_memberships m
               JOIN teams t ON t.id = m.team_id
               WHERE t.org_id = %s AND m.user_id = %s""",
            (org_id, user_id),
        )
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


async def subtree_ids(conn, team_id: str) -> set:
    rows = await (
        await conn.execute(
            """WITH RECURSIVE sub AS (
                 SELECT id FROM teams WHERE id = %s
                 UNION SELECT t.id FROM teams t JOIN sub s ON t.parent_team_id = s.id
               ) SELECT id FROM sub""",
            (team_id,),
        )
    ).fetchall()
    return {r[0] for r in rows}


async def ancestor_ids(conn, team_id: str) -> list:
    """Root-first ancestor chain (excluding self)."""
    out, cur = [], team_id
    for _ in range(10):
        r = await (
            await conn.execute("SELECT parent_team_id FROM teams WHERE id=%s", (cur,))
        ).fetchone()
        if not r or not r[0]:
            break
        out.append(r[0])
        cur = r[0]
    return out[::-1]


async def depth_of(conn, team_id: str) -> int:
    return len(await ancestor_ids(conn, team_id)) + 1


async def covers_event(conn, user_id: str, org_id: str, event_team_id: str | None) -> bool:
    """True if the user may see an event (owner checked by caller)."""
    if not event_team_id:
        return True
    teams = await user_teams(conn, org_id, user_id)
    if not teams:
        return True  # teamless staff sees everything
    for tid, _role in teams:
        if event_team_id in await subtree_ids(conn, tid):
            return True
    return False


async def leads_event(conn, user_id: str, org_id: str, event_team_id: str | None) -> bool:
    if not event_team_id:
        return False
    for tid, role in await user_teams(conn, org_id, user_id):
        if role == "lead" and event_team_id in await subtree_ids(conn, tid):
            return True
    return False


async def team_in_org(conn, org_id: str, team_id: str):
    return await (
        await conn.execute("SELECT id, org_id, name, parent_team_id FROM teams WHERE id=%s AND org_id=%s", (team_id, org_id))
    ).fetchone()


async def staff_covers(conn, org_id: str, team_id: str | None, user_id: str, is_owner: bool) -> bool:
    """Owner sees everything; staff sees covered events (teamless = all)."""
    if is_owner:
        return True
    return await covers_event(conn, user_id, org_id, team_id)


async def user_org_teams(conn, org_id: str, user_id: str) -> set:
    return {t for t, _r in await user_teams(conn, org_id, user_id)}
