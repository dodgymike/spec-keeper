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
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN]),
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),       # global admin, no membership
        # Client manager (admin group) holding billing (manager role) on the project.
        "boss": _tok(rsa_key, "boss-sub", [G_ADMIN]),
        "manager": _tok(rsa_key, "manager-sub", [G_WRITE]),
        "staff": _tok(rsa_key, "staff-sub", [G_WRITE]),
        "staff_billing": _tok(rsa_key, "staff-billing-sub", [G_WRITE]),
        "writer": _tok(rsa_key, "writer-sub", [G_WRITE]),
        "reader": _tok(rsa_key, "reader-sub", [G_READ]),
        "stranger": _tok(rsa_key, "stranger-sub", [G_WRITE]),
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


@pytest.mark.parametrize("who", ["admin", "grantor", "manager", "staff_billing"])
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
    with capp.app_context():
        capp.storage.update_client(on, {"portal_settings": {"show_hours": True,
                                                            "show_amounts": True}})
    _attach(c, h, slug, on)
    _attach(c, h, slug, off)
    url = f"/api/v1/projects/{slug}/clients"
    for who in ("manager", "staff_billing"):
        rows = c.get(url, headers=h[who]).get_json()
        assert [x["portal_settings"] for x in rows] == [
            {"show_hours": False, "show_amounts": False},
            {"show_hours": True, "show_amounts": True}], who
    # Global admins (H1), plain members: the key is ABSENT, not null.
    for who in ("admin", "grantor", "writer", "staff"):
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
