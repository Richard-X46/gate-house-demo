import json
import urllib.error
import urllib.request
import uuid

BASE = "http://localhost:8080"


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


def mk_user(name="U"):
    email = f"u-{uuid.uuid4().hex[:12]}@e.com"
    s, b = req("POST", "/api/auth/register", {"email": email, "password": "password12345", "name": name})
    assert s == 201
    return b["token"], b["user"]


def mk_org(tok):
    s, b = req("POST", "/api/orgs", {"name": "N", "slug": f"s-{uuid.uuid4().hex[:8]}"}, token=tok)
    assert s == 201
    return b["org"]["id"]


def add_member(tok, oid, email, role):
    s, b = req("POST", f"/api/orgs/{oid}/members", {"email": email, "role": role}, token=tok)
    assert s == 201, b
    s, b = req("POST", "/api/auth/login", {"email": email, "password": "password12345"})
    return b["token"]


def mk_team(tok, oid, name, parent=None):
    body = {"name": name}
    if parent:
        body["parent_team_id"] = parent
    s, b = req("POST", f"/api/orgs/{oid}/teams", body, token=tok)
    assert s == 201, b
    return b["team"]["id"]


def mk_event(tok, oid, team=None, title=None):
    body = {"title": title or f"E-{uuid.uuid4().hex[:6]}", "description": "d", "timezone": "UTC",
            "starts_at_local": "2028-06-01T10:00", "ends_at_local": "2028-06-01T12:00"}
    if team:
        body["team_id"] = team
    s, b = req("POST", f"/api/orgs/{oid}/events", body, token=tok)
    assert s == 201, b
    return b["event"]["id"]


def mk_type(tok, oid, eid, price=100, qty=10):
    s, b = req("POST", f"/api/orgs/{oid}/events/{eid}/ticket-types",
               {"name": f"T-{uuid.uuid4().hex[:6]}", "price_cents": price, "quantity": qty}, token=tok)
    assert s == 201, b
    return b["ticket_type"]["id"]


def test_team_crud_constraints():
    tok, _ = mk_user()
    oid = mk_org(tok)
    # staff cannot create roots
    s_tok, s_user = mk_user("Staff")
    add_member(tok, oid, s_user["email"], "staff")
    s_tok = req("POST", "/api/auth/login", {"email": s_user["email"], "password": "password12345"})[1]["token"]
    s, _ = req("POST", f"/api/orgs/{oid}/teams", {"name": "Root"}, token=s_tok)
    assert s == 403
    # owner creates chain of 5
    tids = []
    parent = None
    for i in range(5):
        body = {"name": f"L{i+1}"}
        if parent:
            body["parent_team_id"] = parent
        s, b = req("POST", f"/api/orgs/{oid}/teams", body, token=tok)
        assert s == 201, b
        parent = b["team"]["id"]
        tids.append(parent)
    # 6th level -> 400
    s, b = req("POST", f"/api/orgs/{oid}/teams", {"name": "L6", "parent_team_id": parent}, token=tok)
    assert s == 400 and b["error"]["code"] == "team_too_deep"
    # cycle: parent = self / descendant -> 400
    s, b = req("PATCH", f"/api/orgs/{oid}/teams/{tids[0]}", {"parent_team_id": tids[0]}, token=tok)
    assert s == 400 and b["error"]["code"] == "team_cycle"
    s, b = req("PATCH", f"/api/orgs/{oid}/teams/{tids[0]}", {"parent_team_id": tids[2]}, token=tok)
    assert s == 400 and b["error"]["code"] == "team_cycle"
    # delete with children -> 409, leaf ok
    assert req("DELETE", f"/api/orgs/{oid}/teams/{tids[0]}", token=tok)[0] == 409
    assert req("DELETE", f"/api/orgs/{oid}/teams/{tids[4]}", token=tok)[0] == 204
    # list
    s, b = req("GET", f"/api/orgs/{oid}/teams", token=tok)
    assert s == 200 and len(b["items"]) == 4


def test_team_membership_rights():
    tok, _ = mk_user()
    oid = mk_org(tok)
    root = mk_team(tok, oid, "Toronto")
    child = mk_team(tok, oid, "Music", parent=root)
    lead_tok, lead = mk_user("Lead")
    mem_tok, mem = mk_user("Mem")
    out_tok, out = mk_user("Out")
    # owner adds lead + member anywhere; outsider must be org member first
    assert req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": lead["id"], "role": "lead"}, token=tok)[0] == 404  # not org member yet
    add_member(tok, oid, lead["email"], "staff")
    add_member(tok, oid, mem["email"], "staff")
    add_member(tok, oid, out["email"], "staff")
    s, _ = req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": lead["id"], "role": "lead"}, token=tok)
    assert s == 201
    # lead adds member already in subtree (mem first added to root by owner)
    s, _ = req("POST", f"/api/orgs/{oid}/teams/{root}/members",
               {"user_id": mem["id"], "role": "member"}, token=tok)
    assert s == 201
    lead_login = req("POST", "/api/auth/login", {"email": lead["email"], "password": "password12345"})[1]["token"]
    # mem is in root (parent), not in child's subtree -> 403
    s, b = req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": mem["id"], "role": "member"}, token=lead_login)
    assert s == 403
    # put mem inside the subtree via a grandchild, then lead-add succeeds
    s, b = req("POST", f"/api/orgs/{oid}/teams",
               {"name": "Choir", "parent_team_id": child}, token=lead_login)
    assert s == 201, b
    choir = b["team"]["id"]
    s, _ = req("POST", f"/api/orgs/{oid}/teams/{choir}/members",
               {"user_id": mem["id"], "role": "member"}, token=tok)
    assert s == 201
    s, _ = req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": mem["id"], "role": "member"}, token=lead_login)
    assert s == 201
    # lead adding outsider-to-subtree -> 403
    s, b = req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": out["id"], "role": "member"}, token=lead_login)
    assert s == 403
    # dup -> 409
    s, b = req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": mem["id"], "role": "member"}, token=tok)
    assert s == 409 and b["error"]["code"] == "already_member"
    # lead removing member's last team -> 403 (owner-only); owner can
    _lt, mem2 = mk_user("Mem2")
    add_member(tok, oid, mem2["email"], "staff")
    assert req("POST", f"/api/orgs/{oid}/teams/{child}/members",
               {"user_id": mem2["id"], "role": "member"}, token=tok)[0] == 201
    s, _ = req("DELETE", f"/api/orgs/{oid}/teams/{child}/members/{mem2['id']}", token=lead_login)
    assert s == 403
    assert req("DELETE", f"/api/orgs/{oid}/teams/{root}/members/{mem['id']}", token=tok)[0] == 204
    assert req("DELETE", f"/api/orgs/{oid}/teams/{child}/members/{mem['id']}", token=tok)[0] == 204


def setup_teams():
    tok, _ = mk_user("Owner")
    oid = mk_org(tok)
    toronto = mk_team(tok, oid, "Toronto")
    music = mk_team(tok, oid, "Music", parent=toronto)
    sports = mk_team(tok, oid, "Sports", parent=toronto)
    s_tok, s = mk_user("Teamless")
    add_member(tok, oid, s["email"], "staff")
    s_tok = req("POST", "/api/auth/login", {"email": s["email"], "password": "password12345"})[1]["token"]
    t_tok, t = mk_user("Teamed")
    add_member(tok, oid, t["email"], "staff")
    t_tok = req("POST", "/api/auth/login", {"email": t["email"], "password": "password12345"})[1]["token"]
    l_tok, l = mk_user("Lead")
    add_member(tok, oid, l["email"], "staff")
    l_tok = req("POST", "/api/auth/login", {"email": l["email"], "password": "password12345"})[1]["token"]
    req("POST", f"/api/orgs/{oid}/teams/{music}/members", {"user_id": t["id"], "role": "member"}, token=tok)
    req("POST", f"/api/orgs/{oid}/teams/{music}/members", {"user_id": l["id"], "role": "lead"}, token=tok)
    e_music = mk_event(tok, oid, team=music, title="EM")
    e_sports = mk_event(tok, oid, team=sports, title="ES")
    e_none = mk_event(tok, oid, title="EN")
    for eid in (e_music, e_sports, e_none):
        tt = mk_type(tok, oid, eid)
        req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=tok)
    return locals()


def test_cover_matrix_and_orders():
    ctx = setup_teams()
    tok, oid = ctx["tok"], ctx["oid"]
    e_music, e_sports, e_none = ctx["e_music"], ctx["e_sports"], ctx["e_none"]
    t_tok, s_tok = ctx["t_tok"], ctx["s_tok"]
    # teamed staff: covers music + none; sports is 404
    s, b = req("GET", f"/api/orgs/{oid}/events", token=t_tok)
    got = {e["id"] for e in b["items"]}
    assert e_music in got and e_none in got and e_sports not in got
    assert req("GET", f"/api/orgs/{oid}/events/{e_sports}", token=t_tok)[0] == 404
    assert req("GET", f"/api/orgs/{oid}/events/{e_music}", token=t_tok)[0] == 200
    # teamless staff sees all
    s, b = req("GET", f"/api/orgs/{oid}/events", token=s_tok)
    assert {e["id"] for e in b["items"]} == {e_music, e_sports, e_none}
    # orders: teamed staff on uncovered event -> 404; on covered -> 201
    import uuid as _u

    s, b = req("POST", f"/api/events/{e_sports}/orders",
               {"items": [{"ticket_type_id": "x", "quantity": 1}]},
               token=t_tok, key=f"k-{_u.uuid4().hex}")
    assert s == 404
    s, b = req("GET", f"/api/events/{e_music}")
    ttid_m = b["ticket_types"][0]["id"]
    s, b = req("POST", f"/api/events/{e_music}/orders",
               {"items": [{"ticket_type_id": ttid_m, "quantity": 1}]},
               token=t_tok, key=f"k-{_u.uuid4().hex}")
    assert s == 201
    # public + buyer unaffected
    s, b = req("GET", f"/api/events/{e_sports}")
    assert s == 200
    # owners see everything
    s, b = req("GET", f"/api/orgs/{oid}/orders", token=tok)
    assert s == 200


def _order_paid(tok, eid, ttid, qty=1):
    import uuid as _u

    s, b = req("POST", f"/api/events/{eid}/orders",
               {"items": [{"ticket_type_id": ttid, "quantity": qty}]},
               token=tok, key=f"k-{_u.uuid4().hex}")
    assert s == 201, b
    oid = b["order"]["id"]
    s, b = req("POST", f"/api/orders/{oid}/pay", {"card_number": "4242424242424242"}, token=tok)
    assert s == 200, b
    return oid, b["tickets"]


def test_lead_refund_ledger_webhooks_and_moves():
    import uuid as _u

    ctx = setup_teams()
    tok, oid = ctx["tok"], ctx["oid"]
    e_music, e_sports, e_none = ctx["e_music"], ctx["e_sports"], ctx["e_none"]
    l_tok, t_tok = ctx["l_tok"], ctx["t_tok"]
    s, b = req("GET", f"/api/events/{e_music}")
    ttid = b["ticket_types"][0]["id"]
    oid1, t1 = _order_paid(tok, e_music, ttid, qty=1)
    # lead refunds on led event -> 201
    s, b = req("POST", f"/api/orgs/{oid}/orders/{oid1}/refunds", {"ticket_ids": [t1[0]["id"]]},
               token=l_tok, key=f"r-{_u.uuid4().hex}")
    assert s == 201, b
    assert b["order"]["status"] == "refunded"
    # lead on no-team event (visible, not led) -> 403
    oid2, t2 = _order_paid(tok, e_none, [t for t in req("GET", f"/api/events/{e_none}")[1]["ticket_types"]][0]["id"])
    s, b = req("POST", f"/api/orgs/{oid}/orders/{oid2}/refunds", {"ticket_ids": [t2[0]["id"]]},
               token=l_tok, key=f"r-{_u.uuid4().hex}")
    assert s == 403
    # lead on uncovered event -> 404
    s, b = req("GET", f"/api/events/{e_sports}")
    ttid_s = b["ticket_types"][0]["id"]
    oid3, t3 = _order_paid(tok, e_sports, ttid_s, qty=1)
    s, b = req("POST", f"/api/orgs/{oid}/orders/{oid3}/refunds", {"ticket_ids": [t3[0]["id"]]},
               token=l_tok, key=f"r-{_u.uuid4().hex}")
    assert s == 404
    # ledger: lead sees only music (100c payment, no fees/tax in this org setup)
    s, b = req("GET", f"/api/orgs/{oid}/ledger", token=l_tok)
    assert s == 200
    assert b["summary"]["gross_cents"] == 100
    assert {it["order_id"] for it in b["items"]} <= {oid1}
    # staff non-lead ledger -> 403
    assert req("GET", f"/api/orgs/{oid}/ledger", token=t_tok)[0] == 403
    # webhooks: lead creates own; member-staff cannot
    s, b = req("POST", f"/api/orgs/{oid}/webhooks",
               {"url": "https://example.com/l", "events": ["order.paid"]}, token=l_tok)
    assert s == 201, b
    lwid = b["webhook"]["id"]
    s, _ = req("POST", f"/api/orgs/{oid}/webhooks",
               {"url": "https://example.com/t", "events": ["order.paid"]}, token=t_tok)
    assert s == 403
    s, b = req("GET", f"/api/orgs/{oid}/webhooks", token=l_tok)
    assert [w["id"] for w in b["items"]] == [lwid]
    s, b = req("GET", f"/api/orgs/{oid}/webhooks", token=tok)
    assert lwid in [w["id"] for w in b["items"]]
    assert req("DELETE", f"/api/orgs/{oid}/webhooks/{lwid}", token=t_tok)[0] == 404
    # moves: member non-lead (invisible event) -> 404; lead single-side -> 403; lead to null -> 403
    assert req("PATCH", f"/api/orgs/{oid}/events/{e_sports}", {"team_id": ctx["music"]}, token=t_tok)[0] == 404
    assert req("PATCH", f"/api/orgs/{oid}/events/{e_music}", {"team_id": ctx["sports"]}, token=l_tok)[0] == 403
    assert req("PATCH", f"/api/orgs/{oid}/events/{e_music}", {"team_id": None}, token=l_tok)[0] == 403
    # owner move works
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{e_none}", {"team_id": ctx["sports"]}, token=tok)
    assert s == 200 and b["event"]["team_id"] == ctx["sports"]
    # lead of ancestor Toronto moves music event across children (leads both via ancestor)
    s, b = req("POST", f"/api/orgs/{oid}/teams/{ctx['toronto']}/members",
               {"user_id": ctx["l"]["id"], "role": "lead"}, token=tok)
    assert s == 201
    s, b = req("PATCH", f"/api/orgs/{oid}/events/{e_music}", {"team_id": ctx["sports"]}, token=l_tok)
    assert s == 200 and b["event"]["team_id"] == ctx["sports"]
    # leaving last team restores full access: owner removes T from music (T's only team)
    t_uid = ctx["t"]["id"]
    assert req("DELETE", f"/api/orgs/{oid}/teams/{ctx['music']}/members/{t_uid}", token=tok)[0] == 204
    assert req("GET", f"/api/orgs/{oid}/events/{e_sports}", token=t_tok)[0] == 200


def test_org_remove_clears_teams_no_resurrection():
    owner, _ = mk_user("O")
    oid = mk_org(owner)
    stok, suser = mk_user("S")
    s, _ = req("POST", f"/api/orgs/{oid}/members",
               {"email": suser["email"], "role": "staff"}, token=owner)
    assert s == 201
    tid = mk_team(owner, oid, "Music")
    s, _ = req("POST", f"/api/orgs/{oid}/teams/{tid}/members",
               {"user_id": suser["id"], "role": "lead"}, token=owner)
    assert s == 201
    eid = mk_event(owner, oid, team=tid)
    ttid = mk_type(owner, oid, eid)
    s, _ = req("POST", f"/api/orgs/{oid}/events/{eid}/publish", token=owner)
    assert s == 200
    s, b = req("POST", f"/api/events/{eid}/orders",
               {"items": [{"ticket_type_id": ttid, "quantity": 1}]},
               token=owner, key=f"k-{uuid.uuid4().hex}")
    assert s == 201, b
    paid_oid = b["order"]["id"]
    s, b = req("POST", f"/api/orders/{paid_oid}/pay",
               {"card_number": "4242424242424242"}, token=owner)
    assert s == 200, b
    pay_tids = [t["id"] for t in b["tickets"]]
    # lead can refund the led event (reachable: not 403/404)
    s, _ = req("POST", f"/api/orgs/{oid}/orders/{paid_oid}/refunds",
               {"ticket_ids": pay_tids}, token=stok,
               key=f"k-{uuid.uuid4().hex}")
    assert s == 201, s
    assert req("DELETE", f"/api/orgs/{oid}/members/{suser['id']}", token=owner)[0] == 204
    s, b = req("GET", f"/api/orgs/{oid}/teams/{tid}/members", token=owner)
    assert s == 200 and all(m["user"]["id"] != suser["id"] for m in b["items"])
    # re-add: old lead role must not resurrect (refund now 403, not 201)
    s, _ = req("POST", f"/api/orgs/{oid}/members",
               {"email": suser["email"], "role": "staff"}, token=owner)
    assert s == 201
    s, b = req("GET", f"/api/orgs/{oid}/teams/{tid}/members", token=owner)
    assert all(m["user"]["id"] != suser["id"] for m in b["items"])
    s, b = req("POST", f"/api/events/{eid}/orders",
               {"items": [{"ticket_type_id": ttid, "quantity": 1}]},
               token=owner, key=f"k-{uuid.uuid4().hex}")
    assert s == 201, b
    o2 = b["order"]["id"]
    s, b = req("POST", f"/api/orders/{o2}/pay",
               {"card_number": "4242424242424242"}, token=owner)
    t2 = [t["id"] for t in b["tickets"]]
    s, b = req("POST", f"/api/orgs/{oid}/orders/{o2}/refunds",
               {"ticket_ids": t2}, token=stok, key=f"k-{uuid.uuid4().hex}")
    assert s == 403, (s, b)
