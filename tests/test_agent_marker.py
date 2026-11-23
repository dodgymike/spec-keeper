"""9e76b046 (human decision 2026-11-21): the POSITIVE agent marker.

* ``require_agent_writer`` (the agent-run telemetry writer gate) accepts a
  verified caller carrying ``AUTH_GROUP_AGENT`` (default ``spec-agents``); with
  ``AUTH_REQUIRE_AGENT_GROUP`` off (the rollout default) an unmarked non-human,
  non-client caller still writes (the TELEM-2 negative rule) with a WARNING;
  with it on, that caller is a 403. A human is a 403 even when marked. A marker
  naming a permission/human/client group refuses to boot, and fails closed at
  request time.
* ``scripts/backfill_agents.py``: dry-run by default, refuses ``--apply`` on
  anything unresolved or ambiguous or while the group is missing, idempotent.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import uuid

import pytest
from botocore.exceptions import ClientError

from tests.test_agent_runs import _ok, _run, jwks_patch, rsa_key  # noqa: F401
from tests.test_membership_roles import (
    G_ADMIN, G_HUMAN, G_WRITE, GRANTOR, _BACKENDS, _build, _tok)

G_AGENT = "spec-agents"
MARKED, UNMARKED, HUMAN = (str(uuid.uuid4()) for _ in range(3))


@pytest.fixture(params=_BACKENDS)
def mapp(request, jwks_patch):  # noqa: F811
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


def _world(c, rsa_key):  # noqa: F811
    h = {"grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
         "marked": _tok(rsa_key, MARKED, [G_WRITE, G_AGENT]),
         "unmarked": _tok(rsa_key, UNMARKED, [G_WRITE]),
         "marked_human": _tok(rsa_key, HUMAN, [G_WRITE, G_HUMAN, G_AGENT])}
    slug = f"am-{uuid.uuid4().hex[:8]}"
    _ok(c.post("/api/v1/projects", json={"slug": slug, "name": "P"}, headers=h["grantor"]), 201)
    for sub in (MARKED, UNMARKED, HUMAN):
        _ok(c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": "writer"}, headers=h["grantor"]), 201)
    return slug, h


def _fallback_lines(caplog):
    out = []
    for m in caplog.messages:
        try:
            d = json.loads(m)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("agent_marker") == "fallback":
            out.append(d)
    return out


def test_rollout_default_falls_back_with_a_warning(mapp, rsa_key, caplog):  # noqa: F811
    c = mapp.test_client()
    slug, h = _world(c, rsa_key)
    url = f"/api/v1/projects/{slug}/agent-runs"
    assert mapp.config["AUTH_REQUIRE_AGENT_GROUP"] is False
    with caplog.at_level("WARNING"):
        _ok(c.post(url, json=_run(), headers=h["marked"]), 201)
        assert _fallback_lines(caplog) == []
        _ok(c.post(url, json=_run(), headers=h["unmarked"]), 201)
    lines = _fallback_lines(caplog)
    assert lines == [{"agent_marker": "fallback", "group": G_AGENT,
                      "sub_prefix": UNMARKED[:8], "project": slug}]
    fallback_text = [r.getMessage() for r in caplog.records if "agent_marker" in r.getMessage()]
    assert fallback_text and all(UNMARKED not in m for m in fallback_text)  # prefix only
    # A human is refused whatever the marker or the switch.
    assert c.post(url, json=_run(), headers=h["marked_human"]).status_code == 403


def test_required_group_refuses_an_unmarked_caller(mapp, rsa_key):  # noqa: F811
    c = mapp.test_client()
    slug, h = _world(c, rsa_key)
    url = f"/api/v1/projects/{slug}/agent-runs"
    mapp.config["AUTH_REQUIRE_AGENT_GROUP"] = True  # this test app's own config
    r = c.post(url, json=_run(), headers=h["unmarked"])
    assert r.status_code == 403, r.get_json()
    # Its own message (reliability F4): re-authenticate, not "you are a human".
    from app import helpers
    assert r.get_json()["message"] == helpers.AGENT_MARKER_MISSING_MSG
    r = c.post(url + "/batch", json={"runs": [_run()]}, headers=h["unmarked"])
    assert r.status_code == 403, r.get_json()
    _ok(c.post(url, json=_run(), headers=h["marked"]), 201)
    assert c.post(url, json=_run(), headers=h["marked_human"]).status_code == 403


def test_a_colliding_marker_fails_closed_at_request_time(mapp, rsa_key):  # noqa: F811
    c = mapp.test_client()
    slug, h = _world(c, rsa_key)
    url = f"/api/v1/projects/{slug}/agent-runs"
    mapp.config["AUTH_GROUP_AGENT"] = G_WRITE  # changed after boot
    for who in ("marked", "unmarked"):
        assert c.post(url, json=_run(), headers=h[who]).status_code == 403


@pytest.mark.parametrize("bad", ["spec-writers", "spec-admins", "spec-humans", "spec-clients"])
def test_a_colliding_marker_refuses_to_boot(bad, monkeypatch):
    from app import create_app
    from tests.conftest import TEST_DB_URL, TestConfig
    from tests.test_membership_roles import AUDIENCE, ISSUER, JWKS_URI

    class _Cfg(TestConfig):
        SQLALCHEMY_DATABASE_URI = TEST_DB_URL
        COGNITO_ISSUER = ISSUER
        COGNITO_JWKS_URI = JWKS_URI
        COGNITO_AUDIENCE = [AUDIENCE]
        AUTH_GROUP_AGENT = bad
    with pytest.raises(RuntimeError, match="AUTH_GROUP_AGENT"):
        create_app(_Cfg)


def test_default_group_name_and_blank_override():
    from app import helpers
    assert helpers.agent_group({}) == "spec-agents"
    assert helpers.agent_group({"AUTH_GROUP_AGENT": "  "}) == "spec-agents"


# --------------------------------------------------------------------------- #
# scripts/backfill_agents.py
# --------------------------------------------------------------------------- #
_SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "backfill_agents.py"
DOMAIN = "agents.spec-server.internal"


def _load(monkeypatch):
    """A fresh copy of the script under a test env; its I/O seams are patched
    on THAT copy only."""
    monkeypatch.setenv("POOL_ID", "eu-west-1_TESTPOOL")
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn:test")
    monkeypatch.setenv("AGENT_ENROLLMENTS_TABLE", "enrol-test")
    for k in ("AUTH_GROUP_AGENT", "AUTH_GROUP_HUMAN", "AUTH_GROUP_CLIENT"):
        monkeypatch.delenv(k, raising=False)
    spec = importlib.util.spec_from_file_location("backfill_agents", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _NotFound(Exception):
    pass


class FakeIdp:
    """cognito-idp stand-in keyed by sign-in alias."""

    class exceptions:
        ResourceNotFoundException = _NotFound

    def __init__(self, users, *, group_exists=True):
        self.users = users  # alias -> {"username", "email", "groups"}
        self.group_exists = group_exists
        self.adds = []

    def _by_name(self, username):
        return next(u for u in self.users.values() if u["username"] == username)

    def admin_get_user(self, UserPoolId, Username):
        u = self.users.get(Username)
        if u is None:
            raise ClientError({"Error": {"Code": "UserNotFoundException"}}, "AdminGetUser")
        return {"Username": u["username"],
                "UserAttributes": [{"Name": "email", "Value": u["email"]}]}

    def get_group(self, GroupName, UserPoolId):
        if not self.group_exists:
            raise _NotFound()
        return {}

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        self.adds.append((Username, GroupName))
        self._by_name(Username)["groups"].append(GroupName)

    def get_paginator(self, op):
        idp = self

        class _P:
            def paginate(self, **kw):
                if op == "admin_list_groups_for_user":
                    return [{"Groups": [{"GroupName": g}
                                        for g in idp._by_name(kw["Username"])["groups"]]}]
                if op == "list_users":
                    return [{"Users": [{
                        "Username": u["username"], "Enabled": u.get("enabled", True),
                        "Attributes": [
                            {"Name": "email", "Value": u["email"]},
                            {"Name": "email_verified",
                             "Value": "true" if u.get("email_verified", True) else "false"}]}
                        for u in idp.users.values()]}]
                if op == "list_users_in_group":
                    return [{"Users": [{"Username": u["username"]} for u in idp.users.values()
                                       if kw["GroupName"] in u["groups"]]}]
                raise AssertionError(op)
        return _P()


def _user(name, *groups):
    return {"username": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
            "email": f"{name}@{DOMAIN}", "groups": list(groups)}


def _wire(mod, monkeypatch, idp, roster_names, enrol_rows=()):
    secret = {"users": {n: {"username": f"{n}@{DOMAIN}", "password": "never-read"}
                        for n in roster_names}}
    monkeypatch.setattr(mod, "_idp", lambda: idp)
    monkeypatch.setattr(mod, "load_secret", lambda _sid: secret)
    monkeypatch.setattr(mod, "scan_enrollments", lambda _t: list(enrol_rows))


def _roster_idp(**kw):
    users = {f"{n}@{DOMAIN}": _user(n, "spec-writers") for n in ("reviewer", "security")}
    users[f"spec-keeper@{DOMAIN}"] = _user("spec-keeper", "spec-admins", G_AGENT)
    return FakeIdp(users, **kw)


def test_backfill_dry_run_writes_nothing(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main([]) == 0
    out = capsys.readouterr().out
    assert idp.adds == []
    assert "would add 2 user(s)" in out
    assert "never-read" not in out and "TESTPOOL" not in out


def test_backfill_apply_marks_every_agent_and_is_idempotent(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main(["--apply"]) == 0
    assert sorted(g for _, g in idp.adds) == [G_AGENT, G_AGENT]
    assert all(G_AGENT in u["groups"] for u in idp.users.values())
    idp.adds.clear()
    assert mod.main(["--apply"]) == 0  # a re-run is a no-op
    assert idp.adds == []


def test_backfill_apply_refuses_an_unresolved_agent(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper", "renamed-bot"])
    assert mod.main([]) == 0  # the dry run reports it
    assert "UNRESOLVED: 1" in capsys.readouterr().out
    assert mod.main(["--apply"]) == 2
    assert idp.adds == []


def test_backfill_apply_refuses_an_agent_alias_on_a_human(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    idp.users[f"reviewer@{DOMAIN}"]["groups"].append("spec-humans")
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main(["--apply"]) == 2
    assert idp.adds == []


def test_backfill_apply_refuses_a_stray_marker_member(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    idp.users["someone@example.com"] = dict(_user("someone", "spec-writers", G_AGENT),
                                            email="someone@example.com")
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main(["--apply"]) == 2
    assert "on neither agent list" in capsys.readouterr().out
    assert idp.adds == []


def test_backfill_apply_refuses_while_the_group_is_missing(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp(group_exists=False)
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main([]) == 0
    assert "group=MISSING" in capsys.readouterr().out
    assert mod.main(["--apply"]) == 2
    assert idp.adds == []


def test_backfill_covers_redeemed_enrolments_and_skips_unredeemed(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    alias = mod.enrollment_aliases([{"agent_name": "bot", "project_slug": "p",
                                     "status": "used"}], DOMAIN).pop()
    idp.users[alias] = _user("bot", "spec-writers")
    rows = [{"agent_name": "bot", "project_slug": "p", "status": "used", "used_at": "t"},
            {"agent_name": "later", "project_slug": "p", "status": "active"}]
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"], rows)
    assert mod.main(["--apply"]) == 0
    assert G_AGENT in idp.users[alias]["groups"]
    # A REDEEMED enrolment with no user blocks --apply, like a roster entry.
    del idp.users[alias]
    assert mod.main(["--apply"]) == 2


def test_backfill_refuses_a_colliding_marker(monkeypatch):
    monkeypatch.setenv("AUTH_GROUP_AGENT", "spec-writers")
    monkeypatch.setenv("POOL_ID", "eu-west-1_TESTPOOL")
    monkeypatch.setenv("AGENT_CREDENTIALS_SECRET_ARN", "arn:test")
    monkeypatch.setenv("AGENT_ENROLLMENTS_TABLE", "enrol-test")
    spec = importlib.util.spec_from_file_location("backfill_agents", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with pytest.raises(SystemExit) as ei:
        mod.main([])
    assert ei.value.code == 2


def test_backfill_marks_an_enrolled_agent_whose_row_was_ttl_swept(monkeypatch, capsys):
    """data-reviewer P1: the enrolment table's TTL removes redeemed rows, so
    the pool sweep must find the enrolled agent with the table EMPTY."""
    mod = _load(monkeypatch)
    idp = _roster_idp()
    swept = f"oldbot.p.0123456789abcdef@{DOMAIN}"
    idp.users[swept] = _user("oldbot", "spec-writers")
    idp.users[swept]["email"] = swept
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"], enrol_rows=())
    # The domain alone never decides "agent": unconfirmed it is a REVIEW, which
    # refuses --apply (a self-signup on an open invite looks the same).
    assert mod.main(["--apply"]) == 2
    assert G_AGENT not in idp.users[swept]["groups"]
    who = idp.users[swept]["username"]
    # A dry run otherwise exits 0, so this 2 is the unknown-name refusal itself.
    assert mod.main(["--confirm-swept", "no-such-user"]) == 2
    assert mod.main(["--reject-swept", "no-such-user"]) == 2
    assert mod.main(["--confirm-swept", who, "--reject-swept", who]) == 2  # both flags
    assert mod.main(["--apply", "--confirm-swept", who]) == 0
    assert G_AGENT in idp.users[swept]["groups"]
    # Idempotent for the swept user too, and still reported on every run.
    idp.adds.clear()
    capsys.readouterr()
    assert mod.main(["--apply"]) == 0 and idp.adds == []
    assert "SWEPT-MEMBER" in capsys.readouterr().out
    # Re-running the IDENTICAL confirm command is a no-op with a note, never a refusal.
    assert mod.main(["--apply", "--confirm-swept", who]) == 0 and idp.adds == []
    assert "not added (SWEPT-MEMBER" in capsys.readouterr().err


@pytest.mark.parametrize("change,verdict", [
    ({"email_verified": False}, "REVIEW"),         # an e-mail rewritten to the domain
    ({"groups": ["spec-writers", "spec-humans"]}, "SKIP"),     # a person: settled
    ({"groups": ["spec-writers", "spec-humans", G_AGENT]}, "REVIEW"),  # both markers
    ({"enabled": False}, "SKIP"),                  # blocked
    ({"groups": []}, "SKIP"),                      # no access
    ({}, "REVIEW"),                                # looks like an agent: still unconfirmed
])
def test_backfill_holds_back_doubtful_agent_domain_users(monkeypatch, capsys, change, verdict):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    who = f"maybe@{DOMAIN}"
    idp.users[who] = dict(_user("maybe", "spec-writers"), email=who, **change)
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    before = list(idp.users[who]["groups"])
    rc = mod.main(["--apply"])
    assert idp.users[who]["groups"] == before  # nothing added to a held-back user
    assert rc == (2 if verdict == "REVIEW" else 0)
    assert "agent-domain user" in capsys.readouterr().out


def test_backfill_reject_swept_clears_a_checked_non_agent(monkeypatch, capsys):
    """data-reviewer P2-a: a person on the agent domain must not block the
    rollout gate for ever; --reject-swept settles it as SKIP."""
    mod = _load(monkeypatch)
    idp = _roster_idp()
    who_alias = f"person@{DOMAIN}"
    idp.users[who_alias] = dict(_user("person", "spec-writers"), email=who_alias)
    who = idp.users[who_alias]["username"]
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main(["--apply"]) == 2
    assert mod.main(["--apply", "--reject-swept", who]) == 0
    assert G_AGENT not in idp.users[who_alias]["groups"]
    assert "rejected by the operator" in capsys.readouterr().out


def test_backfill_notes_a_confirm_that_did_nothing(monkeypatch, capsys):
    mod = _load(monkeypatch)
    idp = _roster_idp()
    alias = f"off@{DOMAIN}"
    idp.users[alias] = dict(_user("off", "spec-writers"), email=alias, enabled=False)
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main(["--confirm-swept", idp.users[alias]["username"]]) == 0
    assert "not added (disabled" in capsys.readouterr().err


def test_backfill_reject_of_a_marked_user_is_review_not_an_all_clear(monkeypatch, capsys):
    """security re-verify P1: rejecting a swept user that already holds the
    marker must not pass the gate while it keeps the marker."""
    mod = _load(monkeypatch)
    idp = _roster_idp()
    alias = f"marked@{DOMAIN}"
    idp.users[alias] = dict(_user("marked", "spec-writers", G_AGENT), email=alias)
    _wire(mod, monkeypatch, idp, ["reviewer", "security", "spec-keeper"])
    assert mod.main(["--apply", "--reject-swept", idp.users[alias]["username"]]) == 2
    assert idp.adds == []
    assert "remove it from spec-agents by hand" in capsys.readouterr().out

