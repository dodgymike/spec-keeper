"""CLIENT-3: the clients HTTP surface and its obligations from f19561be.

* Global client operations (list, get, create, update, archive, attach, detach)
  are for client managers only (a token granting ``admin``). Everyone else gets
  ``404 Client not found.``, byte-identical to an unknown or malformed id, and
  before the body is parsed: no existence oracle across clients (H1).
* ``GET /projects/<slug>/clients`` needs read on the project; per-project
  isolation applies. ``portal_settings`` is present only for callers holding
  billing on THAT project, never for a bare global admin, each flag on only when
  stored as exactly ``true``.
* ``ValueError`` from the storage validator -> 422; list endpoints are capped;
  the busy 409 carries ``Retry-After``; a retried detach is a 404.

Runs on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import helpers
from app.blueprints.clients import _portal_view
from app.storage import clients as CL
from app.storage.errors import Conflict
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
    _setup,
    _tok,
)

NF = {"code": 404, "status": "Not Found", "message": CL.CLIENT_NOT_FOUND}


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
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),       # global admin, no membership
        # Client manager (admin group) holding billing (manager role) on the project.
        "boss": _tok(rsa_key, "boss-sub", [G_ADMIN, G_HUMAN]),
        # The same membership signed in without the human marker: an admin agent
        # a grantor made manager. Never billing (7dd9ba19).
        "boss_agent": _tok(rsa_key, "boss-sub", [G_ADMIN]),
        "manager": _tok(rsa_key, "manager-sub", [G_WRITE, G_HUMAN]),
        "staff": _tok(rsa_key, "staff-sub", [G_WRITE, G_HUMAN]),
        "staff_billing": _tok(rsa_key, "staff-billing-sub", [G_WRITE, G_HUMAN]),
        "writer": _tok(rsa_key, "writer-sub", [G_WRITE, G_HUMAN]),
        "reader": _tok(rsa_key, "reader-sub", [G_READ, G_HUMAN]),
        "stranger": _tok(rsa_key, "stranger-sub", [G_WRITE, G_HUMAN]),
    }


@pytest.fixture(params=_BACKENDS)
def backend(request):
    return request.param


@pytest.fixture
def capp(backend):
    a = _build(backend, enforced=True)
    yield a
    a._teardown()


def _client(c, h, name="Acme", currency="GBP"):
    r = c.post("/api/v1/clients", json={"name": name, "currency": currency},
               headers=h["admin"])
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _proj(c, h, slug=None):
    """``_setup``'s project, plus ``boss-sub`` as its manager (billing)."""
    slug = slug or _setup(c, h)
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "boss-sub", "role": "manager"}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    return slug


def _attach(c, h, slug, cid):
    r = c.put(f"/api/v1/projects/{slug}/clients/{cid}", headers=h["boss"])
    assert r.status_code == 204, r.get_json()


# --------------------------------------------------------------------------- #
# CRUD by a client manager
# --------------------------------------------------------------------------- #
def test_client_manager_crud_round_trip(capp, h):
    c = capp.test_client()
    cid = _client(c, h, name="  Zed Ltd  ")
    got = c.get(f"/api/v1/clients/{cid}", headers=h["admin"]).get_json()
    assert got["name"] == "Zed Ltd" and got["currency"] == "GBP"
    assert got["archived_at"] is None
    assert "portal_settings" not in got  # never on the global routes

    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["currency"] == "EUR"

    a1 = c.post(f"/api/v1/clients/{cid}/archive", headers=h["admin"])
    a2 = c.post(f"/api/v1/clients/{cid}/archive", headers=h["admin"])
    assert a1.status_code == a2.status_code == 200
    assert a1.get_json()["archived_at"] == a2.get_json()["archived_at"] is not None

    assert c.get("/api/v1/clients", headers=h["admin"]).get_json() == []
    rows = c.get("/api/v1/clients?include_archived=true", headers=h["admin"]).get_json()
    assert [x["public_id"] for x in rows] == [cid]


def test_list_is_capped_and_paged(capp, h):
    c = capp.test_client()
    ids = [_client(c, h, name=n) for n in ("B", "A", "C")]
    r = c.get("/api/v1/clients?limit=2", headers=h["admin"])
    assert r.status_code == 200
    assert [x["name"] for x in r.get_json()] == ["A", "B"]
    assert r.headers["X-Has-More"] == "true" and r.headers["X-Total-Count"] == "3"
    nxt = c.get(r.headers["Link"].split(">")[0][1:], headers=h["admin"])
    assert [x["name"] for x in nxt.get_json()] == ["C"]
    assert nxt.headers["X-Has-More"] == "false"
    assert c.get("/api/v1/clients?limit=1001", headers=h["admin"]).status_code == 422
    assert c.get("/api/v1/clients?limit=0", headers=h["admin"]).status_code == 422

    slug = _proj(c, h)
    for cid in ids:
        _attach(c, h, slug, cid)
    r = c.get(f"/api/v1/projects/{slug}/clients?limit=1", headers=h["writer"])
    assert len(r.get_json()) == 1 and r.headers["X-Total-Count"] == "3"
    assert c.get(f"/api/v1/projects/{slug}/clients?limit=5000",
                 headers=h["writer"]).status_code == 422


# --------------------------------------------------------------------------- #
# Existence oracle: non-managers, malformed and unknown ids share ONE 404
# --------------------------------------------------------------------------- #
def _global_calls(cid, slug):
    return [
        ("get", "/api/v1/clients", None),
        ("post", "/api/v1/clients", {"name": "X", "currency": "GBP"}),
        ("post", "/api/v1/clients", {"bogus": 1}),  # gate runs before parsing
        ("get", f"/api/v1/clients/{cid}", None),
        ("patch", f"/api/v1/clients/{cid}", {"name": "Y"}),
        ("patch", f"/api/v1/clients/{cid}", {"bogus": 1}),
        ("post", f"/api/v1/clients/{cid}/archive", None),
        ("put", f"/api/v1/projects/{slug}/clients/{cid}", None),
        ("delete", f"/api/v1/projects/{slug}/clients/{cid}", None),
    ]


@pytest.mark.parametrize("who", ["manager", "staff_billing", "writer", "reader", "stranger"])
def test_non_managers_get_the_unknown_client_404(capp, h, who):
    c = capp.test_client()
    slug = _proj(c, h)
    real = _client(c, h)
    _attach(c, h, slug, real)
    unknown = c.get(f"/api/v1/clients/{uuid.uuid4()}", headers=h["admin"])
    assert unknown.status_code == 404 and unknown.get_json() == NF
    for cid in (real, str(uuid.uuid4()), "not-a-uuid"):
        for method, path, body in _global_calls(cid, slug):
            r = getattr(c, method)(path, json=body, headers=h[who])
            assert r.status_code == 404, (who, method, path, r.get_json())
            assert r.get_data() == unknown.get_data(), (who, method, path)
    # Nothing was written by any of those calls.
    names = [x["name"] for x in c.get("/api/v1/clients?include_archived=true",
                                      headers=h["admin"]).get_json()]
    assert names == ["Acme"]


@pytest.mark.parametrize("who", ["admin", "grantor", "manager", "staff_billing", "boss_agent"])
def test_attach_detach_need_client_manager_and_billing(capp, h, who):
    """A bare global admin (an admin agent) has no billing on the project; a
    billing member has no admin group. Both get the unknown-client 404 (H1)."""
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    unknown = c.get(f"/api/v1/clients/{uuid.uuid4()}", headers=h["admin"]).get_data()
    r = c.put(f"/api/v1/projects/{slug}/clients/{cid}", headers=h[who])
    assert (r.status_code, r.get_data()) == (404, unknown)
    _attach(c, h, slug, cid)
    r = c.delete(f"/api/v1/projects/{slug}/clients/{cid}", headers=h[who])
    assert (r.status_code, r.get_data()) == (404, unknown)
    # ...and on a project that does not exist, the same body.
    r = c.put(f"/api/v1/projects/{slug}zz/clients/{cid}", headers=h["boss"])
    assert (r.status_code, r.get_data()) == (404, unknown)
    assert c.get(f"/api/v1/projects/{slug}/clients", headers=h["writer"]).get_json()[0][
        "public_id"] == cid


def test_missing_token_is_401(capp):
    c = capp.test_client()
    for method, path, body in _global_calls(str(uuid.uuid4()), "p"):
        assert getattr(c, method)(path, json=body).status_code == 401, (method, path)
    assert c.get("/api/v1/projects/p/clients").status_code == 401


@pytest.mark.parametrize("bad", [
    lambda u: u.upper(), lambda u: u.replace("-", ""), lambda u: "{" + u + "}",
    lambda u: "x", lambda u: "0" * 300,
])
def test_malformed_ids_match_unknown(capp, h, bad):
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    unknown = c.get(f"/api/v1/clients/{uuid.uuid4()}", headers=h["admin"]).get_data()
    for method, path in [("get", f"/api/v1/clients/{bad(cid)}"),
                         ("patch", f"/api/v1/clients/{bad(cid)}"),
                         ("post", f"/api/v1/clients/{bad(cid)}/archive"),
                         ("put", f"/api/v1/projects/{slug}/clients/{bad(cid)}"),
                         ("delete", f"/api/v1/projects/{slug}/clients/{bad(cid)}")]:
        r = getattr(c, method)(path, json={"name": "N"} if method == "patch" else None,
                               headers=h["boss"])
        assert (r.status_code, r.get_data()) == (404, unknown), (method, path)


def test_attach_unknown_archived_and_unattached_detach_are_identical(capp, h):
    c = capp.test_client()
    slug = _proj(c, h)
    archived = _client(c, h, name="Old")
    c.post(f"/api/v1/clients/{archived}/archive", headers=h["admin"])
    live = _client(c, h, name="Live")
    bodies = set()
    for cid in (archived, str(uuid.uuid4())):
        r = c.put(f"/api/v1/projects/{slug}/clients/{cid}", headers=h["boss"])
        assert r.status_code == 404
        bodies.add(r.get_data())
    r = c.delete(f"/api/v1/projects/{slug}/clients/{live}", headers=h["boss"])
    assert r.status_code == 404
    bodies.add(r.get_data())
    assert len(bodies) == 1


def test_attach_is_idempotent_and_retried_detach_is_404(capp, h):
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, slug, cid)
    _attach(c, h, slug, cid)
    rows = c.get(f"/api/v1/projects/{slug}/clients", headers=h["writer"]).get_json()
    assert [x["public_id"] for x in rows] == [cid]
    assert c.delete(f"/api/v1/projects/{slug}/clients/{cid}", headers=h["boss"]).status_code == 204
    r = c.delete(f"/api/v1/projects/{slug}/clients/{cid}", headers=h["boss"])
    assert r.status_code == 404 and r.get_json() == NF
    assert c.get(f"/api/v1/projects/{slug}/clients", headers=h["writer"]).get_json() == []


def test_archived_client_stays_listed_on_its_project(capp, h):
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, slug, cid)
    c.post(f"/api/v1/clients/{cid}/archive", headers=h["admin"])
    rows = c.get(f"/api/v1/projects/{slug}/clients", headers=h["writer"]).get_json()
    assert rows[0]["public_id"] == cid and rows[0]["archived_at"] is not None


def test_project_list_respects_isolation(capp, h):
    c = capp.test_client()
    slug = _proj(c, h)
    _attach(c, h, slug, _client(c, h))
    missing = c.get(f"/api/v1/projects/{slug}x/clients", headers=h["stranger"])
    r = c.get(f"/api/v1/projects/{slug}/clients", headers=h["stranger"])
    assert r.status_code == missing.status_code == 404
    assert r.get_data().replace(slug.encode(), b"S") == \
        missing.get_data().replace(f"{slug}x".encode(), b"S")


# --------------------------------------------------------------------------- #
# portal_settings: billing on THIS project only, exactly-true flags
# --------------------------------------------------------------------------- #
def test_portal_settings_only_for_billing(capp, h):
    c = capp.test_client()
    slug = _proj(c, h)
    on, off = _client(c, h, name="On"), _client(c, h, name="Off")
    _attach(c, h, slug, on)
    _attach(c, h, slug, off)
    with capp.app_context():  # per (client, project): set on THIS attachment
        capp.storage.set_client_portal_settings(
            slug, on, {"show_hours": True, "show_amounts": True},
            actor_sub="11111111-2222-4333-8444-555555555555")
    url = f"/api/v1/projects/{slug}/clients"
    for who in ("manager", "staff_billing"):
        rows = c.get(url, headers=h[who]).get_json()
        assert [x["portal_settings"] for x in rows] == [
            {"show_hours": False, "show_amounts": False},
            {"show_hours": True, "show_amounts": True}], who
    # Global admins (H1), plain members, and a billing membership used by an
    # agent (no human marker, 7dd9ba19): the key is ABSENT, not null.
    for who in ("admin", "grantor", "writer", "staff", "boss_agent"):
        rows = c.get(url, headers=h[who]).get_json()
        assert len(rows) == 2 and all("portal_settings" not in x for x in rows), who
        assert b"show_" not in c.get(url, headers=h[who]).get_data(), who

    # Billing on ANOTHER project does not carry over.
    other = f"o-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": other, "name": "O"},
                  headers=h["grantor"]).status_code == 201
    _proj(c, h, other)
    for sub in ("writer-sub", "manager-sub"):  # manager-sub: billing on `slug`, plain writer here
        r = c.post(f"/api/v1/projects/{other}/members",
                   json={"principal_sub": sub, "role": "writer"}, headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    _attach(c, h, other, on)
    for who in ("manager", "writer"):
        rows = c.get(f"/api/v1/projects/{other}/clients", headers=h[who]).get_json()
        assert len(rows) == 1 and "portal_settings" not in rows[0], who
    # ... and a project it is newly attached to starts hidden for a billing
    # holder there, although it is opted in on `slug` (task 18b3aaaf).
    rows = c.get(f"/api/v1/projects/{other}/clients", headers=h["boss"]).get_json()
    assert [x["portal_settings"] for x in rows] == [
        {"show_hours": False, "show_amounts": False}]
    rows = c.get(url, headers=h["boss"]).get_json()
    assert {x["name"]: x["portal_settings"]["show_hours"] for x in rows} == {
        "On": True, "Off": False}


def test_portal_settings_cannot_be_written_on_the_global_routes(capp, h):
    c = capp.test_client()
    r = c.post("/api/v1/clients", json={"name": "A", "currency": "GBP",
                                        "portal_settings": {"show_hours": True}},
               headers=h["admin"])
    assert r.status_code == 422
    cid = _client(c, h)
    r = c.patch(f"/api/v1/clients/{cid}", json={"portal_settings": None}, headers=h["admin"])
    assert r.status_code == 422


@pytest.mark.parametrize("stored, shown", [
    (None, (False, False)),
    ({}, (False, False)),
    ({"show_hours": True}, (True, False)),
    ({"show_hours": 1, "show_amounts": 1}, (False, False)),
    ({"show_hours": "true", "show_amounts": True}, (False, False)),
    ({"show_amounts": True}, (False, False)),
    ({"show_hours": True, "show_amounts": "yes"}, (True, False)),
    ("garbage", (False, False)),
])
def test_portal_flags_are_on_only_when_exactly_true(stored, shown):
    v = _portal_view(stored)
    assert (v["show_hours"], v["show_amounts"]) == shown
    assert set(v) == {"show_hours", "show_amounts"}  # allow-list: nothing else


# --------------------------------------------------------------------------- #
# Error mapping
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("body, msg", [
    ({"name": "A", "currency": "gbp"}, None),
    ({"name": "A\x00b", "currency": "GBP"}, "control"),
    ({"name": "   ", "currency": "GBP"}, "non-empty"),
    ({"currency": "GBP"}, None),
    ({"name": "x" * 256, "currency": "GBP"}, None),
])
def test_create_validation_is_422(capp, h, body, msg):
    r = capp.test_client().post("/api/v1/clients", json=body, headers=h["admin"])
    assert r.status_code == 422, r.get_json()
    if msg:
        assert msg in str(r.get_json())
        assert "\x00" not in str(r.get_json())  # never echoes the input


def test_storage_value_error_is_422(capp, h, monkeypatch):
    def boom(*a, **k):
        raise ValueError("currency must be a 3-letter upper-case ISO 4217 code.")
    monkeypatch.setattr(capp.storage, "create_client", boom)
    r = capp.test_client().post("/api/v1/clients", json={"name": "A", "currency": "GBP"},
                               headers=h["admin"])
    assert r.status_code == 422
    assert r.get_json()["message"] == "currency must be a 3-letter upper-case ISO 4217 code."


@pytest.mark.parametrize("msg, retry", [(CL.CLIENT_DETACH_BUSY, True),
                                        (CL.CLIENT_REFERENCED, False)])
@pytest.mark.parametrize("method", ["put", "delete"])
def test_conflicts_are_409_and_only_busy_is_retryable(capp, h, monkeypatch, msg, retry, method):
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)

    def busy(*a, **k):
        raise Conflict(msg)
    monkeypatch.setattr(capp.storage, "attach_client" if method == "put" else "detach_client", busy)
    r = getattr(c, method)(f"/api/v1/projects/{slug}/clients/{cid}", headers=h["boss"])
    assert r.status_code == 409 and r.get_json()["message"] == msg
    assert ("Retry-After" in r.headers) is retry


# --------------------------------------------------------------------------- #
# Non-Cognito modes
# --------------------------------------------------------------------------- #
def test_api_keys_mode_needs_a_key(backend):
    a = _build(backend, cognito=False, enforced=False, api_keys=["k1"])
    try:
        c = a.test_client()
        assert c.get("/api/v1/clients").status_code == 401
        r = c.post("/api/v1/clients", json={"name": "A", "currency": "GBP"},
                   headers={"Authorization": "Bearer k1"})
        assert r.status_code == 201
    finally:
        a._teardown()


def test_open_local_mode_works(backend):
    a = _build(backend, cognito=False, enforced=False)
    try:
        c = a.test_client()
        cid = c.post("/api/v1/clients", json={"name": "A", "currency": "GBP"}).get_json()["public_id"]
        assert c.post("/api/v1/projects", json={"slug": "p1", "name": "P"}).status_code == 201
        assert c.put(f"/api/v1/projects/p1/clients/{cid}").status_code == 204
        rows = c.get("/api/v1/projects/p1/clients").get_json()
        assert rows[0]["portal_settings"] == {"show_hours": False, "show_amounts": False}
    finally:
        a._teardown()


def test_openapi_documents_the_routes(capp):
    spec = capp.test_client().get("/openapi.json").get_json()
    paths = spec["paths"]
    for p in ("/api/v1/clients", "/api/v1/clients/{client_id}",
              "/api/v1/clients/{client_id}/archive", "/api/v1/projects/{slug}/clients",
              "/api/v1/projects/{slug}/clients/{client_id}"):
        assert p in paths, p
    assert "portal_settings" in spec["components"]["schemas"]["ProjectClientOut"]["properties"]
    assert "portal_settings" not in spec["components"]["schemas"]["ClientOut"]["properties"]


# --------------------------------------------------------------------------- #
# The gate's exemption is by endpoint name, and pinned
# --------------------------------------------------------------------------- #
def test_only_the_project_list_get_skips_the_gate(capp):
    from app.blueprints.clients import _PROJECT_READ_ENDPOINTS
    endpoints = {r.endpoint for r in capp.url_map.iter_rules()
                 if r.endpoint.startswith("clients.")}
    assert _PROJECT_READ_ENDPOINTS == {"clients.ProjectClients"} <= endpoints
    rule = next(r for r in capp.url_map.iter_rules() if r.endpoint == "clients.ProjectClients")
    assert rule.methods - {"HEAD", "OPTIONS"} == {"GET"}


def test_cors_preflight_passes_and_carries_no_data(capp):
    c = capp.test_client()
    for path in (f"/api/v1/clients/{uuid.uuid4()}", "/api/v1/clients",
                 "/api/v1/projects/p/clients/" + str(uuid.uuid4())):
        r = c.options(path)
        assert r.status_code not in (401, 404), path
        assert b"Client" not in r.get_data() and b"public_id" not in r.get_data()


def test_head_on_the_project_list_needs_read(capp, h):
    c = capp.test_client()
    slug = _proj(c, h)
    assert c.head(f"/api/v1/projects/{slug}/clients").status_code == 401
    assert c.head(f"/api/v1/projects/{slug}/clients", headers=h["stranger"]).status_code == 404
    assert c.head(f"/api/v1/projects/{slug}/clients", headers=h["writer"]).status_code == 200


# --------------------------------------------------------------------------- #
# Decision a2 (8f18886d): changing a client's CURRENCY needs billing on EVERY
# project the client is attached to; an unattached client needs only a client
# manager; a name-only PATCH keeps the manager rule. The refusal is the
# unknown-client 404. Decision a1 (admins list every client) and b (attach and
# detach need admin AND billing on that project) are unchanged and pinned by
# test_client_manager_crud_round_trip / test_attach_detach_need_client_manager_and_billing.
# --------------------------------------------------------------------------- #
def _boss2(c, h, rsa_key, slug):
    """A second client manager holding billing (manager) on ``slug`` only."""
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "boss2-sub", "role": "manager"}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    return _tok(rsa_key, "boss2-sub", [G_ADMIN, G_HUMAN])


def _currency(c, h, cid):
    return c.get(f"/api/v1/clients/{cid}", headers=h["admin"]).get_json()["currency"]


def test_currency_of_unattached_client_needs_only_a_client_manager(capp, h):
    c = capp.test_client()
    cid = _client(c, h)
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["currency"] == "EUR"


def test_currency_of_attached_client_needs_billing_on_every_project(capp, h, rsa_key):
    c = capp.test_client()
    p1, p2 = _proj(c, h), _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, p1, cid)
    _attach(c, h, p2, cid)
    boss2 = _boss2(c, h, rsa_key, p1)  # billing on p1, NOT on p2
    unknown = c.get(f"/api/v1/clients/{uuid.uuid4()}", headers=h["admin"]).get_data()

    for who, hdr in (("admin", h["admin"]), ("boss2", boss2)):
        for body in ({"currency": "EUR"},
                     {"currency": "GBP"},                      # unchanged value: still refused
                     {"name": "Renamed", "currency": "EUR"}):  # nothing at all is written
            r = c.patch(f"/api/v1/clients/{cid}", json=body, headers=hdr)
            assert (r.status_code, r.get_data()) == (404, unknown), (who, body)
    got = c.get(f"/api/v1/clients/{cid}", headers=h["admin"]).get_json()
    assert (got["name"], got["currency"]) == ("Acme", "GBP")

    # A name-only PATCH keeps today's rule: any client manager.
    r = c.patch(f"/api/v1/clients/{cid}", json={"name": "Acme 2"}, headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["name"] == "Acme 2"

    # Billing on BOTH projects: allowed.
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
    assert r.status_code == 200 and r.get_json()["currency"] == "EUR"

    # Detached from p2, the client is covered by boss2's billing on p1; detached
    # from both, a plain admin may change it again (the check reads the CURRENT
    # attachments, including after a detach on DynamoDB).
    assert c.delete(f"/api/v1/projects/{p2}/clients/{cid}", headers=h["boss"]).status_code == 204
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "USD"}, headers=boss2)
    assert r.status_code == 200 and r.get_json()["currency"] == "USD"
    assert c.patch(f"/api/v1/clients/{cid}", json={"currency": "JPY"},
                   headers=h["admin"]).status_code == 404
    assert c.delete(f"/api/v1/projects/{p1}/clients/{cid}", headers=h["boss"]).status_code == 204
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "JPY"}, headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["currency"] == "JPY"


def test_currency_change_by_an_agent_with_billing_is_refused(capp, h):
    """7dd9ba19: an admin agent whose membership holds billing on every
    attached project is still refused the currency change (it is not human),
    with the gate's 404; the same membership used by a person succeeds."""
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, slug, cid)
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss_agent"])
    assert r.status_code == 404 and r.get_json() == NF
    assert _currency(c, h, cid) == "GBP"
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
    assert r.status_code == 200 and r.get_json()["currency"] == "EUR"


def test_billing_holder_without_admin_still_gets_the_gate_404(capp, h):
    """Billing on every project is ADDED to the client-manager rule, never a
    substitute for it."""
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, slug, cid)
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"},
                headers=h["staff_billing"])
    assert r.status_code == 404 and r.get_json() == NF


def test_attach_between_check_and_write_is_a_retryable_409(capp, h, monkeypatch):
    """The race: the billing check passes against the attachments it read, then
    the client is attached to a project the caller has NO billing on before
    the write. The write must not land (both backends), and the retry is
    refused by the check."""
    c = capp.test_client()
    p1, p2 = _proj(c, h), _setup(c, h)  # boss has billing on p1 only
    cid = _client(c, h)
    _attach(c, h, p1, cid)
    store = capp.storage
    real = store.list_client_projects

    def then_attach(client_id):
        out = real(client_id)
        store.attach_client(p2, client_id)  # lands after the check, before the write
        return out
    monkeypatch.setattr(store, "list_client_projects", then_attach)
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["message"] == CL.CLIENT_ATTACH_CHANGED
    assert r.headers.get("Retry-After") == "1"
    monkeypatch.setattr(store, "list_client_projects", real)
    assert _currency(c, h, cid) == "GBP"
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
    assert r.status_code == 404 and r.get_json() == NF
    assert _currency(c, h, cid) == "GBP"


def test_postgres_currency_write_waits_for_an_in_flight_attach(capp, h, backend):
    """Postgres: an attach holding FOR SHARE on the client row (uncommitted)
    blocks the currency write's FOR UPDATE; once it commits, the write re-reads
    the attachments, sees the new project, and refuses (409), never writes."""
    if backend != "postgres":
        pytest.skip("Postgres row-lock ordering")
    import threading

    import sqlalchemy as sa

    from app.extensions import db

    c = capp.test_client()
    p1, p2 = _proj(c, h), _setup(c, h)
    cid = _client(c, h)
    _attach(c, h, p1, cid)
    with capp.app_context():
        conn = db.engine.connect()
    tx = conn.begin()
    try:
        cpk = conn.execute(sa.text("SELECT id FROM clients WHERE public_id = :c FOR SHARE"),
                           {"c": cid}).scalar_one()
        ppk = conn.execute(sa.text("SELECT id FROM projects WHERE slug = :s"),
                           {"s": p2}).scalar_one()
        conn.execute(sa.text("INSERT INTO project_clients (project_id, client_id, created_at) "
                             "VALUES (:p, :c, now())"), {"p": ppk, "c": cpk})
        out = {}

        def patch():
            out["r"] = capp.test_client().patch(
                f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
        t = threading.Thread(target=patch, daemon=True)
        t.start()
        t.join(1.0)
        assert t.is_alive(), "the currency write did not wait for the attach's row lock"
        tx.commit()
    finally:
        if tx.is_active:
            tx.rollback()
        conn.close()
    t.join(10)
    assert not t.is_alive()
    assert out["r"].status_code == 409, out["r"].get_json()
    assert out["r"].get_json()["message"] == CL.CLIENT_ATTACH_CHANGED
    assert _currency(c, h, cid) == "GBP"


def test_dynamo_attach_seq_fences_the_currency_write(capp, h, backend, monkeypatch):
    """DynamoDB: an attach committed AFTER the fence read but before the write
    moves ``attach_seq``, so the conditional write fails -> retryable Conflict."""
    if backend != "dynamodb":
        pytest.skip("DynamoDB attach_seq fence")
    c = capp.test_client()
    p1, p2 = _proj(c, h), _setup(c, h)
    cid = _client(c, h)
    _attach(c, h, p1, cid)
    store = capp.storage
    with capp.app_context():
        within = frozenset(store.list_client_projects(cid))
    real = store._client_attached_projects

    def then_attach(client_id, item):
        out = real(client_id, item)
        store.attach_client(p2, client_id)
        return out
    monkeypatch.setattr(store, "_client_attached_projects", then_attach)
    with capp.app_context():
        with pytest.raises(Conflict) as ei:
            store.update_client(cid, {"currency": "EUR"}, attached_within=within)
    assert str(ei.value) == CL.CLIENT_ATTACH_CHANGED
    assert _currency(c, h, cid) == "GBP"


def test_dynamo_check_does_not_trust_the_gsi_alone(capp, h, backend, monkeypatch):
    """DynamoDB: the reverse GSI is eventually consistent. With it returning
    nothing (an attach not yet propagated), the client item's ``attached_slugs``
    still makes the check see the attachment."""
    if backend != "dynamodb":
        pytest.skip("DynamoDB GSI lag")
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, slug, cid)
    store = capp.storage
    real_query = store._query

    def lagging(**kw):
        if kw.get("IndexName") == "GSI5" and "PROJECTS" in str(
                kw["KeyConditionExpression"].get_expression()["values"]):
            return []
        return real_query(**kw)
    monkeypatch.setattr(store, "_query", lagging)
    with capp.app_context():
        assert [s for s, _pid in store.list_client_projects(cid)] == [slug]
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["admin"])
    assert r.status_code == 404 and r.get_json() == NF


def test_dynamo_seq_move_that_keeps_the_set_still_succeeds(capp, h, backend, monkeypatch):
    """DynamoDB parity with Postgres (which blocks, re-reads and succeeds): an
    attach_seq bump that leaves the attachment set unchanged (a mark clear, an
    idempotent re-put) makes the fenced write re-validate and land, not 409."""
    if backend != "dynamodb":
        pytest.skip("DynamoDB attach_seq re-validation")
    from app.storage import keys as K
    c = capp.test_client()
    p1 = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, p1, cid)
    store = capp.storage
    real = store._client_attached_projects
    calls = []

    def bump_once(client_id, item):
        out = real(client_id, item)
        if len(calls) == 1:  # the first FENCED pass, after it read attach_seq
            store.table.update_item(
                Key={"PK": K.client_pk(cid), "SK": K.client_sk()},
                UpdateExpression="ADD attach_seq :one",
                ExpressionAttributeValues={":one": 1})
        calls.append(1)
        return out
    monkeypatch.setattr(store, "_client_attached_projects", bump_once)
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
    assert r.status_code == 200 and r.get_json()["currency"] == "EUR"
    assert len(calls) >= 3  # route list + two fenced passes


def test_dynamo_exhausted_txn_conflict_is_the_retryable_409(capp, h, backend, monkeypatch):
    """Sustained TransactionConflict on the fenced write is contention, so the
    retryable 409, never a 503."""
    if backend != "dynamodb":
        pytest.skip("DynamoDB TransactionConflict mapping")
    from botocore.exceptions import ClientError
    from app.storage import dynamo as D
    monkeypatch.setattr(D, "_txn_backoff", lambda attempt: None)
    c = capp.test_client()
    cid = _client(c, h)
    store = capp.storage

    class _Tbl:
        def __getattr__(self, name):
            return getattr(real_tbl, name)

        def update_item(self, **kw):
            raise ClientError({"Error": {"Code": "TransactionConflictException",
                                         "Message": "x"}}, "UpdateItem")
    real_tbl = store.table
    monkeypatch.setattr(store, "table", _Tbl())
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["admin"])
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["message"] == CL.CLIENT_ATTACH_CHANGED
    assert r.headers.get("Retry-After") == "1"


def test_slug_reused_by_a_new_project_is_outside_the_fence(capp, h):
    """Both backends: billing was checked on project X; X is deleted, a NEW
    project re-uses its slug and the client is attached to it before the write.
    The fence compares (slug, project public_id), so the write is refused."""
    c = capp.test_client()
    p1 = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, p1, cid)
    store = capp.storage
    with capp.app_context():
        within = frozenset(store.list_client_projects(cid))
    assert c.delete(f"/api/v1/projects/{p1}", headers=h["grantor"]).status_code in (200, 204)
    assert c.post("/api/v1/projects", json={"slug": p1, "name": "P"},
                  headers=h["grantor"]).status_code == 201
    with capp.app_context():
        store.attach_client(p1, cid)
        assert [s for s, _ in store.list_client_projects(cid)] == [p1]
        assert frozenset(store.list_client_projects(cid)) != within
        with pytest.raises(Conflict) as ei:
            store.update_client(cid, {"currency": "EUR"}, attached_within=within)
    assert str(ei.value) == CL.CLIENT_ATTACH_CHANGED
    assert _currency(c, h, cid) == "GBP"


def test_dynamo_detaching_marked_attachment_still_needs_billing(capp, h, backend):
    """A detach in progress (DynamoDB ``detaching`` mark held) is still an
    attachment until the delete lands (fail closed), as on Postgres, where the
    row exists until the detach commits."""
    if backend != "dynamodb":
        pytest.skip("DynamoDB detaching mark")
    from app.storage import keys as K
    c = capp.test_client()
    slug = _proj(c, h)
    cid = _client(c, h)
    _attach(c, h, slug, cid)
    capp.storage.table.update_item(
        Key={"PK": K.pk(slug), "SK": K.project_client_sk(cid)},
        UpdateExpression="SET detaching = :t", ExpressionAttributeValues={":t": "tok"})
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["admin"])
    assert r.status_code == 404 and r.get_json() == NF
    r = c.patch(f"/api/v1/clients/{cid}", json={"currency": "EUR"}, headers=h["boss"])
    assert r.status_code == 200
