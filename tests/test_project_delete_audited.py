"""c3cd9384 (human decision 2026-11-20): deleting a project that has audit-log
entries needs a HUMAN caller (``spec-humans``) with billing on that project.

Real JWTs, both backends (``TEST_BACKENDS``), isolation on and off. Admin
agents and admins without billing get 403 with a fixed message and the
project, its tasks and its audit entries are kept. A project without audit
entries is deleted by any project admin, as before.
"""
from __future__ import annotations

import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import helpers
from app.storage import audit as AU
from tests.test_audit_log import _audited_project_change, _entry, _list
from tests.test_membership_roles import (
    G_ADMIN, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok,
)

G_HUMAN = "spec-humans"

HUMAN_BILLING, HUMAN_NO_BILLING, AGENT_BILLING, MANAGER = (
    str(uuid.uuid4()) for _ in range(4))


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
        # Creates projects (admin member); grants memberships.
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        # A human global admin with an admin membership that holds billing.
        "human_billing": _tok(rsa_key, HUMAN_BILLING, [G_ADMIN, G_HUMAN]),
        # A human global admin with an admin membership WITHOUT billing.
        "human_no_billing": _tok(rsa_key, HUMAN_NO_BILLING, [G_ADMIN, G_HUMAN]),
        # A human global admin with no membership at all.
        "human_outsider": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN, G_HUMAN]),
        # An admin AGENT whose admin membership even carries billing.
        "agent_billing": _tok(rsa_key, AGENT_BILLING, [G_ADMIN]),
        # A human manager (holds billing) whose groups grant only write: not a
        # project admin, so the admin gate refuses before billing matters.
        "manager": _tok(rsa_key, MANAGER, [G_WRITE, G_HUMAN]),
    }


@pytest.fixture(params=[(b, enf) for b in _BACKENDS for enf in (True, False)],
                ids=lambda p: f"{p[0]}-{'iso' if p[1] else 'open'}")
def tapp(request):
    backend, enforced = request.param
    a = _build(backend, enforced=enforced)
    a._backend = backend
    yield a
    a._teardown()


@pytest.fixture
def c(tapp):
    return tapp.test_client()


def _project(c, h, *, audited: bool, tapp=None):
    slug = f"del-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "D"},
                  headers=h["grantor"]).status_code == 201
    for sub, role, billing in ((HUMAN_BILLING, "admin", True),
                               (HUMAN_NO_BILLING, "admin", False),
                               (AGENT_BILLING, "admin", True),
                               (MANAGER, "manager", False)):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role, "billing": billing},
                   headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    assert c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "t"},
                  headers=h["grantor"]).status_code == 201
    ent = None
    if audited:
        ent = str(uuid.uuid4())
        _audited_project_change(tapp, slug, [_entry(entity_id=ent)])
    return slug, ent


@pytest.mark.parametrize("who", ["human_no_billing", "human_outsider",
                                 "agent_billing", "grantor"])
def test_audited_project_delete_is_refused_without_human_billing(tapp, c, h, who):
    slug, ent = _project(c, h, audited=True, tapp=tapp)
    r = c.delete(f"/api/v1/projects/{slug}", headers=h[who])
    assert r.status_code == 403, r.get_json()
    assert r.get_json()["message"] == AU.AUDITED_PROJECT_DELETE_MSG
    assert c.get(f"/api/v1/projects/{slug}", headers=h["grantor"]).status_code == 200
    assert len(c.get(f"/api/v1/projects/{slug}/tasks",
                     headers=h["grantor"]).get_json()) == 1
    assert len(_list(tapp, project=slug, entity_type="rate", entity_id=ent)) == 1


def test_audited_project_delete_by_a_manager_is_still_the_admin_gate(tapp, c, h):
    """A manager holds billing but is not a project admin: the existing admin
    gate answers first (403 or the missing-project 404), never 204."""
    slug, _ = _project(c, h, audited=True, tapp=tapp)
    r = c.delete(f"/api/v1/projects/{slug}", headers=h["manager"])
    assert r.status_code in (403, 404)
    assert c.get(f"/api/v1/projects/{slug}", headers=h["grantor"]).status_code == 200


def test_audited_project_delete_by_a_human_with_billing_succeeds(tapp, c, h):
    slug, _ = _project(c, h, audited=True, tapp=tapp)
    assert c.delete(f"/api/v1/projects/{slug}", headers=h["human_billing"]).status_code == 204
    assert c.get(f"/api/v1/projects/{slug}", headers=h["grantor"]).status_code == 404


@pytest.mark.parametrize("who", ["agent_billing", "human_no_billing", "grantor"])
def test_unaudited_project_delete_is_unchanged(tapp, c, h, who):
    slug, _ = _project(c, h, audited=False, tapp=tapp)
    assert c.delete(f"/api/v1/projects/{slug}", headers=h[who]).status_code == 204
    assert c.get(f"/api/v1/projects/{slug}", headers=h["grantor"]).status_code == 404
