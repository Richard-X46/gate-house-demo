import hashlib
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import Header

from . import core_config as config
from .core_errors import err

SLUG_RE = re.compile(r"^[a-z0-9-]{3,40}$")


def new_id() -> str:
    return uuid.uuid4().hex


def utc_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode(), hashed.encode())
    except Exception:
        return False


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def valid_slug(s: str) -> bool:
    return bool(SLUG_RE.match(s or ""))


def public_user(row) -> dict:
    # row: (id, email, name, created_at)
    uid, email, name, created_at = row[0], row[1], row[2], row[3]
    return {"id": uid, "email": email, "name": name, "created_at": utc_z(created_at)}


def public_org(row) -> dict:
    # row: (id, name, slug, created_at)
    return {"id": row[0], "name": row[1], "slug": row[2], "created_at": utc_z(row[3])}


async def create_token(conn, user_id: str) -> tuple[str, datetime]:
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=24)
    await conn.execute(
        "INSERT INTO auth_tokens (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
        (sha256_hex(token), user_id, expires),
    )
    return token, expires


async def get_user_by_token(conn, token: str):
    th = sha256_hex(token)
    row = await (await conn.execute(
            """SELECT u.id, u.email, u.name, u.created_at
               FROM auth_tokens t JOIN users u ON u.id = t.user_id
               WHERE t.token_hash = %s AND t.expires_at > now()""",
            (th,),
        )).fetchone()
    return row


async def auth_user(conn, authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization[len("Bearer "):].strip()
    if not token:
        return None
    return await get_user_by_token(conn, token)


def bearer(authorization: str | None = Header(default=None)):
    return authorization


async def membership(conn, org_id: str, user_id: str):
    row = await (await conn.execute(
            "SELECT role FROM memberships WHERE org_id = %s AND user_id = %s",
            (org_id, user_id),
        )).fetchone()
    return row[0] if row else None


async def org_exists(conn, org_id: str) -> bool:
    row = await (await conn.execute("SELECT 1 FROM orgs WHERE id = %s", (org_id,))).fetchone()
    return row is not None
