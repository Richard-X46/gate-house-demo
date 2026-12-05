from pathlib import Path

import psycopg
from psycopg_pool import AsyncConnectionPool

from . import core_config as config

pool: AsyncConnectionPool | None = None


async def open_pool() -> AsyncConnectionPool:
    global pool
    if pool is None:
        if not config.DATABASE_URL:
            raise RuntimeError("DATABASE_URL is required (set it in the environment)")
        pool = AsyncConnectionPool(config.DATABASE_URL, open=False, max_size=20)
        await pool.open()
        await _apply_schema()
    return pool


async def close_pool() -> None:
    global pool
    if pool is not None:
        await pool.close()
        pool = None


async def _apply_schema() -> None:
    schema = Path(__file__).resolve().parents[2] / "db" / "schema.sql"
    sql = schema.read_text()
    assert pool is not None
    async with pool.connection() as conn:
        await conn.execute(sql)  # ty: ignore[no-matching-overload] — stubs want LiteralString; runtime accepts str
        await conn.commit()


async def get_pool() -> AsyncConnectionPool:
    assert pool is not None, "pool not open"
    return pool


async def db_ready() -> bool:
    try:
        assert pool is not None
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True
    except Exception:
        return False
