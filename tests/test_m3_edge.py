import json
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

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
        with urllib.request.urlopen(r) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except Exception:
            return e.code, None


def new_user():
    email = f"e-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "U"})
    assert s == 201
    return b["token"], b["user"]


def mk_event(tok, oid, start="2028-06-01T19:00", end="2028-06-01T22:00", **kw):
    body = {"title": "S", "description": "d", "timezone": "America/Toronto",
            "starts_at_local": start, "ends_at_local": end}
    body.update(kw)
    s, b = req("POST", f"/api/orgs/{oid}/events", body, token=tok)
    assert s == 201, b
    return b["event"]["id"]


def mk_org(tok):
    s, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    assert s == 201
    return b["org"]["id"]


def mk_type(tok, oid, eid, **kw):
    body = {"name": "GA", "price_cents": 1000, "quantity": 10}
    body.update(kw)
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", body, token=tok)
    assert s == 201, b
    return b["ticket_type"]["id"]


def publish(tok, oid, eid):
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200


def test_sales_window_and_started_event_closed():
    tok, _ = new_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    future = mk_type(tok, oid, eid, name="F", sales_start="2030-01-01T00:00:00Z")
    past = mk_type(tok, oid, eid, name="P", sales_end="2020-01-01T00:00:00Z")
    ok = mk_type(tok, oid, eid, name="O")
    publish(tok, oid, eid)
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": future, "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 409 and b["error"]["code"] == "sales_closed"
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": past, "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 409 and b["error"]["code"] == "sales_closed"
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": ok, "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 201
    # started event: sales always close at start
    eid2 = mk_event(tok, oid, start="2020-01-01T10:00", end="2020-01-01T12:00")
    mk_type(tok, oid, eid2)
    publish(tok, oid, eid2)
    s, b = req("POST", f"/api/events/{eid2}/orders", {"items": [{"ticket_type_id": ok, "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 400 and b["error"]["code"] == "validation_error"  # type belongs to eid, not eid2
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid2}/ticket-types",
               {"name": "G2", "price_cents": 100, "quantity": 5}, token=tok)
    # already published; add second type then order it -> sales_closed (event started)
    t2 = b["ticket_type"]["id"] if s == 201 else None
    if t2:
        s, b = req("POST", f"/api/events/{eid2}/orders", {"items": [{"ticket_type_id": t2, "quantity": 1}]},
                   token=tok, key=f"k-{uuid.uuid4().hex}")
        assert s == 409 and b["error"]["code"] == "sales_closed"


def test_cancelled_event_order_404_and_qty_below_sold():
    tok, _ = new_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    ttid = mk_type(tok, oid, eid, quantity=10, price=500)
    publish(tok, oid, eid)
    # sell 3
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": ttid, "quantity": 3}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    oid_ord = b["order"]["id"]
    assert req("POST", f"/api/orders/{oid_ord}/pay", {"card_number": OK}, token=tok)[0] == 200
    # lower below sold -> 409
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{ttid}", {"quantity": 2}, token=tok)
    assert s == 409 and b["error"]["code"] == "quantity_below_sold"
    # lower to exactly sold -> ok
    assert req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{ttid}", {"quantity": 3}, token=tok)[0] == 200
    # cancel event -> order refunded, tickets void
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/cancel", token=tok)[0] == 200
    s, b = req("GET", f"/api/orders/{oid_ord}", token=tok)
    assert s == 200 and b["order"]["status"] == "refunded"
    assert all(t["status"] == "void" for t in b["tickets"])
    # ordering on cancelled -> 404
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": ttid, "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 404
    # patch type on cancelled with valid body -> 409
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{ttid}", {"name": "X"}, token=tok)
    assert s == 409 and b["error"]["code"] == "event_cancelled"


def test_failed_request_does_not_burn_key():
    tok, _ = new_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    ttid = mk_type(tok, oid, eid, quantity=10, max_per_order=2)
    publish(tok, oid, eid)
    key = f"k-{uuid.uuid4().hex}"
    s, _ = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": ttid, "quantity": 5}]},
               token=tok, key=key)
    assert s == 400  # over max_per_order: failed, key not burned
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": ttid, "quantity": 2}]},
               token=tok, key=key)
    assert s == 201


def test_hold_duration_and_no_pan():
    tok, _ = new_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    ttid = mk_type(tok, oid, eid, quantity=5, price=250)
    publish(tok, oid, eid)
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": [{"ticket_type_id": ttid, "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 201
    exp = datetime.fromisoformat(b["order"]["expires_at"].replace("Z", "+00:00"))
    delta = (exp - datetime.now(timezone.utc)).total_seconds()
    assert 500 <= delta <= 605, delta
    s, b = req("POST", f"/api/orders/{b['order']['id']}/pay", {"card_number": OK}, token=tok)
    assert s == 200
    assert OK not in json.dumps(b) and b["order"]["card_last4"] == "4242"


def test_precedence_cancelled_vs_bad_body():
    tok, _ = new_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    mk_type(tok, oid, eid)
    publish(tok, oid, eid)
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/cancel", token=tok)[0] == 200
    # bad body + cancelled -> 400 first (precedence 400 > 409)
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}", {"title": ""}, token=tok)
    assert s == 400
    # valid body + cancelled -> 409
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}", {"title": "New"}, token=tok)
    assert s == 409 and b["error"]["code"] == "event_cancelled"
