from contextlib import asynccontextmanager

import asyncio

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .core_errors import err, unhandled_handler, validation_handler
from .db import close_pool, open_pool
from .routes_auth import router as auth_router
from .routes_door import router as door_router
from .routes_events import router as events_router
from .routes_orders import router as orders_router
from .routes_orgs import router as orgs_router
from .routes_refunds import router as refunds_router
from .routes_teams import router as teams_router
from .routes_transfers import router as transfers_router
from .routes_waitlist import router as waitlist_router
from .routes_webhooks import router as webhooks_router
from .webhook_client import dispatcher as webhook_dispatcher


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await open_pool()
    task = asyncio.create_task(webhook_dispatcher(pool))
    yield
    task.cancel()
    await close_pool()


app = FastAPI(lifespan=lifespan)

JSON_BODY_CAP = 1_048_576  # 1 MB, same precedent as CSV imports


@app.middleware("http")
async def body_size_cap(request: Request, call_next):
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if request.url.path.startswith("/api/") and not ctype.startswith("multipart/"):
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                if int(cl) > JSON_BODY_CAP:
                    return err(413, "payload_too_large", "Body too large")
            except ValueError:
                return err(400, "validation_error", "Invalid request")
        else:
            # chunked / unknown length: count while reading, abort past the cap
            seen = 0
            chunks = []
            async for chunk in request.stream():
                seen += len(chunk)
                if seen > JSON_BODY_CAP:
                    return err(413, "payload_too_large", "Body too large")
                chunks.append(chunk)
            request._body = b"".join(chunks)
    return await call_next(request)

app.add_exception_handler(RequestValidationError, validation_handler)
app.add_exception_handler(Exception, unhandled_handler)
app.include_router(auth_router)
app.include_router(door_router)
app.include_router(events_router)
app.include_router(orders_router)
app.include_router(orgs_router)
app.include_router(refunds_router)
app.include_router(teams_router)
app.include_router(transfers_router)
app.include_router(waitlist_router)
app.include_router(webhooks_router)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    if request.url.path.startswith("/api/"):
        return err(404, "not_found", "Not found")
    return JSONResponse(status_code=404, content={"detail": "Not found"})


@app.get("/api/health")
async def health():
    return {"status": "ok"}
