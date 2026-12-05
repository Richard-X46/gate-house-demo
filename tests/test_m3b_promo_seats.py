"""M3B: promo codes, fees/tax, seats (+ races). Sample-data builders included."""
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
    return b["token"]


def mk_org(tok):
    s, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    assert s == 201
    return b["org"]["id"]


def mk_event(tok, oid, tax=0):
    s, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "S", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00",
        "tax_rate_bps": tax}, token=tok)
    assert s == 201, b
    return b["event"]["id"]


def mk_type(tok, oid, eid, price=1000, qty=10, fee=0, max_per=10, name=None, **kw):
    body = {"name": name or f"T-{uuid.uuid4().hex[:6]}", "price_cents": price,
            "quantity": qty, "max_per_order": max_per, "fee_cents": fee}
    body.update(kw)
    if "seats" in kw:
        body.pop("quantity", None)
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", body, token=tok)
    assert s == 201, b
    return b["ticket_type"]["id"]


def mk_seated(tok, oid, eid, labels, price=1000, fee=0):
    return mk_type(tok, oid, eid, price=price, fee=fee, seats=labels)


def publish(tok, oid, eid):
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200


def mk_promo(tok, oid, eid, code="SAVE10", dtype="percent", dval=10, **kw):
    body = {"code": code, "discount_type": dtype, "discount_value": dval}
    body.update(kw)
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/promo-codes", body, token=tok)
    assert s == 201, b
    return b["promo_code"]


def order(tok, eid, items, promo=None, key=None):
    body = {"items": items}
    if promo is not None:
        body["promo_code"] = promo
    return req("POST", f"/api/events/{eid}/orders", body, token=tok,
               key=f"k-{uuid.uuid4().hex}" if key is None else key)


def test_promo_crud():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    t1 = mk_type(tok, oid, eid)
    p = mk_promo(tok, oid, eid, code="save10", ticket_type_ids=[t1], max_redemptions=5)
    assert p["code"] == "SAVE10" and p["redemptions"] == 0
    # dup (case-insensitive) -> 409
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/promo-codes",
               {"code": "Save10", "discount_type": "percent", "discount_value": 5}, token=tok)
    assert s == 409 and b["error"]["code"] == "promo_code_taken"
    # bad fields -> 400
    for bad in ({"code": "x", "discount_type": "percent", "discount_value": 5},
                {"code": "OK-1", "discount_type": "bogus", "discount_value": 5},
                {"code": "OK-2", "discount_type": "percent", "discount_value": 101},
                {"code": "OK-3", "discount_type": "amount", "discount_value": 0},
                {"code": "OK-4", "discount_type": "percent", "discount_value": 5, "max_redemptions": 0},
                {"code": "OK-5", "discount_type": "percent", "discount_value": 5, "active": "yes"}):
        assert req("POST", f"/api/orgs/{oid}/events/{eid}/promo-codes", bad, token=tok)[0] == 400, bad
    # foreign type -> 400
    eid2 = mk_event(tok, oid)
    t2 = mk_type(tok, oid, eid2, qty=10, name="T2b")
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/promo-codes",
               {"code": "X1-Y2", "discount_type": "percent", "discount_value": 5,
                "ticket_type_ids": [t2]}, token=tok)
    assert s == 400
    # list + patch rules
    s, b = req("GET", f"/api/orgs/{oid}/events/{eid}/promo-codes", token=tok)
    assert s == 200 and len(b["items"]) == 1
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}/promo-codes/{p['id']}",
               {"discount_value": 50}, token=tok)
    assert s == 400
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}/promo-codes/{p['id']}",
               {"active": False}, token=tok)
    assert s == 200 and b["promo_code"]["active"] is False


def test_discount_math_and_snapshot():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid, tax=50)  # 0.5%
    ttid = mk_type(tok, oid, eid, price=999, qty=10, fee=50)
    mk_promo(tok, oid, eid, code="PCT10", dtype="percent", dval=10)
    publish(tok, oid, eid)
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}], promo="pct10")
    assert s == 201
    o = b["order"]
    # floor(999*10/100)=99 discount; paid 900; fee 50; tax (950*50+5000)//10000=5
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"], o["total_cents"]) == (999, 99, 50, 5, 955)
    assert o["promo_code"] == "PCT10"
    assert b["tickets"] == []
    # amount min(): 5000 off 1000 -> paid 0
    t2 = mk_type(tok, oid, eid, price=1000, qty=10, name="T2")
    mk_promo(tok, oid, eid, code="BIG5K", dtype="amount", dval=5000, ticket_type_ids=[t2])
    s, b = order(tok, eid, [{"ticket_type_id": t2, "quantity": 1}], promo="BIG5K")
    assert s == 201 and b["order"]["total_cents"] == 0 and b["order"]["status"] == "paid"
    # half-up: 100c @ 50bps -> (5000+5000)//10000 = 1
    t3 = mk_type(tok, oid, eid, price=100, qty=10, name="T3")
    s, b = order(tok, eid, [{"ticket_type_id": t3, "quantity": 1}])
    assert s == 201 and b["order"]["tax_cents"] == 1 and b["order"]["total_cents"] == 101
    # price change does not touch existing pending order
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}])
    oid_ord = b["order"]["id"]
    assert req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{ttid}",
               {"price_cents": 2000, "fee_cents": 0}, token=tok)[0] == 200
    s, b = req("POST", f"/api/orders/{oid_ord}/pay", {"card_number": OK}, token=tok)
    assert s == 200 and b["order"]["total_cents"] == 999 + 50 + 5


def test_free_boundary_and_fees():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    t = mk_type(tok, oid, eid, price=0, qty=5, fee=100)
    publish(tok, oid, eid)
    s, b = order(tok, eid, [{"ticket_type_id": t, "quantity": 1}])
    assert s == 201 and b["order"]["status"] == "pending" and b["order"]["total_cents"] == 100


def test_promo_use_rules():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    t1 = mk_type(tok, oid, eid, qty=10)
    t2 = mk_type(tok, oid, eid, qty=10, name="T2")
    publish(tok, oid, eid)
    mk_promo(tok, oid, eid, code="ONLY1", ticket_type_ids=[t1], max_redemptions=1)
    mk_promo(tok, oid, eid, code="OFFER", active=False)
    mk_promo(tok, oid, eid, code="FUTURE", starts_at="2030-01-01T00:00:00Z")
    msgs = set()
    for code, items in (("NOPE", [{"ticket_type_id": t1, "quantity": 1}]),
                        ("OFFER", [{"ticket_type_id": t1, "quantity": 1}]),
                        ("FUTURE", [{"ticket_type_id": t1, "quantity": 1}]),
                        ("ONLY1", [{"ticket_type_id": t2, "quantity": 1}])):
        s, b = order(tok, eid, items, promo=code)
        assert s == 400 and b["error"]["code"] == "invalid_promo_code", (code, s, b)
        msgs.add(b["error"]["message"])
    assert len(msgs) == 1  # same message for all four cases
    s, b = order(tok, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="ONLY1")
    assert s == 201
    mine = b["order"]["id"]
    # second use while first pending -> 409
    s, b = order(tok, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="ONLY1")
    assert s == 409 and b["error"]["code"] == "promo_code_already_used"
    # other user: cap is 1 -> exhausted
    tok2 = mk_user()
    s, b = order(tok2, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="ONLY1")
    assert s == 409 and b["error"]["code"] == "promo_code_exhausted"
    # cancel mine -> released, reusable
    assert req("POST", f"/api/orders/{mine}/cancel", token=tok)[0] == 200
    s, b = order(tok, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="ONLY1")
    assert s == 201
    # idempotency: replay adds no redemption (fresh unlimited code + user)
    mk_promo(tok, oid, eid, code="REPLAY")
    tok3 = mk_user()
    key = f"k-{uuid.uuid4().hex}"
    s, b = order(tok3, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="REPLAY", key=key)
    assert s == 201
    s2, b2 = order(tok3, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="REPLAY", key=key)
    assert s2 == 201 and b2["order"]["id"] == b["order"]["id"]
    s, b = req("GET", f"/api/orgs/{oid}/events/{eid}/promo-codes", token=tok)
    assert [p for p in b["items"] if p["code"] == "REPLAY"][0]["redemptions"] == 1
    # same key, different code -> conflict
    s, b = order(tok3, eid, [{"ticket_type_id": t1, "quantity": 1}], promo="FUTURE", key=key)
    assert s == 409 and b["error"]["code"] == "idempotency_conflict"


def test_seats_end_to_end():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    # both/neither -> 400; bad labels -> 400
    for bad in ({"name": "S", "price_cents": 100, "quantity": 3, "seats": ["A1"]},
                {"name": "S", "price_cents": 100},
                {"name": "S", "price_cents": 100, "seats": []},
                {"name": "S", "price_cents": 100, "seats": ["TOOLONG-LABEL-1"]},
                {"name": "S", "price_cents": 100, "seats": ["A1", "a1"]}):
        assert req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", bad, token=tok)[0] == 400, bad
    ttid = mk_seated(tok, oid, eid, ["A1", "A2", "A3"])
    publish(tok, oid, eid)
    # map: all available
    s, b = req("GET", f"/api/events/{eid}/ticket-types/{ttid}/seats")
    assert s == 200 and [x["status"] for x in b["items"]] == ["available"] * 3
    # order errors
    assert order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}])[0] == 400
    assert order(tok, eid, [{"ticket_type_id": ttid, "seats": ["ZZ"]}])[0] == 400
    assert order(tok, eid, [{"ticket_type_id": ttid, "seats": ["A1", "a1"]}])[0] == 400
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "seats": ["A1", "A2"]}])
    assert s == 201
    # clash -> all-or-nothing 409
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "seats": ["A2", "A3"]}])
    assert s == 409 and b["error"]["code"] == "seat_unavailable"
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "seats": ["A3"]}])
    assert s == 201
    # max_per_order counts seats
    t2 = mk_type(tok, oid, eid, price=100, seats=["B1", "B2"], max_per=1)
    s, b = order(tok, eid, [{"ticket_type_id": t2, "seats": ["B1", "B2"]}])
    assert s == 400 and b["error"]["code"] == "max_per_order_exceeded"
    s, b = order(tok, eid, [{"ticket_type_id": t2, "seats": ["B1"]}])
    assert s == 201


def test_seated_remaining_and_patch_rules():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    ttid = mk_seated(tok, oid, eid, ["A1", "A2"])
    publish(tok, oid, eid)
    s, b = req("GET", f"/api/events/{eid}")
    tt = [t for t in b["ticket_types"] if t["id"] == ttid][0]
    assert tt["seated"] is True and tt["remaining"] == 2 and tt["fee_cents"] == 0
    assert b["event"]["tax_rate_bps"] == 0
    # immutability
    assert req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{ttid}", {"seats": ["X1"]}, token=tok)[0] == 400
    assert req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{ttid}", {"quantity": 5}, token=tok)[0] == 400
    # idempotent seat order
    key = f"k-{uuid.uuid4().hex}"
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "seats": ["A2", "A1"]}], key=key)
    s2, b2 = order(tok, eid, [{"ticket_type_id": ttid, "seats": ["A1", "A2"]}], key=key)
    assert s == s2 == 201 and b["order"]["id"] == b2["order"]["id"]


def test_promo_cap_storm_and_seat_clash_storm():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    ttid = mk_type(tok, oid, eid, qty=50)
    mk_promo(tok, oid, eid, code="STORM", max_redemptions=2)
    publish(tok, oid, eid)
    users = [tok] + [mk_user() for _ in range(5)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(order, u, eid, [{"ticket_type_id": ttid, "quantity": 1}],
                          "STORM", f"storm-{uuid.uuid4().hex}") for u in users]
        results = [f.result() for f in futs]
    assert sum(1 for s, _ in results if s == 201) == 2
    assert sum(1 for s, b in results if s == 409 and b["error"]["code"] == "promo_code_exhausted") == 4
    # seat clash: 1 seat, 4 racers
    t2 = mk_seated(tok, oid, eid, ["Z9"], price=100)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(order, u, eid, [{"ticket_type_id": t2, "seats": ["Z9"]}],
                          None, f"clash-{uuid.uuid4().hex}") for u in users[:4]]
        results = [f.result() for f in futs]
    assert sum(1 for s, _ in results if s == 201) == 1
    assert sum(1 for s, b in results if s == 409 and b["error"]["code"] == "seat_unavailable") == 3


def test_promo_double_use_after_refund_stays_blocked():
    tok = mk_user()
    oid = mk_org(tok)
    eid = mk_event(tok, oid)
    ttid = mk_type(tok, oid, eid, price=1000, qty=10)
    publish(tok, oid, eid)
    mk_promo(tok, oid, eid, code="ONCE10")
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}], promo="ONCE10")
    assert s == 201, b
    oid_ = b["order"]["id"]
    s, b = req("POST", f"/api/orders/{oid_}/pay", {"card_number": OK}, token=tok)
    assert s == 200, b
    tids = [t["id"] for t in b["tickets"]]
    s, b = req("POST", f"/api/orgs/{oid}/orders/{oid_}/refunds",
               {"ticket_ids": tids}, token=tok, key=f"r-{uuid.uuid4().hex}")
    assert s == 201, b
    # redemption was not released by the refund: same user + code -> 409
    s, b = order(tok, eid, [{"ticket_type_id": ttid, "quantity": 1}], promo="ONCE10")
    assert s == 409 and b["error"]["code"] == "promo_code_already_used", (s, b)
