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


def mk_user():
    email = f"u-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "U"})
    assert s == 201
    return b["token"], b["user"]


def mk_org(tok):
    s, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    assert s == 201
    return b["org"]["id"]


def mk_event(tok, oid, tax=0):
    s, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "S", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00",
        "tax_rate_bps": tax}, token=tok)
    assert s == 201
    return b["event"]["id"]


def mk_type(tok, oid, eid, price=1000, qty=10, fee=0, name=None, **kw):
    body = {"name": name or f"T-{uuid.uuid4().hex[:6]}", "price_cents": price,
            "quantity": qty, "fee_cents": fee}
    body.update(kw)
    if "seats" in kw:
        body.pop("quantity", None)
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", body, token=tok)
    assert s == 201, b
    return b["ticket_type"]


def order_paid(tok, eid, ttid, qty=1, promo=None):
    body = {"items": [{"ticket_type_id": ttid, "quantity": qty}]}
    if promo:
        body["promo_code"] = promo
    s, b = req("POST", f"/api/events/{eid}/orders", body, token=tok, key=f"k-{uuid.uuid4().hex}")
    assert s == 201, b
    oid = b["order"]["id"]
    s, b = req("POST", f"/api/orders/{oid}/pay", {"card_number": OK}, token=tok)
    assert s == 200, b
    return b["order"]["id"], b["tickets"]


def refund(tok, oid, order_id, tids, key=None):
    return req("POST", f"/api/orgs/{oid}/orders/{order_id}/refunds", {"ticket_ids": tids},
               token=tok, key=key or f"r-{uuid.uuid4().hex}")


def test_refund_ladder_and_codes():
    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid, tax=100)  # 1%
    tt = mk_type(tok, oid, eid, price=1000, qty=10, fee=100)
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    order_id, tickets = order_paid(tok, eid, tt["id"], qty=3)
    # price 1000 + fee 100, tax (1100*100+5000)//10000 = 11 -> per ticket 1011 refund (no fee... wait fee not refunded: 1000+11)
    s, b = refund(tok, oid, order_id, [tickets[0]["id"]])
    assert s == 201
    assert b["refund"]["amount_cents"] == 1000 + 11
    assert b["order"]["status"] == "partially_refunded"
    # double refund same ticket -> 409, nothing changes
    s, b = refund(tok, oid, order_id, [tickets[0]["id"]])
    assert s == 409 and b["error"]["code"] == "already_refunded"
    # foreign ticket -> 400
    _, eid2 = tok, mk_event(tok, oid)
    tt2 = mk_type(tok, oid, eid2, qty=5)
    req("POST", f"/api/orgs/{oid}/events/{eid2}/publish", token=tok)
    oid2, t2 = order_paid(tok, eid2, tt2["id"], qty=1)
    s, b = refund(tok, oid, order_id, [t2[0]["id"]])
    assert s == 400
    # refund rest -> refunded
    rest = [t["id"] for t in tickets[1:]]
    s, b = refund(tok, oid, order_id, rest)
    assert s == 201 and b["order"]["status"] == "refunded"
    # refund on refunded order -> 409
    s, b = refund(tok, oid, order_id, [tickets[1]["id"]])
    assert s == 409 and b["error"]["code"] == "invalid_order_state"
    # atomic: mixed valid + (own) void -> 409, nothing voided
    oid3, t3 = order_paid(tok, eid, tt["id"], qty=2)
    s, _ = refund(tok, oid, oid3, [t3[0]["id"]])
    assert s == 201
    s, b = refund(tok, oid, oid3, [t3[1]["id"], t3[0]["id"]])
    assert s == 409 and b["error"]["code"] == "already_refunded"
    s, b = req("GET", f"/api/orders/{oid3}", token=tok)
    by_id = {t["id"]: t["status"] for t in b["tickets"]}
    assert b["order"]["status"] == "partially_refunded"
    assert by_id[t3[1]["id"]] == "valid" and by_id[t3[0]["id"]] == "void"


def test_refund_idempotency_and_permissions():
    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    tt = mk_type(tok, oid, eid, qty=10)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    order_id, tickets = order_paid(tok, eid, tt["id"], qty=2)
    key = f"r-{uuid.uuid4().hex}"
    s, b = refund(tok, oid, order_id, [tickets[0]["id"]], key=key)
    assert s == 201
    s2, b2 = refund(tok, oid, order_id, [tickets[0]["id"]], key=key)
    assert s2 == 201 and b2["refund"]["id"] == b["refund"]["id"]
    s, b = refund(tok, oid, order_id, [tickets[1]["id"]], key=key)
    assert s == 409 and b["error"]["code"] == "idempotency_conflict"
    # staff forbidden, outsider 404
    _, staff = mk_user()
    req("POST", f"/api/orgs/{oid}/members", {"email": staff["email"], "role": "staff"}, token=tok)
    stok = req("POST", "/api/auth/login", {"email": staff["email"], "password": "password12345"})[1]["token"]
    s, _ = refund(stok, oid, order_id, [tickets[1]["id"]])
    assert s == 403
    tok2, _ = mk_user()
    assert refund(tok2, oid, order_id, [tickets[1]["id"]])[0] == 404


def test_ledger_summary_and_fees():
    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid, tax=100)
    tt = mk_type(tok, oid, eid, price=1000, qty=10, fee=100)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    o1, t1 = order_paid(tok, eid, tt["id"], qty=2)   # total 2*(1000+100+11)=2222
    o2, t2 = order_paid(tok, eid, tt["id"], qty=1)   # 1111
    s, b = req("GET", f"/api/orgs/{oid}/ledger", token=tok)
    assert s == 200
    sm = b["summary"]
    assert (sm["gross_cents"], sm["refunded_cents"], sm["net_cents"]) == (3333, 0, 3333)
    assert sm["fees_cents"] == 300 and sm["tax_cents"] == 33
    # refund one ticket of o1: refund 1011, fees stay
    refund(tok, oid, o1, [t1[0]["id"]])
    s, b = req("GET", f"/api/orgs/{oid}/ledger", token=tok)
    sm = b["summary"]
    assert (sm["gross_cents"], sm["refunded_cents"], sm["net_cents"]) == (3333, 1011, 2322)
    assert sm["fees_cents"] == 300 and sm["tax_cents"] == 22
    # pagination still sums whole org
    s, b = req("GET", f"/api/orgs/{oid}/ledger?limit=1", token=tok)
    assert s == 200 and len(b["items"]) == 1 and b["summary"]["gross_cents"] == 3333


def test_waitlist_flow_and_promotion():
    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    tt = mk_type(tok, oid, eid, price=100, qty=1)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    # join while available -> 409
    assert req("POST", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=tok)[0] == 409
    s, b = req("POST", f"/api/events/{eid}/orders",
               {"items": [{"ticket_type_id": tt["id"], "quantity": 1}]},
               token=tok, key=f"k-{uuid.uuid4().hex}")
    buyer_oid = b["order"]["id"]
    assert req("POST", f"/api/orders/{buyer_oid}/pay", {"card_number": OK}, token=tok)[0] == 200
    w1, _ = mk_user()
    w2, _ = mk_user()
    s, b = req("POST", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=w1)
    assert s == 201 and b["position"] == 1
    s, b = req("POST", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=w2)
    assert s == 201 and b["position"] == 2
    # dup -> 409
    s, b = req("POST", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=w1)
    assert s == 409 and b["error"]["code"] == "already_on_waitlist"
    # me positions
    assert req("GET", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist/me", token=w2)[1]["position"] == 2
    # buyer cancels paid? no - cancel pending instead: new buyer order then cancel -> head promoted
    tok3, _ = mk_user()
    s, b = req("POST", f"/api/events/{eid}/orders",
               {"items": [{"ticket_type_id": tt["id"], "quantity": 1}]},
               token=tok3, key=f"k-{uuid.uuid4().hex}")
    assert s == 409  # sold out
    # refund the sold ticket -> head (w1) promoted to pending
    _, sold = req("GET", f"/api/orders/{buyer_oid}", token=tok)
    s, b = refund(tok, oid, buyer_oid, [t["id"] for t in sold["tickets"]])
    assert s == 201
    s, b = req("GET", f"/api/me/orders", token=w1)
    assert s == 200 and any(o["status"] == "pending" for o in b["items"])
    # w1 gone from list; w2 moved to 1
    assert req("GET", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist/me", token=w1)[0] == 404
    assert req("GET", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist/me", token=w2)[1]["position"] == 1
    # w2 leaves -> 204, then 404
    assert req("DELETE", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=w2)[0] == 204
    assert req("DELETE", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=w2)[0] == 404


def test_full_refund_replay():
    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    tt = mk_type(tok, oid, eid, price=100, qty=5)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    order_id, tickets = order_paid(tok, eid, tt["id"], qty=2)
    key = f"r-{uuid.uuid4().hex}"
    s, b = refund(tok, oid, order_id, [t["id"] for t in tickets], key=key)
    assert s == 201 and b["order"]["status"] == "refunded"
    s2, b2 = refund(tok, oid, order_id, [t["id"] for t in tickets], key=key)
    assert s2 == 201 and b2["refund"]["id"] == b["refund"]["id"]


def test_concurrent_same_key_refund():
    import concurrent.futures

    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    tt = mk_type(tok, oid, eid, price=100, qty=5)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    order_id, tickets = order_paid(tok, eid, tt["id"], qty=2)
    key = f"r-{uuid.uuid4().hex}"
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = [ex.submit(refund, tok, oid, order_id, [tickets[0]["id"]], key) for _ in range(5)]
        results = [f.result() for f in futs]
    assert sum(1 for s, _ in results if s == 201) == 5
    ids = {b["refund"]["id"] for s, b in results if s == 201}
    assert len(ids) == 1


def test_concurrent_promotion_one_each():
    import concurrent.futures

    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    tt = mk_type(tok, oid, eid, price=100, qty=2)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    # two paid 1-ticket orders fill the type
    holders = []
    for _ in range(2):
        s, b = req("POST", f"/api/events/{eid}/orders",
                   {"items": [{"ticket_type_id": tt["id"], "quantity": 1}]},
                   token=tok, key=f"k-{uuid.uuid4().hex}")
        assert s == 201
        assert req("POST", f"/api/orders/{b['order']['id']}/pay", {"card_number": OK}, token=tok)[0] == 200
        holders.append((b["order"]["id"], b))
    users = []
    for _ in range(3):
        t, _ = mk_user()
        s, b = req("POST", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=t)
        assert s == 201
        users.append(t)
    # refund both orders concurrently -> first two heads promoted exactly once each
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        futs = []
        for oid_, _ in holders:
            s, b = req("GET", f"/api/orders/{oid_}", token=tok)
            tids = [t["id"] for t in b["tickets"]]
            futs.append(ex.submit(refund, tok, oid, oid_, tids))
        assert all(f.result()[0] == 201 for f in futs)
    got = []
    for t in users:
        s, b = req("GET", f"/api/me/orders", token=t)
        got += [o for o in b["items"] if o["status"] == "pending"]
    assert len(got) == 2
    s, b = req("GET", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist/me", token=users[2])
    assert s == 200 and b["position"] == 1
    tok, _ = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    tt = mk_type(tok, oid, eid, price=500, qty=20)
    req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    # 10 paid orders x1
    paid = []
    for _ in range(10):
        s, b = req("POST", f"/api/events/{eid}/orders",
                   {"items": [{"ticket_type_id": tt["id"], "quantity": 1}]},
                   token=tok, key=f"k-{uuid.uuid4().hex}")
        assert s == 201
        oid_ = b["order"]["id"]
        assert req("POST", f"/api/orders/{oid_}/pay", {"card_number": OK}, token=tok)[0] == 200
        paid.append(oid_)
    # refund 5 concurrently
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = []
        for oid_ in paid[:5]:
            s, b = req("GET", f"/api/orders/{oid_}", token=tok)
            tids = [t["id"] for t in b["tickets"]]
            futs.append(ex.submit(refund, tok, oid, oid_, tids))
        results = [f.result() for f in futs]
    assert sum(1 for s, _ in results if s == 201) == 5
    s, b = req("GET", f"/api/orgs/{oid}/ledger", token=tok)
    sm = b["summary"]
    assert sm["gross_cents"] == 10 * 500
    assert sm["refunded_cents"] == 5 * 500
    assert sm["net_cents"] == 5 * 500


def test_expiry_promotes_head():
    import subprocess
    import time as _time

    repo = "/Users/richardpears/work/gate-house-demo"
    try:
        env = dict(__import__("os").environ, ORDER_HOLD_SECONDS="2")
        subprocess.run(["docker", "compose", "up", "-d", "api"], cwd=repo,
                       env=env, check=True, capture_output=True)
        _time.sleep(8)
        tok, _ = mk_user()
        oid = mk_org(tok)
        eid = mk_event(tok, oid)
        tt = mk_type(tok, oid, eid, price=100, qty=1)
        req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
        # holder buys the only unit (pending hold)
        s, b = req("POST", f"/api/events/{eid}/orders",
                   {"items": [{"ticket_type_id": tt["id"], "quantity": 1}]},
                   token=tok, key=f"k-{uuid.uuid4().hex}")
        assert s == 201, b
        hold_oid = b["order"]["id"]
        # waiter joins the sold-out type
        wtok, _ = mk_user()
        s, b = req("POST", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist", token=wtok)
        assert s == 201 and b["position"] == 1, (s, b)
        _time.sleep(3)  # hold lapses
        # touching the order expires it and promotes the head
        s, b = req("POST", f"/api/orders/{hold_oid}/pay", {"card_number": OK}, token=tok)
        assert s == 409 and b["error"]["code"] == "invalid_order_state", (s, b)
        s, b = req("GET", f"/api/events/{eid}/ticket-types/{tt['id']}/waitlist/me", token=wtok)
        assert s == 404, (s, b)  # promoted off the list
        s, b = req("GET", "/api/me/orders", token=wtok)
        mine = [o for o in b["items"] if o["status"] == "pending"]
        assert len(mine) == 1, b
    finally:
        subprocess.run(["docker", "compose", "up", "-d", "api"], cwd=repo, capture_output=True)
        __import__("time").sleep(8)
