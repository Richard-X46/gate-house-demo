import json
import urllib.error
import urllib.request
import uuid

BASE = "http://localhost:8080"
OK = "4242424242424242"
DECLINED = "4000000000000002"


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
    email = f"u-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "U"})
    assert s == 201
    return b["token"], b["user"]


def new_event(tok, qty=10, price=1000, max_per=10, **ttkw):
    s, org = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    assert s == 201
    oid = org["org"]["id"]
    s, ev = req("POST", f"/api/orgs/{oid}/events", {
        "title": "Show", "description": "d", "timezone": "America/Toronto",
        "starts_at_local": "2028-06-01T19:00", "ends_at_local": "2028-06-01T22:00"}, token=tok)
    assert s == 201
    eid = ev["event"]["id"]
    body = {"name": "GA", "price_cents": price, "quantity": qty, "max_per_order": max_per}
    body.update(ttkw)
    s, tt = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", body, token=tok)
    assert s == 201
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    return oid, eid, tt["ticket_type"]["id"]


def order(tok, eid, items, key="__auto__"):
    return req("POST", f"/api/events/{eid}/orders", {"items": items}, token=tok,
               key=f"k-{uuid.uuid4().hex}" if key == "__auto__" else key)


def test_happy_pay_flow():
    tok, _ = new_user()
    oid, eid, ttid = new_event(tok, qty=5, price=1000)
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 2}])
    assert s == 201 and b["order"]["status"] == "pending" and b["order"]["total_cents"] == 2000
    assert b["order"]["expires_at"]
    assert b["tickets"] == []
    s, b = req("POST", f"/api/orders/{b['order']['id']}/pay", {"card_number": OK}, token=tok)
    assert s == 200 and b["order"]["status"] == "paid"
    assert len(b["tickets"]) == 2 and b["order"]["card_last4"] == "4242"
    codes = [t["code"] for t in b["tickets"]]
    assert len(set(codes)) == 2
    # double pay blocked
    assert req("POST", f"/api/orders/{b['order']['id']}/pay", {"card_number": OK}, token=tok)[0] == 409
    # get order
    s, b = req("GET", f"/api/orders/{b['order']['id']}", token=tok)
    assert s == 200 and len(b["tickets"]) == 2


def test_all_or_nothing_and_rules():
    tok, _ = new_user()
    oid, eid, ttid = new_event(tok, qty=2, price=500, max_per=10)
    # over stock -> 409, nothing held: full qty still orderable
    assert order(tok, eid, [{"ticket_type_id": ttid, "quantity": 3}])[0] == 409
    assert order(tok, eid, [{"ticket_type_id": ttid, "quantity": 2}])[0] == 201
    assert order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}])[0] == 409
    # foreign type -> 400
    tok2, _ = new_user()
    _, eid2, _ = new_event(tok2)
    assert order(tok, eid2, [{"ticket_type_id": ttid, "quantity": 1}])[0] == 400
    # max per order (merged lines)
    _, eid3, tt3 = new_event(tok, qty=100, max_per=2)
    s, b = order(tok, eid3, [{"ticket_type_id": tt3, "quantity": 1}, {"ticket_type_id": tt3, "quantity": 2}])
    assert s == 400 and b["error"]["code"] == "max_per_order_exceeded"
    # draft event -> 404
    s, org = req("POST", "/api/orgs", {"name": "D", "slug": f"d-{uuid.uuid4().hex[:8]}"}, token=tok)
    s, ev = req("POST", f"/api/orgs/{org['org']['id']}/events", {
        "title": "D", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-01-01T10:00", "ends_at_local": "2028-01-01T12:00"}, token=tok)
    assert order(tok, ev["event"]["id"], [{"ticket_type_id": ttid, "quantity": 1}])[0] == 404


def test_idempotency():
    tok, _ = new_user()
    _, eid, ttid = new_event(tok, qty=10, price=100)
    key = f"k-{uuid.uuid4().hex}"
    items = [{"ticket_type_id": ttid, "quantity": 2}]
    s1, b1 = order(tok, eid, items, key=key)
    assert s1 == 201
    # same body, reordered/split -> replay same status, no new order
    s2, b2 = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}, {"ticket_type_id": ttid, "quantity": 1}], key=key)
    assert s2 == 201 and b2["order"]["id"] == b1["order"]["id"]
    # different body -> conflict
    s3, b3 = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}], key=key)
    assert s3 == 409 and b3["error"]["code"] == "idempotency_conflict"
    # bad keys
    assert order(tok, eid, items, key="")[0] == 400
    assert order(tok, eid, items, key="x" * 256)[0] == 400


def test_pay_cards_and_cancel():
    tok, _ = new_user()
    _, eid, ttid = new_event(tok, qty=5, price=200)
    _, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}])
    oid = b["order"]["id"]
    s, _ = req("POST", f"/api/orders/{oid}/pay", {"card_number": DECLINED}, token=tok)
    assert s == 402
    assert req("POST", f"/api/orders/{oid}/pay", {"card_number": "123"}, token=tok)[0] == 400
    s, b = req("POST", f"/api/orders/{oid}/cancel", token=tok)
    assert s == 200 and b["order"]["status"] == "cancelled"
    # freed inventory reusable
    assert order(tok, eid, [{"ticket_type_id": ttid, "quantity": 5}])[0] == 201
    # cancel non-pending -> 409
    assert req("POST", f"/api/orders/{oid}/cancel", token=tok)[0] == 409


def test_free_order_and_ownership():
    tok, _ = new_user()
    _, eid, ttid = new_event(tok, qty=5, price=0)
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 2}])
    assert s == 201 and b["order"]["status"] == "paid" and len(b["tickets"]) == 2
    # other user: 404 (different org), same-org staff sees but pays 403
    tok2, _ = new_user()
    assert req("GET", f"/api/orders/{b['order']['id']}", token=tok2)[0] == 404
    assert req("POST", f"/api/orders/{b['order']['id']}/pay", {"card_number": OK}, token=tok2)[0] == 404


def test_lists():
    tok, u = new_user()
    _, eid, ttid = new_event(tok, qty=5, price=100)
    order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}])
    assert req("GET", "/api/me/orders", token=tok)[0] == 200
    s, b = req("GET", "/api/me/tickets", token=tok)
    assert s == 200  # none until paid
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}])
    req("POST", f"/api/orders/{b['order']['id']}/pay", {"card_number": OK}, token=tok)
    s, b = req("GET", "/api/me/tickets", token=tok)
    assert s == 200 and len(b["items"]) == 1
