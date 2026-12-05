import concurrent.futures
import csv
import io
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
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, json.loads(raw) if raw and "json" in hdrs.get("content-type", "") else raw
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, json.loads(raw) if raw else None
        except Exception:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, raw


def req_multipart(method, path, field, filename, content, token=None):
    bound = "----BND" + uuid.uuid4().hex[:8]
    head = (f"--{bound}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{bound}--\r\n".encode()
    data = head + content + tail
    h = {"Content-Type": f"multipart/form-data; boundary={bound}"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, json.loads(raw) if raw and "json" in hdrs.get("content-type", "") else raw
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, json.loads(raw) if raw else None
        except Exception:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, raw


def setup():
    email = f"u-{uuid.uuid4().hex[:12]}@e.com"
    s, _, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "O"})
    assert s == 201
    tok = b["token"]
    s, _, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    oid = b["org"]["id"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "S", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00"}, token=tok)
    eid = b["event"]["id"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
                  {"name": "GA", "price_cents": 100, "quantity": 10}, token=tok)
    ga = b["ticket_type"]["id"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
                  {"name": "VIP", "price_cents": 500, "seats": ["S1", "S2"]}, token=tok)
    assert s == 201, b
    vip = b["ticket_type"]["id"]
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    return tok, oid, eid, ga, vip


def buy_pay(tok, eid, ttid, qty=1, seats=None):
    items = [{"ticket_type_id": ttid, "seats": seats}] if seats else [{"ticket_type_id": ttid, "quantity": qty}]
    s, _, b = req("POST", f"/api/events/{eid}/orders", {"items": items}, token=tok,
                  key=f"k-{uuid.uuid4().hex}")
    assert s == 201, b
    oid = b["order"]["id"]
    s, _, b = req("POST", f"/api/orders/{oid}/pay", {"card_number": OK}, token=tok)
    assert s == 200, b
    return oid, b["tickets"]


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 100
GIF = b"GIF89a" + b"\x00" * 100


def test_checkin_flow_and_races():
    tok, oid, eid, ga, vip = setup()
    _, tickets = buy_pay(tok, eid, ga, qty=2)
    c1, c2 = tickets[0]["code"], tickets[1]["code"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": c1}, token=tok)
    assert s == 200 and b["ticket"]["status"] == "checked_in" and b["ticket"]["checked_in_at"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": c1}, token=tok)
    assert s == 409 and b["error"]["code"] == "already_checked_in"
    # concurrent double scan: exactly one 200
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(req, "POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": c2}, tok)
                for _ in range(2)]
        res = [f.result()[0] for f in futs]
    assert sorted(res) == [200, 409]
    # void via refund -> 409 ticket_void
    _, t3 = buy_pay(tok, eid, ga, qty=1)
    s, _, _ = req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": t3[0]["code"]}, token=tok)
    assert s == 200
    # refund checked-in -> 409 ticket_checked_in
    s, _, b = req("GET", f"/api/orders/{t3[0]['order_id']}", token=tok)
    s, _, b = req("POST", f"/api/orgs/{oid}/orders/{t3[0]['order_id']}/refunds",
                  {"ticket_ids": [t3[0]["id"]]}, token=tok, key=f"r-{uuid.uuid4().hex}")
    assert s == 409 and b["error"]["code"] == "ticket_checked_in"
    # unknown code -> 404; other-event code -> 404
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": "nope"}, token=tok)[0] == 404
    tok2 = tok
    _, eid2 = eid, None
    s, _, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "S2", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-07-01T10:00", "ends_at_local": "2028-07-01T12:00"}, token=tok2)
    eid2 = b["event"]["id"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events/{eid2}/ticket-types",
                  {"name": "G", "price_cents": 100, "quantity": 5}, token=tok2)
    req("POST", f"/api/orgs/{oid}/events/{eid2}/publish", token=tok2)
    _, tx = buy_pay(tok2, eid2, b["ticket_type"]["id"], qty=1)
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": tx[0]["code"]}, token=tok)[0] == 404


def test_attendees_search_and_export():
    tok, oid, eid, ga, vip = setup()
    buy_pay(tok, eid, ga, qty=1)
    body = "email,name,ticket_type\nuser%40x@y.z,100% Sure,GA\nh@h.hh,=HACK,GA\n"
    s, _, b = req_multipart("POST", f"/api/orgs/{oid}/events/{eid}/attendees/import",
                            "file", "a.csv", body.encode(), token=tok)
    assert s == 200 and b["imported"] == 2, b
    s, _, b = req("GET", f"/api/orgs/{oid}/events/{eid}/attendees?q=100%25", token=tok)
    assert s == 200 and len(b["items"]) == 1 and b["items"][0]["holder_name"] == "100% Sure"
    s, _, b = req("GET", f"/api/orgs/{oid}/events/{eid}/attendees.csv", token=tok)
    assert s == 200
    text = b.decode() if isinstance(b, bytes) else b
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["ticket_id", "email", "name", "ticket_type", "seat", "status", "checked_in_at"]
    names = [r[2] for r in rows[1:]]
    assert "'=HACK" in names and "100% Sure" in names


def test_import_validation_and_limits():
    tok, oid, eid, ga, vip = setup()
    s, _, b = req_multipart("POST", f"/api/orgs/{oid}/events/{eid}/attendees/import",
                            "file", "a.csv", b"email,name\n", token=tok)
    assert s == 400
    body = ("email,name,ticket_type\n"
            "a@a.aa,A,GA\nbad-email,B,GA\nc@c.cc,C,NOPE\n"
            "d@d.dd,D,VIP\n")  # VIP is seated -> invalid row
    s, _, b = req_multipart("POST", f"/api/orgs/{oid}/events/{eid}/attendees/import",
                            "file", "a.csv", body.encode(), token=tok)
    assert s == 200 and b["imported"] == 1, b
    assert [e["row"] for e in b["errors"]] == [2, 3, 4]
    # over remaining -> whole 409, nothing created
    small = mk_small(tok, oid)
    s, _, before = req("GET", f"/api/orgs/{oid}/events/{small}/attendees", token=tok)
    n0 = len(before["items"])
    body2 = "email,name,ticket_type\n" + "".join(f"u{i}@u.uu,U{i},ONE\n" for i in range(3))
    s, _, b = req_multipart("POST", f"/api/orgs/{oid}/events/{small}/attendees/import",
                            "file", "a.csv", body2.encode(), token=tok)
    assert s == 409 and b["error"]["code"] == "sold_out"
    s, _, after = req("GET", f"/api/orgs/{oid}/events/{small}/attendees", token=tok)
    assert len(after["items"]) == n0
    # >1000 rows -> 413
    big = "email,name,ticket_type\n" + "".join(f"u{i}@u.uu,U{i},GA\n" for i in range(1001))
    s, _, _ = req_multipart("POST", f"/api/orgs/{oid}/events/{eid}/attendees/import",
                            "file", "a.csv", big.encode(), token=tok)
    assert s == 413
    # >1MB -> 413
    s, _, _ = req_multipart("POST", f"/api/orgs/{oid}/events/{eid}/attendees/import",
                            "file", "a.csv", b"x" * 1_048_577, token=tok)
    assert s == 413


def mk_small(tok, oid):
    s, _, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "Sm", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-08-01T10:00", "ends_at_local": "2028-08-01T12:00"}, token=tok)
    eid = b["event"]["id"]
    s, _, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
                  {"name": "ONE", "price_cents": 100, "quantity": 2}, token=tok)
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    return eid


def test_covers():
    tok, oid, eid, ga, vip = setup()
    s, _, b = req_multipart("PUT", f"/api/orgs/{oid}/events/{eid}/cover", "file", "a.png", PNG, token=tok)
    assert s == 200 and b["cover_url"] == f"/api/events/{eid}/cover"
    s, h, body = req("GET", f"/api/events/{eid}/cover")
    assert s == 200 and h["content-type"] == "image/png" and body == PNG
    s, _, b = req_multipart("PUT", f"/api/orgs/{oid}/events/{eid}/cover", "file", "a.jpg", JPG, token=tok)
    assert s == 200
    s, h, body = req("GET", f"/api/events/{eid}/cover")
    assert h["content-type"] == "image/jpeg" and body == JPG
    assert req_multipart("PUT", f"/api/orgs/{oid}/events/{eid}/cover", "file", "a.gif", GIF, token=tok)[0] == 400
    assert req_multipart("PUT", f"/api/orgs/{oid}/events/{eid}/cover", "file", "big.png",
                         b"\x89PNG\r\n\x1a\n" + b"\x00" * 5_242_880, token=tok)[0] == 413
    # draft event: PUT ok, public GET 404
    s, _, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "Dr", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-09-01T10:00", "ends_at_local": "2028-09-01T12:00"}, token=tok)
    did = b["event"]["id"]
    assert req_multipart("PUT", f"/api/orgs/{oid}/events/{did}/cover", "file", "a.png", PNG, token=tok)[0] == 200
    assert req("GET", f"/api/events/{did}/cover")[0] == 404
