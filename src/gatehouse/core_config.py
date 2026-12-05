import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# No default credentials: compose supplies DATABASE_URL from POSTGRES_* (dev
# fallback below); bare process boot without it fails fast in db.open_pool.
DATABASE_URL = os.getenv("DATABASE_URL", "")
ORDER_HOLD_SECONDS = _int("ORDER_HOLD_SECONDS", 600)
WEBHOOK_RETRY_BASE_SECONDS = _int("WEBHOOK_RETRY_BASE_SECONDS", 2)
WEBHOOK_ALLOWED_HOSTS = {
    h.strip().lower() for h in os.getenv("WEBHOOK_ALLOWED_HOSTS", "").split(",") if h.strip()
}
