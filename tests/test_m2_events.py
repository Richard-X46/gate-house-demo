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
        with urllib.request.urlopen(r) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except Exception:
            return e.code, None


def setup_org():
    email = f"o-{uuid.uuid4().hex[:12]}@e.com"
    s, reg = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": "O"})
    assert s == 201
    slug = f"e-{uuid.uuid4().hex[:8]}"
    s, org = req("POST", "/api/orgs", {"name": "E", "slug": slug}, token=reg["token"])
    assert s == 201
    return reg["token"], org["org"]["id"]


def create_event(tok, oid, **kw):
    body = {
        "title": "Show",
        "description": "d",
        "timezone": "America/Toronto",
        "starts_at_local": "2027-06-01T19:00",
        "ends_at_local": "2027-06-01T22:00",
    }
    body.update(kw)
    return req("POST", f"/api/orgs/{oid}/events", body, token=tok)


def add_type(tok, oid, eid, **kw):
    body = {"name": "GA", "price_cents": 1000, "quantity": 10}
    body.update(kw)
    return req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types", body, token=tok)


def test_create_event_utc_and_validation():
    tok, oid = setup_org()
    s, body = create_event(tok, oid)
    assert s == 201 and body["event"]["status"] == "draft"
    assert body["event"]["starts_at"] == "2027-06-01T23:00:00Z"  # EDT = UTC-4
    assert body["event"]["ends_at"] == "2027-06-02T02:00:00Z"

    # unknown zone
    assert create_event(tok, oid, timezone="Mars/Olympus")[0] == 400
    # DST gap: 2027-03-14T02:30 never happens in Toronto
    s, b = create_event(tok, oid, starts_at_local="2027-03-14T02:30", ends_at_local="2027-03-14T04:00")
    assert s == 400 and b["error"]["code"] == "invalid_local_time"
    # DST fold resolves to earlier occurrence: 2027-11-07T01:30 EDT = 05:30Z
    s, b = create_event(tok, oid, starts_at_local="2027-11-07T01:30", ends_at_local="2027-11-07T03:00")
    assert s == 201 and b["event"]["starts_at"] == "2027-11-07T05:30:00Z"
    # ends before starts
    assert create_event(tok, oid, starts_at_local="2027-06-02T10:00", ends_at_local="2027-06-01T10:00")[0] == 400


def test_publish_flow_and_public():
    tok, oid = setup_org()
    s, body = create_event(tok, oid)
    eid = body["event"]["id"]
    # no types -> 409
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    assert s == 409 and b["error"]["code"] == "no_ticket_types"
    # draft invisible publicly
    assert req("GET", f"/api/events/{eid}")[0] == 404
    assert add_type(tok, oid, eid)[0] == 201
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    assert s == 200 and b["event"]["status"] == "published"
    # re-publish no-op
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    # public now
    s, b = req("GET", f"/api/events/{eid}")
    assert s == 200 and b["event"]["id"] == eid
    assert b["ticket_types"][0]["remaining"] == 10
    # unknown org slug -> empty list
    s, b = req("GET", "/api/events?org=nope-nope")
    assert s == 200 and b["items"] == []


def test_ticket_type_validation_and_patch():
    tok, oid = setup_org()
    _, e = create_event(tok, oid)
    eid = e["event"]["id"]
    for bad in ({"price_cents": -1}, {"price_cents": 100_000_001}, {"quantity": 0},
                {"max_per_order": 0}, {"max_per_order": 1001}, {"price_cents": "10"}):
        assert add_type(tok, oid, eid, **bad)[0] == 400, bad
    s, b = add_type(tok, oid, eid)
    assert s == 201 and b["ticket_type"]["max_per_order"] == 10
    tid = b["ticket_type"]["id"]
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{eid}/ticket-types/{tid}", {"quantity": 5}, token=tok)
    assert s == 200 and b["ticket_type"]["quantity"] == 5


def test_cancel_rules_and_cross_org():
    tok, oid = setup_org()
    _, e = create_event(tok, oid)
    eid = e["event"]["id"]
    assert add_type(tok, oid, eid)[0] == 201
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 200
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/cancel", token=tok)
    assert s == 200 and b["event"]["status"] == "cancelled"
    # cancelled: edit/publish/cancel/type-add all 409
    assert req("PATCH", f"/api/orgs/{oid}/events/{eid}", {"title": "x"}, token=tok)[0] == 409
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)[0] == 409
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/cancel", token=tok)[0] == 409
    assert add_type(tok, oid, eid, name="VIP")[0] == 409
    # public gone
    assert req("GET", f"/api/events/{eid}")[0] == 404
    # other org cannot see it
    tok2, oid2 = setup_org()
    assert req("GET", f"/api/orgs/{oid2}/events/{eid}", token=tok2)[0] == 404


def test_staff_cancel_forbidden_and_member_lists():
    tok, oid = setup_org()
    _, e = create_event(tok, oid)
    eid = e["event"]["id"]
    # staff member
    s, reg = req("POST", "/api/auth/register", {"email": f"s-{uuid.uuid4().hex[:8]}@e.com", "password": "password12345", "name": "S"})
    assert req("POST", f"/api/orgs/{oid}/members", {"email": reg["user"]["email"], "role": "staff"}, token=tok)[0] == 201
    stok = req("POST", "/api/auth/login", {"email": reg["user"]["email"], "password": "password12345"})[1]["token"]
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/cancel", token=stok)[0] == 403
    # staff can create + publish
    assert add_type(stok, oid, eid)[0] == 201
    assert req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=stok)[0] == 200
    # member list + pagination
    s, b = req("GET", f"/api/orgs/{oid}/events?limit=1", token=tok)
    assert s == 200 and len(b["items"]) == 1
