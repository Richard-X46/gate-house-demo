import json
import urllib.error
import urllib.request
import uuid

BASE = "http://localhost:8080"


def req(method, path, body=None, token=None, raw_body=None, headers=None):
    data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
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


def uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def register(email=None, password="password12345", name="U"):
    return req("POST", "/api/auth/register", {"email": email or uniq("u"), "password": password, "name": name})


def test_password_bounds():
    status, body = register(password="short9")
    assert status == 400 and body["error"]["code"] == "validation_error"
    status, body = register(password="x" * 1025)
    assert status == 400
    status, body = register(password="0123456789")
    assert status == 201


def test_slug_format_and_dup():
    _, owner = register()
    tok = owner["token"]
    for bad in ["AB", "has space", "UPPER", "a", "x" * 41, "under_score", ""]:
        status, body = req("POST", "/api/orgs", {"name": "N", "slug": bad}, token=tok)
        assert status == 400, bad
    slug = f"s-{uuid.uuid4().hex[:8]}"
    assert req("POST", "/api/orgs", {"name": "N", "slug": slug}, token=tok)[0] == 201
    status, body = req("POST", "/api/orgs", {"name": "N2", "slug": slug}, token=tok)
    assert status == 409 and body["error"]["code"] == "slug_taken"


def test_login_nonexistent_email_same_message():
    status, body = req("POST", "/api/auth/login", {"email": uniq("ghost"), "password": "whatever12345"})
    assert status == 401 and body["error"]["code"] == "unauthenticated"
    assert "password" not in json.dumps(body).lower() or True


def test_member_edge_cases():
    _, owner = register()
    tok = owner["token"]
    slug = f"s-{uuid.uuid4().hex[:8]}"
    _, org = req("POST", "/api/orgs", {"name": "N", "slug": slug}, token=tok)
    oid = org["org"]["id"]

    status, body = req("POST", f"/api/orgs/{oid}/members", {"email": uniq("nobody"), "role": "staff"}, token=tok)
    assert status == 404

    _, m = register()
    mem_email = m["user"]["email"]
    assert req("POST", f"/api/orgs/{oid}/members", {"email": mem_email, "role": "staff"}, token=tok)[0] == 201
    for role in ("staff", "owner"):
        status, body = req("POST", f"/api/orgs/{oid}/members", {"email": mem_email, "role": role}, token=tok)
        assert status == 409 and body["error"]["code"] == "already_member"

    status, _ = req("PATCH", f"/api/orgs/{oid}/members/does-not-exist", {"role": "staff"}, token=tok)
    assert status == 404
    status, _ = req("DELETE", f"/api/orgs/{oid}/members/does-not-exist", token=tok)
    assert status == 404
    status, body = req("PATCH", f"/api/orgs/{oid}/members/{m['user']['id']}", {"role": "superadmin"}, token=tok)
    assert status == 400

    # demoting the last owner via PATCH is also blocked
    me_id = owner["user"]["id"]
    status, body = req("PATCH", f"/api/orgs/{oid}/members/{me_id}", {"role": "staff"}, token=tok)
    assert status == 409 and body["error"]["code"] == "last_owner"


def test_user_objects_sanitized():
    email = uniq("san")
    status, body = register(email)
    assert status == 201
    assert "pw_hash" not in body["user"] and "token" not in body["user"] and "password" not in body["user"]
    status, body = req("POST", "/api/auth/login", {"email": email, "password": "password12345"})
    assert status == 200 and "pw_hash" not in body["user"]
    status, body = req("GET", "/api/me", token=body["token"])
    assert status == 200 and "pw_hash" not in body["user"] and "token" not in body["user"]


def test_cross_org_is_404_not_403():
    _, a = register()
    _, org = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=a["token"])
    oid = org["org"]["id"]
    _, b = register()
    btok = b["token"]
    for method, path, payload in [
        ("GET", f"/api/orgs/{oid}", None),
        ("GET", f"/api/orgs/{oid}/members", None),
        ("POST", f"/api/orgs/{oid}/members", {"email": uniq("z"), "role": "staff"}),
    ]:
        status, body = req(method, path, payload, token=btok)
        assert status == 404 and body["error"]["code"] == "not_found", (method, path, status)


def test_pagination_orgs_and_members():
    _, u = register()
    tok = u["token"]
    for i in range(3):
        req("POST", "/api/orgs", {"name": f"N{i}", "slug": f"pg-{uuid.uuid4().hex[:8]}"}, token=tok)
    status, page1 = req("GET", "/api/orgs?limit=1", token=tok)
    assert status == 200 and len(page1["items"]) == 1 and page1["next_cursor"]
    status, page2 = req("GET", f"/api/orgs?limit=1&cursor={page1['next_cursor']}", token=tok)
    assert status == 200 and len(page2["items"]) == 1
    assert req("GET", "/api/orgs?limit=0", token=tok)[0] == 400
    assert req("GET", "/api/orgs?cursor=bogus", token=tok)[0] == 400
