"""Concurrency: oversell / same-key / double-pay races (stdlib threads, live API)."""
import concurrent.futures
import json
import urllib.error
import urllib.request
import uuid

BASE = "http://localhost:8080"
OK = "4242424242424242"


def req(method, path, body=None, token=None, key=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if key is not None:
        h["Idempotency-Key"] = key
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
    except Exception as e:
        return -1, str(e)


def prep(qty=5, price=100):
    email = f"c-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "C"})
    assert s == 201
    tok = b["token"]
    s, org = req("POST", "/api/orgs", {"name": "N", "slug": f"c-{uuid.uuid4().hex[:8]}"}, token=tok)
    oid = org["org"]["id"]
    s, ev = req("POST", f"/api/orgs/{oid}/events", {
        "title": "S", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00"}, token=tok)
    eid = ev["event"]["id"]
    s, tt = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
                {"name": "GA", "price_cents": price, "quantity": qty}, token=tok)
    ttid = tt["ticket_type"]["id"]
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    return tok, eid, ttid


def test_last_unit_race_no_oversell():
    tok, eid, ttid = prep(qty=5)
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
        futs = [ex.submit(req, "POST", f"/api/events/{eid}/orders",
                           {"items": [{"ticket_type_id": ttid, "quantity": 1}]},
                           tok, f"race-{uuid.uuid4().hex}")
                for _ in range(20)]
        results = [f.result() for f in futs]
    ok = [r for r in results if r[0] == 201]
    assert len(ok) == 5, f"expected exactly 5 wins, got {len(ok)}"


def test_same_key_race_one_order():
    tok, eid, ttid = prep(qty=10)
    key = f"k-{uuid.uuid4().hex}"
    body = {"items": [{"ticket_type_id": ttid, "quantity": 1}]}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(req, "POST", f"/api/events/{eid}/orders", body, tok, key) for _ in range(10)]
        results = [f.result() for f in futs]
    ok = [r for r in results if r[0] == 201]
    assert len(ok) == 10
    assert len({r[1]["order"]["id"] for r in ok}) == 1


def test_double_pay_race_single_charge():
    tok, eid, ttid = prep(qty=5, price=300)
    s, b = req("POST", f"/api/events/{eid}/orders",
               {"items": [{"ticket_type_id": ttid, "quantity": 2}]}, tok, f"k-{uuid.uuid4().hex}")
    oid = b["order"]["id"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(req, "POST", f"/api/orders/{oid}/pay", {"card_number": OK}, tok, None)
                for _ in range(5)]
        results = [f.result() for f in futs]
    ok = [r for r in results if r[0] == 200]
    assert len(ok) == 1 and len(ok[0][1]["tickets"]) == 2
    s, b = req("GET", f"/api/orders/{oid}", token=tok)
    assert len(b["tickets"]) == 2
