import base64
import json


def encode_cursor(created_at: str, row_id: str) -> str:
    raw = json.dumps({"c": created_at, "i": row_id}).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode() + b"==")
        obj = json.loads(raw)
        return str(obj["c"]), str(obj["i"])
    except Exception:
        raise ValueError("bad cursor")


def parse_limit(limit: int | None) -> int:
    if limit is None:
        return 50
    if limit < 1:
        raise ValueError("bad limit")
    return min(limit, 100)
