# Skill: python-api (generic FastAPI + psycopg patterns)

## Error envelope
```python
def err(status: int, code: str, message: str):
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})
```

## Pool accessor (don't import the variable)
```python
pool: AsyncConnectionPool | None = None
async def get_pool():
    assert pool is not None, "pool not open"
    return pool
```

## Awaited fetch (psycopg3 async)
```python
row = await (await conn.execute("SELECT ... WHERE id = %s", (x,))).fetchone()
count = (await (await conn.execute("SELECT count(*) ...", args)).fetchone())[0]
rows = await (await conn.execute(q, args)).fetchall()
```

## Last-owner style guard
Lock before counting: `SELECT ... FOR UPDATE`, then `count(*)`, then act —
same transaction, so concurrent demotes serialize.
