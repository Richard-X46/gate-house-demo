"""Wall-clock <-> UTC conversion with DST gap/fold handling (stdlib zoneinfo)."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class BadZone(Exception):
    pass


class BadLocalTime(Exception):
    pass


class InvalidLocalTime(Exception):
    """Local time never happened (DST spring-forward gap)."""


def ensure_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "")
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise BadZone()


def parse_wall_to_utc(tz: ZoneInfo, s: str) -> datetime:
    """'2027-03-14T10:00' -> aware UTC. Raises BadLocalTime / InvalidLocalTime."""
    try:
        naive = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        raise BadLocalTime()
    if naive.tzinfo is not None:
        raise BadLocalTime()
    aware = naive.replace(tzinfo=tz, fold=0)  # fold=0 -> earlier occurrence
    utc = aware.astimezone(timezone.utc)
    back = utc.astimezone(tz)
    if back.replace(tzinfo=None).isoformat() != naive.isoformat():
        raise InvalidLocalTime()
    return utc


def parse_utc_nullable(s) -> datetime | None:
    if s is None:
        return None
    if not isinstance(s, str):
        raise BadLocalTime()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        raise BadLocalTime()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
