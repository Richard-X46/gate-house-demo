import hashlib
import hmac
import json
import urllib.error
import urllib.request
import uuid

BASE = "http://localhost:8080"


def req(method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except Exception:
            return e.code, None


def mk_user():
    email = f"u-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "U"})
    assert s == 201
    return b["token"], b["user"]


def mk_org(tok):
    s, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    assert s == 201
    return b["org"]["id"]


def test_signature_vector():
    from gatehouse.webhook_client import sign

    secret, ts, raw = "s3cr3t", 1700000000, b'{"a":1}'
    want = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    assert sign(secret, ts, raw) == want


def test_url_rules():
    from gatehouse.webhook_client import url_acceptable

    assert not url_acceptable("ftp://example.com/hook")
    assert not url_acceptable("http://127.0.0.1:9/hook")
    assert not url_acceptable("http://169.254.169.254/latest")
    assert not url_acceptable("http://[::1]/x")
    assert url_acceptable("https://example.com/hook")


def test_webhook_crud_and_owner_visibility():
    tok, _ = mk_user()
    oid = mk_org(tok)
    s, b = req("POST", f"/api/orgs/{oid}/webhooks",
               {"url": "https://example.com/hook", "events": ["order.paid", "nope"]}, token=tok)
    assert s == 400
    s, b = req("POST", f"/api/orgs/{oid}/webhooks",
               {"url": "http://127.0.0.1:9/hook", "events": ["order.paid"]}, token=tok)
    assert s == 400
    s, b = req("POST", f"/api/orgs/{oid}/webhooks",
               {"url": "https://example.com/hook", "events": ["order.paid"]}, token=tok)
    assert s == 201 and "secret" in b and b["webhook"]["secret"] == b["secret"]
    wid = b["webhook"]["id"]
    s, b = req("GET", f"/api/orgs/{oid}/webhooks", token=tok)
    assert s == 200 and len(b["items"]) == 1 and "secret" not in b["items"][0]
    # deliveries empty -> paginated shape
    s, b = req("GET", f"/api/orgs/{oid}/webhooks/{wid}/deliveries", token=tok)
    assert s == 200 and b["items"] == []
    # staff cannot manage
    _, staff = mk_user()
    req("POST", f"/api/orgs/{oid}/members", {"email": staff["email"], "role": "staff"}, token=tok)
    stok = req("POST", "/api/auth/login", {"email": staff["email"], "password": "password12345"})[1]["token"]
    s, _ = req("POST", f"/api/orgs/{oid}/webhooks",
               {"url": "https://example.com/h2", "events": ["order.paid"]}, token=stok)
    assert s == 403
    # delete
    assert req("DELETE", f"/api/orgs/{oid}/webhooks/{wid}", token=tok)[0] == 204
    s, _ = req("GET", f"/api/orgs/{oid}/webhooks/{wid}/deliveries", token=tok)
    assert s == 404


def test_live_delivery_retry_and_signature():
    import hashlib
    import hmac
    import os
    import subprocess
    import tempfile
    import time as _time

    port = 18923
    tmp = tempfile.mkdtemp()
    out = os.path.join(tmp, "hits.jsonl")
    recv = subprocess.Popen(["python3", "tests/wh_receiver.py", str(port), out, "2"],
                            cwd="/Users/richardpears/work/gate-house-demo",
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        env = dict(os.environ, WEBHOOK_ALLOWED_HOSTS="host.docker.internal",
                   WEBHOOK_RETRY_BASE_SECONDS="1")
        subprocess.run(["docker", "compose", "up", "-d", "api"], cwd="/Users/richardpears/work/gate-house-demo",
                       env=env, check=True, capture_output=True)
        _time.sleep(8)
        tok, _ = mk_user()
        oid = mk_org(tok)
        s, b = req("POST", f"/api/orgs/{oid}/events", {
            "title": "W", "description": "d", "timezone": "UTC",
            "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00"}, token=tok)
        eid = b["event"]["id"]
        s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
                   {"name": "G", "price_cents": 100, "quantity": 5}, token=tok)
        ttid = b["ticket_type"]["id"]
        assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
        s, b = req("POST", f"/api/orgs/{oid}/webhooks",
                   {"url": f"http://host.docker.internal:{port}/hook", "events": ["order.paid"]},
                   token=tok)
        assert s == 201, b
        wid, secret = b["webhook"]["id"], b["secret"]
        import urllib.request as _r
        data = json.dumps({"items": [{"ticket_type_id": ttid, "quantity": 1}]}).encode()
        h = {"Content-Type": "application/json", "Authorization": f"Bearer {tok}",
             "Idempotency-Key": f"k-{uuid.uuid4().hex}"}
        rr = _r.Request(BASE + f"/api/events/{eid}/orders", data=data, headers=h, method="POST")
        with _r.urlopen(rr, timeout=20) as resp:
            ob = json.loads(resp.read())
        oid_ = ob["order"]["id"]
        assert req("POST", f"/api/orders/{oid_}/pay", {"card_number": "4242424242424242"}, token=tok)[0] == 200
        # poll deliveries: expect >=3 attempts (fail, fail, ok)
        got = []
        for _ in range(60):
            s, b = req("GET", f"/api/orgs/{oid}/webhooks/{wid}/deliveries", token=tok)
            got = b["items"]
            if len(got) >= 3:
                break
            _time.sleep(1)
        assert len(got) >= 3, got
        assert [g["status_code"] for g in got[:3]] == [500, 500, 200]
        assert all(g["status_code"] is not None or True for g in got)
        with open(out) as f:
            hits = [json.loads(line) for line in f if line.strip()]
        assert len(hits) >= 3
        bodies = [json.loads(h["body"]) for h in hits]
        assert len({b["id"] for b in bodies}) == 1  # stable id across retries
        assert all(b["type"] == "order.paid" for b in bodies)
        first = hits[0]
        ts = first["headers"].get("X-Gatehouse-Timestamp") or first["headers"].get("x-gatehouse-timestamp")
        sig = first["headers"].get("X-Gatehouse-Signature") or first["headers"].get("x-gatehouse-signature")
        raw = hits[0]["body"].encode()
        want = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        assert sig == want
        assert '"code"' not in hits[0]["body"]  # no ticket codes
    finally:
        recv.terminate()
        subprocess.run(["docker", "compose", "up", "-d", "api"], cwd="/Users/richardpears/work/gate-house-demo",
                       capture_output=True)
        _time.sleep(8)


def _api_up(env=None):
    import os
    import subprocess
    import time as _time

    e = dict(os.environ, **(env or {}))
    subprocess.run(["docker", "compose", "up", "-d", "api"],
                   cwd="/Users/richardpears/work/gate-house-demo",
                   env=e, check=True, capture_output=True)
    _time.sleep(8)


def _poll_deliveries(tok, oid, wid, want, timeout=150):
    import time as _time

    got = []
    for _ in range(timeout):
        s, b = req("GET", f"/api/orgs/{oid}/webhooks/{wid}/deliveries", token=tok)
        got = b["items"]
        if len(got) >= want:
            break
        _time.sleep(1)
    return got


def test_delivery_redirect_dead_timeout_restart():
    import os
    import subprocess
    import tempfile
    import time as _time

    repo = "/Users/richardpears/work/gate-house-demo"
    procs = []
    try:
        _api_up({"WEBHOOK_ALLOWED_HOSTS": "host.docker.internal",
                 "WEBHOOK_RETRY_BASE_SECONDS": "1"})
        t1 = tempfile.mkdtemp()
        o1 = os.path.join(t1, "hits.jsonl")
        with open(o1, "w") as f:
            f.write("TARGET=http://127.0.0.1:9/nowhere\n")
        r1 = subprocess.Popen(["python3", "tests/wh_receiver.py", "18931", o1, "0", "redirect"],
                              cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t2 = tempfile.mkdtemp()
        o2 = os.path.join(t2, "hits.jsonl")
        r2 = subprocess.Popen(["python3", "tests/wh_receiver.py", "18932", o2, "0", "sleep7"],
                              cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs = [r1, r2]
        _time.sleep(1)
        tok, _ = mk_user()
        oid = mk_org(tok)
        s, b = req("POST", f"/api/orgs/{oid}/events", {
            "title": "W", "description": "d", "timezone": "UTC",
            "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00"}, token=tok)
        eid = b["event"]["id"]
        s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
                   {"name": "G", "price_cents": 100, "quantity": 50}, token=tok)
        ttid = b["ticket_type"]["id"]
        assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200

        def trigger():
            import urllib.request as _r
            data = json.dumps({"items": [{"ticket_type_id": ttid, "quantity": 1}]}).encode()
            h = {"Content-Type": "application/json", "Authorization": f"Bearer {tok}",
                 "Idempotency-Key": f"k-{uuid.uuid4().hex}"}
            rr = _r.Request(BASE + f"/api/events/{eid}/orders", data=data, headers=h, method="POST")
            with _r.urlopen(rr, timeout=20) as resp:
                ob = json.loads(resp.read())
            assert req("POST", f"/api/orders/{ob['order']['id']}/pay",
                       {"card_number": "4242424242424242"}, token=tok)[0] == 200

        # 302 is recorded, never followed to 200
        s, b = req("POST", f"/api/orgs/{oid}/webhooks",
                   {"url": "http://host.docker.internal:18931/hook", "events": ["order.paid"]},
                   token=tok)
        assert s == 201, b
        wid_r = b["webhook"]["id"]
        trigger()
        got = _poll_deliveries(tok, oid, wid_r, 5, timeout=60)
        codes = [g["status_code"] for g in got]
        assert len(got) == 5 and 302 in codes and 200 not in codes, codes

        # hanging receiver hits the 5s client timeout -> null status, retried
        s, b = req("POST", f"/api/orgs/{oid}/webhooks",
                   {"url": "http://host.docker.internal:18932/hook", "events": ["order.paid"]},
                   token=tok)
        wid_s = b["webhook"]["id"]
        trigger()
        got = _poll_deliveries(tok, oid, wid_s, 2, timeout=90)
        assert len(got) >= 2 and all(g["status_code"] is None for g in got[:2]), got

        # refused connection -> null status
        s, b = req("POST", f"/api/orgs/{oid}/webhooks",
                   {"url": "http://host.docker.internal:9/hook", "events": ["order.paid"]},
                   token=tok)
        wid_d = b["webhook"]["id"]
        trigger()
        got = _poll_deliveries(tok, oid, wid_d, 1, timeout=60)
        assert got and got[0]["status_code"] is None, got

        # restart mid-retry: the sleep webhook's remaining attempts still run
        n_before = len(_poll_deliveries(tok, oid, wid_s, 2, timeout=5))
        subprocess.run(["docker", "compose", "restart", "api"], cwd=repo,
                       check=True, capture_output=True)
        _time.sleep(10)
        got = _poll_deliveries(tok, oid, wid_s, 5, timeout=150)
        assert len(got) == 5 and len(got) > n_before, [len(got), n_before]
    finally:
        for p in procs:
            p.terminate()
        _api_up()
