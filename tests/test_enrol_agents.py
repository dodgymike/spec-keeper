"""Unit tests for the pure classification/guard logic of the agent-enrolment script.

These cover the parts that do NOT need AWS: group classification, the env-list
parser, and the three fail-closed config guards. The live Cognito calls are not
exercised here — but every guard below runs BEFORE the first `aws()` call, which
is the property that makes them testable at all, and the property worth pinning:
a mistake in classification provisions a real identity with real authority.

`ADMINS`/`READERS` are import-time constants, so each test re-executes the module
under a patched environment rather than mutating the loaded one.
"""
import importlib.util
import pathlib
import subprocess
import sys

_SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "enrol_agents.py"


def load(monkeypatch, **env):
    """Exec a fresh copy of the script with the given env (unset = project default)."""
    for key in ("ADMINS", "READERS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("enrol_agents", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
def test_group_precedence_admins_readers_then_write_default(monkeypatch):
    ea = load(monkeypatch)
    assert ea.group_for("spec-keeper") == ea.GROUP_ADMIN
    assert ea.group_for("aws-infra") == ea.GROUP_ADMIN
    # Anything unclassified falls through to WRITE — the documented hazard.
    assert ea.group_for("feature-runner") == ea.GROUP_WRITE
    assert ea.group_for("a-brand-new-agent") == ea.GROUP_WRITE


def test_readers_is_empty_by_default_and_that_is_deliberate(monkeypatch):
    """READERS defaults to EMPTY, and `backlog-triage` is no longer in it (b9732865).

    This assertion is inverted from what it originally said, and the reason is the
    point of the test. `spec-readers` grants only `read`, but **taking a resource
    lease is a WRITE** (`app/blueprints/locks.py`). So a read-only group could not
    acquire its own lease; triage had to delegate to `spec-keeper`, and because
    `holder` is derived server-side from the token, two concurrent triage runs
    presented the SAME holder — the second acquire returned 200 (idempotent
    re-acquire) rather than 409, silently degrading mutual exclusion to advisory.

    A read-only posture is still expressible, just not here: the per-project
    membership role (`role=reader`) enforced by `require_project_perm` ON TOP of
    the group, which binds per project rather than platform-wide.
    """
    ea = load(monkeypatch)
    assert ea.READERS == set()
    assert ea.group_for("backlog-triage") == ea.GROUP_WRITE


def test_readers_is_env_overridable(monkeypatch):
    ea = load(monkeypatch, READERS="reviewer,security")
    assert ea.group_for("reviewer") == ea.GROUP_READ
    assert ea.group_for("security") == ea.GROUP_READ
    # Overriding READERS must not disturb the ADMINS default.
    assert ea.group_for("spec-keeper") == ea.GROUP_ADMIN
    # ...and the previous default reader is no longer one.
    assert ea.group_for("backlog-triage") == ea.GROUP_WRITE


def test_groups_are_exactly_the_three_the_pool_has(monkeypatch):
    ea = load(monkeypatch)
    assert {ea.GROUP_ADMIN, ea.GROUP_WRITE, ea.GROUP_READ} == {
        "spec-admins", "spec-writers", "spec-readers"
    }


# --------------------------------------------------------------------------- #
# Env-list parsing
# --------------------------------------------------------------------------- #
def test_names_drops_empties_and_strips(monkeypatch):
    # A bare "".split(",") is [""], which would make an EMPTY set look populated.
    assert load(monkeypatch, ADMINS="").ADMINS == set()
    # Unstripped " aws-infra" silently matched nothing before.
    ea = load(monkeypatch, READERS=" reviewer , , security ")
    assert ea.READERS == {"reviewer", "security"}


# --------------------------------------------------------------------------- #
# Fail-closed guards. Each must reject BEFORE any AWS call, so `aws` being
# absent from PATH is irrelevant to the outcome — these assert on exit code 2.
# --------------------------------------------------------------------------- #
def _run(env, *args):
    # `sys.executable` is absolute, so the interpreter still resolves while PATH is
    # poisoned — poisoning PATH is the point: it proves no `aws` call can have
    # happened before the guard, rather than merely asserting it did not.
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True, text=True,
        env={"PATH": "/nonexistent-so-aws-cannot-run", **env},
    )


def test_guard_rejects_name_in_both_admins_and_readers():
    r = _run({"ADMINS": "aws-infra", "READERS": "aws-infra"}, "backlog-triage")
    assert r.returncode == 2, r.stderr
    assert "BOTH ADMINS and READERS" in r.stderr


def test_guard_rejects_classification_entry_that_matches_no_agent():
    """A READERS typo is dangerous: it silently leaves the agent on WRITE."""
    r = _run({"READERS": "backlog-trige"}, "backlog-triage")
    assert r.returncode == 2, r.stderr
    assert "match no agent prompt file" in r.stderr


def test_guard_rejects_unknown_unclassified_argv_name():
    """A mistyped argv name would mint a NEW write-capable identity."""
    r = _run({}, "backlog-trige")
    assert r.returncode == 2, r.stderr
    assert "no agent prompt file" in r.stderr


def test_targeted_run_of_a_classified_agent_is_allowed():
    """Regression: validating against the run's subset broke single-agent runs.

    `enrol_agents.py backlog-triage` must not trip the guard merely because the
    default ADMINS (spec-keeper, aws-infra) are absent from a one-name roster.
    Getting past the guards means reaching the missing `aws` binary, not exit 2.

    POOL_ID is set here (unlike the guard tests above) because it is now a
    separate, REQUIRED config check — checked only after the classification
    guards below pass, and still before the first real AWS call — not one of
    the classification guards this test exercises.
    """
    r = _run({"READERS": "backlog-triage", "POOL_ID": "eu-west-1_test00000"}, "backlog-triage")
    assert r.returncode != 2, f"guard wrongly rejected a valid targeted run: {r.stderr}"


def test_guard_rejects_missing_pool_id_after_classification_passes():
    """POOL_ID has no baked-in default (public repo) and is REQUIRED.

    Checked after the classification guards (so those keep failing on their own
    message first) but still before any AWS call."""
    r = _run({"READERS": "backlog-triage"}, "backlog-triage")
    assert r.returncode == 2, r.stderr
    assert "POOL_ID is not set" in r.stderr
    assert "COGNITO_USER_POOL_ID" in r.stderr


def test_guard_rejects_empty_string_pool_id():
    r = _run({"READERS": "backlog-triage", "POOL_ID": ""}, "backlog-triage")
    assert r.returncode == 2, r.stderr
    assert "POOL_ID is not set" in r.stderr


# --------------------------------------------------------------------------- #
# Error redaction
# --------------------------------------------------------------------------- #
def test_safe_err_redacts_the_password_and_survives_empty_stderr(monkeypatch):
    ea = load(monkeypatch)
    pw = "Ag1!SUPERSECRETVALUE123"
    got = ea._safe_err(subprocess.CompletedProcess([], 1, "", f"boom {pw} bad"), pw)
    assert pw not in got and "***" in got
    # A non-zero exit with empty stderr must not raise IndexError: that would
    # abort the loop before the secret write and lose every user created so far.
    assert ea._safe_err(subprocess.CompletedProcess([], 1, "", "")) == ""


# --------------------------------------------------------------------------- #
# 9e76b046: every NEW agent also joins the spec-agents marker
# --------------------------------------------------------------------------- #
def _fake_aws(marker_exists=True, marker_error="ResourceNotFoundException"):
    """A stand-in for the module's ``aws()`` (the fresh module copy, never a
    shared object): just enough cognito-idp and secretsmanager."""
    import json as _json
    state = {"groups": {}, "secret": None, "calls": []}

    def aws(*args):
        state["calls"].append(args)
        ok = subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ("secretsmanager", "get-secret-value"):
            return subprocess.CompletedProcess(args, 0, _json.dumps({"users": {}}), "")
        if args[:2] == ("secretsmanager", "put-secret-value"):
            state["secret"] = _json.loads(args[args.index("--secret-string") + 1])
            return ok
        user = args[args.index("--username") + 1] if "--username" in args else None
        if args[1] == "admin-add-user-to-group":
            grp = args[args.index("--group-name") + 1]
            if grp == "spec-agents" and not marker_exists:
                return subprocess.CompletedProcess(
                    args, 254, "", f"An error occurred ({marker_error})")
            state["groups"].setdefault(user, []).append(grp)
            return ok
        if args[1] == "admin-list-groups-for-user":
            return subprocess.CompletedProcess(
                args, 0, _json.dumps(state["groups"].get(user, [])), "")
        return ok  # admin-create-user, admin-set-user-password
    return aws, state


def test_new_agent_joins_the_agent_marker(monkeypatch):
    ea = load(monkeypatch, POOL_ID="eu-west-1_TESTPOOL")
    aws, state = _fake_aws()
    monkeypatch.setattr(ea, "aws", aws)
    monkeypatch.setattr(sys, "argv", ["enrol_agents.py", "feature-runner"])
    assert ea.main() == 0
    user = f"feature-runner@{ea.DOMAIN}"
    assert sorted(state["groups"][user]) == ["spec-agents", "spec-writers"]
    # The secret still records the single CAPABILITY group (the marker grants nothing).
    assert state["secret"]["users"]["feature-runner"]["groups"] == ["spec-writers"]


def test_missing_marker_group_does_not_fail_enrolment(monkeypatch, capsys):
    """Rollout order: the script may run before the group's Terraform is applied."""
    ea = load(monkeypatch, POOL_ID="eu-west-1_TESTPOOL")
    aws, state = _fake_aws(marker_exists=False)
    monkeypatch.setattr(ea, "aws", aws)
    monkeypatch.setattr(sys, "argv", ["enrol_agents.py", "feature-runner"])
    assert ea.main() == 0
    assert state["groups"][f"feature-runner@{ea.DOMAIN}"] == ["spec-writers"]
    assert "backfill_agents.py --apply" in capsys.readouterr().out


def test_guard_rejects_an_agent_marker_naming_a_permission_group():
    r = _run({"AUTH_GROUP_AGENT": "spec-writers"}, "backlog-triage")
    assert r.returncode == 2, r.stderr
    assert "AUTH_GROUP_AGENT" in r.stderr


def test_other_marker_add_errors_fail_the_enrolment(monkeypatch, capsys):
    """Only a missing group is tolerated; a throttle on the marker add is a
    FAIL and nothing is written to the secret (it is the record)."""
    ea = load(monkeypatch, POOL_ID="eu-west-1_TESTPOOL")
    aws, state = _fake_aws(marker_exists=False, marker_error="TooManyRequestsException")
    monkeypatch.setattr(ea, "aws", aws)
    monkeypatch.setattr(sys, "argv", ["enrol_agents.py", "feature-runner"])
    assert ea.main() == 1
    assert state["secret"] is None
    assert "add-to-group spec-agents" in capsys.readouterr().out
