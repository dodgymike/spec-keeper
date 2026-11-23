"""The positive human marker (53e2f746): the ``spec-humans`` Cognito group.

Covers:
  * ``app.helpers.caller_is_human`` in every auth mode (JWT / API_KEYS / open),
    reading ONLY the verified token's ``cognito:groups``;
  * ``POST /api/v1/admin/users/<u>/approve`` adds the marker only with
    ``human: true`` (default false), marker first, never via ``group``; and
    ``human: true`` only from a HUMAN caller, never for itself (10a2e14f);
  * agent enrolment (``/agent-enrollments/redeem``) never adds the marker,
    including the re-enroll path;
  * ``scripts/backfill_humans.py`` classification against a fake roster, its
    enrolled-alias derivation pinned to ``enroll._provisioned_username``, and its
    fail-fast config guard.

No storage-layer code changed; Cognito is faked in-memory.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import uuid

import pytest
from botocore.exceptions import ClientError
from flask import g

from app import helpers
from tests import test_admin_users as tau
from tests import test_enroll_redeem as ter

_SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "backfill_humans.py"
_SPEC = importlib.util.spec_from_file_location("backfill_humans", _SCRIPT)
bh = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bh)

# Re-export the admin-users fixtures used below.
fake_cognito = tau.fake_cognito
rsa_key = tau.rsa_key
jwks = tau.jwks
_patch_jwks = tau._patch_jwks
cognito_app = tau.cognito_app
fakes = ter.fakes


# --------------------------------------------------------------------------- #
# caller_is_human
# --------------------------------------------------------------------------- #
def _is_human(app, claims=None):
    with app.test_request_context("/"):
        if claims is not None:
            g.cognito_claims = claims
        return helpers.caller_is_human()


def test_jwt_mode_true_only_with_marker_group():
    app = tau._app(COGNITO_ISSUER=tau.ISSUER)
    assert _is_human(app, {"sub": "s", "cognito:groups": ["spec-writers", "spec-humans"]})
    assert _is_human(app, {"sub": "s", "cognito:groups": "spec-humans"})  # bare string
    assert not _is_human(app, {"sub": "s", "cognito:groups": ["spec-writers"]})
    assert not _is_human(app, {"sub": "s", "cognito:groups": ["spec-admins"]})
    assert not _is_human(app, {"sub": "s"})


def test_jwt_mode_without_verified_claims_fails_closed():
    app = tau._app(COGNITO_ISSUER=tau.ISSUER)
    assert not _is_human(app)


def test_jwt_mode_honours_renamed_group():
    app = tau._app(COGNITO_ISSUER=tau.ISSUER, AUTH_GROUP_HUMAN="lookhere-people")
    assert _is_human(app, {"sub": "s", "cognito:groups": ["lookhere-people"]})
    assert not _is_human(app, {"sub": "s", "cognito:groups": ["spec-humans"]})


@pytest.mark.parametrize("bad", ["spec-readers", "spec-writers", "spec-admins"])
def test_marker_colliding_with_permission_group_fails_closed(bad):
    app = tau._app(COGNITO_ISSUER=tau.ISSUER, AUTH_GROUP_HUMAN=bad)
    assert not _is_human(app, {"sub": "s", "cognito:groups": [bad]})


def test_api_keys_mode_is_never_human():
    app = tau._app(API_KEYS=["k1"])
    assert not _is_human(app)
    # Claims cannot exist in this mode; even if something stashed them, no.
    assert not _is_human(app, {"cognito:groups": ["spec-humans"]})


def test_open_mode_is_human_for_local_dev():
    assert _is_human(tau._app())


def test_jwt_end_to_end_marker_read_from_verified_token(cognito_app, rsa_key, _patch_jwks):
    """The value comes from the VERIFIED token, through require_api_key."""
    seen = {}

    @cognito_app.get("/__probe_human")
    def _probe():
        helpers.require_api_key(required="read")
        seen["human"] = helpers.caller_is_human()
        return ""

    c = cognito_app.test_client()
    tok = tau._mint(rsa_key, groups=["spec-readers", "spec-humans"])
    assert c.get("/__probe_human", headers=tau._auth(tok)).status_code == 200
    assert seen["human"] is True
    tok = tau._mint(rsa_key, groups=["spec-writers"])
    assert c.get("/__probe_human", headers=tau._auth(tok)).status_code == 200
    assert seen["human"] is False
    # A body/header claiming humanity is ignored.
    r = c.get("/__probe_human", headers={**tau._auth(tok), "X-Human": "1"})
    assert r.status_code == 200 and seen["human"] is False


# --------------------------------------------------------------------------- #
# approve path
# --------------------------------------------------------------------------- #
def _add_person(fake, name, *, groups=(), verified=True):
    fake.add_user(name, email=name, groups=groups)
    fake.users[name]["attributes"]["email_verified"] = "true" if verified else "false"


def test_approve_human_true_adds_marker_first(fake_cognito):
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post(
        "/api/v1/admin/users/h@x.io/approve", json={"group": "spec-writers", "human": True}
    )
    assert r.status_code == 204
    assert fake_cognito.users["h@x.io"]["groups"] == {"spec-writers", "spec-humans"}
    assert fake_cognito.calls == [("add", "h@x.io", "spec-humans"),
                                  ("add", "h@x.io", "spec-writers")]


def test_approve_default_does_not_mark_human(fake_cognito):
    """The agent re-grant path uses the same endpoint without `human`."""
    fake_cognito.add_user("bot@x.io", email="bot@x.io", groups=[])
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post(
        "/api/v1/admin/users/bot@x.io/approve", json={"group": "spec-writers"}
    )
    assert r.status_code == 204
    assert fake_cognito.users["bot@x.io"]["groups"] == {"spec-writers"}
    r = app.test_client().post("/api/v1/admin/users/bot@x.io/approve", json={"human": False})
    assert r.status_code == 204
    assert "spec-humans" not in fake_cognito.users["bot@x.io"]["groups"]


def test_approve_human_is_idempotent(fake_cognito):
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    for _ in range(2):
        r = app.test_client().post("/api/v1/admin/users/h@x.io/approve", json={"human": True})
        assert r.status_code == 204
    assert fake_cognito.users["h@x.io"]["groups"] == {"spec-readers", "spec-humans"}


def test_group_field_cannot_name_the_marker(fake_cognito):
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post(
        "/api/v1/admin/users/h@x.io/approve", json={"group": "spec-humans"}
    )
    assert r.status_code == 422
    assert fake_cognito.users["h@x.io"]["groups"] == set()


def test_approve_refuses_marker_that_names_a_permission_group(fake_cognito):
    """AUTH_GROUP_HUMAN=spec-admins must not turn `human: true` into a promote."""
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID, AUTH_GROUP_HUMAN="spec-admins")
    r = app.test_client().post("/api/v1/admin/users/h@x.io/approve", json={"human": True})
    assert r.status_code == 500
    assert fake_cognito.users["h@x.io"]["groups"] == set()
    assert fake_cognito.calls == []


def test_marker_does_not_make_a_user_active(fake_cognito):
    """spec-humans is not a permission group: alone it leaves the user pending."""
    fake_cognito.add_user("h@x.io", email="h@x.io", groups=["spec-humans"])
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    users = app.test_client().get("/api/v1/admin/users").get_json()
    assert users[0]["status"] == "pending"


def test_approve_human_requires_admin(cognito_app, rsa_key, _patch_jwks, fake_cognito):
    """A writer cannot mark anyone (itself included) human."""
    fake_cognito.add_user(tau.CALLER_USERNAME, email=tau.CALLER_USERNAME,
                          sub=tau.CALLER_SUB, groups=["spec-writers"])
    tok = tau._mint(rsa_key, groups=["spec-writers"])
    r = cognito_app.test_client().post(
        f"/api/v1/admin/users/{tau.CALLER_USERNAME}/approve",
        json={"human": True}, headers=tau._auth(tok),
    )
    assert r.status_code == 403
    assert "spec-humans" not in fake_cognito.users[tau.CALLER_USERNAME]["groups"]


# --------------------------------------------------------------------------- #
# human: true is human-only, and never self (10a2e14f)
# --------------------------------------------------------------------------- #
def _approve(app, username, body, tok=None, headers=None):
    hdrs = dict(headers or {})
    if tok is not None:
        hdrs.update(tau._auth(tok))
    return app.test_client().post(
        f"/api/v1/admin/users/{username}/approve", json=body, headers=hdrs
    )


def test_admin_agent_cannot_mark_another_user_human(cognito_app, rsa_key, _patch_jwks,
                                                     fake_cognito):
    """spec-admins without spec-humans (an admin AGENT) is refused, 403, no write."""
    _add_person(fake_cognito, "h@x.io")
    tok = tau._mint(rsa_key, groups=["spec-admins"])
    r = _approve(cognito_app, "h@x.io", {"human": True}, tok)
    assert r.status_code == 403
    assert "spec-humans" in r.get_json()["message"]
    assert fake_cognito.users["h@x.io"]["groups"] == set()
    assert fake_cognito.calls == []


def test_admin_agent_cannot_mark_itself_human(cognito_app, rsa_key, _patch_jwks,
                                              fake_cognito):
    """The headline gap: an admin agent marking ITSELF human (then holding billing)."""
    fake_cognito.add_user(tau.CALLER_USERNAME, email=tau.CALLER_USERNAME,
                          sub=tau.CALLER_SUB, groups=["spec-admins"])
    fake_cognito.users[tau.CALLER_USERNAME]["attributes"]["email_verified"] = "true"
    tok = tau._mint(rsa_key, groups=["spec-admins"])
    r = _approve(cognito_app, tau.CALLER_USERNAME, {"human": True}, tok)
    assert r.status_code == 403
    assert fake_cognito.users[tau.CALLER_USERNAME]["groups"] == {"spec-admins"}
    assert fake_cognito.calls == []


def test_non_human_refusal_happens_before_any_cognito_call(cognito_app, rsa_key,
                                                           _patch_jwks, monkeypatch):
    """Fail closed early: a refused caller never reaches the pool (no read either)."""
    from app.blueprints import admin as admin_bp

    def _boom(cfg):
        raise AssertionError("Cognito must not be touched for a non-human caller")
    monkeypatch.setattr(admin_bp, "_cognito_client", _boom)
    tok = tau._mint(rsa_key, groups=["spec-admins"])
    assert _approve(cognito_app, "anyone@x.io", {"human": True}, tok).status_code == 403


def test_human_claim_in_body_or_header_is_ignored(cognito_app, rsa_key, _patch_jwks,
                                                  fake_cognito):
    _add_person(fake_cognito, "h@x.io")
    tok = tau._mint(rsa_key, groups=["spec-admins"])
    r = _approve(cognito_app, "h@x.io", {"human": True}, tok,
                 headers={"X-Human": "1", "X-Cognito-Groups": "spec-humans"})
    assert r.status_code == 403
    assert fake_cognito.users["h@x.io"]["groups"] == set()


def test_human_admin_can_mark_another_user_human(cognito_app, rsa_key, _patch_jwks,
                                                 fake_cognito):
    _add_person(fake_cognito, "h@x.io")
    tok = tau._mint(rsa_key, groups=["spec-admins", "spec-humans"])
    r = _approve(cognito_app, "h@x.io", {"human": True}, tok)
    assert r.status_code == 204
    assert fake_cognito.users["h@x.io"]["groups"] == {"spec-readers", "spec-humans"}


def test_human_admin_cannot_mark_itself_human_by_username(cognito_app, rsa_key,
                                                          _patch_jwks, fake_cognito):
    fake_cognito.add_user(tau.CALLER_USERNAME, email=tau.CALLER_USERNAME,
                          sub=tau.CALLER_SUB, groups=["spec-admins"])
    fake_cognito.users[tau.CALLER_USERNAME]["attributes"]["email_verified"] = "true"
    tok = tau._mint(rsa_key, groups=["spec-admins", "spec-humans"])
    r = _approve(cognito_app, tau.CALLER_USERNAME, {"human": True}, tok)
    assert r.status_code == 403
    assert fake_cognito.calls == []


def test_human_admin_cannot_mark_itself_human_by_sub_alias(cognito_app, rsa_key,
                                                           _patch_jwks, fake_cognito):
    """Self is matched on the immutable sub too, not only the path username."""
    fake_cognito.add_user("alias@x.io", email="alias@x.io", sub=tau.CALLER_SUB,
                          groups=["spec-admins"])
    fake_cognito.users["alias@x.io"]["attributes"]["email_verified"] = "true"
    tok = tau._mint(rsa_key, groups=["spec-admins", "spec-humans"])
    r = _approve(cognito_app, "alias@x.io", {"human": True}, tok)
    assert r.status_code == 403
    assert fake_cognito.calls == []


def test_self_check_precedes_the_unverified_email_409(cognito_app, rsa_key, _patch_jwks,
                                                      fake_cognito):
    """Self is refused as a permission failure (403), not the e-mail 409."""
    fake_cognito.add_user(tau.CALLER_USERNAME, email=tau.CALLER_USERNAME,
                          sub=tau.CALLER_SUB, groups=["spec-admins"])
    fake_cognito.users[tau.CALLER_USERNAME]["attributes"]["email_verified"] = "false"
    tok = tau._mint(rsa_key, groups=["spec-admins", "spec-humans"])
    r = _approve(cognito_app, tau.CALLER_USERNAME, {"human": True}, tok)
    assert r.status_code == 403
    assert fake_cognito.calls == []


def test_admin_agent_regrant_without_human_still_works(cognito_app, rsa_key, _patch_jwks,
                                                      fake_cognito):
    """The gate is on human: true only; the agent re-grant path is unchanged."""
    fake_cognito.add_user("bot@x.io", email="bot@x.io", groups=[])
    tok = tau._mint(rsa_key, groups=["spec-admins"])
    r = _approve(cognito_app, "bot@x.io", {"group": "spec-writers"}, tok)
    assert r.status_code == 204
    assert fake_cognito.users["bot@x.io"]["groups"] == {"spec-writers"}


def test_misconfigured_marker_under_jwt_refuses_with_403(fake_cognito, rsa_key,
                                                         _patch_jwks):
    """AUTH_GROUP_HUMAN naming a permission group: nobody is human, so 403, no write."""
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID, COGNITO_ISSUER=tau.ISSUER,
                   COGNITO_JWKS_URI=tau.JWKS_URI, COGNITO_AUDIENCE=[tau.AUDIENCE],
                   AUTH_GROUP_HUMAN="spec-admins")
    tok = tau._mint(rsa_key, groups=["spec-admins"])
    r = _approve(app, "h@x.io", {"human": True}, tok)
    assert r.status_code == 403
    assert fake_cognito.calls == []


def test_api_keys_mode_refuses_human_true(fake_cognito):
    """A shared key carries no identity: human: true is refused, human: false is not."""
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID, API_KEYS=["k"])
    hdr = {"Authorization": "Bearer k"}
    assert _approve(app, "h@x.io", {"human": True}, headers=hdr).status_code == 403
    assert fake_cognito.calls == []
    assert _approve(app, "h@x.io", {}, headers=hdr).status_code == 204
    assert fake_cognito.users["h@x.io"]["groups"] == {"spec-readers"}


def test_open_mode_allows_human_true(fake_cognito):
    """Open local mode: caller_is_human() is True there, so the mark is allowed."""
    _add_person(fake_cognito, "h@x.io")
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    assert _approve(app, "h@x.io", {"human": True}).status_code == 204
    assert "spec-humans" in fake_cognito.users["h@x.io"]["groups"]


# --------------------------------------------------------------------------- #
# agent enrolment never marks human
# --------------------------------------------------------------------------- #
def test_enrollment_never_adds_human_marker(fakes):
    table, cog = fakes
    app = ter._app(AUTH_GROUP_HUMAN="spec-humans")
    c = app.test_client()
    slug = f"proj-{uuid.uuid4().hex[:8]}"
    ter._mk_project(c, slug)
    for _ in range(2):  # first enrol, then the idempotent re-enroll path
        token = "tok-" + uuid.uuid4().hex
        table.seed(token, project_slug=slug, role="admin", agent_name="hbot")
        r = c.post("/api/v1/agent-enrollments/redeem", json={"token": token})
        assert r.status_code == 201, r.get_json()
    # spec-writers, plus the agent marker (9e76b046), which grants nothing.
    assert cog.group_calls and all(gn in ("spec-writers", "spec-agents")
                                   for _, gn in cog.group_calls)
    assert all("spec-humans" not in u["groups"] for u in cog.users.values())


# --------------------------------------------------------------------------- #
# backfill classification
# --------------------------------------------------------------------------- #
_ACCESS = frozenset({"spec-admins", "spec-writers", "spec-readers"})
_DOMAIN = "agents.spec-server.internal"


def _u(username, *, sub=None, email=None, verified=True, enabled=True, groups=("spec-writers",)):
    return {"username": username, "sub": sub or f"sub-{username}", "email": email,
            "email_verified": verified, "enabled": enabled, "groups": list(groups)}


def _classify(users, roster_secret, enroll_rows=()):
    roster = bh.roster_aliases(roster_secret)
    aliases = set(roster.values()) | bh.enrollment_aliases(enroll_rows, _DOMAIN)
    # Resolve alias -> sub the way main() does (here: from the fake pool).
    by_email = {(u["email"] or "").lower(): u["sub"] for u in users}
    subs = {by_email[a] for a in aliases if a in by_email}
    out = bh.classify(users, agent_subs=subs, agent_aliases=aliases,
                      human_group="spec-humans", access_groups=_ACCESS,
                      agent_domain=_DOMAIN)
    return {u["username"]: (v, r) for u, v, r in out}


_ROSTER = {"users": {
    "spec-keeper": {"username": "spec-keeper@agents.spec-server.internal",
                    "password": "NEVER-PRINT-ME", "groups": ["spec-admins"]},
    # A roster agent whose alias is NOT on the agent domain: still an agent.
    "odd": {"username": "odd-agent@example.com", "password": "x"},
}}


def test_classification_uses_roster_not_suffix():
    users = [
        _u("u1", email="spec-keeper@agents.spec-server.internal"),
        _u("u2", email="odd-agent@example.com"),
        _u("u3", email="alice@lookhere.example"),
        _u("u4", email="bob@lookhere.example", groups=("spec-readers", "spec-humans")),
        _u("u5", email="carol@lookhere.example", groups=()),
        _u("u6", email="dave@lookhere.example", enabled=False),
        _u("u7", email="eve@lookhere.example", verified=False),
        _u("u8", email="ghost@agents.spec-server.internal"),
    ]
    got = _classify(users, _ROSTER)
    assert got["u1"][0] == bh.SKIP and "agent" in got["u1"][1]
    assert got["u2"][0] == bh.SKIP and "agent" in got["u2"][1]
    assert got["u3"][0] == bh.ADD
    assert got["u4"] == (bh.SKIP, "already marked")
    assert got["u5"][0] == bh.SKIP and "pending" in got["u5"][1]
    assert got["u6"][0] == bh.SKIP and "disabled" in got["u6"][1]
    assert got["u7"][0] == bh.REVIEW
    assert got["u8"][0] == bh.REVIEW  # suffix only HOLDS BACK, never decides
    assert [k for k, (v, _) in got.items() if v == bh.ADD] == ["u3"]


def test_agent_matched_by_sub_even_after_renaming_its_email():
    """An agent resolved to its sub (before the rename) stays an agent."""
    renamed = _u("u9", sub="agent-sub", email="totally-human@example.com")
    out = bh.classify([renamed], agent_subs={"agent-sub"}, agent_aliases=set(),
                      human_group="spec-humans", access_groups=_ACCESS,
                      agent_domain=_DOMAIN)
    assert out[0][1] == bh.SKIP


def test_enrolled_agents_are_agents():
    alias = bh.enrolled_alias("alice-bot", "proj-x", _DOMAIN)
    users = [_u("u1", email=alias)]
    got = _classify(users, {"users": {}}, [{"agent_name": "alice-bot", "project_slug": "proj-x"}])
    assert got["u1"][0] == bh.SKIP


@pytest.mark.parametrize("name,slug", [
    ("alice-bot", "proj-x"),
    ("Some Very Long Agent Name With Spaces!!", "A_Project.Slug-That-Is-Long"),
    ("..", "--"),
])
def test_enrolled_alias_matches_server_derivation(name, slug):
    from app.blueprints import enroll as enroll_bp
    app = tau._app()
    with app.app_context():
        expected = enroll_bp._provisioned_username(
            app.config, agent_name=name, project_slug=slug
        ).lower()
    assert bh.enrolled_alias(name, slug, app.config.get(
        "ENROLL_AGENT_DOMAIN", _DOMAIN)) == expected


def test_roster_reader_never_returns_passwords():
    aliases = bh.roster_aliases(_ROSTER)
    assert "NEVER-PRINT-ME" not in repr(aliases)
    assert aliases == {"spec-keeper": "spec-keeper@agents.spec-server.internal",
                       "odd": "odd-agent@example.com"}
    with pytest.raises(ValueError):
        bh.roster_aliases({"pool_id": "x"})


def test_mask_email():
    assert bh.mask_email("alice@lookhere.example") == "a***@lookhere.example"
    assert bh.mask_email(None) == "-"


def _run(env, *args):
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args], capture_output=True, text=True,
        env={"PATH": "/nonexistent-so-nothing-external-can-run", **env},
    )


def test_cli_refuses_without_required_config_before_any_io():
    r = _run({}, "--apply")
    assert r.returncode == 2
    assert "POOL_ID" in r.stderr and "AGENT_ENROLLMENTS_TABLE" in r.stderr
    assert r.stdout == ""


def test_cli_refuses_marker_naming_a_permission_group():
    r = _run({"POOL_ID": "p", "AGENT_CREDENTIALS_SECRET_ARN": "s",
              "AGENT_ENROLLMENTS_TABLE": "t", "AUTH_GROUP_HUMAN": "spec-admins"})
    assert r.returncode == 2 and "permission group" in r.stderr
    assert r.stdout == ""


def test_cli_help_needs_no_config():
    r = _run({}, "--help")
    assert r.returncode == 0 and "--apply" in r.stdout


def test_approve_human_refuses_unverified_email(fake_cognito):
    """An account that rewrote its own e-mail lost verification: never mark it."""
    _add_person(fake_cognito, "renamed@x.io", verified=False)
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/renamed@x.io/approve", json={"human": True})
    assert r.status_code == 409
    assert fake_cognito.users["renamed@x.io"]["groups"] == set()
    # Approving WITHOUT the marker still works for it.
    r = app.test_client().post("/api/v1/admin/users/renamed@x.io/approve", json={})
    assert r.status_code == 204
    assert fake_cognito.users["renamed@x.io"]["groups"] == {"spec-readers"}


def test_approve_human_503_when_marker_group_missing(fake_cognito, monkeypatch):
    from botocore.exceptions import ClientError
    _add_person(fake_cognito, "h@x.io")
    real = fake_cognito.admin_add_user_to_group

    def add(UserPoolId, Username, GroupName):
        if GroupName == "spec-humans":
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}},
                              "AdminAddUserToGroup")
        return real(UserPoolId, Username, GroupName)

    monkeypatch.setattr(fake_cognito, "admin_add_user_to_group", add)
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post("/api/v1/admin/users/h@x.io/approve", json={"human": True})
    assert r.status_code == 503
    assert fake_cognito.users["h@x.io"]["groups"] == set()


def test_approve_partial_failure_leaves_user_pending_and_retry_converges(fake_cognito, monkeypatch):
    from botocore.exceptions import ClientError
    _add_person(fake_cognito, "h@x.io")
    real = fake_cognito.admin_add_user_to_group
    state = {"fail": True}

    def add(UserPoolId, Username, GroupName):
        if GroupName == "spec-readers" and state["fail"]:
            raise ClientError({"Error": {"Code": "TooManyRequestsException"}},
                              "AdminAddUserToGroup")
        return real(UserPoolId, Username, GroupName)

    monkeypatch.setattr(fake_cognito, "admin_add_user_to_group", add)
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    c = app.test_client()
    # TestConfig propagates exceptions (TESTING); deployed, this is a 500.
    with pytest.raises(ClientError):
        c.post("/api/v1/admin/users/h@x.io/approve", json={"human": True})
    assert fake_cognito.users["h@x.io"]["groups"] == {"spec-humans"}
    assert c.get("/api/v1/admin/users").get_json()[0]["status"] == "pending"
    state["fail"] = False
    assert c.post("/api/v1/admin/users/h@x.io/approve", json={"human": True}).status_code == 204
    assert fake_cognito.users["h@x.io"]["groups"] == {"spec-readers", "spec-humans"}


@pytest.mark.parametrize("action", ["block", "reject"])
def test_block_and_reject_strip_the_marker(fake_cognito, action):
    _add_person(fake_cognito, "h@x.io", groups=["spec-writers", "spec-humans"])
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post(f"/api/v1/admin/users/h@x.io/{action}")
    assert r.status_code == 204
    assert fake_cognito.users["h@x.io"]["groups"] == set()


@pytest.mark.parametrize("action", ["block", "reject"])
def test_block_and_reject_strip_the_agent_marker(fake_cognito, action):
    """9e76b046 (reliability F6): the agent marker goes too, so block ->
    unblock -> re-approve corrects a wrongly marked account."""
    _add_person(fake_cognito, "a@x.io", groups=["spec-writers", "spec-agents"])
    app = tau._app(COGNITO_USER_POOL_ID=tau.POOL_ID)
    r = app.test_client().post(f"/api/v1/admin/users/a@x.io/{action}")
    assert r.status_code == 204
    assert fake_cognito.users["a@x.io"]["groups"] == set()


# --------------------------------------------------------------------------- #
# backfill: live alias resolution (resolve_agents) against a fake pool
# --------------------------------------------------------------------------- #
class _FakeIdp:
    def __init__(self, by_alias):
        self.by_alias = by_alias  # alias -> sub

    def admin_get_user(self, UserPoolId, Username):
        from botocore.exceptions import ClientError
        if Username not in self.by_alias:
            raise ClientError({"Error": {"Code": "UserNotFoundException"}}, "AdminGetUser")
        return {"Username": self.by_alias[Username],
                "UserAttributes": [{"Name": "sub", "Value": self.by_alias[Username]}]}


def test_resolve_agents_reports_renamed_redeemed_enrolment():
    """A REDEEMED enrolled agent whose alias no longer resolves (it rewrote its
    e-mail) must be reported, so --apply refuses; an UNREDEEMED one is normal."""
    redeemed = {"agent_name": "renamer", "project_slug": "p1", "status": "used"}
    pending = {"agent_name": "later", "project_slug": "p1", "status": "active"}
    # Redeemed, then revoked: status flipped, used_at kept, Cognito user live.
    revoked = {"agent_name": "revoker", "project_slug": "p1", "status": "revoked",
               "used_at": 1763380000}
    ok = {"agent_name": "fine", "project_slug": "p1", "status": "used"}
    roster = {"spec-keeper": "spec-keeper@agents.spec-server.internal"}
    idp = _FakeIdp({
        "spec-keeper@agents.spec-server.internal": "sub-keeper",
        bh.enrolled_alias("fine", "p1", _DOMAIN): "sub-fine",
        # "renamer" absent: renamed itself away from its alias.
    })
    subs, aliases, unresolved = bh.resolve_agents(
        idp, roster, [redeemed, pending, ok, revoked], _DOMAIN, pool_id="p")
    assert subs == {"sub-keeper", "sub-fine"}
    assert len(unresolved) == 2
    assert any("renamer" in u for u in unresolved)
    assert any("revoker" in u for u in unresolved)
    assert bh.enrolled_alias("later", "p1", _DOMAIN) in aliases


def test_resolve_agents_reports_unresolved_roster_entry():
    subs, _, unresolved = bh.resolve_agents(
        _FakeIdp({}), {"gone": "gone@agents.spec-server.internal"}, [], _DOMAIN, pool_id="p")
    assert subs == set() and unresolved == ["roster entry 'gone'"]


def test_resolve_sub_propagates_non_notfound_errors():
    from botocore.exceptions import ClientError

    class _Throttled:
        def admin_get_user(self, **kw):
            raise ClientError({"Error": {"Code": "TooManyRequestsException"}}, "AdminGetUser")

    with pytest.raises(ClientError):
        bh.resolve_sub(_Throttled(), "x@y", pool_id="p")
