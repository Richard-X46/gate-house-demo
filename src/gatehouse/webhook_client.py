"""Outbound webhook client (trust boundary: the only network egress).

Routes live in routes_webhooks.py; this module owns signing, SSRF validation,
DNS-pinned delivery and the retry dispatcher. No HTTP route code here.
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import socket
import time
import urllib.parse
from datetime import datetime, timezone

from . import core_config as config


def sign(secret: str, ts: int, raw: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()


def host_allowed(hostname: str) -> bool:
    return hostname.lower() in config.WEBHOOK_ALLOWED_HOSTS


def url_acceptable(url: str) -> bool:
    """http(s) only; no non-public targets unless allowlisted."""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    if host_allowed(p.hostname):
        return True
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except Exception:
        return False
    ips = {info[4][0] for info in infos}
    if not ips:
        return False
    for s in ips:
        try:
            ip = ipaddress.ip_address(s)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def _global_ips(hostname: str, port: int, enforce_public: bool = True) -> list | None:
    """Resolve once; return sorted IPs, or None if any answer isn't public.

    With enforce_public=False (explicitly allowlisted hosts), any resolved
    address is accepted — but the caller still pins to that same answer.
    """
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except Exception:
        return None
    ips = sorted({info[4][0] for info in infos})
    if not ips:
        return None
    if not enforce_public:
        return ips
    for s in ips:
        try:
            if not ipaddress.ip_address(s).is_global:
                return None
        except ValueError:
            return None
    return ips


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """TCP goes to the validated IP; Host header keeps the original hostname."""

    def connect(self):
        self.sock = socket.create_connection(
            (self._pin_ip, self.port), self.timeout, self.source_address
        )
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(_PinnedHTTPConnection, http.client.HTTPSConnection):
    """As above, but TLS SNI + cert verification still use the real hostname."""

    def connect(self):
        _PinnedHTTPConnection.connect(self)
        if self._tunnel_host:
            server_hostname = self._tunnel_host.split(":", 0)[0]
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


def _deliver_pinned(url: str, raw: bytes, headers: dict, timeout: float = 5.0) -> int | None:
    """POST with DNS pinned: the check and the connect use the same validated IP.

    Never follows redirects (http.client doesn't); any failure returns None.
    """
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return None
        port = p.port or (443 if p.scheme == "https" else 80)
        ips = _global_ips(p.hostname, port, enforce_public=not host_allowed(p.hostname))
        if not ips:
            return None
        cls = _PinnedHTTPSConnection if p.scheme == "https" else _PinnedHTTPConnection
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        conn = cls(p.hostname, port, timeout=timeout)
        conn._pin_ip = ips[0]
        conn.request("POST", path, body=raw, headers=headers)
        resp = conn.getresponse()
        resp.read()
        code = resp.status
        conn.close()
        return code
    except Exception:
        return None


async def deliver_one(pool, wid: str, evt: tuple) -> None:
    eid, wtype, payload, attempts = evt
    async with pool.connection() as conn:
        w = await (
            await conn.execute("SELECT url, secret FROM webhooks WHERE id=%s", (wid,))
        ).fetchone()
        if not w:
            await conn.execute("UPDATE webhook_events SET done=TRUE WHERE id=%s", (eid,))
            await conn.commit()
            return
        url, secret = w
        raw = json.dumps(payload).encode()
        ts = int(time.time())
        ok, code = False, None
        if url_acceptable(url):
            import asyncio as _aio

            headers = {"Content-Type": "application/json",
                       "X-Gatehouse-Timestamp": str(ts),
                       "X-Gatehouse-Signature": sign(secret, ts, raw)}
            try:
                code = await _aio.to_thread(_deliver_pinned, url, raw, headers)
            except Exception:
                code = None
            ok = code is not None and 200 <= code < 300
        await conn.execute(
            "INSERT INTO webhook_attempts (webhook_id, event_id, status_code) VALUES (%s,%s,%s)",
            (wid, eid, code),
        )
        n = attempts + 1
        if ok or n >= 5:
            await conn.execute(
                "UPDATE webhook_events SET attempts=%s, done=TRUE WHERE id=%s", (n, eid)
            )
        else:
            import datetime as _dt

            wait = config.WEBHOOK_RETRY_BASE_SECONDS * (2 ** (n - 1))
            nxt = datetime.now(timezone.utc) + _dt.timedelta(seconds=wait)
            await conn.execute(
                "UPDATE webhook_events SET attempts=%s, next_retry_at=%s WHERE id=%s", (n, nxt, eid)
            )
        await conn.commit()


async def dispatcher(pool) -> None:
    import asyncio as _aio

    while True:
        try:
            async with pool.connection() as conn:
                rows = await (
                    await conn.execute(
                        """SELECT id, webhook_id, type, payload, attempts FROM webhook_events
                           WHERE done=FALSE AND attempts < 5 AND next_retry_at <= now()
                           ORDER BY created_at ASC LIMIT 20 FOR UPDATE SKIP LOCKED""",
                    )
                ).fetchall()
                ids = [(r[1], (r[0], r[2], r[3], r[4])) for r in rows]
                await conn.commit()
            for wid, evt in ids:
                try:
                    await deliver_one(pool, wid, evt)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            await _aio.sleep(1)
        except Exception:
            return
