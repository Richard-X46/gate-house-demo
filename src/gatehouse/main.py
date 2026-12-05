from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .core_errors import err, unhandled_handler, validation_handler
from .db import close_pool, open_pool
from .routes_auth import router as auth_router
from .routes_events import router as events_router
from .routes_orders import router as orders_router
from .routes_orgs import router as orgs_router
from .routes_refunds import router as refunds_router
from .routes_waitlist import router as waitlist_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    await open_pool()
    yield
    await close_pool()


app = FastAPI(lifespan=lifespan)

app.add_exception_handler(RequestValidationError, validation_handler)
app.add_exception_handler(Exception, unhandled_handler)
app.include_router(auth_router)
app.include_router(events_router)
app.include_router(orders_router)
app.include_router(orgs_router)
app.include_router(refunds_router)
app.include_router(waitlist_router)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    if request.url.path.startswith("/api/"):
        return err(404, "not_found", "Not found")
    return JSONResponse(status_code=404, content={"detail": "Not found"})


@app.get("/api/health")
async def health():
    return {"status": "ok"}
