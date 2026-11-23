"""ACCESS-4: membership roles ``staff``/``manager`` and the ``billing`` permission.

Decision H1 (DECISIONS.md, 2026-11-15): lookhere runs inside the SHARED server, so
billing must be held through membership of the project. It is ``role == manager``
or an explicit ``billing: true`` grant, and a global ``spec-admins`` group NEVER
implies it. This module covers every cell of the BOARDS_DEEPDIVE 6.5 matrix that
exists in code today:

* staff and manager: read and write a project as a writer would, never admin;
* billing: held by manager or an explicit grant, never by a global admin (with no
  membership, or with an admin membership), and denied in API_KEYS mode;
* billing needs a HUMAN caller (the ``spec-humans`` marker, 7dd9ba19): a member
  whose stored membership holds billing is still denied without the marker, so
  no grant, a grantor's included, lets an agent hold billing;
* managers manage staff members of THEIR projects only, never another role, never
  billing, and never another project;
* manager/billing grants need ``BILLING_GRANTOR_SUBS``, so an admin token
  (an admin agent) cannot self-grant money visibility;
* oracle safety: the billing denial is byte-identical to a missing project, and a
  non-manager's members-route 403 does not depend on the project existing;
* agent enrollment still cannot mint staff/manager;
* storage parity of the ``billing`` attribute, including legacy DynamoDB items.

The matrix cells for timers, hours, rates, money, approval and invites have no
routes yet. Their tasks (TIME, BILLING, ACCESS-11) gate them with
``require_project_billing`` / ``caller_has_project_billing``, which the test
route below exercises directly.

Runs on every backend in ``TEST_BACKENDS`` (Postgres + DynamoDB Local).
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import jsonify

from app import create_app, helpers
from app.config import TestConfig
from app.extensions import db
from app.schemas import EnrollmentIn, MemberIn
from tests.conftest import TEST_DB_URL, _create_dynamo_table, _dynamo_clients

ISSUER = "https://cognito-idp.test.amazonaws.com/us-east-1_ROLEPOOL"
JWKS_URI = ISSUER + "/.well-known/jwks.json"
AUDIENCE = "roles-client-id"
KID = "roles-key-1"
G_READ, G_WRITE, G_ADMIN = "spec-readers", "spec-writers", "spec-admins"
#: The human marker (``AUTH_GROUP_HUMAN`` default, 53e2f746). Billing needs it
#: (7dd9ba19), so every token below that stands for a person carries it; the
#: admin agent (``ADMIN``) does not.
G_HUMAN = "spec-humans"

GRANTOR = "grantor-sub"     # a human owner: global admin AND in BILLING_GRANTOR_SUBS
ADMIN = "admin-agent-sub"   # a global admin that is NOT a grantor (an admin agent)

_BACKENDS = [b.strip() for b in os.environ.get("TEST_BACKENDS", "postgres").split(",")
             if b.strip()]


# --------------------------------------------------------------------------- #
# Keys, tokens, app factory (mirrors tests/test_isolation.py)
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def jwks(rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    return {"keys": [k]}


@pytest.fixture(autouse=True)
def _patch_jwks(monkeypatch, jwks):
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: jwks)
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


def _tok(rsa_key, sub, groups):
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": sub, "client_id": AUDIENCE, "aud": AUDIENCE,
              "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
              "cognito:groups": list(groups)}
    t = jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": KID})
    return {"Authorization": f"Bearer {t}"}


def _register_probe(app):
    """A stand-in for a future money route: the ACCESS-11 enforcement hook."""
    def probe(slug):
        helpers.require_project_billing(slug)
        return jsonify({"ok": True})

    def probe_write(slug):
        helpers.require_project_billing(slug, "write")
        return jsonify({"ok": True})

    def predicate(slug):
        # 257ba424: through the client-read facade (the read gate, plus the
        # sanctioned project read), as any client-reachable route must; a
        # client 2xx with no scoped read is otherwise the backstop's 404.
        from app.scoped_reads import scoped_reads
        scoped_reads(slug).get_project()
        return jsonify({"billing": helpers.caller_has_project_billing(slug)})

    app.add_url_rule("/_t/billing/<slug>", "t_billing", probe)
    app.add_url_rule("/_t/billing-w/<slug>", "t_billing_w", probe_write, methods=["POST"])
    app.add_url_rule("/_t/has-billing/<slug>", "t_has_billing", predicate)


def _build(backend, *, enforced=True, cognito=True, api_keys=None):
    extra = {
        "COGNITO_ISSUER": ISSUER if cognito else None,
        "COGNITO_JWKS_URI": JWKS_URI if cognito else None,
        "COGNITO_AUDIENCE": [AUDIENCE] if cognito else [],
        "API_KEYS": list(api_keys or []),
        "PROJECT_ISOLATION_ENFORCED": enforced,
        # A grantor list without Cognito refuses to boot (app/_validate_config).
        "BILLING_GRANTOR_SUBS": frozenset({GRANTOR}) if cognito else frozenset(),
    }
    if backend == "postgres":
        cfg = type("_Cfg", (TestConfig,), {"STORAGE_BACKEND": "postgres",
                                           "SQLALCHEMY_DATABASE_URI": TEST_DB_URL, **extra})
        app = create_app(cfg)
        with app.app_context():
            db.drop_all()
            db.create_all()

        def _td():
            with app.app_context():
                db.drop_all()
        app._teardown = _td
    else:
        endpoint = os.environ.get("DYNAMODB_ENDPOINT_URL")
        if not endpoint:
            pytest.skip("DynamoDB Local not configured (set DYNAMODB_ENDPOINT_URL).")
        table = f"spec-roles-{uuid.uuid4().hex[:8]}"
        os.environ["DYNAMODB_TABLE"] = table
        client, _ = _dynamo_clients(endpoint, os.environ.get("AWS_REGION", "us-east-1"))
        _create_dynamo_table(client, table)
        cfg = type("_Cfg", (TestConfig,), {"STORAGE_BACKEND": "dynamodb",
                                           "SQLALCHEMY_DATABASE_URI": TEST_DB_URL, **extra})
        app = create_app(cfg)
        app._teardown = lambda: client.delete_table(TableName=table)
    app._backend = backend
    _register_probe(app)
    return app


@pytest.fixture(params=_BACKENDS)
def backend(request):
    return request.param


@pytest.fixture
def app_on(backend):
    app = _build(backend, enforced=True)
    yield app
    app._teardown()


@pytest.fixture
def app_off(backend):
    app = _build(backend, enforced=False)
    yield app
    app._teardown()


@pytest.fixture
def h(rsa_key):
    """Token headers by principal name. People carry the human marker; the
    ``*_agent`` entries are the SAME subs without it (an agent signed in to a
    membership that holds billing)."""
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "admin": _tok(rsa_key, ADMIN, [G_ADMIN]),
        "manager": _tok(rsa_key, "manager-sub", [G_WRITE, G_HUMAN]),
        "manager_ro": _tok(rsa_key, "manager-ro-sub", [G_READ, G_HUMAN]),
        "staff": _tok(rsa_key, "staff-sub", [G_WRITE, G_HUMAN]),
        "staff_billing": _tok(rsa_key, "staff-billing-sub", [G_WRITE, G_HUMAN]),
        "reader_billing": _tok(rsa_key, "reader-billing-sub",  # role reader
                               [G_WRITE, G_HUMAN]),
        "writer": _tok(rsa_key, "writer-sub", [G_WRITE, G_HUMAN]),
        "stranger": _tok(rsa_key, "stranger-sub", [G_WRITE, G_HUMAN]),
        "manager_agent": _tok(rsa_key, "manager-sub", [G_WRITE]),
        "staff_billing_agent": _tok(rsa_key, "staff-billing-sub", [G_WRITE]),
        "reader_billing_agent": _tok(rsa_key, "reader-billing-sub", [G_WRITE]),
    }


def _setup(c, h):
    """A project with one member per role, granted by the grantor. Returns slug."""
    slug = f"roles-{uuid.uuid4().hex[:8]}"
    r = c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    for sub, role, billing in [
        ("manager-sub", "manager", False), ("manager-ro-sub", "manager", False),
        ("staff-sub", "staff", False), ("staff-billing-sub", "staff", True),
        ("reader-billing-sub", "reader", True), ("writer-sub", "writer", False),
    ]:
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role, "billing": billing},
                   headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    return slug


def _member(c, h, slug, sub):
    rows = c.get(f"/api/v1/projects/{slug}/members", headers=h["grantor"]).get_json()
    return next((m for m in rows if m["principal_sub"] == sub), None)


# =========================================================================== #
# Matrix: staff and manager read/write like a writer, never admin.
# =========================================================================== #
@pytest.mark.parametrize("who", ["staff", "manager"])
def test_staff_and_manager_read_and_write_but_not_admin(app_on, h, who):
    c = app_on.test_client()
    slug = _setup(c, h)
    assert c.get(f"/api/v1/projects/{slug}/tasks", headers=h[who]).status_code == 200
    r = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "T"}, headers=h[who])
    assert r.status_code == 201, r.get_json()
    # A project-admin action stays forbidden.
    r = c.patch(f"/api/v1/projects/{slug}", json={"name": "X"}, headers=h[who])
    assert r.status_code == 403


def test_staff_on_another_project_is_a_non_member(app_on, h):
    c = app_on.test_client()
    _setup(c, h)
    other = f"roles-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": other, "name": "O"},
                  headers=h["grantor"]).status_code == 201
    assert c.get(f"/api/v1/projects/{other}/tasks", headers=h["staff"]).status_code == 404


# =========================================================================== #
# Billing: manager or explicit grant only; never a global admin.
# =========================================================================== #
@pytest.mark.parametrize("who,expected", [
    ("manager", True), ("manager_ro", True), ("staff_billing", True),
    ("reader_billing", True),
    ("staff", False), ("writer", False),
])
def test_billing_predicate_per_member(app_on, h, who, expected):
    c = app_on.test_client()
    slug = _setup(c, h)
    r = c.get(f"/_t/has-billing/{slug}", headers=h[who])
    assert r.status_code == 200 and r.get_json() == {"billing": expected}
    assert c.get(f"/_t/billing/{slug}", headers=h[who]).status_code == (200 if expected else 404)


def test_global_admin_with_no_membership_is_denied_billing(app_on, h):
    """The acceptance criterion's named test: admin bypass does NOT apply."""
    c = app_on.test_client()
    slug = _setup(c, h)
    c.delete(f"/api/v1/projects/{slug}/members/{GRANTOR}", headers=h["grantor"])
    for who in ("admin", "grantor"):
        assert c.get(f"/api/v1/projects/{slug}/tasks", headers=h[who]).status_code == 200
        assert c.get(f"/_t/has-billing/{slug}", headers=h[who]).get_json() == {"billing": False}
        assert c.get(f"/_t/billing/{slug}", headers=h[who]).status_code == 404


def test_global_admin_with_admin_membership_is_denied_billing(app_on, h):
    """The project creator holds an ``admin`` membership; that is not billing."""
    c = app_on.test_client()
    slug = _setup(c, h)
    assert _member(c, h, slug, GRANTOR)["role"] == "admin"
    assert c.get(f"/_t/billing/{slug}", headers=h["grantor"]).status_code == 404


@pytest.mark.parametrize("body", [{"role": "manager"}, {"role": "admin", "billing": True}])
def test_admin_agent_granted_billing_by_a_grantor_is_still_denied(app_on, h, rsa_key, body):
    """7dd9ba19 (human decision 2026-11-19): admin agents NEVER hold billing.

    Before it, an explicit grantor-made grant gave a global admin billing. Now
    the grant is stored but does nothing for a caller without the human marker;
    the same sub signed in as a person (with the marker) holds it."""
    c = app_on.test_client()
    slug = _setup(c, h)
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": ADMIN, **body}, headers=h["grantor"])
    assert r.status_code == 201, r.get_json()
    m = _member(c, h, slug, ADMIN)
    assert m["role"] == "manager" or m["billing"] is True  # the grant is stored
    assert c.get(f"/_t/has-billing/{slug}", headers=h["admin"]).get_json() == {"billing": False}
    assert c.get(f"/_t/billing/{slug}", headers=h["admin"]).status_code == 404
    assert c.post(f"/_t/billing-w/{slug}", headers=h["admin"]).status_code == 404
    human = _tok(rsa_key, ADMIN, [G_ADMIN, G_HUMAN])
    assert c.get(f"/_t/billing/{slug}", headers=human).status_code == 200
    assert c.post(f"/_t/billing-w/{slug}", headers=human).status_code == 200


@pytest.mark.parametrize("who", ["manager_agent", "staff_billing_agent", "reader_billing_agent"])
def test_billing_membership_without_the_human_marker_is_denied(app_on, h, who):
    """7dd9ba19: the stored membership holds billing, the token lacks
    ``spec-humans`` -> no billing, read or write, and the denial is the
    missing-project 404 byte for byte. Non-money reads are unaffected."""
    c = app_on.test_client()
    slug = _setup(c, h)
    ghost = "roles-" + "0" * 8
    assert c.get(f"/api/v1/projects/{slug}/tasks", headers=h[who]).status_code == 200
    assert c.get(f"/_t/has-billing/{slug}", headers=h[who]).get_json() == {"billing": False}
    missing = c.get(f"/_t/billing/{ghost}", headers=h[who])
    for denied in (c.get(f"/_t/billing/{slug}", headers=h[who]),
                   c.post(f"/_t/billing-w/{slug}", headers=h[who])):
        assert denied.status_code == missing.status_code == 404
        assert denied.get_data().replace(slug.encode(), b"S") == \
            missing.get_data().replace(ghost.encode(), b"S")


def test_billing_human_marker_colliding_with_a_permission_group_denies(app_on, h):
    """A misconfigured ``AUTH_GROUP_HUMAN`` that names a permission group would
    make every writer "human"; ``caller_is_human`` fails closed, so billing does too."""
    c = app_on.test_client()
    slug = _setup(c, h)
    assert c.get(f"/_t/billing/{slug}", headers=h["manager"]).status_code == 200
    app_on.config["AUTH_GROUP_HUMAN"] = G_WRITE
    try:
        for who in ("manager", "manager_agent", "staff_billing"):
            assert c.get(f"/_t/billing/{slug}", headers=h[who]).status_code == 404, who
    finally:
        app_on.config["AUTH_GROUP_HUMAN"] = G_HUMAN


def test_billing_human_marker_follows_auth_group_human(app_on, h, rsa_key):
    """The marker is the CONFIGURED group, not the literal ``spec-humans``."""
    c = app_on.test_client()
    slug = _setup(c, h)
    app_on.config["AUTH_GROUP_HUMAN"] = "lookhere-people"
    try:
        assert c.get(f"/_t/billing/{slug}", headers=h["manager"]).status_code == 404
        renamed = _tok(rsa_key, "manager-sub", [G_WRITE, "lookhere-people"])
        assert c.get(f"/_t/billing/{slug}", headers=renamed).status_code == 200
    finally:
        app_on.config["AUTH_GROUP_HUMAN"] = G_HUMAN


def test_billing_write_needs_role_write_too(app_on, h):
    """A reader holding an explicit billing grant may read money, never write it."""
    c = app_on.test_client()
    slug = _setup(c, h)
    assert c.get(f"/_t/billing/{slug}", headers=h["reader_billing"]).status_code == 200
    assert c.post(f"/_t/billing-w/{slug}", headers=h["reader_billing"]).status_code == 404
    assert c.post(f"/_t/billing-w/{slug}", headers=h["manager"]).status_code == 200
    # A manager whose GLOBAL groups grant only read is stopped by the global gate.
    assert c.post(f"/_t/billing-w/{slug}", headers=h["manager_ro"]).status_code == 403


def test_billing_is_enforced_even_when_isolation_is_off(app_off, h):
    c = app_off.test_client()
    slug = _setup(c, h)
    assert c.get(f"/_t/billing/{slug}", headers=h["stranger"]).status_code == 404
    assert c.get(f"/_t/billing/{slug}", headers=h["admin"]).status_code == 404
    assert c.get(f"/_t/billing/{slug}", headers=h["manager_agent"]).status_code == 404
    assert c.get(f"/_t/billing/{slug}", headers=h["manager"]).status_code == 200


def test_billing_denial_is_byte_identical_to_a_missing_project(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    ghost = "roles-" + "0" * 8
    denied = c.get(f"/_t/billing/{slug}", headers=h["admin"])
    missing = c.get(f"/_t/billing/{ghost}", headers=h["admin"])
    assert denied.status_code == missing.status_code == 404
    assert denied.get_data().replace(slug.encode(), b"S") == \
        missing.get_data().replace(ghost.encode(), b"S")
    # A write probe denies the same way, not with a 403 that would confirm the project.
    w = c.post(f"/_t/billing-w/{slug}", headers=h["staff"])
    assert w.status_code == 404
    assert w.get_data().replace(slug.encode(), b"S") == \
        missing.get_data().replace(ghost.encode(), b"S")


def test_billing_requires_a_token(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    assert c.get(f"/_t/billing/{slug}").status_code == 401


def test_api_keys_mode_has_no_identity_so_no_billing(backend):
    app = _build(backend, enforced=False, cognito=False, api_keys=["k1"])
    try:
        c = app.test_client()
        hk = {"Authorization": "Bearer k1"}
        assert c.post("/api/v1/projects", json={"slug": "ak", "name": "A"},
                      headers=hk).status_code == 201
        assert c.get("/_t/billing/ak", headers=hk).status_code == 404
        assert c.post("/_t/billing-w/ak", headers=hk).status_code == 404
        # And no manager/billing can be granted without an identity.
        r = c.post("/api/v1/projects/ak/members",
                   json={"principal_sub": "x", "role": "manager"}, headers=hk)
        assert r.status_code == 403
        r = c.post("/api/v1/projects/ak/members",
                   json={"principal_sub": "x", "role": "staff"}, headers=hk)
        assert r.status_code == 201
    finally:
        app._teardown()


def test_grantor_list_without_cognito_refuses_to_boot():
    class _Cfg(TestConfig):
        STORAGE_BACKEND = "postgres"
        SQLALCHEMY_DATABASE_URI = TEST_DB_URL
        BILLING_GRANTOR_SUBS = frozenset({"someone"})
    with pytest.raises(RuntimeError, match="BILLING_GRANTOR_SUBS"):
        create_app(_Cfg)


def test_open_local_mode_allows_billing_and_grants(backend):
    """No Cognito and no API_KEYS: the documented local-only mode, all open.
    ``caller_is_human`` is True there (no principal to tell apart), so the
    7dd9ba19 human requirement does not close local dev."""
    app = _build(backend, enforced=False, cognito=False)
    try:
        c = app.test_client()
        assert c.post("/api/v1/projects", json={"slug": "op", "name": "O"}).status_code == 201
        assert c.get("/_t/billing/op").status_code == 200
        r = c.post("/api/v1/projects/op/members",
                   json={"principal_sub": "x", "role": "manager", "billing": True})
        assert r.status_code == 201 and r.get_json()["billing"] is True
    finally:
        app._teardown()


# =========================================================================== #
# Grants: manager and billing need a billing grantor; admins alone cannot.
# =========================================================================== #
@pytest.mark.parametrize("body", [
    {"role": "manager"},
    {"role": "staff", "billing": True},
    {"role": "reader", "billing": True},
])
@pytest.mark.parametrize("target", ["other-sub", ADMIN])  # ADMIN = self-grant
def test_admin_who_is_not_a_grantor_cannot_grant_billing(app_on, h, body, target):
    c = app_on.test_client()
    slug = _setup(c, h)
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": target, **body}, headers=h["admin"])
    assert r.status_code == 403, r.get_json()
    assert "billing grantor" in r.get_json()["message"]
    assert _member(c, h, slug, target) is None


def test_admin_who_is_not_a_grantor_keeps_todays_powers(app_on, h):
    """reader/writer/admin/staff grants, demotion and removal are unchanged."""
    c = app_on.test_client()
    slug = _setup(c, h)
    for role in ("reader", "writer", "admin", "staff"):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": f"n-{role}", "role": role}, headers=h["admin"])
        assert r.status_code == 201, r.get_json()
        assert r.get_json()["billing"] is False
    # Demote a manager (a revocation needs no grantor) and remove another.
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "manager-sub", "role": "writer"}, headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["role"] == "writer"
    assert c.delete(f"/api/v1/projects/{slug}/members/manager-ro-sub",
                    headers=h["admin"]).status_code == 204
    assert c.get(f"/_t/billing/{slug}", headers=h["manager"]).status_code == 404


def test_repost_without_billing_keeps_the_grant(app_on, h):
    """7fed3218 (human decision 2026-11-19): an omitted ``billing`` keeps the
    stored value; only an explicit ``billing: false`` revokes it."""
    c = app_on.test_client()
    slug = _setup(c, h)
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "staff-billing-sub", "role": "staff"},
               headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["billing"] is True
    assert c.get(f"/_t/billing/{slug}", headers=h["staff_billing"]).status_code == 200
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "staff-billing-sub", "billing": False},
               headers=h["admin"])
    assert r.status_code == 200 and r.get_json()["billing"] is False
    assert r.get_json()["role"] == "staff"
    assert c.get(f"/_t/billing/{slug}", headers=h["staff_billing"]).status_code == 404


def test_post_updates_only_the_fields_sent(app_on, h):
    """7fed3218: role, principal_name and billing each keep their stored value
    when omitted; a null principal_name clears it."""
    c = app_on.test_client()
    slug = _setup(c, h)
    url = f"/api/v1/projects/{slug}/members"
    assert c.post(url, json={"principal_sub": "staff-billing-sub", "principal_name": "Sam"},
                  headers=h["grantor"]).status_code == 200
    m = _member(c, h, slug, "staff-billing-sub")
    assert (m["role"], m["billing"], m["principal_name"]) == ("staff", True, "Sam")
    r = c.post(url, json={"principal_sub": "staff-billing-sub", "role": "writer"},
               headers=h["grantor"])
    assert r.status_code == 200, r.get_json()
    assert (r.get_json()["role"], r.get_json()["billing"],
            r.get_json()["principal_name"]) == ("writer", True, "Sam")
    r = c.post(url, json={"principal_sub": "staff-billing-sub", "principal_name": None},
               headers=h["grantor"])
    assert r.status_code == 200
    assert (r.get_json()["role"], r.get_json()["billing"],
            r.get_json()["principal_name"]) == ("writer", True, None)
    # An empty update writes back what was read: nothing changes.
    r = c.post(url, json={"principal_sub": "staff-billing-sub"}, headers=h["grantor"])
    assert r.status_code == 200
    assert (r.get_json()["role"], r.get_json()["billing"]) == ("writer", True)


def test_create_still_needs_a_role_and_defaults_billing_false(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    url = f"/api/v1/projects/{slug}/members"
    r = c.post(url, json={"principal_sub": "new-sub"}, headers=h["grantor"])
    assert r.status_code == 422
    # The same body the schema gives for any other missing required field.
    missing_sub = c.post(url, json={"role": "staff"}, headers=h["grantor"])
    assert missing_sub.status_code == 422
    assert set(r.get_json()) == set(missing_sub.get_json())
    assert r.get_json()["errors"] == {"json": {"role": ["Missing data for required field."]}}
    assert _member(c, h, slug, "new-sub") is None
    r = c.post(url, json={"principal_sub": "new-sub", "role": "staff"}, headers=h["grantor"])
    assert r.status_code == 201
    assert r.get_json()["billing"] is False and r.get_json()["principal_name"] is None


def test_non_grantor_may_keep_but_never_grant_money(app_on, h):
    """Keeping a manager role or billing the stored membership already holds is
    not a grant, so a non-grantor admin may rename such a member or change
    their other fields; adding the manager role or billing is still 403."""
    c = app_on.test_client()
    slug = _setup(c, h)
    url = f"/api/v1/projects/{slug}/members"
    for sub in ("manager-sub", "staff-billing-sub"):
        r = c.post(url, json={"principal_sub": sub, "principal_name": "Renamed"},
                   headers=h["admin"])
        assert r.status_code == 200, r.get_json()
    m = _member(c, h, slug, "manager-sub")
    assert (m["role"], m["principal_name"]) == ("manager", "Renamed")
    assert _member(c, h, slug, "staff-billing-sub")["billing"] is True
    # Explicitly re-sending what is stored is not a grant either.
    assert c.post(url, json={"principal_sub": "staff-billing-sub", "billing": True},
                  headers=h["admin"]).status_code == 200
    # Granting is: billing onto a member without it, manager onto a non-manager.
    for body in ({"principal_sub": "staff-sub", "billing": True},
                 {"principal_sub": "staff-billing-sub", "role": "manager"},
                 {"principal_sub": "writer-sub", "role": "manager"}):
        r = c.post(url, json=body, headers=h["admin"])
        assert r.status_code == 403 and "billing grantor" in r.get_json()["message"]
    assert _member(c, h, slug, "staff-sub")["billing"] is False
    assert _member(c, h, slug, "staff-billing-sub")["role"] == "staff"
    assert _member(c, h, slug, "writer-sub")["role"] == "writer"


def test_manager_partial_update_of_plain_staff(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    url = f"/api/v1/projects/{slug}/members"
    r = c.post(url, json={"principal_sub": "staff-sub", "principal_name": "S"},
               headers=h["manager"])
    assert r.status_code == 200, r.get_json()
    assert (r.get_json()["role"], r.get_json()["billing"]) == ("staff", False)
    # Still nothing outside plain staff, omitted fields or not.
    for body in ({"principal_sub": "staff-billing-sub", "principal_name": "X"},
                 {"principal_sub": "writer-sub", "principal_name": "X"},
                 {"principal_sub": "staff-sub", "billing": True}):
        r = c.post(url, json=body, headers=h["manager"])
        assert r.status_code == 403, (body, r.get_json())
    # A create without a role is 422 for a manager too (managers list members).
    assert c.post(url, json={"principal_sub": "brand-new"},
                  headers=h["manager"]).status_code == 422
    assert _member(c, h, slug, "staff-billing-sub")["principal_name"] is None


def test_grantor_must_also_be_a_global_admin(backend, rsa_key):
    """BILLING_GRANTOR_SUBS adds a requirement; it never replaces the admin gate."""
    app = _build(backend)
    try:
        c = app.test_client()
        admin = _tok(rsa_key, GRANTOR, [G_ADMIN])
        assert c.post("/api/v1/projects", json={"slug": "gg", "name": "G"},
                      headers=admin).status_code == 201
        demoted = _tok(rsa_key, GRANTOR, [G_WRITE])
        c.delete(f"/api/v1/projects/gg/members/{GRANTOR}", headers=admin)
        r = c.post("/api/v1/projects/gg/members",
                   json={"principal_sub": "x", "role": "manager"}, headers=demoted)
        assert r.status_code == 403
    finally:
        app._teardown()


# =========================================================================== #
# Managers manage staff members of their projects only.
# =========================================================================== #
def test_manager_can_list_add_update_and_remove_staff(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    base = f"/api/v1/projects/{slug}/members"
    assert c.get(base, headers=h["manager"]).status_code == 200
    r = c.post(base, json={"principal_sub": "new-staff", "role": "staff"}, headers=h["manager"])
    assert r.status_code == 201, r.get_json()
    r = c.post(base, json={"principal_sub": "new-staff", "principal_name": "N", "role": "staff"},
               headers=h["manager"])
    assert r.status_code == 200 and r.get_json()["principal_name"] == "N"
    assert c.delete(f"{base}/new-staff", headers=h["manager"]).status_code == 204
    assert c.delete(f"{base}/never-there", headers=h["manager"]).status_code == 204


@pytest.mark.parametrize("body", [
    {"principal_sub": "n", "role": "reader"},
    {"principal_sub": "n", "role": "writer"},
    {"principal_sub": "n", "role": "admin"},
    {"principal_sub": "n", "role": "manager"},
    {"principal_sub": "n", "role": "staff", "billing": True},
    {"principal_sub": "manager-sub", "role": "staff", "billing": True},  # self-grant
    {"principal_sub": "writer-sub", "role": "staff"},          # touches a non-staff member
    {"principal_sub": "staff-billing-sub", "role": "staff"},   # strips another's billing
    {"principal_sub": "manager-ro-sub", "role": "staff"},      # demotes a peer
    {"principal_sub": GRANTOR, "role": "staff"},               # demotes the admin
])
def test_manager_cannot_step_outside_plain_staff(app_on, h, body):
    c = app_on.test_client()
    slug = _setup(c, h)
    before = _member(c, h, slug, body["principal_sub"])
    r = c.post(f"/api/v1/projects/{slug}/members", json=body, headers=h["manager"])
    assert r.status_code == 403, r.get_json()
    assert _member(c, h, slug, body["principal_sub"]) == before


@pytest.mark.parametrize("target", ["writer-sub", "staff-billing-sub", "manager-ro-sub",
                                    "manager-sub", GRANTOR])
def test_manager_cannot_remove_non_staff(app_on, h, target):
    c = app_on.test_client()
    slug = _setup(c, h)
    r = c.delete(f"/api/v1/projects/{slug}/members/{target}", headers=h["manager"])
    assert r.status_code == 403
    assert _member(c, h, slug, target) is not None


@pytest.mark.parametrize("who", ["staff", "staff_billing", "writer", "stranger", "manager_ro"])
def test_non_managers_get_todays_403_on_members(app_on, h, who):
    """A non-admin without a manager role (or whose groups lack write) is 403,
    the same body as before ACCESS-4."""
    c = app_on.test_client()
    slug = _setup(c, h)
    # The exact body require_api_key(required="admin") produced before ACCESS-4.
    expected = c.post("/api/v1/projects", json={"slug": "never", "name": "N"},
                      headers=h["staff"])
    assert expected.status_code == 403
    for r in (c.get(f"/api/v1/projects/{slug}/members", headers=h[who]),
              c.post(f"/api/v1/projects/{slug}/members",
                     json={"principal_sub": "z", "role": "staff"}, headers=h[who]),
              c.delete(f"/api/v1/projects/{slug}/members/staff-sub", headers=h[who])):
        assert r.status_code == 403
        assert r.get_data() == expected.get_data()


def test_manager_has_no_power_over_another_project_and_no_oracle(app_on, h):
    c = app_on.test_client()
    _setup(c, h)
    other = f"roles-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": other, "name": "O"},
                  headers=h["grantor"]).status_code == 201
    exists = c.get(f"/api/v1/projects/{other}/members", headers=h["manager"])
    ghost = c.get("/api/v1/projects/roles-00000000/members", headers=h["manager"])
    assert exists.status_code == ghost.status_code == 403
    assert exists.get_data() == ghost.get_data()
    r = c.post(f"/api/v1/projects/{other}/members",
               json={"principal_sub": "z", "role": "staff"}, headers=h["manager"])
    assert r.status_code == 403


@pytest.mark.parametrize("evil", [
    "x new_role=manager new_billing=True",
    "x\nmember_change action=upsert new_role=manager new_billing=True",
])
def test_member_change_audit_line_cannot_be_forged(app_on, h, caplog, evil):
    c = app_on.test_client()
    slug = _setup(c, h)
    caplog.clear()
    with caplog.at_level("INFO"):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": evil, "role": "staff"}, headers=h["manager"])
    assert r.status_code == 201, r.get_json()
    lines = [rec.getMessage() for rec in caplog.records
             if rec.getMessage().startswith("member_change")]
    assert len(lines) == 1
    line = lines[0]
    assert "\n" not in line                       # no second physical line
    rec = json.loads(line[len("member_change "):])
    assert rec["target"] == evil                  # the value stays a value
    assert rec["new_role"] == "staff" and rec["new_billing"] is False
    assert rec["caller"] == "manager-sub" and rec["scope"] == "manager"


def test_principal_sub_is_length_bounded(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    for bad in ("", "s" * 129):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": bad, "role": "staff"}, headers=h["grantor"])
        assert r.status_code == 422


# =========================================================================== #
# Agents, schemas, storage parity.
# =========================================================================== #
@pytest.mark.parametrize("role", ["staff", "manager"])
def test_agent_enrollment_cannot_mint_lookhere_roles(role):
    errs = EnrollmentIn().validate({"project_slug": "p", "agent_name": "a", "role": role})
    assert "role" in errs


def test_member_schema_accepts_new_roles_and_leaves_omitted_fields_out():
    """7fed3218: the schema fills in nothing, so the route can tell an
    omitted field (keep the stored value) from a sent one."""
    for role in ("reader", "writer", "admin", "staff", "manager"):
        assert MemberIn().load({"principal_sub": "s", "role": role}) == {
            "principal_sub": "s", "role": role}
    assert MemberIn().load({"principal_sub": "s"}) == {"principal_sub": "s"}
    assert "role" in MemberIn().validate({"principal_sub": "s", "role": "owner"})


def test_billing_roundtrips_in_storage(app_on):
    with app_on.app_context():
        st = app_on.storage
        st.create_project({"slug": "rt", "name": "R"})
        m = st.add_member("rt", "s1", None, "staff", billing=True)
        assert m.billing is True and st.get_membership("rt", "s1").billing is True
        st.add_member("rt", "s1", None, "staff")  # full replace: billing omitted -> False
        assert st.get_membership("rt", "s1").billing is False
        assert all(x.billing is False for x in st.list_projects_for_principal("s1"))
        # The principal index (DynamoDB GSI6) must carry billing too, or the two
        # backends would disagree on this read.
        st.add_member("rt", "s3", None, "reader", billing=True)
        assert [x.billing for x in st.list_projects_for_principal("s3")] == [True]
        st.add_member("rt", "s2", None, "manager")
        assert helpers.member_has_billing(st.get_membership("rt", "s2")) is True
        assert helpers.member_has_billing(st.get_membership("rt", "s1")) is False
        assert helpers.member_has_billing(None) is False


def test_creator_admin_membership_has_no_billing(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    m = _member(c, h, slug, GRANTOR)
    assert m["role"] == "admin" and m["billing"] is False


def test_legacy_dynamo_member_item_without_billing_reads_false(app_on):
    if app_on._backend != "dynamodb":
        pytest.skip("DynamoDB-specific legacy-item shape")
    from app.storage import keys as K
    with app_on.app_context():
        st = app_on.storage
        st.create_project({"slug": "lg", "name": "L"})
        st.table.put_item(Item={
            "PK": K.pk("lg"), "SK": K.member_sk("old"), "type": "member",
            "project_slug": "lg", "principal_sub": "old", "principal_name": None,
            "role": "manager", "created_at": "2026-01-01T00:00:00+00:00",
            "GSI6PK": K.gsi6_member_pk("old"), "GSI6SK": K.gsi6_sk("lg"),
        })
        m = st.get_membership("lg", "old")
        assert m.billing is False and helpers.member_has_billing(m) is True


# =========================================================================== #
# 2484f2cf: a grant that lands between the route's read and its write is never
# overwritten. The race is injected deterministically: the storage write is
# wrapped so the "concurrent" grant commits just before it runs.
# =========================================================================== #
def _inject_before(monkeypatch, app, method, change):
    real = getattr(app.storage, method)
    fired = []

    def wrapped(*a, **kw):
        if not fired:  # the injected change itself goes straight through
            fired.append(True)
            change(app.storage)
        return real(*a, **kw)

    monkeypatch.setattr(app.storage, method, wrapped)


@pytest.mark.parametrize("who,body", [
    ("manager", {"principal_sub": "staff-sub", "principal_name": "S", "role": "staff"}),
    ("admin", {"principal_sub": "staff-sub", "role": "writer"}),
])
def test_post_racing_a_grant_is_409_and_the_grant_survives(app_on, h, monkeypatch, who, body):
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "add_member",
                   lambda s: s.add_member(slug, "staff-sub", None, "staff", billing=True))
    r = c.post(f"/api/v1/projects/{slug}/members", json=body, headers=h[who])
    assert r.status_code == 409, r.get_json()
    monkeypatch.undo()
    m = _member(c, h, slug, "staff-sub")
    assert (m["role"], m["billing"]) == ("staff", True)


@pytest.mark.parametrize("body", [
    {"principal_sub": "staff-billing-sub", "principal_name": "Renamed"},
    {"principal_sub": "staff-billing-sub", "role": "writer"},
])
def test_partial_update_racing_a_revoke_is_409_and_never_regrants(app_on, h, monkeypatch, body):
    """7fed3218 + 2484f2cf: an omitted billing is taken from the READ, so a
    revoke that lands between the read and the write must not be undone by
    writing the stale ``billing: true`` back: the CAS refuses it (409)."""
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "add_member",
                   lambda s: s.add_member(slug, "staff-billing-sub", None, "staff",
                                          billing=False))
    r = c.post(f"/api/v1/projects/{slug}/members", json=body, headers=h["grantor"])
    assert r.status_code == 409, r.get_json()
    monkeypatch.undo()
    m = _member(c, h, slug, "staff-billing-sub")
    assert (m["role"], m["billing"], m["principal_name"]) == ("staff", False, None)


@pytest.mark.parametrize("who", ["grantor", "admin"])
@pytest.mark.parametrize("race", ["revoke", "remove"])
def test_partial_update_racing_a_revoke_or_removal_by_any_admin(app_on, h, monkeypatch,
                                                                who, race):
    """The same race with a NON-grantor admin, and with a DELETE: 409, never a
    re-grant and never a re-created member (security P2-3, reliability P2-3)."""
    c = app_on.test_client()
    slug = _setup(c, h)
    if race == "revoke":
        change = lambda s: s.add_member(slug, "staff-billing-sub", None, "staff",  # noqa: E731
                                        billing=False)
    else:
        change = lambda s: s.remove_member(slug, "staff-billing-sub")  # noqa: E731
    _inject_before(monkeypatch, app_on, "add_member", change)
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "staff-billing-sub", "principal_name": "N"},
               headers=h[who])
    assert r.status_code == 409, r.get_json()
    monkeypatch.undo()
    m = _member(c, h, slug, "staff-billing-sub")
    if race == "revoke":
        assert (m["billing"], m["principal_name"]) == (False, None)
    else:
        assert m is None


def test_dynamo_membership_read_is_strongly_consistent(app_on):
    """data-reviewer P1: the route decides 422/403/200 from this read, so on
    DynamoDB it must be a ConsistentRead (Local is always consistent, so the
    flag itself is pinned here)."""
    if app_on._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres reads committed data.")
    st = app_on.storage
    seen = []
    real = st._get

    def spy(pk, sk, *a, **kw):
        seen.append((sk, kw.get("consistent", a[0] if a else False)))
        return real(pk, sk, *a, **kw)

    with app_on.app_context():
        st.create_project({"slug": "cr", "name": "C"})
        st.add_member("cr", "s1", None, "staff")
        import unittest.mock as um
        with um.patch.object(st, "_get", spy):
            assert st.get_membership("cr", "s1").role == "staff"
    from app.storage import keys as K
    assert (K.member_sk("s1"), True) in seen


def test_manager_post_racing_a_create_is_409(app_on, h, monkeypatch):
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "add_member",
                   lambda s: s.add_member(slug, "fresh-sub", None, "manager"))
    r = c.post(f"/api/v1/projects/{slug}/members",
               json={"principal_sub": "fresh-sub", "role": "staff"}, headers=h["manager"])
    assert r.status_code == 409, r.get_json()
    monkeypatch.undo()
    assert _member(c, h, slug, "fresh-sub")["role"] == "manager"


def test_manager_delete_racing_a_promotion_is_409_and_keeps_the_member(app_on, h, monkeypatch):
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "remove_member",
                   lambda s: s.add_member(slug, "staff-sub", None, "manager"))
    r = c.delete(f"/api/v1/projects/{slug}/members/staff-sub", headers=h["manager"])
    assert r.status_code == 409, r.get_json()
    monkeypatch.undo()
    assert _member(c, h, slug, "staff-sub")["role"] == "manager"


def test_admin_delete_stays_unconditional(app_on, h, monkeypatch):
    """An admin may remove any member whatever its state, so its DELETE has no
    read-dependent decision to protect and is not made conditional."""
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "remove_member",
                   lambda s: s.add_member(slug, "staff-sub", None, "staff", billing=True))
    assert c.delete(f"/api/v1/projects/{slug}/members/staff-sub",
                    headers=h["admin"]).status_code == 204
    monkeypatch.undo()
    assert _member(c, h, slug, "staff-sub") is None


def test_admin_delete_of_a_member_read_as_absent_is_a_no_op(app_on, h, monkeypatch):
    """Read as absent, then created concurrently: the admin's DELETE is the 204
    no-op at its read and never removes a member it did not see."""
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "remove_member",
                   lambda s: s.add_member(slug, "late-sub", None, "staff", billing=True))
    assert c.delete(f"/api/v1/projects/{slug}/members/late-sub",
                    headers=h["admin"]).status_code == 204
    monkeypatch.undo()
    assert _member(c, h, slug, "late-sub")["billing"] is True


def test_a_lost_race_is_logged_as_a_warning(app_on, h, monkeypatch, caplog):
    c = app_on.test_client()
    slug = _setup(c, h)
    _inject_before(monkeypatch, app_on, "add_member",
                   lambda s: s.add_member(slug, "staff-sub", None, "staff", billing=True))
    caplog.clear()  # drop _setup's own audit lines
    with caplog.at_level(logging.INFO):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": "staff-sub", "role": "staff"}, headers=h["manager"])
    assert r.status_code == 409
    hits = [rec for rec in caplog.records
            if rec.getMessage().startswith("member_change ")
            and '"action": "upsert_conflict"' in rec.getMessage()]
    assert len(hits) == 1 and hits[0].levelno == logging.WARNING
    assert not [rec for rec in caplog.records if '"action": "upsert"' in rec.getMessage()]
