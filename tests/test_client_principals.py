"""ACCESS-5: client principals, on every backend in ``TEST_BACKENDS``.

* ``client_members`` links a principal (verified ``sub``) to AT MOST ONE client:
  add is idempotent for the same client and a 409-class ``Conflict`` for another;
  an unknown, malformed or archived client is ``NotFound``; remove is idempotent
  and only removes a link naming that client.
* ``client_attached`` is the exact "is client X attached to live project P" read.
* Confinement: a token carrying the client group (``AUTH_GROUP_CLIENT``) reaches
  only ``helpers.CLIENT_ALLOWED_ENDPOINTS``. Every other route, for every method,
  answers byte-identically to an unknown URL, before body parsing, whatever
  other groups or memberships the token has. Groups come only from a verified
  token: a tampered or foreign-key token is a 401, never an unconfined caller.
* Visibility: a client may read a project only while its (non-archived) client
  is attached to it; a client never writes through a project gate and never
  holds billing.
"""
from __future__ import annotations

import base64
import json
import re
import uuid

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import create_app, helpers
from app.config import TestConfig
from app.storage import clients as CL
from app.storage.errors import Conflict, InvalidInput, NotFound
from tests.conftest import TEST_DB_URL
from tests.test_membership_roles import (  # noqa: F401  (fixtures)
    G_ADMIN, G_HUMAN, G_READ, G_WRITE, GRANTOR, ISSUER, _BACKENDS, _build,
    _patch_jwks, _tok, jwks, rsa_key,
)

G_CLIENT = helpers.CLIENT_GROUP
CLIENT_SUB = str(uuid.uuid4())
WRITER = str(uuid.uuid4())


# --------------------------------------------------------------------------- #
# storage: client_members and client_attached (shared session app, both backends)
# --------------------------------------------------------------------------- #
def _mk_client(store, name="Acme"):
    return store.create_client({"name": name, "currency": "EUR"}).public_id


def test_link_roundtrip_and_one_client_per_principal(app):
    store = app.storage
    with app.app_context():
        a, b = _mk_client(store, "A"), _mk_client(store, "B")
        sub = str(uuid.uuid4())
        assert store.get_client_member(sub) is None
        m = store.add_client_member(a, sub)
        assert (m.principal_sub, m.client_id) == (sub, a)
        again = store.add_client_member(a, sub)                  # idempotent
        assert (again.principal_sub, again.client_id) == (sub, a)
        assert store.get_client_member(sub).client_id == a
        with pytest.raises(Conflict) as exc:                     # never a silent move
            store.add_client_member(b, sub)
        assert str(exc.value) == CL.CLIENT_MEMBER_TAKEN
        assert store.get_client_member(sub).client_id == a
        other = str(uuid.uuid4())
        store.add_client_member(a, other)
        assert [x.principal_sub for x in store.list_client_members(a)] == sorted([sub, other])
        assert store.list_client_members(b) == []
        store.remove_client_member(b, sub)                       # names another client: no-op
        assert store.get_client_member(sub).client_id == a
        store.remove_client_member(a, sub)
        store.remove_client_member(a, sub)                       # idempotent
        assert store.get_client_member(sub) is None
        assert [x.principal_sub for x in store.list_client_members(a)] == [other]
        store.add_client_member(b, sub)                          # now free to relink
        assert store.get_client_member(sub).client_id == b


def test_link_refuses_unknown_malformed_archived_client_and_bad_sub(app):
    store = app.storage
    with app.app_context():
        a = _mk_client(store)
        for bad in (str(uuid.uuid4()), "not-a-uuid", a.upper()):
            with pytest.raises(NotFound) as exc:
                store.add_client_member(bad, str(uuid.uuid4()))
            assert str(exc.value) == CL.CLIENT_NOT_FOUND
        for bad_sub in ("", "a#b", "x" * 257, "a\x00b"):
            with pytest.raises(InvalidInput):
                store.add_client_member(a, bad_sub)
            assert store.get_client_member(bad_sub) is None
        sub = str(uuid.uuid4())
        store.add_client_member(a, sub)
        store.archive_client(a)
        with pytest.raises(NotFound):                            # even the existing link
            store.add_client_member(a, sub)
        with pytest.raises(NotFound):
            store.add_client_member(a, str(uuid.uuid4()))
        # Archiving keeps the link; visibility drops it (helpers, tested below).
        assert store.get_client_member(sub).client_id == a
        with pytest.raises(NotFound):
            store.list_client_members("nope")


def test_client_attached(app, client, project):
    store = app.storage
    with app.app_context():
        a, b = _mk_client(store, "A"), _mk_client(store, "B")
        store.attach_client(project, a)
        assert store.client_attached(project, a) is True
        assert store.client_attached(project, b) is False
        assert store.client_attached("no-such-project", a) is False
        assert store.client_attached(project, "not-a-uuid") is False
        store.detach_client(project, a)
        assert store.client_attached(project, a) is False


# --------------------------------------------------------------------------- #
# HTTP: confinement and visibility (Cognito JWT apps, both backends)
# --------------------------------------------------------------------------- #
@pytest.fixture(params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


@pytest.fixture
def toks(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "writer": _tok(rsa_key, WRITER, [G_WRITE, G_HUMAN]),
        "client": _tok(rsa_key, CLIENT_SUB, [G_CLIENT, G_HUMAN]),
        # Misconfigured: the client ALSO carries every permission group.
        "client_admin": _tok(rsa_key, CLIENT_SUB, [G_CLIENT, G_ADMIN, G_WRITE, G_READ, G_HUMAN]),
    }


def _setup(c, japp, toks, *, attach=True, link=True, role="admin"):
    slug = f"cp-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "P"},
                  headers=toks["grantor"]).status_code == 201
    for sub, r in ((WRITER, "writer"), (CLIENT_SUB, role)):
        resp = c.post(f"/api/v1/projects/{slug}/members",
                      json={"principal_sub": sub, "role": r}, headers=toks["grantor"])
        assert resp.status_code == 201, resp.get_json()
    assert c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "t", "key": "C-1"},
                  headers=toks["writer"]).status_code == 201
    with japp.app_context():
        cid = _mk_client(japp.storage)
        if attach:
            japp.storage.attach_client(slug, cid)
        if link:
            japp.storage.add_client_member(cid, CLIENT_SUB)
    return slug, cid


def _unknown(c, headers):
    r = c.get(f"/api/v1/no-such-route-{uuid.uuid4().hex}", headers=headers)
    assert r.status_code == 404
    return r.get_data()


def _url(rule, slug):
    def sub(m):
        name = m.group(0).strip("<>").split(":")[-1]
        return slug if name == "slug" else "x"
    return re.sub(r"<[^>]+>", sub, rule.rule)


def test_client_is_confined_on_every_route_off_the_allow_list(japp, toks):
    """Every route x method, with a malformed body: the unknown-URL 404, byte for
    byte, even for a token that also carries every permission group and holds an
    admin membership of an attached project."""
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    want = _unknown(c, toks["client"])
    assert json.loads(want) == {"code": 404, "status": "Not Found"}
    checked = 0
    for rule in japp.url_map.iter_rules():
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            if (rule.endpoint, method) in helpers.CLIENT_ALLOWED_ENDPOINTS:
                continue
            url = _url(rule, slug)
            for who in ("client", "client_admin"):
                r = c.open(url, method=method, headers=toks[who],
                           data="{not json", content_type="application/json")
                assert r.status_code == 404, (who, method, url, r.status_code)
                assert r.get_data() == want, (who, method, url)
                checked += 1
    assert checked > 100


def test_allow_listed_routes_answer_a_client(japp, toks):
    c = japp.test_client()
    for path in ("/healthz", "/openapi.json"):
        assert c.get(path, headers=toks["client"]).status_code == 200, path


def test_project_clients_list_is_off_the_client_allow_list(japp, toks):
    """CLIENT-3 security note: GET /projects/{slug}/clients names every client on
    the project, so it stays 404 for a client, even an attached one."""
    assert not any(ep == "clients.ProjectClients" for ep, _ in helpers.CLIENT_ALLOWED_ENDPOINTS)
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    for who in ("client", "client_admin"):
        r = c.get(f"/api/v1/projects/{slug}/clients", headers=toks[who])
        assert r.status_code == 404 and r.get_data() == _unknown(c, toks[who])
    assert c.get(f"/api/v1/projects/{slug}/clients", headers=toks["writer"]).status_code == 200


def test_non_client_callers_are_unaffected(japp, toks):
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    assert c.get(f"/api/v1/projects/{slug}/tasks", headers=toks["writer"]).status_code == 200
    assert c.get(f"/api/v1/projects/{slug}", headers=toks["writer"]).status_code == 200


def _b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def test_no_group_spoofing(japp, toks, rsa_key):
    """Groups come only from a VERIFIED token: a client token with its groups
    edited, or one signed by another key, is a 401, never an unconfined (or a
    confined) caller; a header or body naming groups does nothing."""
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    url = f"/api/v1/projects/{slug}/tasks"
    raw = toks["client"]["Authorization"][7:]
    head, payload, sig = raw.split(".")
    pad = payload + "=" * (-len(payload) % 4)
    claims = json.loads(base64.urlsafe_b64decode(pad))
    claims["cognito:groups"] = [G_ADMIN]                     # strip the client group
    forged = {"Authorization": f"Bearer {head}.{_b64(claims)}.{sig}"}
    assert c.get(url, headers=forged).status_code == 401
    foreign = _tok(rsa.generate_private_key(public_exponent=65537, key_size=2048),
                   CLIENT_SUB, [G_ADMIN])
    assert c.get(url, headers=foreign).status_code == 401
    # Headers or a body claiming groups are ignored either way.
    spoof = {**toks["client"], "X-Cognito-Groups": G_ADMIN, "X-Groups": G_ADMIN}
    assert c.get(url, headers=spoof).status_code == 404
    hint = {**toks["writer"], "X-Cognito-Groups": G_CLIENT}
    assert c.get(url, headers=hint).status_code == 200


# --- the client project gate, through an allow-listed stand-in route ---------
@pytest.fixture
def allow(monkeypatch):
    """Allow-list the test routes the way PORTAL-2 will allow-list its own."""
    def _allow(*pairs):
        monkeypatch.setattr(helpers, "CLIENT_ALLOWED_ENDPOINTS",
                            helpers.CLIENT_ALLOWED_ENDPOINTS | frozenset(pairs))
    return _allow


def _probe(c, slug, headers):
    # tests/test_membership_roles._register_probe: require_project_perm(slug,
    # "read"), then reports caller_has_project_billing(slug).
    return c.get(f"/_t/has-billing/{slug}", headers=headers)


def _missing(c, headers):
    ghost = f"ghost-{uuid.uuid4().hex[:8]}"
    r = _probe(c, ghost, headers)
    assert r.status_code == 404
    return ghost, r.get_data(as_text=True)


def test_client_sees_an_attached_project_only_and_never_billing(japp, toks, allow):
    allow(("t_has_billing", "GET"))
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks, role="manager")           # even a manager membership
    r = _probe(c, slug, toks["client"])
    assert r.status_code == 200 and r.get_json() == {"billing": False}
    # Not attached: the missing-project 404, byte-identical (no oracle), even
    # with an admin membership and every permission group.
    other, _ = _setup(c, japp, toks, attach=False, link=False)
    ghost, want = _missing(c, toks["client_admin"])
    for who in ("client", "client_admin"):
        got = _probe(c, other, toks[who])
        assert got.status_code == 404
        assert got.get_data(as_text=True).replace(other, "S") == want.replace(ghost, "S")


def test_client_without_a_link_or_with_an_archived_client_sees_nothing(japp, toks, allow):
    allow(("t_has_billing", "GET"))
    c = japp.test_client()
    slug, cid = _setup(c, japp, toks)
    assert _probe(c, slug, toks["client"]).status_code == 200
    with japp.app_context():
        japp.storage.archive_client(cid)                      # fail closed (CLIENT-3)
    assert _probe(c, slug, toks["client"]).status_code == 404
    slug2, cid2 = _setup(c, japp, toks, link=False)
    with japp.app_context():
        japp.storage.remove_client_member(cid, CLIENT_SUB)
    assert _probe(c, slug2, toks["client"]).status_code == 404
    with japp.app_context():
        japp.storage.add_client_member(cid2, CLIENT_SUB)
    assert _probe(c, slug2, toks["client"]).status_code == 200
    with japp.app_context():
        japp.storage.detach_client(slug2, cid2)               # re-read every call
    assert _probe(c, slug2, toks["client"]).status_code == 404


def test_client_never_writes_through_a_project_gate(japp, toks, allow):
    allow(("tasks.TasksCollection", "POST"))
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    for who in ("client", "client_admin"):
        r = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "x", "key": "C-9"},
                   headers=toks[who])
        assert r.status_code == 404, who


def test_confinement_does_not_depend_on_isolation_enforcement(backend, toks, allow):
    allow(("t_has_billing", "GET"))
    a = _build(backend, enforced=False)
    try:
        c = a.test_client()
        slug, _ = _setup(c, a, toks, attach=False)
        assert _probe(c, slug, toks["client"]).status_code == 404
        assert c.get(f"/api/v1/projects/{slug}", headers=toks["client"]).status_code == 404
    finally:
        a._teardown()


@pytest.fixture(params=_BACKENDS)
def backend(request):
    return request.param


@pytest.mark.parametrize("bad", ["spec-writers", "spec-admins", "spec-readers", "spec-humans"])
def test_boot_refuses_a_client_group_that_names_another_group(bad):
    cfg = type("_Cfg", (TestConfig,), {"SQLALCHEMY_DATABASE_URI": TEST_DB_URL,
                                       "COGNITO_ISSUER": ISSUER, "AUTH_GROUP_CLIENT": bad})
    with pytest.raises(RuntimeError, match="AUTH_GROUP_CLIENT"):
        create_app(cfg)


# --------------------------------------------------------------------------- #
# gate follow-ups: no global permission for a client token, one verification
# per request, the hook's failure is final, member-txn retry classification
# --------------------------------------------------------------------------- #
def test_client_token_holds_no_global_permission_even_with_admin_groups(japp, toks, allow):
    """Security P2-2: an allow-listed route that checks a global group (here the
    client-manager gate, which needs ``admin``) never treats a client token that
    also carries spec-admins as an admin."""
    allow(("clients.ClientsCollection", "GET"))
    c = japp.test_client()
    assert c.get("/api/v1/clients", headers=toks["grantor"]).status_code == 200
    r = c.get("/api/v1/clients", headers=toks["client_admin"])
    assert r.status_code == 404 and r.get_json()["message"] == CL.CLIENT_NOT_FOUND
    from flask import g
    with japp.test_request_context("/"):
        g.cognito_claims = {"sub": CLIENT_SUB, "cognito:groups": [G_CLIENT, G_ADMIN]}
        assert helpers.caller_is_global_admin() is False
        g.cognito_claims = {"sub": GRANTOR, "cognito:groups": [G_ADMIN]}
        assert helpers.caller_is_global_admin() is True


def _count_verifies(monkeypatch, fail_first=False):
    real = helpers._decode_and_verify
    calls = []
    armed = [fail_first]

    def wrapped(token, cfg, issuer):
        calls.append(1)
        if armed[0]:
            armed[0] = False
            from flask_smorest import abort
            abort(401, message="Unknown token signing key.")
        return real(token, cfg, issuer)
    monkeypatch.setattr(helpers, "_decode_and_verify", wrapped)
    return calls


def test_one_verification_per_request(japp, toks, monkeypatch):
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    calls = _count_verifies(monkeypatch)
    assert c.get(f"/api/v1/projects/{slug}/tasks", headers=toks["writer"]).status_code == 200
    assert len(calls) == 1


def test_a_failed_hook_verification_is_final_for_the_request(japp, toks, monkeypatch):
    """If the hook cannot verify the token (a JWKS blip), the route reuses that
    failure instead of verifying again: one verification, and the same 401.

    Known, pre-existing and NOT client-specific (follow-up filed): smorest
    parses the body before the handler's auth runs, so an UNVERIFIABLE token
    with a malformed body gets the parser's 400, as any anonymous caller does.
    Nothing there identifies the caller as a client or reaches a handler."""
    c = japp.test_client()
    slug, _ = _setup(c, japp, toks)
    calls = _count_verifies(monkeypatch, fail_first=True)
    r = c.post(f"/api/v1/projects/{slug}/tasks", headers=toks["client"],
               json={"title": "x", "key": "C-8"})
    assert r.status_code == 401, r.get_data()
    assert len(calls) == 1
    calls.clear()
    # Once the token verifies again, a client is confined before body parsing.
    r = c.post(f"/api/v1/projects/{slug}/tasks", headers=toks["client"],
               data="{not json", content_type="application/json")
    assert r.status_code == 404 and len(calls) == 1


def test_member_txn_retry_classification():
    from app.storage.dynamo import _member_txn_retryable
    ok = {"Code": "None"}
    assert _member_txn_retryable([])
    assert _member_txn_retryable([{"Code": "ConditionalCheckFailed"}, ok, ok])
    assert _member_txn_retryable([ok, ok, {"Code": "TransactionConflict"}])
    assert not _member_txn_retryable([{"Code": "ThrottlingError"}, ok, ok])
    assert not _member_txn_retryable([ok, {"Code": "ValidationError"}, ok])
