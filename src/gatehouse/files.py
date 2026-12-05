"""Shared file-upload helpers (trust boundary: untrusted bytes in).

Centralizes the magic-byte cover sniff and CSV formula escaping so routes
don't reimplement them.
"""

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"


def sniff_cover(raw: bytes) -> str | None:
    """Return 'image/png' / 'image/jpeg' by magic bytes, else None."""
    if raw[:8] == PNG_MAGIC:
        return "image/png"
    if raw[:3] == JPEG_MAGIC:
        return "image/jpeg"
    return None


def excel_safe(v) -> str:
    """Prefix spreadsheet formula triggers so exports open safely."""
    s = "" if v is None else str(v)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s
