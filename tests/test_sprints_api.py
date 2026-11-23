"""SPRINT-4: the milestone and sprint HTTP routes (``SPRINTS_DEEPDIVE.md`` §5.1, §5.4).

Open-mode tests run on every backend of the parametrised ``app`` fixture; the
auth tests build a Cognito-enforced app per ``TEST_BACKENDS`` (as
``tests/test_clients_api.py``). What is pinned here, from the gate notes on
SPRINT-4: the actor comes from the verified token (a body ``created_by_*`` is a
422), every ``SprintConflict`` is a 409 with a STRING ``code``, unknown fields
are refused, ``If-Match`` is parsed and bounded (junk is a 412 with nothing
written), lists are paged, "current sprint" excludes the backlog, and the write
role (agents included, H-S8 A) creates sprints.
"""
from __future__ import annotations

import threading
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import helpers
from tests.test_membership_roles import (
    G_HUMAN,
    G_READ,
    G_WRITE,
    KID,
    _BACKENDS,
    _build,
    _setup,
    _tok,
)

API = "/api/v1/projects/demo"
SPRINT = {"name": "Sprint 1", "start_date": "2027-01-04", "end_date": "2027-01-15"}


def _ms(client, key="M1", **kw):
    r = client.post(f"{API}/milestones", json={"key": key, "title": f"Milestone {key}", **kw})
    assert r.status_code == 201, r.get_json()
    return r


def _sp(client, key="S1", milestone="M1", **kw):
    r = client.post(f"{API}/sprints", json={"key": key, "milestone": milestone, **SPRINT, **kw})
    assert r.status_code == 201, r.get_json()
    return r


# --------------------------------------------------------------------------- #
# Milestones
# --------------------------------------------------------------------------- #
def test_milestone_crud_round_trip(client, project):
    r = _ms(client, due_date="2027-03-31", description="d")
    body = r.get_json()
    assert r.headers["ETag"] == '"v1"'
    assert (body["key"], body["state"], body["version"], body["due_date"]) == (
        "M1", "open", 1, "2027-03-31")
    assert body["created_by_sub"] is None  # open local mode: no verified identity
    for ident in ("M1", body["public_id"]):
        g = client.get(f"{API}/milestones/{ident}")
        assert g.status_code == 200 and g.get_json() == body and g.headers["ETag"] == '"v1"'
    p = client.patch(f"{API}/milestones/M1", json={"title": "New", "due_date": None},
                     headers={"If-Match": '"v1"'})
    assert p.status_code == 200, p.get_json()
    assert (p.get_json()["title"], p.get_json()["due_date"], p.get_json()["version"]) == (
        "New", None, 2)
    assert p.headers["ETag"] == '"v2"'
    stale = client.patch(f"{API}/milestones/M1", json={"title": "X"}, headers={"If-Match": '"v1"'})
    assert stale.status_code == 412
    assert client.get(f"{API}/milestones/M1").get_json()["title"] == "New"
    assert client.get(f"{API}/milestones/nope").status_code == 404


@pytest.mark.parametrize("if_match", [
    '"v1", "v2"', "*", 'W/v1', 'w/"v1"', '"v1', "v99999999999", "v2147483648", "vx", "", '""',
    "1" * 200,
])
def test_if_match_is_parsed_and_bounded(client, project, if_match):
    _ms(client)
    r = client.patch(f"{API}/milestones/M1", json={"title": "X"}, headers={"If-Match": if_match})
    assert r.status_code == 412, r.get_json()
    assert r.get_json()["message"].startswith("If-Match must be one version")
    got = client.get(f"{API}/milestones/M1").get_json()
    assert (got["title"], got["version"]) == ("Milestone M1", 1)


@pytest.mark.parametrize("if_match", ['"v1"', "v1", '"1"', "1", "v01", ' "v1" ', 'W/"v1"'])
def test_if_match_accepted_shapes(client, project, if_match):
    _ms(client)
    r = client.patch(f"{API}/milestones/M1", json={"title": "X"}, headers={"If-Match": if_match})
    assert r.status_code == 200, r.get_json()


@pytest.mark.parametrize("body", [
    {"key": "M1", "title": "t", "created_by_sub": "forged"},
    {"key": "M1", "title": "t", "created_by_label": "forged"},
    {"key": "M1", "title": "t", "version": 7},
    {"key": "M1", "title": "t", "public_id": str(uuid.uuid4())},
    {"key": "M1\n", "title": "t"}, {"key": "a#b", "title": "t"}, {"key": "", "title": "t"},
    {"key": "M1", "title": "a\nb"}, {"key": "M1", "title": "a\x00b"}, {"key": "M1", "title": ""},
    {"key": "M1", "title": "t", "state": "done"}, {"key": "M1", "title": "t", "due_date": "x"},
    {"key": "M1", "title": "x" * 501}, {"title": "t"}, {"key": "M1"},
])
def test_milestone_create_refuses_bad_bodies(client, project, body):
    r = client.post(f"{API}/milestones", json=body)
    assert r.status_code == 422, r.get_json()
    assert client.get(f"{API}/milestones").get_json() == []


@pytest.mark.parametrize("body", [{"key": "M2"}, {"version": 3}, {"title": None},
                                  {"created_by_sub": "x"}, {"state": "archived"}])
def test_milestone_patch_refuses_bad_bodies(client, project, body):
    _ms(client)
    r = client.patch(f"{API}/milestones/M1", json=body)
    assert r.status_code == 422, r.get_json()
    assert client.get(f"{API}/milestones/M1").get_json()["version"] == 1


def test_milestone_duplicate_is_409(client, project):
    _ms(client)
    r = client.post(f"{API}/milestones", json={"key": "M1", "title": "again"})
    assert r.status_code == 409 and r.get_json()["code"] == 409


def test_milestone_list_is_paged_and_filtered(client, project):
    for k in ("M3", "M1", "M2"):
        _ms(client, k)
    client.patch(f"{API}/milestones/M2", json={"state": "closed"})
    r = client.get(f"{API}/milestones?limit=2")
    assert [m["key"] for m in r.get_json()] == ["M1", "M2"]
    assert (r.headers["X-Has-More"], r.headers["X-Total-Count"]) == ("true", "3")
    link = r.headers["Link"]
    assert link.startswith(f"<{API}/milestones?") and 'rel="next"' in link
    nxt = client.get(link[1:link.index(">")])
    assert [m["key"] for m in nxt.get_json()] == ["M3"] and nxt.headers["X-Has-More"] == "false"
    assert "Link" not in nxt.headers
    assert [m["key"] for m in client.get(f"{API}/milestones?state=closed").get_json()] == ["M2"]
    for q in ("state=bogus", "limit=0", "limit=1001", "offset=-1"):
        assert client.get(f"{API}/milestones?{q}").status_code == 422, q


def test_milestone_close_refused_while_sprint_targets_it(client, project):
    _ms(client)
    _sp(client)
    r = client.patch(f"{API}/milestones/M1", json={"state": "closed"})
    assert r.status_code == 409
    assert r.get_json()["code"] == "milestone_has_open_sprints"
    assert client.get(f"{API}/milestones/M1").get_json()["state"] == "open"
    client.post(f"{API}/sprints/S1/cancel")
    assert client.patch(f"{API}/milestones/M1", json={"state": "closed"}).status_code == 200


# --------------------------------------------------------------------------- #
# Sprints
# --------------------------------------------------------------------------- #
def test_sprint_create_get_patch(client, project):
    _ms(client)
    _ms(client, "M2")
    r = _sp(client, goal="ship")
    body = r.get_json()
    assert r.headers["ETag"] == '"v1"'
    assert (body["key"], body["state"], body["kind"], body["milestone"], body["goal"],
            body["start_date"], body["version"], body["carry_over_to"], body["closed_at"]) == (
        "S1", "planned", "iteration", "M1", "ship", "2027-01-04", 1, None, None)
    assert client.get(f"{API}/sprints/{body['public_id']}").get_json() == body
    p = client.patch(f"{API}/sprints/S1", json={"milestone": "M2", "name": "Renamed"},
                     headers={"If-Match": "v1"})
    assert p.status_code == 200, p.get_json()
    assert (p.get_json()["milestone"], p.get_json()["version"]) == ("M2", 2)
    assert client.patch(f"{API}/sprints/S1", json={"name": "x"},
                        headers={"If-Match": "v1"}).status_code == 412
    bad = client.patch(f"{API}/sprints/S1", json={"end_date": "2026-01-01"})
    assert bad.status_code == 422


@pytest.mark.parametrize("body", [
    {"key": "S1", **SPRINT},                                       # no milestone
    {"key": "S1", "milestone": "M1", "name": "n"},                 # no dates
    {"milestone": "M1", **SPRINT},                                 # no key
    {"key": "S1", "milestone": "M1", **SPRINT, "state": "active"},
    {"key": "S1", "milestone": "M1", **SPRINT, "created_by_sub": "forged"},
    {"key": "S1", "milestone": "M1", **SPRINT, "kind": "team"},
    {"key": "S1", "milestone": "M1", **{**SPRINT, "name": "a\tb"}},
    {"key": "S1", "milestone": "M1", **{**SPRINT, "name": "a\x7fb"}},
    {"key": "S1", "milestone": "M1", **{**SPRINT, "name": ""}},
    {"key": "S1", "milestone": "M1", **{**SPRINT, "name": "   "}},
    {"key": "S1", "milestone": "M1\n", **SPRINT},
    {"key": "backlog", "milestone": "M1", **SPRINT},
    {"key": "BackLog", "milestone": "M1", **SPRINT},
    {"key": "S1", "milestone": "M1", **{**SPRINT, "end_date": "2027-01-01"}},
    {"kind": "backlog", "key": "backlog"},
    {"kind": "backlog", "name": "Later"},
])
def test_sprint_create_refuses_bad_bodies(client, project, body):
    _ms(client)
    r = client.post(f"{API}/sprints", json=body)
    assert r.status_code == 422, r.get_json()
    assert client.get(f"{API}/sprints").get_json() == []


@pytest.mark.parametrize("body", [{"key": "S2"}, {"state": "active"}, {"kind": "backlog"},
                                  {"milestone": None}, {"name": "a\nb"}, {"foo": 1}])
def test_sprint_patch_refuses_bad_bodies(client, project, body):
    _ms(client)
    _sp(client)
    assert client.patch(f"{API}/sprints/S1", json=body).status_code == 422
    assert client.get(f"{API}/sprints/S1").get_json()["version"] == 1


def test_sprint_target_milestone_rules(client, project):
    r = client.post(f"{API}/sprints", json={"key": "S1", "milestone": "M9", **SPRINT})
    assert r.status_code == 404
    _ms(client, state="closed")
    r = client.post(f"{API}/sprints", json={"key": "S1", "milestone": "M1", **SPRINT})
    assert r.status_code == 409 and r.get_json()["code"] == "milestone_closed"
    _ms(client, "M2")
    _sp(client, milestone="M2")
    dup = client.post(f"{API}/sprints", json={"key": "S1", "milestone": "M2", **SPRINT})
    assert dup.status_code == 409 and dup.get_json()["code"] == 409


def test_start_one_active_and_retry_guidance(client, project):
    _ms(client)
    _sp(client)
    _sp(client, "S2")
    r = client.post(f"{API}/sprints/S1/start", headers={"If-Match": '"v1"'})
    assert r.status_code == 200, r.get_json()
    assert (r.get_json()["state"], r.get_json()["version"], r.headers["ETag"]) == (
        "active", 2, '"v2"')
    other = client.post(f"{API}/sprints/S2/start")
    assert other.status_code == 409
    assert other.get_json() == {
        "code": "sprint_active_exists", "status": "Conflict", "active_sprint": "S1",
        "message": other.get_json()["message"]}
    # A retried start after a lost response: 409 sprint_not_planned (or 412 with
    # If-Match). The documented check: GET the sprint, compare state and version.
    again = client.post(f"{API}/sprints/S1/start")
    assert again.status_code == 409 and again.get_json()["code"] == "sprint_not_planned"
    assert client.post(f"{API}/sprints/S1/start",
                       headers={"If-Match": '"v1"'}).status_code == 412
    got = client.get(f"{API}/sprints/S1").get_json()
    assert (got["state"], got["version"]) == ("active", 2)
    redate = client.patch(f"{API}/sprints/S1", json={"milestone": "M1"})
    assert redate.status_code == 409 and redate.get_json()["code"] == "sprint_not_planned"


def test_cancel(client, project):
    _ms(client)
    _sp(client)
    r = client.post(f"{API}/sprints/S1/cancel", headers={"If-Match": "v1"})
    assert r.status_code == 200 and r.get_json()["state"] == "cancelled"
    again = client.post(f"{API}/sprints/S1/cancel")
    assert again.status_code == 409 and again.get_json()["code"] == "sprint_not_planned"
    redate = client.patch(f"{API}/sprints/S1", json={"start_date": "2027-01-05"})
    assert redate.status_code == 409 and redate.get_json()["code"] == "sprint_not_open"
    assert client.post(f"{API}/sprints/S1/start").get_json()["code"] == "sprint_not_planned"
    assert client.post(f"{API}/sprints/nope/cancel").status_code == 404


def test_backlog_sprint_and_current_sprint_filter(client, project):
    a = client.post(f"{API}/sprints", json={"kind": "backlog"})
    assert a.status_code == 200, a.get_json()
    b = client.post(f"{API}/sprints", json={"kind": "backlog"})
    assert b.get_json()["public_id"] == a.get_json()["public_id"]
    assert (a.get_json()["key"], a.get_json()["kind"], a.get_json()["state"],
            a.get_json()["milestone"]) == ("backlog", "backlog", "active", None)
    for action in ("start", "cancel"):
        r = client.post(f"{API}/sprints/backlog/{action}")
        assert r.status_code == 409 and r.get_json()["code"] == "sprint_is_backlog"
    r = client.patch(f"{API}/sprints/backlog", json={"start_date": "2027-01-01"})
    assert r.status_code == 409 and r.get_json()["code"] == "sprint_is_backlog"
    _ms(client)
    _sp(client)
    _sp(client, "S2")
    client.post(f"{API}/sprints/S1/start")
    active = client.get(f"{API}/sprints?state=active").get_json()
    assert [s["key"] for s in active] == ["backlog", "S1"]
    current = client.get(f"{API}/sprints?state=active&kind=iteration")
    assert [s["key"] for s in current.get_json()] == ["S1"]
    assert current.headers["X-Total-Count"] == "1"


def test_sprint_list_paged_and_validated(client, project):
    _ms(client)
    _ms(client, "M2")
    for i, k in enumerate(("S3", "S1", "S2")):
        _sp(client, k, milestone="M2" if k == "S3" else "M1",
            start_date=f"2027-01-0{i + 1}")
    r = client.get(f"{API}/sprints?limit=2&milestone=M1")
    assert [s["key"] for s in r.get_json()] == ["S1", "S2"]
    assert (r.headers["X-Has-More"], r.headers["X-Total-Count"]) == ("false", "2")
    r = client.get(f"{API}/sprints?limit=1")
    assert r.headers["X-Has-More"] == "true" and "offset=1" in r.headers["Link"]
    for q in ("state=done", "kind=team", "milestone=a%23b", "milestone=M1%0A", "limit=5000"):
        assert client.get(f"{API}/sprints?{q}").status_code == 422, q


def test_concurrent_starts_one_winner_over_http(app, project):
    c = app.test_client()
    _ms(c)
    keys = [f"S{i}" for i in range(6)]
    for k in keys:
        _sp(c, k)
    barrier = threading.Barrier(len(keys))
    results = {}

    def go(k):
        cl = app.test_client()
        barrier.wait()
        r = cl.post(f"{API}/sprints/{k}/start")
        results[k] = (r.status_code, (r.get_json() or {}).get("code"))

    threads = [threading.Thread(target=go, args=(k,)) for k in keys]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [k for k, v in results.items() if v[0] == 200]
    assert len(winners) == 1, results
    assert all(v == (409, "sprint_active_exists") for k, v in results.items()
               if k not in winners), results


def test_routes_in_openapi_and_off_client_allowlist(client):
    paths = client.get("/openapi.json").get_json()["paths"]
    for p in ("/api/v1/projects/{slug}/milestones", "/api/v1/projects/{slug}/milestones/{key}",
              "/api/v1/projects/{slug}/sprints", "/api/v1/projects/{slug}/sprints/{key}",
              "/api/v1/projects/{slug}/sprints/{key}/start",
              "/api/v1/projects/{slug}/sprints/{key}/cancel"):
        assert p in paths, p
    allowed = {ep for ep, _ in helpers.CLIENT_ALLOWED_ENDPOINTS}
    assert not any(ep.startswith(("milestones.", "sprints.")) for ep in allowed)


# --------------------------------------------------------------------------- #
# Auth: verified actor, write role (agents included), read-only, non-member, client
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _patch_jwks(monkeypatch, rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture(params=_BACKENDS)
def capp(request):
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


def _h(rsa_key):
    from tests.test_membership_roles import ADMIN, G_ADMIN, GRANTOR
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),
        "agent": _tok(rsa_key, "writer-sub", [G_WRITE]),          # a writer agent
        "reader": _tok(rsa_key, "reader-billing-sub", [G_READ, G_HUMAN]),
        "stranger": _tok(rsa_key, "stranger-sub", [G_WRITE, G_HUMAN]),
        "client": _tok(rsa_key, "writer-sub", [helpers.CLIENT_GROUP, G_WRITE, G_HUMAN]),
    }


def test_auth_actor_and_permissions(capp, rsa_key):
    h = _h(rsa_key)
    c = capp.test_client()
    slug = _setup(c, h)
    base = f"/api/v1/projects/{slug}"
    r = c.post(f"{base}/milestones", json={"key": "M1", "title": "t"}, headers=h["agent"])
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["created_by_sub"] == "writer-sub"
    forged = c.post(f"{base}/milestones", json={"key": "M2", "title": "t",
                                                "created_by_sub": "someone-else"},
                    headers=h["agent"])
    assert forged.status_code == 422
    s = c.post(f"{base}/sprints", json={"key": "S1", "milestone": "M1", **SPRINT},
               headers=h["agent"])
    assert s.status_code == 201 and s.get_json()["created_by_sub"] == "writer-sub"
    assert c.post(f"{base}/sprints/S1/start", headers=h["agent"]).status_code == 200
    # Read-only member: reads, never writes.
    assert c.get(f"{base}/sprints", headers=h["reader"]).status_code == 200
    assert c.get(f"{base}/milestones/M1", headers=h["reader"]).status_code == 200
    for method, path, body in [
        ("post", "/milestones", {"key": "M3", "title": "t"}),
        ("patch", "/milestones/M1", {"title": "x"}),
        ("post", "/sprints", {"key": "S2", "milestone": "M1", **SPRINT}),
        ("patch", "/sprints/S1", {"name": "x"}),
        ("post", "/sprints/S1/cancel", None),
    ]:
        r = getattr(c, method)(base + path, json=body, headers=h["reader"])
        assert r.status_code == 403, (method, path, r.status_code)
    # Non-member and client tokens: the project is invisible.
    for who in ("stranger", "client"):
        for path in ("/milestones", "/sprints", "/sprints/S1"):
            assert c.get(base + path, headers=h[who]).status_code == 404, (who, path)
    assert c.get(f"{base}/sprints").status_code == 401
    assert c.get(f"{base}/milestones/M1", headers=h["agent"]).get_json()["version"] == 1


def test_progress_routes_confinement(capp, rsa_key):
    """SPRINT-10 (security P3-3): progress needs read; a client token gets 404
    (Q2 default: clients do not see milestone progress); no token 401."""
    h = _h(rsa_key)
    c = capp.test_client()
    slug = _setup(c, h)
    base = f"/api/v1/projects/{slug}"
    assert c.post(f"{base}/milestones", json={"key": "M1", "title": "t"},
                  headers=h["agent"]).status_code == 201
    assert c.post(f"{base}/sprints", json={"key": "S1", "milestone": "M1", **SPRINT},
                  headers=h["agent"]).status_code == 201
    for path in ("/milestones/M1/progress", "/sprints/S1/progress"):
        assert c.get(base + path, headers=h["reader"]).status_code == 200, path
        assert c.get(base + path, headers=h["client"]).status_code == 404, path
        assert c.get(base + path, headers=h["stranger"]).status_code == 404, path
        assert c.get(base + path).status_code == 401, path


def test_close_and_cancel_permissions(capp, rsa_key):
    """SPRINT-9 (security P3-1): close/cancel need write; a reader is 403, a
    non-member 403, a client token 404, no token 401; nothing changes."""
    h = _h(rsa_key)
    c = capp.test_client()
    slug = _setup(c, h)
    base = f"/api/v1/projects/{slug}"
    assert c.post(f"{base}/milestones", json={"key": "M1", "title": "t"},
                  headers=h["agent"]).status_code == 201
    for k in ("S1", "S2"):
        assert c.post(f"{base}/sprints", json={"key": k, "milestone": "M1", **SPRINT},
                      headers=h["agent"]).status_code == 201
    assert c.post(f"{base}/sprints/S1/start", headers=h["agent"]).status_code == 200
    for path in ("/sprints/S1/close", "/sprints/S2/cancel"):
        body = {"carry_over_to": "backlog"}
        assert c.post(base + path, json=body, headers=h["reader"]).status_code == 403, path
        # A non-member writer is refused as every write is (403); a client token
        # never sees the route (404, off the allow-list).
        assert c.post(base + path, json=body, headers=h["stranger"]).status_code == 403, path
        assert c.post(base + path, json=body, headers=h["client"]).status_code == 404, path
        assert c.post(base + path, json=body).status_code == 401, path
    states = {s["key"]: s["state"] for s in
              c.get(f"{base}/sprints", headers=h["agent"]).get_json()}
    assert (states["S1"], states["S2"]) == ("active", "planned")
    r = c.post(f"{base}/sprints/S1/close", json={"carry_over_to": "S2"}, headers=h["agent"])
    assert r.status_code == 200 and r.get_json()["state"] == "closed", r.get_json()


# --------------------------------------------------------------------------- #
# Gate fixes (data-reviewer + security P1, reviewer/security P2)
# --------------------------------------------------------------------------- #
def _raw(client, method, path, raw):
    return getattr(client, method)(path, data=raw, content_type="application/json")


@pytest.mark.parametrize("bad", [r"a\u0000b", r"a\ud800b", r"\udfff"])
def test_nul_and_lone_surrogates_are_422_on_both_backends(client, project, bad):
    """Postgres cannot store NUL or a lone surrogate (it 500ed), DynamoDB did:
    both now answer 422 and write nothing."""
    _ms(client)
    _sp(client)
    for method, path, raw in [
        ("post", f"{API}/milestones", '{"key":"M9","title":"%s"}' % bad),
        ("post", f"{API}/milestones", '{"key":"M9","title":"t","description":"%s"}' % bad),
        ("patch", f"{API}/milestones/M1", '{"title":"%s"}' % bad),
        ("patch", f"{API}/milestones/M1", '{"description":"%s"}' % bad),
        ("post", f"{API}/sprints", '{"key":"S9","milestone":"M1","start_date":"2027-01-04",'
                                   '"end_date":"2027-01-15","name":"%s"}' % bad),
        ("post", f"{API}/sprints", '{"key":"S9","milestone":"M1","start_date":"2027-01-04",'
                                   '"end_date":"2027-01-15","name":"n","goal":"%s"}' % bad),
        ("patch", f"{API}/sprints/S1", '{"name":"%s"}' % bad),
        ("patch", f"{API}/sprints/S1", '{"goal":"%s"}' % bad),
    ]:
        r = _raw(client, method, path, raw)
        assert r.status_code == 422, (method, path, r.status_code, r.get_json())
    assert [m["key"] for m in client.get(f"{API}/milestones").get_json()] == ["M1"]
    assert client.get(f"{API}/milestones/M1").get_json()["version"] == 1
    assert [s["key"] for s in client.get(f"{API}/sprints").get_json()] == ["S1"]
    assert client.get(f"{API}/sprints/S1").get_json()["version"] == 1


@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b"])
def test_storage_rules_refuse_unstorable_text_on_both_backends(app, project, bad):
    from app.storage.errors import InvalidInput
    with app.app_context():
        st = app.storage
        st.create_milestone("demo", {"key": "M1", "title": "t"})
        with pytest.raises(InvalidInput):
            st.create_milestone("demo", {"key": "M2", "title": "t", "description": bad})
        for field in ("title", "description"):
            with pytest.raises(InvalidInput):
                st.update_milestone("demo", "M1", {field: bad})
        assert st.get_milestone("demo", "M1").version == 1
        with pytest.raises(InvalidInput):
            st.create_sprint("demo", {"key": "S1", "milestone": "M1", "name": "n", "goal": bad,
                                      "start_date": "2027-01-04", "end_date": "2027-01-15"})
        with pytest.raises(InvalidInput):
            st.create_sprint("demo", {"key": "S1", "milestone": "M1", "name": bad,
                                      "start_date": "2027-01-04", "end_date": "2027-01-15"})
        assert [m.key for m in st.list_milestones("demo")] == ["M1"]
        assert st.list_sprints("demo") == []
        st.create_sprint("demo", {"key": "S1", "milestone": "M1", "name": "n",
                                  "start_date": "2027-01-04", "end_date": "2027-01-15"})
        for field in ("name", "goal"):
            with pytest.raises(InvalidInput):
                st.update_sprint("demo", "S1", {field: bad})
        assert st.get_sprint("demo", "S1").version == 1


@pytest.mark.parametrize("name", ["a‮b", "a b", "​", "ab"])
def test_names_refuse_bidi_separator_zero_width_private_use(client, project, name):
    r = client.post(f"{API}/milestones", json={"key": "M1", "title": name})
    assert r.status_code == 422
    _ms(client)
    r = client.post(f"{API}/sprints", json={"key": "S1", "milestone": "M1", **{**SPRINT, "name": name}})
    assert r.status_code == 422


def test_emoji_zwj_names_are_allowed(client, project):
    r = client.post(f"{API}/milestones", json={"key": "M1", "title": "Team \U0001F468‍\U0001F4BB"})
    assert r.status_code == 201, r.get_json()


@pytest.mark.parametrize("action", ["start", "cancel"])
def test_start_cancel_refuse_a_body_field(client, project, action):
    _ms(client)
    _sp(client)
    r = client.post(f"{API}/sprints/S1/{action}", json={"version": 1})
    assert r.status_code == 422
    assert client.get(f"{API}/sprints/S1").get_json()["version"] == 1
    assert client.post(f"{API}/sprints/S1/{action}", json={}).status_code == 200


def test_backlog_ensure_and_actions_declare_etag_and_404(client):
    paths = client.get("/openapi.json").get_json()["paths"]
    post = paths["/api/v1/projects/{slug}/sprints"]["post"]["responses"]
    assert "ETag" in post["200"]["headers"]
    for p in ("/api/v1/projects/{slug}/sprints/{key}/start",
              "/api/v1/projects/{slug}/sprints/{key}/cancel"):
        assert "404" in paths[p]["post"]["responses"], p


def test_created_by_label_is_the_verified_username(capp, rsa_key):
    import time
    from tests.test_membership_roles import AUDIENCE, ISSUER
    h = _h(rsa_key)
    c = capp.test_client()
    slug = _setup(c, h)
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": "writer-sub", "client_id": AUDIENCE, "aud": AUDIENCE,
              "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
              "username": "planner-agent", "cognito:groups": [G_WRITE]}
    tok = {"Authorization": "Bearer " + jwt.encode(claims, rsa_key, algorithm="RS256",
                                                   headers={"kid": KID})}
    base = f"/api/v1/projects/{slug}"
    m = c.post(f"{base}/milestones", json={"key": "M1", "title": "t"}, headers=tok).get_json()
    assert (m["created_by_sub"], m["created_by_label"]) == ("writer-sub", "planner-agent")
    s = c.post(f"{base}/sprints", json={"key": "S1", "milestone": "M1", **SPRINT},
               headers=tok).get_json()
    assert (s["created_by_sub"], s["created_by_label"]) == ("writer-sub", "planner-agent")
    r = c.post(f"{base}/sprints/S1/cancel", headers={**tok, "If-Match": '"v1"'})
    assert r.status_code == 200 and r.get_json()["state"] == "cancelled"
