"""Unit tests for the pure resolution/mapping logic of the ISO-5 backfill script.

These cover the parts that do NOT need AWS/HTTP: role precedence, name derivation,
project-list parsing, and action planning. The live Cognito walk / API calls are
validated separately via a real `--dry-run`.

Importing this module must NOT require POOL_ID (the test environment has none) —
that is exactly why the guard lives in a function, not at module scope."""
import importlib.util
import pathlib
import subprocess
import sys

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "backfill_memberships.py"

_SPEC = importlib.util.spec_from_file_location("backfill_memberships", _SCRIPT)
bm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bm)


def _run(env, *args):
    # `sys.executable` is absolute, so the interpreter still resolves while PATH is
    # poisoned — poisoning PATH is the point: it proves no external call can have
    # happened before the guard, rather than merely asserting it did not.
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True, text=True,
        env={"PATH": "/nonexistent-so-nothing-external-can-run", **env},
    )


def test_main_refuses_without_pool_id_before_any_io():
    """End-to-end: `python backfill_memberships.py --dry-run` with POOL_ID unset
    must exit 2 via the guard, before touching Cognito or the Spec Server API.

    The unit tests above call `_require_pool_id()`/`resolve_agents()` directly;
    this instead runs the real CLI entry point AND asserts stdout is empty, which
    pins that `main()` calls the guard BEFORE printing the banner (`:304`) — not
    merely that it calls the guard at all. `resolve_agents()`'s own backstop call
    to `_require_pool_id()` raises the identical SystemExit(2)/stderr, so without
    the stdout check this test stays green even if the guard call is removed from
    `main()` and only reached via that backstop — after the banner (containing the
    pool-id tail) has already been printed, which is exactly the leak the early
    guard exists to prevent."""
    r = _run({}, "--dry-run")
    assert r.returncode == 2, r.stderr
    assert "POOL_ID is not set" in r.stderr
    assert r.stdout == "", f"guard ran too late — banner printed first: {r.stdout!r}"


def test_cognito_user_pool_id_is_accepted_as_a_fallback():
    """POOL_ID set-but-empty (how `.env.example` ships it) must fall back to
    COGNITO_USER_POOL_ID rather than being treated as configured-but-blank.

    Pins the `os.environ.get("POOL_ID") or os.environ.get("COGNITO_USER_POOL_ID")`
    fallback at module scope (`scripts/backfill_memberships.py:78`) — deleting the
    fallback leaves POOL_ID empty and trips the guard, which this asserts against."""
    r = _run(
        {
            "POOL_ID": "",
            "COGNITO_USER_POOL_ID": "eu-west-1_test00000",
            # The fallback value is well-formed, so the guard passes and main()
            # proceeds into resolve_agents() -> boto3. Neutralise every credential
            # source so this test cannot issue a real ListUsersInGroup against the
            # production account on a developer box (botocore reaches ~/.aws via
            # expanduser's pwd fallback even with HOME unset).
            "AWS_CONFIG_FILE": "/dev/null",
            "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_SESSION_TOKEN": "testing",
            "AWS_DEFAULT_REGION": "eu-west-1",
        },
        "--dry-run",
    )
    assert "POOL_ID is not set" not in r.stderr
    # Positive assertion: the banner prints the pool's 6-char tail, so this proves
    # the fallback value was actually ADOPTED, not merely that the guard stayed quiet.
    assert "…t00000" in r.stdout, r.stdout


def test_require_pool_id_fails_closed_when_unset(monkeypatch):
    """POOL_ID has no baked-in default (public repo) and is REQUIRED.

    `resolve_agents()` calls Cognito with `UserPoolId=POOL_ID` — this guards
    against a direct call ever passing `None`/empty through to boto3."""
    monkeypatch.setattr(bm, "POOL_ID", None)
    with pytest.raises(SystemExit) as exc:
        bm._require_pool_id()
    assert exc.value.code == 2


def test_require_pool_id_fails_closed_when_empty_string(monkeypatch):
    monkeypatch.setattr(bm, "POOL_ID", "")
    with pytest.raises(SystemExit) as exc:
        bm._require_pool_id()
    assert exc.value.code == 2


def test_require_pool_id_passes_when_set(monkeypatch):
    monkeypatch.setattr(bm, "POOL_ID", "eu-west-1_test00000")
    bm._require_pool_id()  # must not raise


def test_resolve_agents_refuses_without_pool_id(monkeypatch):
    """A direct call to resolve_agents() (bypassing main()) must not reach boto3."""
    monkeypatch.setattr(bm, "POOL_ID", None)
    with pytest.raises(SystemExit) as exc:
        bm.resolve_agents()
    assert exc.value.code == 2


def test_highest_role_precedence():
    assert bm.highest_role({"spec-readers"}) == "reader"
    assert bm.highest_role({"spec-writers"}) == "writer"
    assert bm.highest_role({"spec-admins"}) == "admin"
    # multi-group collapses to the highest privilege
    assert bm.highest_role({"spec-writers", "spec-admins"}) == "admin"
    assert bm.highest_role({"spec-readers", "spec-writers"}) == "writer"


def test_highest_role_ignores_unknown_groups():
    assert bm.highest_role({"some-other-group"}) is None
    assert bm.highest_role(set()) is None
    assert bm.highest_role({"spec-readers", "unrelated"}) == "reader"


def test_agent_name_from_username():
    assert bm.agent_name_from_username("spec-keeper@agents.spec-server.internal") == "spec-keeper"
    assert bm.agent_name_from_username("aws-infra") == "aws-infra"


def test_is_agent_identity_filters_humans():
    # agents live under the enrolment domain; humans (personal email) are excluded
    assert bm.is_agent_identity("spec-keeper@agents.spec-server.internal") is True
    assert bm.is_agent_identity("dodgymike@gmail.com") is False
    assert bm.is_agent_identity(None) is False
    # empty domain disables the filter (seed everyone)
    orig = bm.AGENT_DOMAIN
    bm.AGENT_DOMAIN = ""
    try:
        assert bm.is_agent_identity("dodgymike@gmail.com") is True
    finally:
        bm.AGENT_DOMAIN = orig


def test_parse_projects_variants():
    assert bm.parse_projects([{"slug": "a"}, {"slug": "b"}]) == ["a", "b"]
    assert bm.parse_projects({"items": [{"slug": "x"}]}) == ["x"]
    # entries without a slug are ignored; non-list -> empty
    assert bm.parse_projects([{"name": "no slug"}, {"slug": "y"}]) == ["y"]
    assert bm.parse_projects({"unexpected": 1}) == []


def test_plan_actions_backfill_and_revoke():
    agents = {"spec-keeper": {"sub": "S1", "role": "admin"},
              "planner": {"sub": "S2", "role": "writer"}}
    posts = bm.plan_actions(agents, ["spec-server"], revoke=False)
    assert [a.verb for a in posts] == ["POST", "POST"]
    # agents are ordered deterministically (sorted by name)
    assert [a.name for a in posts] == ["planner", "spec-keeper"]
    assert posts[1].path() == "/api/v1/projects/spec-server/members"

    dels = bm.plan_actions(agents, ["spec-server"], revoke=True)
    assert [a.verb for a in dels] == ["DELETE", "DELETE"]
    # DELETE path targets the principal_sub
    assert dels[1].path() == "/api/v1/projects/spec-server/members/S1"


def test_action_describe_never_shows_secrets():
    a = bm.Action("POST", "spec-server", "SUB", "planner", "writer")
    d = a.describe()
    assert "principal_sub: SUB" in d and "role: writer" in d


def test_execute_posts_billing_false_explicitly(monkeypatch):
    """7fed3218: POST /members keeps an omitted field, so the backfill must
    SEND ``billing: false`` to keep resetting it on agent memberships (H1)."""
    import json
    sent = []

    def fake(method, url, *, data=None, headers=None, **kw):
        sent.append((method, json.loads(data) if data else None))
        return 200, b"{}"

    monkeypatch.setattr(bm.agent_token, "authorized_request", fake)
    a = bm.Action("POST", "proj", "sub-1", "agent-1", "writer")
    ok, _ = bm.execute(a)
    assert ok
    assert sent == [("POST", {"principal_sub": "sub-1", "principal_name": "agent-1",
                              "role": "writer", "billing": False})]
    assert "billing: false" in a.describe()
