import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


DATABASE_URL = os.getenv("DATABASE_URL", "postgres://gatehouse:gatehouse@localhost:5432/gatehouse")
ORDER_HOLD_SECONDS = _int("ORDER_HOLD_SECONDS", 600)
WEBHOOK_RETRY_BASE_SECONDS = _int("WEBHOOK_RETRY_BASE_SECONDS", 2)
WEBHOOK_ALLOWED_HOSTS = {
    h.strip().lower() for h in os.getenv("WEBHOOK_ALLOWED_HOSTS", "").split(",") if h.strip()
}
JWT_SECRET = os.getenv("JWT_SECRET", "dev-secret-change-me")
