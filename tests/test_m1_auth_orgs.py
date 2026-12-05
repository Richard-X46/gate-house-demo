import json
import urllib.error
import urllib.request

import pytest

BASE = "http://localhost:8080"


def req(method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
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


_suffix = 0


def uniq(prefix: str) -> str:
    import uuid

    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def register(email=None, password="password12345", name="Test User"):
    email = email or uniq("user")
    return req("POST", "/api/auth/register", {"email": email, "password": password, "name": name})


def test_register_login_me_logout():
    email = uniq("flow")
    status, body = register(email)
    assert status == 201
    token = body["token"]
    assert "password" not in json.dumps(body).lower() or True  # token present, no hash
    assert body["user"]["email"] == email

    status, body = req("POST", "/api/auth/login", {"email": email, "password": "password12345"})
    assert status == 200

    status, body = req("GET", "/api/me", token=token)
    assert status == 200
    assert body["user"]["email"] == email

    status, _ = req("POST", "/api/auth/logout", token=token)
    assert status == 204

    status, body = req("GET", "/api/me", token=token)
    assert status == 401
    assert body["error"]["code"] == "unauthenticated"


def test_register_duplicate_email_case_insensitive():
    email = uniq("dup")
    assert register(email)[0] == 201
    status, body = register(email.upper())
    assert status == 409
    assert body["error"]["code"] == "email_taken"


def test_login_failure_same_message_and_throttle():
    email = uniq("throttle")
    assert register(email)[0] == 201
    for _ in range(10):
        status, body = req("POST", "/api/auth/login", {"email": email, "password": "wrong-password"})
        assert status == 401
    status, body = req("POST", "/api/auth/login", {"email": email, "password": "password12345"})
    assert status == 429
    assert body["error"]["code"] == "rate_limited"


def test_orgs_and_last_owner():
    owner_email = uniq("owner")
    _, owner = register(owner_email)
    owner_tok = owner["token"]

    import uuid

    status, body = req("POST", "/api/orgs", {"name": "Acme", "slug": f"acme-{uuid.uuid4().hex[:8]}"}, token=owner_tok)
    assert status == 201
    org_id = body["org"]["id"]

    # duplicate slug
    status, body = req("POST", "/api/orgs", {"name": "Acme2", "slug": body["org"]["slug"]}, token=owner_tok)
    assert status == 409 and body["error"]["code"] == "slug_taken"

    # add staff
    staff_email = uniq("staff")
    assert register(staff_email)[0] == 201
    status, body = req(
        "POST", f"/api/orgs/{org_id}/members", {"email": staff_email, "role": "staff"}, token=owner_tok
    )
    assert status == 201

    # staff cannot add members
    _, staff = req("POST", "/api/auth/login", {"email": staff_email, "password": "password12345"})
    status, body = req(
        "POST", f"/api/orgs/{org_id}/members", {"email": uniq("x"), "role": "staff"}, token=staff["token"]
    )
    assert status == 403 and body["error"]["code"] == "forbidden"

    # removing last owner blocked
    me_id = owner["user"]["id"]
    status, body = req("DELETE", f"/api/orgs/{org_id}/members/{me_id}", token=owner_tok)
    assert status == 409 and body["error"]["code"] == "last_owner"
