"""BILLING-3: the rates HTTP surface (``app/blueprints/rates.py``).

* Billing on the URL's project, checked FIRST (before the body is parsed and
  before any rate, scope or currency read): everyone else gets the
  missing-project 404, byte-identical, so the currency 422 is no probe.
* Client routes: the client attached to the URL's project, and billing on EVERY
  project it is attached to, else ``404 Client not found.``.
* Bounded integer amounts, aware ``effective_from``, currency mismatch 422.
* ``Idempotency-Key``: the record is in the rate's own transaction; a replay
  answers 201 with money WITHHELD (b25d80dc); a same-key loser at the write
  replays the winner instead of a 503; the key is scoped to caller and scope.
* Every create writes exactly one audit entry.

Runs on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

import app.storage.postgres as pg_mod
from app import helpers
from app.storage import clients as CL
from app.storage import rates as RT
from tests.test_membership_roles import (
    ADMIN,
    G_ADMIN,
    G_HUMAN,
    G_READ,
    G_WRITE,
    GRANTOR,
    KID,
    _BACKENDS,
    _build,
    _tok,
)

BOSS = str(uuid.uuid4())       # client manager + manager (billing) on A and B
MGR_A = str(uuid.uuid4())      # manager (billing) on A only
STAFF = str(uuid.uuid4())      # staff on A, no billing
READER_B = str(uuid.uuid4())   # reader with billing on A (read-only groups)
MONEY_KEYS = ("rate_kind", "amount_minor_per_hour", "currency")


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


@pytest.fixture
def h(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),
        "admin_human": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN, G_HUMAN]),
        "boss": _tok(rsa_key, BOSS, [G_ADMIN, G_HUMAN]),
        "mgr_a": _tok(rsa_key, MGR_A, [G_WRITE, G_HUMAN]),
        # MGR_A's own membership, signed in without the human marker (an agent).
        "mgr_a_agent": _tok(rsa_key, MGR_A, [G_WRITE]),
        "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
        "reader_billing": _tok(rsa_key, READER_B, [G_READ, G_HUMAN]),
    }


@pytest.fixture(params=_BACKENDS)
def backend(request):
    return request.param


@pytest.fixture
def rapp(backend):
    a = _build(backend, enforced=True)
    yield a
    a._teardown()


class W:
    """The world: project A (client C, GBP) with an epic and a task, project B
    (no client yet), and client C attached to A only."""


def _ok(r, code=201):
    assert r.status_code == code, (r.status_code, r.get_data())
    return r.get_json() if r.get_data() else None


def _world(c, h):
    w = W()
    w.a, w.b = (f"rt-{uuid.uuid4().hex[:8]}" for _ in range(2))
    for slug in (w.a, w.b):
        _ok(c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"]))
        _ok(c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": BOSS, "role": "manager"}, headers=h["grantor"]))
    for sub, role, billing in ((MGR_A, "manager", False), (STAFF, "staff", False),
                               (READER_B, "reader", True)):
        _ok(c.post(f"/api/v1/projects/{w.a}/members",
                   json={"principal_sub": sub, "role": role, "billing": billing},
                   headers=h["grantor"]))
    w.c = _ok(c.post("/api/v1/clients", json={"name": "Acme", "currency": "GBP"},
                     headers=h["admin"]))["public_id"]
    w.c2 = _ok(c.post("/api/v1/clients", json={"name": "Other", "currency": "EUR"},
                      headers=h["admin"]))["public_id"]
    _ok(c.put(f"/api/v1/projects/{w.a}/clients/{w.c}", headers=h["boss"]), 204)
    _ok(c.patch(f"/api/v1/projects/{w.a}", json={"client_id": w.c}, headers=h["boss"]), 200)
    w.pid = _ok(c.get(f"/api/v1/projects/{w.a}", headers=h["boss"]), 200)["public_id"]
    w.bpid = _ok(c.get(f"/api/v1/projects/{w.b}", headers=h["boss"]), 200)["public_id"]
    w.epic = _ok(c.post(f"/api/v1/projects/{w.a}/epics", json={"key": "EP", "title": "E"},
                        headers=h["boss"]))["public_id"]
    w.task = _ok(c.post(f"/api/v1/projects/{w.a}/tasks", json={"title": "T"},
                        headers=h["boss"]))["public_id"]
    return w


def _body(scope_type, scope_id, **kw):
    return {"scope_type": scope_type, "scope_id": scope_id, "rate_kind": "tracked",
            "amount_minor_per_hour": 9_000, "currency": "GBP", **kw}


def _client_body(**kw):
    return {"rate_kind": "tracked", "amount_minor_per_hour": 7_000, "currency": "GBP", **kw}


def _rates_audit(app, slug=None, client_id=None):
    with app.app_context():
        rows = app.storage.list_rates(project=slug, client_id=client_id)
        audit = [e for r in rows for e in app.storage.list_audit_entries(
            project=slug, client_id=client_id, entity_type="rate", entity_id=r.public_id)]
    return rows, audit


def _norm(resp, slug):
    return resp.get_data().replace(slug.encode(), b"S")


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #
def test_manager_sets_and_lists_project_epic_and_task_rates(rapp, h):
    c = rapp.test_client()
    w = _world(c, h)
    url = f"/api/v1/projects/{w.a}/rates"
    made = {}
    for st, sid in (("project", w.pid), ("epic", w.epic), ("task", w.task)):
        made[st] = _ok(c.post(url, json=_body(st, sid), headers=h["mgr_a"]))
        got = made[st]
        assert (got["scope_type"], got["scope_id"], got["rate_kind"],
                got["amount_minor_per_hour"], got["currency"], got["created_by_sub"]) == (
            st, sid, "tracked", 9_000, "GBP", MGR_A)
    back = _ok(c.post(url, json=_body("task", w.task, amount_minor_per_hour=0,
                                      rate_kind="status:in_progress",
                                      effective_from="2026-01-01T00:00:00+01:00"),
                      headers=h["boss"]))
    assert back["effective_from"].startswith("2025-12-31T23:00:00")

    r = c.get(url, headers=h["mgr_a"])
    rows = _ok(r, 200)
    assert len(rows) == 4 and r.headers["X-Total-Count"] == "4"
    assert r.headers["X-Has-More"] == "false"
    assert [x["scope_type"] for x in rows] == ["epic", "project", "task", "task"]
    only = _ok(c.get(f"{url}?scope_type=task&scope_id={w.task}&rate_kind=tracked",
                     headers=h["mgr_a"]), 200)
    assert [x["public_id"] for x in only] == [made["task"]["public_id"]]
    page = c.get(f"{url}?limit=1", headers=h["mgr_a"])
    assert len(_ok(page, 200)) == 1 and page.headers["X-Has-More"] == "true"
    assert "Link" in page.headers
    assert _ok(c.get(f"{url}?scope_type=task&scope_id=not-a-uuid",
                     headers=h["mgr_a"]), 200) == []
    assert c.get(f"{url}?scope_id={w.task}", headers=h["mgr_a"]).status_code == 422
    # A billing reader reads (read-only groups) but cannot write (403 group gate).
    assert len(_ok(c.get(url, headers=h["reader_billing"]), 200)) == 4
    assert c.post(url, json=_body("task", w.task),
                  headers=h["reader_billing"]).status_code == 403

    rates, audit = _rates_audit(rapp, slug=w.a)
    assert len(rates) == 4 and len(audit) == 4
    assert {(e.action, e.actor_sub) for e in audit} == {("create", MGR_A), ("create", BOSS)}


# --------------------------------------------------------------------------- #
# Who: billing first, before validation and before the currency check
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("who", ["admin", "admin_human", "mgr_a_agent", "staff"])
def test_non_billing_callers_get_the_missing_project_404_whatever_they_send(rapp, h, who):
    c = rapp.test_client()
    w = _world(c, h)
    ghost = "ghost-" + uuid.uuid4().hex[:8]
    reference = c.get(f"/api/v1/projects/{ghost}/tasks", headers=h["grantor"])
    assert reference.status_code == 404
    bodies = [_body("project", w.pid, currency="EUR"),     # mismatch: 422 for billing
              _body("project", w.pid, amount_minor_per_hour=1.5),
              _body("task", str(uuid.uuid4())),             # unknown task: 404 for billing
              {"bogus": 1}]
    for path in (f"rates", f"clients/{w.c}/rates", f"clients/{w.c2}/rates"):
        for body in bodies:
            r = c.post(f"/api/v1/projects/{w.a}/{path}", json=body, headers=h[who])
            assert r.status_code == 404, (path, body, r.get_json())
            assert _norm(r, w.a) == _norm(reference, ghost), (path, body)
        r = c.get(f"/api/v1/projects/{w.a}/{path}", headers=h[who])
        assert r.status_code == 404 and _norm(r, w.a) == _norm(reference, ghost)
    assert _rates_audit(rapp, slug=w.a) == ([], [])
    assert _rates_audit(rapp, client_id=w.c) == ([], [])


def test_validation_and_currency_rules_for_a_billing_holder(rapp, h):
    c = rapp.test_client()
    w = _world(c, h)
    url = f"/api/v1/projects/{w.a}/rates"
    bad = [
        _body("project", w.pid, amount_minor_per_hour=1.5),
        _body("project", w.pid, amount_minor_per_hour="100"),
        _body("project", w.pid, amount_minor_per_hour=True),
        _body("project", w.pid, amount_minor_per_hour=-1),
        _body("project", w.pid, amount_minor_per_hour=RT.MAX_AMOUNT_MINOR_PER_HOUR + 1),
        _body("project", w.pid, effective_from="2026-01-01T00:00:00"),   # naive
        _body("project", w.pid, effective_from="1999-12-31T00:00:00Z"),
        _body("project", w.pid, rate_kind="status:nope"),
        _body("project", w.pid, currency="gbp"),
        _body("client", w.c),
        {**_body("project", w.pid), "extra": 1},
        {k: v for k, v in _body("project", w.pid).items() if k != "currency"},
    ]
    for body in bad:
        r = c.post(url, json=body, headers=h["mgr_a"])
        assert r.status_code == 422, (body, r.get_json())
        assert "{" not in str(r.get_json().get("message", "")), r.get_json()
    assert c.post(url, json=_body("project", w.pid,
                                  amount_minor_per_hour=RT.MAX_AMOUNT_MINOR_PER_HOUR),
                  headers=h["mgr_a"]).status_code == 201
    r = c.post(url, json=_body("project", w.pid, currency="EUR"), headers=h["mgr_a"])
    assert r.status_code == 422 and r.get_json()["message"] == RT.RATE_CURRENCY_MISMATCH
    # Project B has no client: no currency to match.
    r = c.post(f"/api/v1/projects/{w.b}/rates", json=_body("project", w.bpid),
               headers=h["boss"])
    assert r.status_code == 422 and r.get_json()["message"] == RT.RATE_NO_CLIENT
    for body, msg in ((_body("task", str(uuid.uuid4())), RT.TASK_NOT_FOUND),
                      (_body("epic", "x"), RT.EPIC_NOT_FOUND),
                      (_body("project", w.bpid), f"Project '{w.a}' not found.")):
        r = c.post(url, json=body, headers=h["mgr_a"])
        assert r.status_code == 404 and r.get_json()["message"] == msg, body
    assert len(_rates_audit(rapp, slug=w.a)[0]) == 1


def test_open_local_mode_cannot_set_a_rate(backend):
    """No verified identity, so no audit actor: 422, nothing written."""
    app = _build(backend, enforced=False, cognito=False)
    try:
        c = app.test_client()
        assert c.post("/api/v1/projects", json={"slug": "op", "name": "O"}).status_code == 201
        pid = c.get("/api/v1/projects/op").get_json()["public_id"]
        r = c.post("/api/v1/projects/op/rates", json=_body("project", pid))
        assert r.status_code == 422 and "actor_sub" in r.get_json()["message"]
        assert c.get("/api/v1/projects/op/rates").get_json() == []
    finally:
        app._teardown()


# --------------------------------------------------------------------------- #
# Client routes: billing on EVERY attached project
# --------------------------------------------------------------------------- #
def test_client_rates_need_billing_on_every_project_the_client_is_attached_to(rapp, h):
    c = rapp.test_client()
    w = _world(c, h)
    url = f"/api/v1/projects/{w.a}/clients/{w.c}/rates"
    made = _ok(c.post(url, json=_client_body(), headers=h["mgr_a"]))
    assert (made["scope_type"], made["scope_id"], made["amount_minor_per_hour"]) == (
        "client", w.c, 7_000)
    assert [x["public_id"] for x in _ok(c.get(url, headers=h["mgr_a"]), 200)] == [
        made["public_id"]]
    r = c.post(url, json=_client_body(currency="EUR"), headers=h["mgr_a"])
    assert r.status_code == 422 and r.get_json()["message"] == RT.RATE_CURRENCY_MISMATCH
    # Client rates are not in the project list.
    assert _ok(c.get(f"/api/v1/projects/{w.a}/rates", headers=h["mgr_a"]), 200) == []

    nf = {"code": 404, "status": "Not Found", "message": CL.CLIENT_NOT_FOUND}
    # Attach C to B too: MGR_A has no billing on B, so loses the client's rates.
    _ok(c.put(f"/api/v1/projects/{w.b}/clients/{w.c}", headers=h["boss"]), 204)
    for method, kw in (("get", {}), ("post", {"json": _client_body()}),
                       ("post", {"json": {"bogus": 1}})):
        r = getattr(c, method)(url, headers=h["mgr_a"], **kw)
        assert r.status_code == 404 and r.get_json() == nf, (method, kw)
    # BOSS has billing on both, through either project's URL.
    assert len(_ok(c.get(url, headers=h["boss"]), 200)) == 1
    _ok(c.post(f"/api/v1/projects/{w.b}/clients/{w.c}/rates", json=_client_body(),
               headers=h["boss"]))
    # Unattached, unknown and malformed clients: one body.
    for cid in (w.c2, str(uuid.uuid4()), "nope", w.c.upper()):
        for method, kw in (("get", {}), ("post", {"json": _client_body()})):
            r = getattr(c, method)(f"/api/v1/projects/{w.a}/clients/{cid}/rates",
                                   headers=h["boss"], **kw)
            assert r.status_code == 404 and r.get_json() == nf, (cid, method)
    rates, audit = _rates_audit(rapp, client_id=w.c)
    assert len(rates) == 2 and len(audit) == 2


# --------------------------------------------------------------------------- #
# Idempotency-Key
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope", ["task", "client"])
def test_a_keyed_retry_replays_with_money_withheld_and_writes_once(rapp, h, scope):
    c = rapp.test_client()
    w = _world(c, h)
    if scope == "client":
        url, body, owner = (f"/api/v1/projects/{w.a}/clients/{w.c}/rates",
                            _client_body(), {"client_id": w.c})
    else:
        url, body, owner = (f"/api/v1/projects/{w.a}/rates", _body("task", w.task),
                            {"slug": w.a})
    key = {"Idempotency-Key": "k-" + uuid.uuid4().hex}
    first = _ok(c.post(url, json=body, headers={**h["mgr_a"], **key}))
    assert all(k in first for k in MONEY_KEYS)
    again = c.post(url, json=body, headers={**h["mgr_a"], **key})
    assert again.status_code == 201
    replay = again.get_json()
    assert replay["public_id"] == first["public_id"]
    assert not any(k in replay for k in MONEY_KEYS), replay
    # A different body with the same key still replays the first (not compared).
    assert _ok(c.post(url, json={**body, "amount_minor_per_hour": 1},
                      headers={**h["mgr_a"], **key}))["public_id"] == first["public_id"]
    rates, audit = _rates_audit(rapp, **owner)
    assert len(rates) == 1 and len(audit) == 1
    # Scoped to the caller: the same key from another manager is a new rate.
    other = _ok(c.post(url, json=body, headers={**h["boss"], **key}))
    assert other["public_id"] != first["public_id"]
    assert len(_rates_audit(rapp, **owner)[0]) == 2
    # Too long a key is refused before anything is written.
    long_key = {"Idempotency-Key": "x" * 256}
    assert c.post(url, json=body, headers={**h["boss"], **long_key}).status_code == 422
    assert len(_rates_audit(rapp, **owner)[0]) == 2


def test_the_key_is_scoped_to_the_scope(rapp, h):
    c = rapp.test_client()
    w = _world(c, h)
    url = f"/api/v1/projects/{w.a}/rates"
    key = {"Idempotency-Key": "same"}
    a = _ok(c.post(url, json=_body("task", w.task), headers={**h["mgr_a"], **key}))
    b = _ok(c.post(url, json=_body("epic", w.epic), headers={**h["mgr_a"], **key}))
    assert a["public_id"] != b["public_id"] and b["scope_type"] == "epic"


@pytest.mark.parametrize("scope", ["task", "client"])
def test_a_same_key_loser_at_the_write_replays_the_winner(rapp, h, monkeypatch, scope):
    """The pre-write lookup misses (as when two same-key requests race), so the
    second create reaches its write and loses on the idempotency record
    (``uq_idempotency`` / ``attribute_not_exists``). It must replay the winner,
    never 503, and leave exactly one rate and one audit entry."""
    c = rapp.test_client()
    w = _world(c, h)
    if scope == "client":
        url, body, owner = (f"/api/v1/projects/{w.a}/clients/{w.c}/rates",
                            _client_body(), {"client_id": w.c})
    else:
        url, body, owner = (f"/api/v1/projects/{w.a}/rates", _body("task", w.task),
                            {"slug": w.a})
    key = {"Idempotency-Key": "race-" + uuid.uuid4().hex}
    first = _ok(c.post(url, json=body, headers={**h["mgr_a"], **key}))
    misses = {"n": 0}
    if rapp.config["STORAGE_BACKEND"] == "postgres":
        real = pg_mod.lookup_idempotent

        def miss_once(*a, **kw):
            misses["n"] += 1
            return None if misses["n"] == 1 else real(*a, **kw)
        monkeypatch.setattr(pg_mod, "lookup_idempotent", miss_once)
    else:
        real = rapp.storage._lookup_idem

        def miss_once(*a, **kw):
            misses["n"] += 1
            return None if misses["n"] == 1 else real(*a, **kw)
        monkeypatch.setitem(vars(rapp.storage), "_lookup_idem", miss_once)
    again = c.post(url, json=body, headers={**h["mgr_a"], **key})
    # The pre-write lookup really missed (Postgres's loser then finds the winner
    # through ``store_idempotent``'s own lookup; DynamoDB's through
    # ``_idem_replay_after_cancel``, a second ``_lookup_idem``).
    assert misses["n"] >= 1
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["public_id"] == first["public_id"]
    assert not any(k in again.get_json() for k in MONEY_KEYS)
    rates, audit = _rates_audit(rapp, **owner)
    assert len(rates) == 1 and len(audit) == 1


def test_openapi_documents_the_routes_and_their_errors(rapp):
    spec = rapp.test_client().get("/openapi.json").get_json()
    for path in ("/api/v1/projects/{slug}/rates",
                 "/api/v1/projects/{slug}/clients/{client_id}/rates"):
        ops = spec["paths"][path]
        assert set(ops["get"]["responses"]) >= {"200", "404", "422"}, path
        assert set(ops["post"]["responses"]) >= {"201", "404", "422", "503"}, path
        text = str(ops["post"]["responses"])
        assert "Rate currency must be the client's currency." in text
        assert "Idempotency-Key" in text
    assert "Client not found." in str(
        spec["paths"]["/api/v1/projects/{slug}/clients/{client_id}/rates"])
