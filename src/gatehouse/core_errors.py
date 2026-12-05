from fastapi import Request
from fastapi.responses import JSONResponse

import logging

logger = logging.getLogger("gatehouse")


def err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def validation_handler(request: Request, exc):
    return err(400, "validation_error", "Invalid request")


async def unhandled_handler(request: Request, exc: Exception):
    # Never leak internals; malformed input must be 4xx, crashes become generic 400 per spec NFR.
    # Path-only server log so silent failures stay diagnosable (never headers/bodies/secrets).
    logger.exception("unhandled %s %s: %r", request.method, request.url.path, exc)
    return err(400, "validation_error", "Invalid request")
