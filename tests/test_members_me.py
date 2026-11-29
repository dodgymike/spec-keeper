"""GET /projects/<slug>/members/me: the verified caller's own membership (bfe9-members-me).

Runs on every backend in ``TEST_BACKENDS``; reuses the Cognito/isolation fakes of
``tests/test_membership_roles.py``."""
from __future__ import annotations

import uuid
from datetime import datetime

import pytest

from tests.test_membership_roles import (  # noqa: F401  (fixtures)
    ADMIN, G_ADMIN, G_READ, G_WRITE, GRANTOR, _build, _patch_jwks, _setup, _tok,
    backend, h, jwks, rsa_key,
)

ISSUER_CLIENT_GROUP = "spec-clients"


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


def _me(c, slug, headers=None):
    return c.get(f"/api/v1/projects/{slug}/members/me", headers=headers or {})


@pytest.mark.parametrize("who,role,perms,billing", [
    ("manager", "manager", ["read", "write"], False),
    ("staff", "staff", ["read", "write"], False),
    ("staff_billing", "staff", ["read", "write"], True),
    ("writer", "writer", ["read", "write"], False),
])
def test_member_gets_role_and_effective_permissions(app_on, h, who, role, perms, billing):
    c = app_on.test_client()
    slug = _setup(c, h)
    r = _me(c, slug, h[who])
    assert r.status_code == 200, r.get_json()
    b = r.get_json()
    assert (b["role"], b["effective_permissions"], b["billing"]) == (role, perms, billing)
    assert b["project_slug"] == slug and b["global_admin"] is False
    assert b["isolation_enforced"] is True and b["created_at"]
    assert datetime.fromisoformat(b["created_at"]).tzinfo is not None


def test_reader_and_admin_roles(app_on, h, rsa_key):
    c = app_on.test_client()
    slug = _setup(c, h)
    for sub, role, groups, perms in [
        ("rd-sub", "reader", [G_READ], ["read"]),
        ("ad-sub", "admin", [G_WRITE], ["read", "write"]),  # intersect: token only writes
    ]:
        assert c.post(f"/api/v1/projects/{slug}/members",
                      json={"principal_sub": sub, "role": role},
                      headers=h["grantor"]).status_code == 201
        b = _me(c, slug, _tok(rsa_key, sub, groups)).get_json()
        assert b["role"] == role and b["effective_permissions"] == perms
    # reader membership under a writer token: role limits it to read.
    c.post(f"/api/v1/projects/{slug}/members",
           json={"principal_sub": "rw-sub", "role": "reader"}, headers=h["grantor"])
    assert _me(c, slug, _tok(rsa_key, "rw-sub", [G_WRITE])).get_json()[
        "effective_permissions"] == ["read"]


def test_non_member_404_is_byte_identical_to_missing_project(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    ghost = "roles-" + "0" * 8
    denied = _me(c, slug, h["stranger"])
    missing = _me(c, ghost, h["stranger"])
    proj = c.get(f"/api/v1/projects/{slug}", headers=h["stranger"])
    proj_missing = c.get(f"/api/v1/projects/{ghost}", headers=h["stranger"])
    assert denied.status_code == missing.status_code == proj.status_code == 404
    norm = lambda r, s: r.data.replace(s.encode(), b"S")  # noqa: E731
    assert norm(denied, slug) == norm(missing, ghost) == norm(proj, slug) == norm(proj_missing, ghost)


def test_byte_identity_isolation_off_and_global_admin(app_off, h):
    c = app_off.test_client()
    slug = _setup(c, h)
    ghost = "roles-" + "1" * 8
    norm = lambda r, s: r.data.replace(s.encode(), b"S")  # noqa: E731
    for who in ("stranger", "admin"):
        denied, missing = _me(c, slug, h[who]), _me(c, ghost, h[who])
        assert denied.status_code == missing.status_code == 404
        assert norm(denied, slug) == norm(missing, ghost)


def test_global_admin_missing_project_byte_identical(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    ghost = "roles-" + "2" * 8
    denied, missing = _me(c, slug, h["admin"]), _me(c, ghost, h["admin"])
    assert denied.status_code == missing.status_code == 404
    assert denied.data.replace(slug.encode(), b"S") == missing.data.replace(ghost.encode(), b"S")


def test_effective_project_permissions_client_is_empty(app_on, rsa_key):
    import types
    from flask import g
    from app.helpers import effective_project_permissions
    with app_on.test_request_context():
        g.cognito_claims = {"sub": "x", "cognito:groups": [G_WRITE, ISSUER_CLIENT_GROUP]}
        assert effective_project_permissions(types.SimpleNamespace(role="staff")) == frozenset()
        g.cognito_claims = {"sub": "x", "cognito:groups": [G_WRITE]}
        assert effective_project_permissions(types.SimpleNamespace(role="reader")) == {"read"}


def test_member_of_other_project_only_is_404_with_isolation_on(app_on, h):
    c = app_on.test_client()
    _setup(c, h)
    other = f"roles-{uuid.uuid4().hex[:8]}"
    c.post("/api/v1/projects", json={"slug": other, "name": "O"}, headers=h["grantor"])
    assert _me(c, other, h["staff"]).status_code == 404


def test_global_admin_non_member_is_404_though_project_get_is_200(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    assert c.get(f"/api/v1/projects/{slug}", headers=h["admin"]).status_code == 200
    assert _me(c, slug, h["admin"]).status_code == 404


def test_global_admin_member_reports_role_and_global_admin(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    b = _me(c, slug, h["grantor"]).get_json()  # project creator: admin membership
    assert b["role"] == "admin" and b["global_admin"] is True
    assert b["effective_permissions"] == ["admin", "read", "write"]


def test_isolation_off_member_still_gets_role_with_global_grant(app_off, h, rsa_key):
    c = app_off.test_client()
    slug = _setup(c, h)
    c.post(f"/api/v1/projects/{slug}/members",
           json={"principal_sub": "rd2", "role": "reader"}, headers=h["grantor"])
    b = _me(c, slug, _tok(rsa_key, "rd2", [G_WRITE])).get_json()
    assert b["role"] == "reader" and b["isolation_enforced"] is False
    assert b["effective_permissions"] == ["read", "write"]  # the global grant only
    assert _me(c, slug, h["stranger"]).status_code == 404  # still no membership


def test_client_token_gets_unknown_url_404(app_on, h, rsa_key):
    c = app_on.test_client()
    slug = _setup(c, h)
    r = _me(c, slug, _tok(rsa_key, "staff-sub", [G_WRITE, ISSUER_CLIENT_GROUP]))
    assert r.status_code == 404 and r.get_json() == {"code": 404, "status": "Not Found"}


def test_missing_token_is_401(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    assert _me(c, slug).status_code == 401


def test_no_identity_modes_are_404(backend):
    for kw in ({"cognito": False}, {"cognito": False, "api_keys": ["k1"]}):
        app = _build(backend, enforced=False, **kw)
        try:
            c = app.test_client()
            hd = {"Authorization": "Bearer k1"} if kw.get("api_keys") else {}
            assert c.post("/api/v1/projects", json={"slug": "pa", "name": "P"},
                          headers=hd).status_code == 201
            assert _me(c, "pa", hd).status_code == 404
        finally:
            app._teardown()


def test_delete_members_me_still_routes_to_member_item(app_on, h):
    """A GET-only static /me rule must not turn DELETE /members/me into a 405:
    it is the idempotent member removal for a sub literally named 'me' (204)."""
    c = app_on.test_client()
    slug = _setup(c, h)
    assert c.delete(f"/api/v1/projects/{slug}/members/me",
                    headers=h["grantor"]).status_code == 204
    # Other methods on /me / other subs are unchanged: no GET item route.
    assert c.get(f"/api/v1/projects/{slug}/members/someone-else",
                 headers=h["grantor"]).status_code == 405
    assert c.post(f"/api/v1/projects/{slug}/members/me",
                  headers=h["grantor"]).status_code == 405


def test_read_only_no_member_change_logged(app_on, h, caplog):
    c = app_on.test_client()
    slug = _setup(c, h)
    caplog.clear()
    with caplog.at_level("INFO"):
        _me(c, slug, h["staff"])
    assert "member_change" not in caplog.text


def test_openapi_lists_route_and_schema(app_on):
    spec = app_on.test_client().get("/openapi.json").get_json()
    op = spec["paths"]["/api/v1/projects/{slug}/members/me"]["get"]
    ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/MemberSelfOut")
    props = spec["components"]["schemas"]["MemberSelfOut"]["properties"]
    assert {"role", "global_admin", "isolation_enforced", "effective_permissions"} <= set(props)
    assert "404" in op["responses"]


def test_member_token_without_read_group_is_403(app_on, h, rsa_key):
    c = app_on.test_client()
    slug = _setup(c, h)
    c.post(f"/api/v1/projects/{slug}/members",
           json={"principal_sub": "nogrp", "role": "staff"}, headers=h["grantor"])
    assert _me(c, slug, _tok(rsa_key, "nogrp", [])).status_code == 403


def test_read_only_writes_no_event(app_on, h):
    c = app_on.test_client()
    slug = _setup(c, h)
    ev = lambda: c.get(f"/api/v1/projects/{slug}/events", headers=h["grantor"])  # noqa: E731
    before = ev()
    assert before.status_code == 200, before.data
    for who in ("staff", "stranger"):
        _me(c, slug, h[who])
    assert ev().get_json() == before.get_json()
