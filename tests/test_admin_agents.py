"""Admin AGENT inventory tests (AUTH-11): GET /api/v1/admin/agents.

The endpoint is the server-authoritative agent inventory: pool users on the
agent domain (ENROLL_AGENT_DOMAIN), LEFT-JOINed to the agent-enrollments table.
Cognito + the enrollments table are faked in-memory (monkeypatched into
``admin._cognito_client`` / ``admin._enrollments_table``) so no AWS is required.
Authz reuses the in-process RSA/JWKS harness (mirrors test_admin_users).
"""
from __future__ import annotations

import datetime as dt
import time

import jwt
import pytest
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa

from app import create_app, helpers
from app.blueprints import admin as admin_bp
from app.blueprints import enroll as enroll_bp
from app.config import TestConfig
from app.extensions import db
from tests.conftest import TEST_DB_URL

POOL_ID = "us-east-1_TESTPOOL"
DOMAIN = "agents.spec-server.internal"


class FakeCognito:
    """In-memory stand-in for boto3 cognito-idp (subset used by the agent list)."""

    def __init__(self):
        self.users: dict[str, dict] = {}

    def add_user(self, username, *, email=None, groups=(), enabled=True):
        attrs = {}
        if email is not None:
            attrs["email"] = email
        self.users[username] = {
            "attributes": attrs, "enabled": enabled, "groups": set(groups),
            "created": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        }

    def _u(self, username):
        if username not in self.users:
            raise ClientError(
                {"Error": {"Code": "UserNotFoundException", "Message": "no"}}, "AdminGetUser"
            )
        return self.users[username]

    def _attr_list(self, u):
        return [{"Name": k, "Value": v} for k, v in u["attributes"].items()]

    def list_users(self, UserPoolId, Limit=None, PaginationToken=None):
        return {"Users": [
            {"Username": name, "Enabled": u["enabled"],
             "Attributes": self._attr_list(u), "UserCreateDate": u["created"]}
            for name, u in self.users.items()
        ]}

    def admin_list_groups_for_user(self, UserPoolId, Username, Limit=None, NextToken=None):
        return {"Groups": [{"GroupName": g} for g in sorted(self._u(Username)["groups"])]}


class FakeEnrollTable:
    """In-memory stand-in for the enrollments DynamoDB Table (scan-only here)."""

    def __init__(self, items=None):
        self.items = list(items or [])

    def scan(self, ExclusiveStartKey=None):
        return {"Items": list(self.items)}


@pytest.fixture
def fake_cognito(monkeypatch):
    fake = FakeCognito()
    monkeypatch.setattr(admin_bp, "_cognito_client", lambda cfg: fake)
    return fake


def _app(**overrides):
    class _Cfg(TestConfig):
        SQLALCHEMY_DATABASE_URI = TEST_DB_URL
    for k, v in overrides.items():
        setattr(_Cfg, k, v)
    app = create_app(_Cfg)
    with app.app_context():
        db.create_all()
    return app


def _prov_username(app, agent_name, project_slug):
    with app.app_context():
        return enroll_bp._provisioned_username(
            app.config, agent_name=agent_name, project_slug=project_slug
        )


# --------------------------------------------------------------------------- #
# Behaviour (auth off)
# --------------------------------------------------------------------------- #
def test_unconfigured_pool_returns_501():
    app = _app()  # no COGNITO_USER_POOL_ID
    assert app.test_client().get("/api/v1/admin/agents").status_code == 501


def test_lists_only_agents_not_humans(fake_cognito):
    fake_cognito.add_user("bot.demo.abcd@" + DOMAIN, email="bot.demo.abcd@" + DOMAIN,
                          groups=["spec-writers"])
    fake_cognito.add_user("alice@gmail.com", email="alice@gmail.com", groups=["spec-admins"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    body = app.test_client().get("/api/v1/admin/agents").get_json()
    assert [a["username"] for a in body] == ["bot.demo.abcd@" + DOMAIN]
    a = body[0]
    assert a["slug"] == "bot.demo.abcd"
    assert a["enabled"] is True
    assert a["status"] == "active"          # in a spec-* group
    assert a["groups"] == ["spec-writers"]
    assert a["created_at"].startswith("2026-01-01")
    assert a["enrollments"] == []           # no enrollments table configured


def test_agent_detected_by_username_when_email_absent(fake_cognito):
    # No email attribute — the synthetic username alone still identifies an agent.
    fake_cognito.add_user("bot.x.0000@" + DOMAIN, email=None, groups=[])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    body = app.test_client().get("/api/v1/admin/agents").get_json()
    assert [a["username"] for a in body] == ["bot.x.0000@" + DOMAIN]
    assert body[0]["status"] == "pending"   # in no spec-* group


def test_enrollment_left_join(monkeypatch):
    fake = FakeCognito()
    monkeypatch.setattr(admin_bp, "_cognito_client", lambda cfg: fake)
    app = _app(COGNITO_USER_POOL_ID=POOL_ID,
               AGENT_ENROLLMENTS_TABLE="spec-server-agent-enrollments")
    uname = _prov_username(app, "bot-1", "demo")
    fake.add_user(uname, email=uname, groups=["spec-writers"])
    # A second, unmatched agent with NO enrollment row.
    other = _prov_username(app, "bot-2", "demo")
    fake.add_user(other, email=other, groups=["spec-writers"])

    table = FakeEnrollTable([
        {"token_hash": "h1", "project_slug": "demo", "agent_name": "bot-1",
         "role": "writer", "status": "active", "created_at": 100, "expires_at": 200},
        {"token_hash": "h2", "project_slug": "demo", "agent_name": "bot-1",
         "role": "writer", "status": "revoked", "created_at": 50, "expires_at": 150},
    ])
    monkeypatch.setattr(admin_bp, "_enrollments_table", lambda cfg: table)

    by_user = {a["username"]: a for a in app.test_client().get("/api/v1/admin/agents").get_json()}
    joined = by_user[uname]["enrollments"]
    assert {(e["status"], e["role"], e["project_slug"]) for e in joined} == {
        ("active", "writer", "demo"), ("revoked", "writer", "demo")
    }
    # No token/secret leaks into the join view.
    assert all("token" not in e and "token_hash" not in e for e in joined)
    assert by_user[other]["enrollments"] == []   # LEFT join: unmatched -> empty


# --------------------------------------------------------------------------- #
# Authz (Cognito on) — admin-gated
# --------------------------------------------------------------------------- #
ISSUER = "https://cognito-idp.test.amazonaws.com/us-east-1_USERSPOOL"
JWKS_URI = ISSUER + "/.well-known/jwks.json"
AUDIENCE = "users-test-client"
KID = "users-key-1"


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def jwks(rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    public_jwk = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    public_jwk.update({"kid": KID, "use": "sig", "alg": "RS256"})
    return {"keys": [public_jwk]}


@pytest.fixture
def _patch_jwks(monkeypatch, jwks):
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: jwks)
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


def _mint(rsa_key, groups):
    now = int(time.time())
    claims = {
        "iss": ISSUER, "sub": "s", "username": "me@x.io", "client_id": AUDIENCE,
        "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
        "aud": AUDIENCE, "cognito:groups": list(groups),
    }
    return jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": KID})


@pytest.fixture
def cognito_app(fake_cognito):
    return _app(COGNITO_USER_POOL_ID=POOL_ID, COGNITO_ISSUER=ISSUER,
                COGNITO_JWKS_URI=JWKS_URI, COGNITO_AUDIENCE=[AUDIENCE])


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_non_admin_forbidden(cognito_app, rsa_key, _patch_jwks):
    tok = _mint(rsa_key, ["spec-writers"])
    assert cognito_app.test_client().get(
        "/api/v1/admin/agents", headers=_auth(tok)).status_code == 403


def test_missing_token_401(cognito_app, _patch_jwks):
    assert cognito_app.test_client().get("/api/v1/admin/agents").status_code == 401


def test_admin_can_list(cognito_app, rsa_key, _patch_jwks, fake_cognito):
    fake_cognito.add_user("b.p.0@" + DOMAIN, email="b.p.0@" + DOMAIN, groups=["spec-writers"])
    tok = _mint(rsa_key, ["spec-admins"])
    r = cognito_app.test_client().get("/api/v1/admin/agents", headers=_auth(tok))
    assert r.status_code == 200
    assert r.get_json()[0]["username"] == "b.p.0@" + DOMAIN
