"""Admin user-lifecycle endpoint tests (HA-5).

Covers GET /api/v1/admin/users and the approve/reject/block/unblock/promote/
demote/delete actions. The Cognito pool is faked in-memory (monkeypatched into
``app.blueprints.admin._cognito_client``) so no real Cognito is required. Authz
tests reuse the in-process RSA/JWKS harness (mirrors test_admin_invites).
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import pathlib
import subprocess
import sys
import time

import jwt
import marshmallow
import pytest
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa

import app.schemas as schemas
from app import create_app, helpers
from app.blueprints import admin as admin_bp
from app.config import TestConfig
from app.extensions import db
from tests.conftest import TEST_DB_URL

POOL_ID = "us-east-1_TESTPOOL"


class FakeCognito:
    """In-memory stand-in for a boto3 cognito-idp client (subset used by HA-5)."""

    def __init__(self):
        # username -> {"attributes": {...}, "enabled": bool, "groups": set, "created": dt}
        self.users: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def add_user(self, username, *, email=None, sub=None, groups=(), enabled=True):
        attrs = {}
        if email is not None:
            attrs["email"] = email
        if sub is not None:
            attrs["sub"] = sub
        self.users[username] = {
            "attributes": attrs,
            "enabled": enabled,
            "groups": set(groups),
            "created": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        }

    def _u(self, username):
        if username not in self.users:
            raise ClientError(
                {"Error": {"Code": "UserNotFoundException", "Message": "not found"}},
                "AdminGetUser",
            )
        return self.users[username]

    def _attr_list(self, u):
        return [{"Name": k, "Value": v} for k, v in u["attributes"].items()]

    def admin_get_user(self, UserPoolId, Username):
        u = self._u(Username)
        return {"Username": Username, "Enabled": u["enabled"],
                "UserAttributes": self._attr_list(u), "UserCreateDate": u["created"]}

    def list_users(self, UserPoolId, Limit=None, PaginationToken=None):
        return {"Users": [
            {"Username": name, "Enabled": u["enabled"],
             "Attributes": self._attr_list(u), "UserCreateDate": u["created"]}
            for name, u in self.users.items()
        ]}

    def admin_list_groups_for_user(self, UserPoolId, Username, Limit=None, NextToken=None):
        u = self._u(Username)
        return {"Groups": [{"GroupName": g} for g in sorted(u["groups"])]}

    def list_users_in_group(self, UserPoolId, GroupName, Limit=None, NextToken=None):
        return {"Users": [
            {"Username": name} for name, u in self.users.items() if GroupName in u["groups"]
        ]}

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        self._u(Username)["groups"].add(GroupName)
        self.calls.append(("add", Username, GroupName))

    def admin_remove_user_from_group(self, UserPoolId, Username, GroupName):
        self._u(Username)["groups"].discard(GroupName)
        self.calls.append(("remove", Username, GroupName))

    def admin_disable_user(self, UserPoolId, Username):
        self._u(Username)["enabled"] = False
        self.calls.append(("disable", Username))

    def admin_enable_user(self, UserPoolId, Username):
        self._u(Username)["enabled"] = True
        self.calls.append(("enable", Username))

    def admin_delete_user(self, UserPoolId, Username):
        self._u(Username)
        del self.users[Username]
        self.calls.append(("delete", Username))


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


# --------------------------------------------------------------------------- #
# Behaviour (auth off) — actions operate on the fake pool
# --------------------------------------------------------------------------- #
def test_unconfigured_pool_returns_501():
    app = _app()  # COGNITO_USER_POOL_ID unset
    r = app.test_client().get("/api/v1/admin/users")
    assert r.status_code == 501


def test_list_users_status_filter(fake_cognito):
    fake_cognito.add_user("pend@x.io", email="pend@x.io", groups=[])
    fake_cognito.add_user("act@x.io", email="act@x.io", groups=["spec-readers"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    c = app.test_client()

    allr = c.get("/api/v1/admin/users").get_json()
    assert {u["username"]: u["status"] for u in allr} == {
        "pend@x.io": "pending", "act@x.io": "active"
    }
    pend = c.get("/api/v1/admin/users?status=pending").get_json()
    assert [u["username"] for u in pend] == ["pend@x.io"]
    assert pend[0]["created_at"].startswith("2026-01-01")


def test_approve_adds_default_readers(fake_cognito):
    fake_cognito.add_user("new@x.io", email="new@x.io", groups=[])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/new@x.io/approve", json={})
    assert r.status_code == 204
    assert fake_cognito.users["new@x.io"]["groups"] == {"spec-readers"}


def test_approve_can_grant_writers(fake_cognito):
    fake_cognito.add_user("new@x.io", email="new@x.io", groups=[])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post(
        "/api/v1/admin/users/new@x.io/approve", json={"group": "spec-writers"}
    )
    assert r.status_code == 204
    assert fake_cognito.users["new@x.io"]["groups"] == {"spec-writers"}


def test_block_disables_and_strips_groups(fake_cognito):
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=["spec-writers", "spec-readers"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/u@x.io/block", json={})
    assert r.status_code == 204
    u = fake_cognito.users["u@x.io"]
    assert u["enabled"] is False
    assert u["groups"] == set()


def test_unblock_reenables(fake_cognito):
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=[], enabled=False)
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/u@x.io/unblock", json={})
    assert r.status_code == 200
    body = r.get_json()
    assert fake_cognito.users["u@x.io"]["enabled"] is True
    assert body == {
        "username": "u@x.io",
        "enabled": True,
        "status": "pending",
        "groups": [],
        "needs_approval": True,
    }


def test_unblock_does_not_restore_stripped_groups(fake_cognito):
    # DECISION (HA-5-UNBLOCK): unblock re-enables the Cognito account ONLY. The
    # spec-* groups stripped by block/reject are NOT silently restored — that
    # would hand privilege (spec-admins included) back to a previously-blocked
    # principal without review. Re-granting is a separate, deliberate act via
    # /approve or /promote. This test locks that contract in end to end: block
    # then unblock must never re-add the caller's original groups.
    fake_cognito.add_user("u@x.io", email="u@x.io",
                           groups=["spec-admins", "spec-writers"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    c = app.test_client()

    r = c.post("/api/v1/admin/users/u@x.io/block", json={})
    assert r.status_code == 204

    r = c.post("/api/v1/admin/users/u@x.io/unblock", json={})
    assert r.status_code == 200
    body = r.get_json()
    assert body["needs_approval"] is True
    assert body["groups"] == []
    assert body["status"] == "pending"

    u = fake_cognito.users["u@x.io"]
    assert u["enabled"] is True
    assert u["groups"] == set()  # still no group — NOT re-granted spec-admins

    # No add-to-group call was ever made for the unblock request.
    assert not any(call[0] == "add" for call in fake_cognito.calls)


def test_unblock_reports_real_access_state_for_out_of_band_group(fake_cognito):
    # A user disabled outside the block/reject flow while still holding a
    # spec-* group (e.g. disabled directly in the Cognito console) should NOT
    # be flagged needs_approval — the flag reflects actual group membership,
    # not a hardcoded "always true after unblock" assumption.
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=["spec-readers"],
                           enabled=False)
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/u@x.io/unblock", json={})
    assert r.status_code == 200
    body = r.get_json()
    assert body["needs_approval"] is False
    assert body["status"] == "active"
    assert body["groups"] == ["spec-readers"]


def test_unblock_then_approve_recovery_path(fake_cognito):
    # The documented recovery path: block -> unblock (needs_approval) -> the
    # required /approve follow-up restores real access.
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=["spec-writers"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    c = app.test_client()

    assert c.post("/api/v1/admin/users/u@x.io/block", json={}).status_code == 204

    r = c.post("/api/v1/admin/users/u@x.io/unblock", json={})
    assert r.status_code == 200
    assert r.get_json()["needs_approval"] is True

    r = c.post("/api/v1/admin/users/u@x.io/approve",
               json={"group": "spec-writers"})
    assert r.status_code == 204

    listing = c.get("/api/v1/admin/users").get_json()
    u = next(x for x in listing if x["username"] == "u@x.io")
    assert u["status"] == "active"
    assert "spec-writers" in u["groups"]


def test_promote_adds_admins(fake_cognito):
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=["spec-writers"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/u@x.io/promote", json={})
    assert r.status_code == 204
    assert "spec-admins" in fake_cognito.users["u@x.io"]["groups"]


def test_demote_removes_admins_when_not_last(fake_cognito):
    fake_cognito.add_user("a@x.io", email="a@x.io", groups=["spec-admins"])
    fake_cognito.add_user("b@x.io", email="b@x.io", groups=["spec-admins"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/a@x.io/demote", json={})
    assert r.status_code == 204
    assert "spec-admins" not in fake_cognito.users["a@x.io"]["groups"]


def test_demote_last_admin_refused(fake_cognito):
    fake_cognito.add_user("solo@x.io", email="solo@x.io", groups=["spec-admins"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/solo@x.io/demote", json={})
    assert r.status_code == 409
    assert "spec-admins" in fake_cognito.users["solo@x.io"]["groups"]


def test_delete_removes_user(fake_cognito):
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=[])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().delete("/api/v1/admin/users/u@x.io")
    assert r.status_code == 204
    assert "u@x.io" not in fake_cognito.users


def test_unknown_user_404(fake_cognito):
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/ghost@x.io/approve", json={})
    assert r.status_code == 404


def test_self_guarded_mutation_fails_closed_under_static_keys(fake_cognito):
    # API_KEYS auth (no COGNITO_ISSUER) => current_identity() is blind, so the
    # self-lockout guard can't protect the caller: block/delete/demote 501 rather
    # than run the guard blind. Approve (not self-protected) still works.
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=["spec-admins"])
    app = _app(COGNITO_USER_POOL_ID=POOL_ID, API_KEYS=["k"])
    hdr = {"Authorization": "Bearer k"}
    c = app.test_client()
    assert c.post("/api/v1/admin/users/u@x.io/block", json={}, headers=hdr).status_code == 501
    assert c.delete("/api/v1/admin/users/u@x.io", headers=hdr).status_code == 501
    assert c.post("/api/v1/admin/users/u@x.io/demote", json={}, headers=hdr).status_code == 501
    # Non-self-protected actions remain available under static-key auth.
    assert c.post("/api/v1/admin/users/u@x.io/approve", json={}, headers=hdr).status_code == 204


# --------------------------------------------------------------------------- #
# Authz + self-lockout guardrail (Cognito on)
# --------------------------------------------------------------------------- #
ISSUER = "https://cognito-idp.test.amazonaws.com/us-east-1_USERSPOOL"
JWKS_URI = ISSUER + "/.well-known/jwks.json"
AUDIENCE = "users-test-client"
KID = "users-key-1"
CALLER_SUB = "caller-sub-123"
CALLER_USERNAME = "me@x.io"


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


def _mint(rsa_key, groups, *, sub=CALLER_SUB, username=CALLER_USERNAME):
    now = int(time.time())
    claims = {
        "iss": ISSUER, "sub": sub, "username": username, "client_id": AUDIENCE,
        "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
        "aud": AUDIENCE,
    }
    if groups is not None:
        claims["cognito:groups"] = list(groups)
    return jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": KID})


@pytest.fixture
def cognito_app(fake_cognito):
    return _app(
        COGNITO_USER_POOL_ID=POOL_ID,
        COGNITO_ISSUER=ISSUER,
        COGNITO_JWKS_URI=JWKS_URI,
        COGNITO_AUDIENCE=[AUDIENCE],
    )


def _auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_non_admin_cannot_list(cognito_app, rsa_key, _patch_jwks):
    tok = _mint(rsa_key, groups=["spec-writers"])
    r = cognito_app.test_client().get("/api/v1/admin/users", headers=_auth(tok))
    assert r.status_code == 403


def test_missing_token_401(cognito_app, _patch_jwks):
    r = cognito_app.test_client().get("/api/v1/admin/users")
    assert r.status_code == 401


def test_admin_can_list(cognito_app, rsa_key, _patch_jwks, fake_cognito):
    fake_cognito.add_user("u@x.io", email="u@x.io", groups=["spec-readers"])
    tok = _mint(rsa_key, groups=["spec-admins"])
    r = cognito_app.test_client().get("/api/v1/admin/users", headers=_auth(tok))
    assert r.status_code == 200
    assert r.get_json()[0]["username"] == "u@x.io"


def test_self_block_refused(cognito_app, rsa_key, _patch_jwks, fake_cognito):
    # Target user's sub attribute matches the caller's token sub -> self-action.
    fake_cognito.add_user(CALLER_USERNAME, email=CALLER_USERNAME, sub=CALLER_SUB,
                          groups=["spec-admins"])
    tok = _mint(rsa_key, groups=["spec-admins"])
    r = cognito_app.test_client().post(
        f"/api/v1/admin/users/{CALLER_USERNAME}/block", json={}, headers=_auth(tok)
    )
    assert r.status_code == 409
    assert fake_cognito.users[CALLER_USERNAME]["enabled"] is True


def test_self_delete_refused(cognito_app, rsa_key, _patch_jwks, fake_cognito):
    fake_cognito.add_user(CALLER_USERNAME, email=CALLER_USERNAME, sub=CALLER_SUB,
                          groups=["spec-admins"])
    tok = _mint(rsa_key, groups=["spec-admins"])
    r = cognito_app.test_client().delete(
        f"/api/v1/admin/users/{CALLER_USERNAME}", headers=_auth(tok)
    )
    assert r.status_code == 409
    assert CALLER_USERNAME in fake_cognito.users


def test_self_demote_refused(cognito_app, rsa_key, _patch_jwks, fake_cognito):
    fake_cognito.add_user(CALLER_USERNAME, email=CALLER_USERNAME, sub=CALLER_SUB,
                          groups=["spec-admins"])
    fake_cognito.add_user("other@x.io", email="other@x.io", groups=["spec-admins"])
    tok = _mint(rsa_key, groups=["spec-admins"])
    r = cognito_app.test_client().post(
        f"/api/v1/admin/users/{CALLER_USERNAME}/demote", json={}, headers=_auth(tok)
    )
    assert r.status_code == 409
    assert "spec-admins" in fake_cognito.users[CALLER_USERNAME]["groups"]


# --------------------------------------------------------------------------- #
# HA-10 — AdminApproveIn.group's validate.OneOf(...) values are resolved from
# AUTH_GROUP_READ / AUTH_GROUP_WRITE at MODULE IMPORT TIME (mirrors
# app/config.py), not from a runtime-arbitrary callable, so the accepted
# values follow a renamed deployment's groups and the enum still shows up in
# the generated OpenAPI document (agents' interface contract).
# --------------------------------------------------------------------------- #
@pytest.fixture
def reload_schemas_with_env(monkeypatch):
    """Yield a ``reload(read=..., write=...)`` callable that patches
    AUTH_GROUP_READ/AUTH_GROUP_WRITE and reloads app.schemas, returning the
    freshly-reloaded module object.

    The reload helper is yielded BY the fixture (rather than living at module
    scope) so a test cannot reach it without also requesting the cleanup that
    comes with it — that pairing is what makes the leak below impossible.

    CRITICAL test hygiene: `importlib.reload` mutates the *shared* module
    object in `sys.modules['app.schemas']` for the whole process, not just
    this test. A leaked reload would corrupt every other test in the session
    (including ones that ran before this file, if session-scoped caching
    exists). This fixture therefore, in a `finally:` block that runs no
    matter how the test exits (pass, fail, or raise), calls
    `monkeypatch.undo()` to restore the original environment and reloads
    `app.schemas` ONE MORE TIME so the module is left in its pristine,
    default-env state before the next test runs.

    NOTE: reloading rebinds `app.schemas.AdminApproveIn` to a NEW class
    object. `app/blueprints/admin.py` imported the ORIGINAL `AdminApproveIn`
    at its own module-import time and keeps that reference — it does NOT
    see the reloaded class. So this fixture (and the tests that use it) only
    assert against the reloaded MODULE's own attributes/classes; it does
    NOT attempt to exercise the real HTTP /approve endpoint under an env
    override, because that would just be testing a lie (the blueprint would
    still validate against the pristine, un-reloaded schema).
    """
    def _reload(*, read=None, write=None):
        """`None` means "unset the var" (the also-unset case); pass
        `""`/`"   "` to test the empty/whitespace fallback, or a real string
        to override."""
        for var, val in (("AUTH_GROUP_READ", read), ("AUTH_GROUP_WRITE", write)):
            if val is None:
                monkeypatch.delenv(var, raising=False)
            else:
                monkeypatch.setenv(var, val)
        return importlib.reload(schemas)

    try:
        yield _reload
    finally:
        monkeypatch.undo()
        importlib.reload(schemas)


def test_config_override_renames_not_widens(reload_schemas_with_env):
    mod = reload_schemas_with_env(read="spec-readers", write="acme-writers")

    assert mod.APPROVE_GROUP_VALUES == ("spec-readers", "acme-writers")

    # The renamed value loads fine.
    loaded = mod.AdminApproveIn().load({"group": "acme-writers"})
    assert loaded["group"] == "acme-writers"

    # The retired default write-group must NOT still be accepted...
    with pytest.raises(marshmallow.ValidationError):
        mod.AdminApproveIn().load({"group": "spec-writers"})
    # ...and the set must not have silently widened to accept anything.
    with pytest.raises(marshmallow.ValidationError):
        mod.AdminApproveIn().load({"group": "random-group"})


@pytest.mark.parametrize("read", [None, "", "   "])
@pytest.mark.parametrize("write", [None, "", "   "])
def test_unset_or_blank_env_falls_back_to_defaults(
    reload_schemas_with_env, read, write
):
    mod = reload_schemas_with_env(read=read, write=write)

    assert mod.APPROVE_GROUP_VALUES == ("spec-readers", "spec-writers")
    assert mod.APPROVE_GROUP_READ == "spec-readers"
    assert mod.APPROVE_GROUP_WRITE == "spec-writers"

    # Defaults still load, and are never empty / never widened to "anything".
    loaded = mod.AdminApproveIn().load({"group": "spec-readers"})
    assert loaded["group"] == "spec-readers"
    with pytest.raises(marshmallow.ValidationError):
        mod.AdminApproveIn().load({"group": "not-a-real-group"})


def test_both_knobs_same_group_dedupes(reload_schemas_with_env):
    mod = reload_schemas_with_env(read="acme-all", write="acme-all")

    assert mod.APPROVE_GROUP_VALUES == ("acme-all",)
    loaded = mod.AdminApproveIn().load({"group": "acme-all"})
    assert loaded["group"] == "acme-all"


def test_openapi_enum_survives_for_approve_group():
    # Deliberately does NOT use the reload fixture: this observes the
    # PRISTINE, default-env app.schemas module (imported once at file/module
    # collection time), proving the enum survives apispec generation under
    # normal conditions -- a regression to a bare `fields.Str()` (no `enum`
    # key at all) must fail this test loudly.
    app = _app(COGNITO_USER_POOL_ID=POOL_ID)
    spec = app.test_client().get("/openapi.json").get_json()

    body_schema = (
        spec["paths"]["/api/v1/admin/users/{username}/approve"]["post"]
        ["requestBody"]["content"]["application/json"]["schema"]
    )
    ref = body_schema["$ref"]
    assert ref.startswith("#/components/schemas/")
    schema_name = ref.rsplit("/", 1)[-1]
    resolved = spec["components"]["schemas"][schema_name]

    group_prop = resolved["properties"]["group"]
    assert "enum" in group_prop, (
        "AdminApproveIn.group lost its OpenAPI enum -- agents rely on this "
        "to discover valid /approve group values from the interface contract."
    )
    # load_default=None makes the field nullable, so None may ride along in
    # the enum; filter it out before comparing against the real values.
    enum_values = tuple(v for v in group_prop["enum"] if v is not None)
    assert enum_values == schemas.APPROVE_GROUP_VALUES
    assert enum_values == ("spec-readers", "spec-writers")


# The `enum` is only worth anything if it tracks the deployment. The two tests
# above prove (a) APPROVE_GROUP_VALUES follows the env and (b) the published
# enum equals APPROVE_GROUP_VALUES; this one closes the composition end to end
# for the actual regression we care about — a renamed pool publishing the OLD
# enum. It has to run in a SUBPROCESS: the values are resolved at import time,
# so the only honest way to observe a different environment is a fresh
# interpreter. That also means zero reload/hygiene risk for this process.
_ENUM_DUMP = """
import json
from app import create_app
from app.config import TestConfig

class C(TestConfig):
    SQLALCHEMY_DATABASE_URI = {db!r}
    COGNITO_USER_POOL_ID = {pool!r}

spec = create_app(C).test_client().get("/openapi.json").get_json()
ref = (spec["paths"]["/api/v1/admin/users/{{username}}/approve"]["post"]
       ["requestBody"]["content"]["application/json"]["schema"]["$ref"])
prop = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]["properties"]["group"]
print(json.dumps({{"enum": prop.get("enum"), "description": prop.get("description")}}))
"""


def test_openapi_enum_follows_renamed_write_group():
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    env = {**os.environ, "AUTH_GROUP_WRITE": "acme-writers"}
    proc = subprocess.run(
        [sys.executable, "-c", _ENUM_DUMP.format(db=TEST_DB_URL, pool=POOL_ID)],
        capture_output=True, text=True, env=env, cwd=str(repo_root),
    )
    assert proc.returncode == 0, proc.stderr
    published = json.loads(proc.stdout.strip().splitlines()[-1])

    enum_values = [v for v in published["enum"] if v is not None]
    # The renamed group is published; the retired default is gone (renamed,
    # not widened) and the read group is untouched.
    assert enum_values == ["spec-readers", "acme-writers"]
    # The human-readable description tracks the rename too, so the Swagger UI
    # and the enum can never disagree.
    assert "acme-writers" in published["description"]
    assert "spec-writers" not in published["description"]
