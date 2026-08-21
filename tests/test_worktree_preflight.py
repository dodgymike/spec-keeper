"""AGENTS-11: scripts/worktree_preflight.sh — the stale-base pre-flight.

A worktree created from a stale start-point sits at an ANCESTOR of ``main``.
Committing there produces a diff that looks like the feature while silently
reverting every commit that landed after the stale point. The pre-flight
answers exactly one question — ``git merge-base --is-ancestor <base> HEAD`` —
and must fail loudly when the answer is no.

These tests build throwaway git repos under pytest's ``tmp_path`` (never inside
this repo) and need no database, so they run standalone:

    pytest tests/test_worktree_preflight.py -q
"""
from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "worktree_preflight.sh"
GUARD_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "redaction_guard.sh"

# Exit codes are part of the script's contract (an agent harness branches on them).
EXIT_OK = 0
EXIT_STALE = 1
EXIT_ERROR = 2
EXIT_SECRET = 3

# --------------------------------------------------------------------------- #
# SEC-REDACT-1: worktree_preflight.sh now also runs scripts/redaction_guard.sh,
# which fails closed (exit 2, "cannot verify") when it can't find a `.env`
# with the three known identifiers. The synthetic repos these tests build
# under `tmp_path` never have a `.env`, so every ancestry-only test would now
# spuriously hit that "cannot verify" path unless we hand the guard a `.env`
# of our own.
#
# These values are FAKE and exist ONLY for this test run's REDACTION_GUARD_ENV
# override — they are never the real account id / pool id / client id, and
# they never appear in any tracked file (`grep` this file if in doubt). They
# also must not appear anywhere in the synthetic repos' content (commit
# messages like "c1"/"c2"/"feature"), or a plain-ancestry test would trip the
# guard's "found a match" path by accident.
# --------------------------------------------------------------------------- #
_FAKE_ACCOUNT_ID = "900123456789"
_FAKE_POOL_ID = "eu-test-1_FAKEPOOL0X9Z"
_FAKE_UI_CLIENT_ID = "fakeuiclient0x9z"

_fake_env_dir = tempfile.mkdtemp(prefix="preflight-fake-env-")
atexit.register(shutil.rmtree, _fake_env_dir, True)
FAKE_ENV_FILE = Path(_fake_env_dir) / ".env"
FAKE_ENV_FILE.write_text(
    f"AWS_ACCOUNT_ID={_FAKE_ACCOUNT_ID}\n"
    f"COGNITO_USER_POOL_ID={_FAKE_POOL_ID}\n"
    f"COGNITO_UI_CLIENT_ID={_FAKE_UI_CLIENT_ID}\n",
    encoding="utf-8",
)


# Ambient git state would silently redirect these tests at the REAL repository
# (an inherited GIT_DIR makes `git init`/`worktree add` operate on it), and an
# ambient PREFLIGHT_BASE_REF would change what the script under test checks.
# Scrub both classes of variable rather than inheriting them.
_HOSTILE_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG", "GIT_CONFIG_COUNT", "PREFLIGHT_BASE_REF",
)


def _clean_env() -> dict:
    env = dict(os.environ)
    for var in _HOSTILE_ENV:
        env.pop(var, None)
    for key in [k for k in env if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        env.pop(key, None)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    # Point the redaction guard at a FAKE .env by default, so the ancestry
    # tests below (which build repos with none of the real identifiers) don't
    # spuriously fail with "cannot verify". Tests that specifically exercise
    # the guard's own error/found paths override this via `extra_env`.
    env["REDACTION_GUARD_ENV"] = str(FAKE_ENV_FILE)
    return env


def _git(repo: Path, *args: str) -> str:
    """Run a git command in ``repo`` with a hermetic identity/config."""
    env = _clean_env()
    env.update(
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e",
    )
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=env, check=True,
    )
    return out.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _run(target: Path, base_ref: str | None = None, shell: str = "bash", **kwargs):
    env = _clean_env()
    if base_ref is not None:
        env["PREFLIGHT_BASE_REF"] = base_ref
    env.update(kwargs.pop("extra_env", {}))
    return subprocess.run(
        [shell, str(SCRIPT), str(target)],
        capture_output=True, text=True, env=env, **kwargs,
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A throwaway repo with `main` at c2, plus a branch rooted at c1 (stale)."""
    r = tmp_path / "origin"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    c1 = _commit(r, "c1")
    # A branch created from the STALE start-point c1...
    _git(r, "branch", "stale-branch", c1)
    # ...while main moves on.
    _commit(r, "c2")
    _commit(r, "c3")
    # A branch created from the CURRENT tip.
    _git(r, "branch", "fresh-branch", "main")
    return r


# --------------------------------------------------------------------------- #
# The script exists and is executable + committed with the exec bit.
# --------------------------------------------------------------------------- #
def test_script_is_executable():
    assert SCRIPT.is_file(), f"missing {SCRIPT}"
    assert os.access(SCRIPT, os.X_OK), f"{SCRIPT} is not executable (chmod +x)"


# --------------------------------------------------------------------------- #
# PASS path
# --------------------------------------------------------------------------- #
def test_fresh_worktree_passes(repo: Path, tmp_path: Path):
    wt = tmp_path / "wt-fresh"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")

    res = _run(wt)
    assert res.returncode == EXIT_OK, f"expected pass, got {res.returncode}: {res.stderr}"
    assert "OK" in res.stdout
    assert "ancestor of HEAD" in res.stdout


def test_passes_when_branch_is_ahead_of_base(repo: Path, tmp_path: Path):
    """Extra commits ON TOP of a current base are fine — that is normal work."""
    wt = tmp_path / "wt-ahead"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")
    _commit(wt, "feature")

    res = _run(wt)
    assert res.returncode == EXIT_OK, res.stderr


def test_on_base_branch_itself_passes(repo: Path, tmp_path: Path):
    """main is trivially an ancestor of itself."""
    res = _run(repo)
    assert res.returncode == EXIT_OK, res.stderr


# --------------------------------------------------------------------------- #
# FAIL path — the actual hazard
# --------------------------------------------------------------------------- #
def test_stale_worktree_fails_loudly(repo: Path, tmp_path: Path):
    wt = tmp_path / "wt-stale"
    _git(repo, "worktree", "add", str(wt), "stale-branch")

    res = _run(wt)
    assert res.returncode == EXIT_STALE, (
        f"stale base MUST fail with {EXIT_STALE}, got {res.returncode}\n{res.stdout}"
    )
    # Loud: the diagnosis goes to stderr, names the problem and the remedy.
    assert "STALE BASE" in res.stderr
    assert "DO NOT COMMIT" in res.stderr
    assert "NOT an ancestor" in res.stderr
    assert "2 commit(s)" in res.stderr, res.stderr
    assert "rebase" in res.stderr
    assert "git worktree add" in res.stderr


def test_stale_worktree_still_fails_after_local_work(repo: Path, tmp_path: Path):
    """The dangerous case: a clean tree, real work committed, still stale."""
    wt = tmp_path / "wt-stale-work"
    _git(repo, "worktree", "add", str(wt), "stale-branch")
    _commit(wt, "my-feature")

    res = _run(wt)
    assert res.returncode == EXIT_STALE, res.stdout
    assert "STALE BASE" in res.stderr


def test_diverged_branch_fails(repo: Path, tmp_path: Path):
    """Divergence (both sides have unique commits) is also 'base not ancestor'."""
    wt = tmp_path / "wt-div"
    _git(repo, "worktree", "add", str(wt), "stale-branch")
    _commit(wt, "divergent")
    res = _run(wt)
    assert res.returncode == EXIT_STALE


# --------------------------------------------------------------------------- #
# Base-ref selection + error handling
# --------------------------------------------------------------------------- #
def test_base_ref_is_overridable(repo: Path, tmp_path: Path):
    """PREFLIGHT_BASE_REF picks the ref to be caught up with."""
    wt = tmp_path / "wt-override"
    _git(repo, "worktree", "add", str(wt), "stale-branch")

    # Against `main` it is stale...
    assert _run(wt, base_ref="main").returncode == EXIT_STALE
    # ...but against its own tip it is trivially current.
    assert _run(wt, base_ref="stale-branch").returncode == EXIT_OK


def test_missing_base_ref_is_an_error_not_a_pass(repo: Path, tmp_path: Path):
    """A typo'd/absent base ref must NOT silently report success."""
    res = _run(repo, base_ref="no-such-ref")
    assert res.returncode == EXIT_ERROR, res.stdout
    assert "not found" in res.stderr


def test_non_git_directory_is_an_error(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    res = _run(plain)
    assert res.returncode == EXIT_ERROR
    assert "not inside a git work tree" in res.stderr


def test_missing_directory_is_an_error(tmp_path: Path):
    res = _run(tmp_path / "does-not-exist")
    assert res.returncode == EXIT_ERROR
    assert "no such directory" in res.stderr


def test_unborn_head_is_an_error(tmp_path: Path):
    """A repo with no commits cannot be ancestry-checked — error, not pass."""
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q", "-b", "main")
    res = _run(empty)
    assert res.returncode == EXIT_ERROR
    assert "HEAD" in res.stderr


def test_falls_back_to_origin_base_ref(repo: Path, tmp_path: Path):
    """In a clone with only remote-tracking refs, origin/<ref> is used."""
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(repo), str(clone)],
        check=True, capture_output=True, env=_clean_env(),
    )
    # Detach and delete the local `main` so only origin/main remains.
    _git(clone, "checkout", "-q", "--detach", "HEAD~1")
    _git(clone, "branch", "-D", "main")

    res = _run(clone, base_ref="main")
    assert res.returncode == EXIT_STALE, res.stdout
    assert "origin/main" in res.stderr


# --------------------------------------------------------------------------- #
# Portability: the script claims POSIX-sh safety, so prove it under /bin/sh.
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(shutil.which("sh") is None, reason="no /bin/sh")
def test_runs_under_posix_sh(repo: Path, tmp_path: Path):
    fresh = tmp_path / "wt-sh-ok"
    stale = tmp_path / "wt-sh-stale"
    _git(repo, "worktree", "add", str(fresh), "fresh-branch")
    _git(repo, "worktree", "add", str(stale), "stale-branch")

    assert _run(fresh, shell="sh").returncode == EXIT_OK
    assert _run(stale, shell="sh").returncode == EXIT_STALE


def test_defaults_to_cwd_when_no_argument(repo: Path, tmp_path: Path):
    wt = tmp_path / "wt-cwd"
    _git(repo, "worktree", "add", str(wt), "stale-branch")
    res = subprocess.run(
        ["bash", str(SCRIPT)], cwd=str(wt),
        capture_output=True, text=True, env=_clean_env(),
    )
    assert res.returncode == EXIT_STALE, res.stdout


# --------------------------------------------------------------------------- #
# Hardening: a check that can be tricked into a false PASS is worse than none.
# --------------------------------------------------------------------------- #
def test_git_failure_is_an_error_not_a_stale_verdict(repo: Path, tmp_path: Path):
    """A non-1 exit from --is-ancestor means ancestry was NEVER established.

    It must surface as ERROR (2), never be collapsed into STALE and never into
    a pass. Driven with a git shim that fails only on --is-ancestor.
    """
    wt = tmp_path / "wt-shim"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")

    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    real_git = shutil.which("git")
    (shim_dir / "git").write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--is-ancestor" ]; then exit 128; fi\n'
        "done\n"
        f'exec {real_git} "$@"\n',
        encoding="utf-8",
    )
    (shim_dir / "git").chmod(0o755)

    res = _run(wt, extra_env={"PATH": f"{shim_dir}:{os.environ['PATH']}"})
    assert res.returncode == EXIT_ERROR, (
        f"a git failure must be ERROR, got {res.returncode}\n{res.stdout}{res.stderr}"
    )
    assert "ancestry NOT verified" in res.stderr


def test_dash_prefixed_directory_cannot_force_a_false_pass(repo: Path, tmp_path: Path):
    """A dir named `-L` must not be eaten by `cd` as an option (needs `cd --`).

    Without `cd --` the script would chdir to $HOME and cheerfully validate an
    unrelated tree, reporting OK for a stale worktree.
    """
    weird = tmp_path / "-L"
    _git(repo, "worktree", "add", str(weird), "stale-branch")

    # `cd -L` (no operand) lands in $HOME, so point $HOME at a NON-stale repo:
    # the buggy version then validates that and reports OK, while the correct
    # version validates `-L` and reports STALE. Without this the mutant would
    # merely error out and the test would not discriminate.
    decoy = tmp_path / "decoy-home"
    _git(repo, "worktree", "add", str(decoy), "fresh-branch")

    env = _clean_env()
    env["HOME"] = str(decoy)
    # Invoke with the bare, dash-prefixed name from within tmp_path.
    res = subprocess.run(
        ["bash", str(SCRIPT), "-L"], cwd=str(tmp_path),
        capture_output=True, text=True, env=env,
    )
    assert res.returncode == EXIT_STALE, (
        "a stale worktree named '-L' must be reported STALE, not validated "
        f"somewhere else (got rc={res.returncode})\n{res.stdout}{res.stderr}"
    )


def test_dash_prefixed_base_ref_is_rejected():
    """PREFLIGHT_BASE_REF must never be parsed by git as an option."""
    res = _run(Path("."), base_ref="--output=/dev/null")
    assert res.returncode == EXIT_ERROR
    assert "must not start with '-'" in res.stderr


# --------------------------------------------------------------------------- #
# SEC-REDACT-1: the redaction guard, wired in as a second gate.
# --------------------------------------------------------------------------- #
def _seed_secret(wt: Path) -> None:
    """Commit a tracked file containing a known-fake published identifier."""
    (wt / "leaked.txt").write_text(f"account = {_FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(wt, "add", "leaked.txt")
    _git(wt, "commit", "-m", "oops, leaked a fake secret")


def test_preflight_exits_secret_when_guard_finds_something(repo: Path, tmp_path: Path):
    wt = tmp_path / "wt-secret"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")
    _seed_secret(wt)

    res = _run(wt)
    assert res.returncode == EXIT_SECRET, f"expected {EXIT_SECRET}, got {res.returncode}\n{res.stdout}{res.stderr}"
    assert "REDACTION GUARD FAILED" in res.stderr
    assert "DO NOT COMMIT" in res.stderr
    # The guard's own no-leak property is covered in test_redaction_guard.py;
    # the wiring must not leak it either.
    assert _FAKE_ACCOUNT_ID not in (res.stdout + res.stderr)


def test_preflight_exits_error_when_guard_cannot_verify(repo: Path, tmp_path: Path):
    """The guard's 'cannot verify' (2) maps to the preflight's own ERROR (2),
    not to a silent pass and not to a different code."""
    wt = tmp_path / "wt-guard-unverifiable"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")

    res = _run(wt, extra_env={"REDACTION_GUARD_ENV": str(tmp_path / "does-not-exist" / ".env")})
    assert res.returncode == EXIT_ERROR, f"expected {EXIT_ERROR}, got {res.returncode}\n{res.stdout}{res.stderr}"
    assert "redaction guard could not verify" in res.stderr


def test_stale_base_reported_before_secret(repo: Path, tmp_path: Path):
    """Ancestry runs FIRST: a stale worktree that also leaks a secret must be
    reported STALE (1), not SECRET (3) — the guard only runs once ancestry
    passes, per the script's own comment."""
    wt = tmp_path / "wt-stale-and-secret"
    _git(repo, "worktree", "add", str(wt), "stale-branch")
    _seed_secret(wt)

    res = _run(wt)
    assert res.returncode == EXIT_STALE, f"expected {EXIT_STALE}, got {res.returncode}\n{res.stdout}{res.stderr}"
    assert "STALE BASE" in res.stderr


def test_relative_dollar_zero_still_runs_guard(repo: Path, tmp_path: Path):
    """Regression pin: SCRIPT_DIR must resolve BEFORE the `cd -- $TARGET`, so
    invoking the script via a RELATIVE $0 from a cwd other than its own
    directory still finds and runs redaction_guard.sh beside it, rather than
    silently skipping the gate (the 'not found beside this script' tolerated
    case, which was the fail-open bug: resolving $0 after cd'ing into TARGET
    looks for the guard inside the tree being CHECKED instead)."""
    project_root = SCRIPT.parent.parent
    assert (project_root / "scripts" / "redaction_guard.sh").is_file()

    wt = tmp_path / "wt-relative-argv0"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")
    _seed_secret(wt)

    env = _clean_env()
    res = subprocess.run(
        ["bash", "scripts/worktree_preflight.sh", str(wt)],
        cwd=str(project_root),
        capture_output=True, text=True, env=env,
    )
    # If SCRIPT_DIR resolution regressed to "after cd", the guard would be
    # reported "not found beside this script" (tolerated) and this would
    # come back EXIT_OK instead — silently skipping the gate.
    assert res.returncode == EXIT_SECRET, (
        f"expected the guard to run and catch the leak ({EXIT_SECRET}), "
        f"got {res.returncode} — did SCRIPT_DIR resolution regress to "
        f"after the cd?\n{res.stdout}{res.stderr}"
    )
    assert "not found beside this script" not in res.stderr


def test_preflight_from_subdir_still_catches_root_leak(repo: Path, tmp_path: Path):
    """Fail-open #2 (redaction guard pathspec), pinned through the preflight
    wiring: invoking worktree_preflight.sh (default TARGET = cwd) from INSIDE
    a subdirectory of the worktree must still catch a root-level leak via the
    guard, not just report a pass scoped to that subtree."""
    wt = tmp_path / "wt-subdir-leak"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")
    (wt / "AGENT_LOG.md").write_text(f"leak = {_FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(wt, "add", "AGENT_LOG.md")
    _git(wt, "commit", "-m", "root-level leak")

    subdir = wt / "app"
    subdir.mkdir()
    (subdir / "clean.py").write_text("nothing to see here\n", encoding="utf-8")
    _git(wt, "add", "app/clean.py")
    _git(wt, "commit", "-m", "clean subdir file")

    env = _clean_env()
    res = subprocess.run(
        ["bash", str(SCRIPT)], cwd=str(subdir),
        capture_output=True, text=True, env=env,
    )
    assert res.returncode == EXIT_SECRET, (
        f"invoking preflight from inside a subdirectory must still detect "
        f"the root-level leak; got {res.returncode}\n{res.stdout}{res.stderr}"
    )


def test_missing_guard_is_an_error_not_a_silent_skip(repo: Path, tmp_path: Path):
    """Fail-open #4: worktree_preflight.sh must NOT tolerate a missing
    redaction_guard.sh beside it. An earlier draft skipped the gate silently
    "for synthetic fixture repos" whenever the guard file was absent — that
    tolerance is removed, and its absence must now be ERROR (2), never a pass.

    Reproduced by copying ONLY worktree_preflight.sh into a scratch `scripts/`
    directory with no `redaction_guard.sh` beside it, then invoking that copy
    directly (SCRIPT_DIR resolves to that scratch directory)."""
    wt = tmp_path / "wt-no-guard"
    _git(repo, "worktree", "add", str(wt), "fresh-branch")

    lonely_scripts = tmp_path / "lonely-scripts"
    lonely_scripts.mkdir()
    lonely_copy = lonely_scripts / "worktree_preflight.sh"
    shutil.copy(SCRIPT, lonely_copy)
    lonely_copy.chmod(0o755)
    assert not (lonely_scripts / "redaction_guard.sh").exists()

    env = _clean_env()
    res = subprocess.run(
        ["bash", str(lonely_copy), str(wt)],
        capture_output=True, text=True, env=env,
    )
    assert res.returncode == EXIT_ERROR, (
        f"a missing redaction guard must be ERROR ({EXIT_ERROR}), never a "
        f"silent pass; got {res.returncode}\n{res.stdout}{res.stderr}"
    )
    assert "redaction guard missing" in res.stderr


def test_remediation_text_is_shell_quoted(repo: Path, tmp_path: Path):
    """The printed remediation is copy-pasted by humans and agents alike.

    A path containing a single quote must not close the quoting and leave the
    remainder as live shell.
    """
    nasty = tmp_path / "a'b"
    _git(repo, "worktree", "add", str(nasty), "stale-branch")

    res = _run(nasty)
    assert res.returncode == EXIT_STALE
    # POSIX-safe escaping of `'` is `'\''`; the raw unescaped path must not appear.
    assert "'\\''" in res.stderr, res.stderr
    assert f"git worktree remove '{nasty}'" not in res.stderr
