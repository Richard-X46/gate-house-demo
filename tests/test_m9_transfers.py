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
            return e.code, raw


def req_csv(method, path, text, token=None):
    bound = "----BND" + uuid.uuid4().hex[:8]
    head = (f"--{bound}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.csv\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{bound}--\r\n".encode()
    data = head + text.encode() + tail
    h = {"Content-Type": f"multipart/form-data; boundary={bound}"}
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
            return e.code, raw


def mk_user():
    email = f"u-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "U"})
    assert s == 201, b
    return b["token"], b["user"]


def setup(seats=None, price=100, qty=5, start="2028-06-01T10:00", end="2028-06-01T12:00"):
    tok, _ = mk_user()
    s, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    oid = b["org"]["id"]
    s, b = req("POST", f"/api/orgs/{oid}/events", {
        "title": "S", "description": "d", "timezone": "UTC",
        "starts_at_local": start, "ends_at_local": end}, token=tok)
    eid = b["event"]["id"]
    body = {"name": "GA", "price_cents": price}
    if seats:
        body["seats"] = seats
    else:
        body["quantity"] = qty
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", body, token=tok)
    assert s == 201, b
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    return tok, oid, eid, b["ticket_type"]["id"]


def buy_pay(tok, eid, ttid, qty=1, seats=None):
    items = [{"ticket_type_id": ttid, "seats": seats}] if seats else [{"ticket_type_id": ttid, "quantity": qty}]
    s, b = req("POST", f"/api/events/{eid}/orders", {"items": items}, token=tok,
               key=f"k-{uuid.uuid4().hex}")
    assert s == 201, b
    oid = b["order"]["id"]
    s, b = req("POST", f"/api/orders/{oid}/pay", {"card_number": OK}, token=tok)
    assert s == 200, b
    return oid, b["tickets"]


def test_holder_matrix_and_flow():
    tok, oid, eid, ttid = setup()
    _, tickets = buy_pay(tok, eid, ttid)
    tid = tickets[0]["id"]
    old_code = tickets[0]["code"]
    # holder sees own ticket + code
    s, b = req("GET", f"/api/tickets/{tid}", token=tok)
    assert s == 200 and b["ticket"]["code"] == old_code
    # stranger (non-holder) -> 404; unauth -> 401
    tok2, _ = mk_user()
    assert req("GET", f"/api/tickets/{tid}", token=tok2)[0] == 404
    assert req("GET", f"/api/tickets/{tid}")[0] == 401
    assert req("POST", f"/api/tickets/{tid}/transfer", {"to_email": "x@y.zz"}, token=tok2)[0] == 404
    # bad bodies -> 400
    assert req("POST", f"/api/tickets/{tid}/transfer", {"to_email": "not-an-email"}, token=tok)[0] == 400
    assert req("POST", f"/api/tickets/{tid}/transfer", {"to_email": tickets[0]["holder_email"]}, token=tok)[0] == 400
    # transfer: former holder must NOT see the new code (spec "Who sees the code")
    new_holder = f"new-{uuid.uuid4().hex[:6]}@y.zz"
    s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": new_holder}, token=tok)
    assert s == 200, b
    t = b["ticket"]
    assert t["id"] == tid and t["holder_email"] == new_holder
    assert t["code"] is None
    # new holder sees their ticket + code; ex-holder gets 404
    new_tok = login_as(new_holder)
    s, b = req("GET", f"/api/tickets/{tid}", token=new_tok)
    assert s == 200 and b["ticket"]["code"] and b["ticket"]["code"] != old_code
    # ex-holder now 404 everywhere; new holder sees it in me/tickets
    assert req("GET", f"/api/tickets/{tid}", token=tok)[0] == 404
    tok3, _ = mk_user()  # unrelated user, also 404
    assert req("GET", f"/api/tickets/{tid}", token=tok3)[0] == 404
    # buyer order view: ticket still listed, code hidden, holder shown
    s, b = req("GET", f"/api/orders/{tickets[0]['order_id']}", token=tok)
    assert s == 200
    mine = [x for x in b["tickets"] if x["id"] == tid][0]
    assert mine["code"] is None and mine["holder_email"] == new_holder
    # old code dead
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": old_code}, token=tok)[0] == 404


def test_cap_and_closed():
    tok, oid, eid, ttid = setup()
    _, tickets = buy_pay(tok, eid, ttid)
    tid = tickets[0]["id"]
    tag = uuid.uuid4().hex[:6]
    emails = [f"h{i}-{tag}@y.zz" for i in range(4)]
    # chain 3 transfers (each new holder passes on; register each recipient to act)
    cur_tok = tok
    for i in range(3):
        s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": emails[i]}, token=cur_tok)
        assert s == 200, (i, s, b)
        cur_tok = login_as(emails[i])
    # 4th -> 409 transfer_limit_reached
    s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": emails[3]}, token=cur_tok)
    assert s == 409 and b["error"]["code"] == "transfer_limit_reached", (s, b)
    # void -> 409 ticket_void ; checked-in -> 409 ticket_checked_in
    _, tickets2 = buy_pay(tok, eid, ttid)
    t2 = tickets2[0]["id"]
    s, b = req("POST", f"/api/orgs/{oid}/orders/{tickets2[0]['order_id']}/refunds",
               {"ticket_ids": [t2]}, token=tok, key=f"r-{uuid.uuid4().hex}")
    assert s == 201, b
    # buyer is no longer holder after... buyer IS still holder here (no transfer) but void
    s, b = req("POST", f"/api/tickets/{t2}/transfer", {"to_email": "z@y.zz"}, token=tok)
    assert s == 409 and b["error"]["code"] == "ticket_void", (s, b)


def login_as(email):
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "H"})
    assert s == 201, b
    return b["token"]


def test_checked_in_and_closed():
    tok, oid, eid, ttid = setup()
    _, tickets = buy_pay(tok, eid, ttid)
    t = tickets[0]
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": t["code"]}, token=tok)[0] == 200
    s, b = req("POST", f"/api/tickets/{t['id']}/transfer", {"to_email": "z@y.zz"}, token=tok)
    assert s == 409 and b["error"]["code"] == "ticket_checked_in"
    # draft event -> transfer_closed
    tok2, _ = mk_user()
    s, b = req("POST", "/api/orgs", {"name": "N2", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok2)
    oid2 = b["org"]["id"]
    s, b = req("POST", f"/api/orgs/{oid2}/events", {
        "title": "D", "description": "d", "timezone": "UTC",
        "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00"}, token=tok2)
    did = b["event"]["id"]
    s, b = req("POST", f"/api/orgs/{oid2}/events/{did}/ticket-types",
               {"name": "G", "price_cents": 0, "quantity": 5}, token=tok2)
    # comp ticket via CSV import stays valid on the draft event -> transfer_closed
    import csv as _csv
    import io as _io

    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["email", "name", "ticket_type"])
    me = f"holder-{uuid.uuid4().hex[:8]}@y.zz"
    w.writerow([me, "Me", "G"])
    s, b = req_csv("POST", f"/api/orgs/{oid2}/events/{did}/attendees/import", buf.getvalue(), token=tok2)
    assert s == 200 and b["imported"] == 1, (s, b)
    s, b = req("GET", f"/api/orgs/{oid2}/events/{did}/attendees", token=tok2)
    tid = [t for t in b["items"] if t["holder_email"].lower() == me][0]["id"]
    # register the holder so the transfer caller matches holder_email
    holder_tok = login_as(me)
    s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": "z@y.zz"}, token=holder_tok)
    assert s == 409 and b["error"]["code"] == "transfer_closed", (s, b)


def test_refund_after_transfer():
    tok, oid, eid, ttid = setup(price=1000)
    oid_, tickets = buy_pay(tok, eid, ttid)
    tid = tickets[0]["id"]
    new_mail = f"new-{uuid.uuid4().hex[:6]}@y.zz"
    s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": new_mail}, token=tok)
    assert s == 200, b
    # new holder's code comes from their own GET (transfer response is masked)
    new_tok = login_as(new_mail)
    s, b = req("GET", f"/api/tickets/{tid}", token=new_tok)
    assert s == 200
    new_code = b["ticket"]["code"]
    # buyer refunds transferred ticket -> void for new holder, money back to buyer
    s, b = req("POST", f"/api/orgs/{oid}/orders/{oid_}/refunds",
               {"ticket_ids": [tid]}, token=tok, key=f"r-{uuid.uuid4().hex}")
    assert s == 201, b
    assert b["order"]["status"] == "refunded"
    # new holder's ticket is void; check-in with new code -> 409 ticket_void
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": new_code}, token=tok)
    assert s == 409 and b["error"]["code"] == "ticket_void", (s, b)


def test_transfer_checkin_race():
    for _ in range(10):
        tok, oid, eid, ttid = setup()
        _, tickets = buy_pay(tok, eid, ttid)
        t = tickets[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            race_mail = f"r-{uuid.uuid4().hex[:6]}@y.zz"
            f_tr = ex.submit(req, "POST", f"/api/tickets/{t['id']}/transfer", {"to_email": race_mail}, tok)
            f_ci = ex.submit(req, "POST", f"/api/orgs/{oid}/events/{eid}/check-in", {"code": t["code"]}, tok)
            s_tr, b_tr = f_tr.result()
            s_ci, _ = f_ci.result()
        # exactly one wins
        assert (s_tr, s_ci) in ((200, 404), (409, 200)), (s_tr, b_tr, s_ci)


def test_transfer_refund_race():
    for _ in range(10):
        tok, oid, eid, ttid = setup()
        oid_, tickets = buy_pay(tok, eid, ttid)
        tid = tickets[0]["id"]
        key = f"r-{uuid.uuid4().hex}"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            race_mail = f"r-{uuid.uuid4().hex[:6]}@y.zz"
            f_tr = ex.submit(req, "POST", f"/api/tickets/{tid}/transfer", {"to_email": race_mail}, tok)
            f_rf = ex.submit(req, "POST", f"/api/orgs/{oid}/orders/{oid_}/refunds",
                             {"ticket_ids": [tid]}, tok, key)
            s_tr, b_tr = f_tr.result()
            s_rf, b_rf = f_rf.result()
        assert s_rf == 201, (s_rf, b_rf)
        if s_tr == 200:
            # transferred then refunded: ticket void (fetch code as new holder)
            ntok = login_as(race_mail)
            s, b = req("GET", f"/api/tickets/{tid}", token=ntok)
            assert s == 200, (s, b)
            s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/check-in",
                       {"code": b["ticket"]["code"]}, token=tok)
            assert s == 409 and b["error"]["code"] == "ticket_void", (s, b)
        else:
            assert s_tr == 409 and b_tr["error"]["code"] == "ticket_void", (s_tr, b_tr)


def test_double_transfer_race():
    for _ in range(10):
        tok, oid, eid, ttid = setup()
        _, tickets = buy_pay(tok, eid, ttid)
        tid = tickets[0]["id"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = [ex.submit(req, "POST", f"/api/tickets/{tid}/transfer",
                              {"to_email": f"w{i}@y.zz"}, tok) for i in range(2)]
            res = [f.result()[0] for f in futs]
        assert sorted(res) == [200, 404], res


def test_transfer_closed_after_start():
    tok, oid, eid, ttid = setup()
    _, tickets = buy_pay(tok, eid, ttid)
    tid = tickets[0]["id"]
    # move the event into the past (ends stays after starts)
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}",
               {"starts_at_local": "2020-01-01T10:00", "ends_at_local": "2020-01-01T12:00"}, token=tok)
    assert s == 200, b
    s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": "z@y.zz"}, token=tok)
    assert s == 409 and b["error"]["code"] == "transfer_closed", (s, b)


def test_transfer_webhook_fires_sans_code():
    import os
    import subprocess
    import tempfile
    import time as _time

    repo = "/Users/richardpears/work/gate-house-demo"
    recv = None
    try:
        port = 18941
        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, "hits.jsonl")
        recv = subprocess.Popen(["python3", "tests/wh_receiver.py", str(port), out, "0"],
                                cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        open(out, "w").close()  # receiver only creates it on first POST
        env = dict(os.environ, WEBHOOK_ALLOWED_HOSTS="host.docker.internal",
                   WEBHOOK_RETRY_BASE_SECONDS="1")
        subprocess.run(["docker", "compose", "up", "-d", "api"], cwd=repo,
                       env=env, check=True, capture_output=True)
        _time.sleep(8)
        tok, oid, eid, ttid = setup()
        s, b = req("POST", f"/api/orgs/{oid}/webhooks",
                   {"url": f"http://host.docker.internal:{port}/hook",
                    "events": ["ticket.transferred"]}, token=tok)
        assert s == 201, b
        _, tickets = buy_pay(tok, eid, ttid)
        tid = tickets[0]["id"]
        wh_mail = f"wh-{uuid.uuid4().hex[:6]}@y.zz"
        s, b = req("POST", f"/api/tickets/{tid}/transfer", {"to_email": wh_mail}, token=tok)
        assert s == 200, b
        bodies = []
        for _ in range(30):
            with open(out) as f:
                bodies = [json.loads(line) for line in f if line.strip()]
            if bodies:
                break
            _time.sleep(1)
        assert bodies, "no webhook delivery"
        payload = json.loads(bodies[0]["body"])
        assert payload["type"] == "ticket.transferred"
        data = payload["data"]
        assert data["from_email"].lower() == tickets[0]["holder_email"].lower()
        assert data["to_email"].endswith("@y.zz")
        assert "code" not in data and data["id"] == tid
        assert data["seat"] is None or isinstance(data["seat"], str)
        assert len({json.loads(h["body"])["id"] for h in bodies}) == 1  # stable id
    finally:
        if recv is not None:
            recv.terminate()
        subprocess.run(["docker", "compose", "up", "-d", "api"], cwd=repo, capture_output=True)
        _time.sleep(8)
