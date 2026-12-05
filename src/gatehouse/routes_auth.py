from fastapi import APIRouter, Request

import asyncio

from .core_auth import (
    auth_user,
    bearer,
    create_token,
    hash_password,
    new_id,
    public_user,
    sha256_hex,
    verify_password,
)
from .core_errors import err
from .db import get_pool

router = APIRouter()

# Real bcrypt hash of a throwaway: unknown-email logins cost the same as real
# ones, closing the account-enumeration timing channel (1.2). Computed once.
_DUMMY_HASH = hash_password("gatehouse-nonexistent-login")


def _user_dict(row) -> dict:
    return public_user(row)


@router.post("/api/auth/register", status_code=201)
async def register(request: Request):
    try:
        body = await request.json()
    except Exception:
        return err(400, "validation_error", "Invalid JSON")
    email = (body.get("email") or "").strip()
    password = body.get("password") or ""
    name = (body.get("name") or "").strip()
    if not email or "@" not in email:
        return err(400, "validation_error", "Invalid email")
    if not isinstance(password, str) or not (10 <= len(password) <= 1024):
        return err(400, "validation_error", "Password must be 10-1024 chars")
    if not name:
        return err(400, "validation_error", "Name required")

    pool = await get_pool()
    async with pool.connection() as conn:
        existing = await (await conn.execute("SELECT 1 FROM users WHERE email_lower = %s", (email.lower(),))).fetchone()
        if existing:
            return err(409, "email_taken", "Email already taken")
        uid = new_id()
        pw_hash = await asyncio.to_thread(hash_password, password)
        await conn.execute(
            "INSERT INTO users (id, email, email_lower, name, pw_hash) VALUES (%s, %s, %s, %s, %s)",
            (uid, email, email.lower(), name, pw_hash),
        )
        token, _ = await create_token(conn, uid)
        await conn.commit()
        row = await (await conn.execute(
                "SELECT id, email, name, created_at FROM users WHERE id = %s", (uid,)
            )).fetchone()
        return {"user": _user_dict(row), "token": token}


@router.post("/api/auth/login")
async def login(request: Request):
    try:
        body = await request.json()
    except Exception:
        return err(400, "validation_error", "Invalid JSON")
    email = (body.get("email") or "").strip()
    password = body.get("password") or ""
    if not email or not isinstance(password, str) or not password:
        return err(401, "unauthenticated", "Invalid credentials")

    pool = await get_pool()
    async with pool.connection() as conn:
        # per-email serialization: concurrent failures can't overshoot the window
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (email.lower(),))
        # throttle first: even correct password is 429 inside window
        cnt = (await (await conn.execute(
                "SELECT count(*) FROM login_attempts WHERE email_lower = %s AND attempted_at > now() - interval '60 seconds'",
                (email.lower(),),
            )).fetchone())[0]
        if cnt >= 10:
            return err(429, "rate_limited", "Too many attempts")

        row = await (await conn.execute(
                "SELECT id, email, name, created_at, pw_hash FROM users WHERE email_lower = %s",
                (email.lower(),),
            )).fetchone()
        ok = await asyncio.to_thread(verify_password, password, row[4] if row else _DUMMY_HASH)
        if not row or not ok:
            await conn.execute(
                "INSERT INTO login_attempts (email_lower) VALUES (%s)", (email.lower(),)
            )
            await conn.commit()
            return err(401, "unauthenticated", "Invalid credentials")
        token, _ = await create_token(conn, row[0])
        await conn.commit()
        return {"user": {"id": row[0], "email": row[1], "name": row[2], "created_at": row[3].isoformat().replace("+00:00", "Z") if hasattr(row[3], "isoformat") else str(row[3])}, "token": token}


@router.post("/api/auth/logout", status_code=204)
async def logout(request: Request):
    auth = request.headers.get("authorization")
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, auth)
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        token = auth[len("Bearer "):].strip()
        await conn.execute(
            "DELETE FROM auth_tokens WHERE token_hash = %s", (sha256_hex(token),)
        )
        await conn.commit()
        from fastapi.responses import Response

        return Response(status_code=204)


@router.get("/api/me")
async def me(request: Request):
    pool = await get_pool()
    async with pool.connection() as conn:
        user = await auth_user(conn, request.headers.get("authorization"))
        if not user:
            return err(401, "unauthenticated", "Invalid token")
        return {"user": public_user(user)}
