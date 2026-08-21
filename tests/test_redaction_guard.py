"""SEC-REDACT-1: scripts/redaction_guard.sh — the published-identifier guard.

`CLAUDE.md` -> "Secrets & safety (hard rules)" forbids writing the AWS
account id, the Cognito user-pool id, or a Cognito app-client id into a
tracked file (this repo is PUBLIC). That rule regressed twice by hand, so
this script mechanically enforces it: read the real values from the
gitignored `.env`, then grep the tracked tree (working tree AND index) for
them. It must never echo the value it found.

These tests build throwaway git repos under pytest's ``tmp_path`` (never
inside this repo) and need no database, so they run standalone:

    pytest tests/test_redaction_guard.py -q --noconftest
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "scripts" / "redaction_guard.sh"

EXIT_CLEAN = 0
EXIT_FOUND = 1
EXIT_ERROR = 2

_HOSTILE_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG", "GIT_CONFIG_COUNT", "REDACTION_GUARD_ENV",
)


def _clean_env() -> dict:
    env = dict(os.environ)
    for var in _HOSTILE_ENV:
        env.pop(var, None)
    for key in [k for k in env if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        env.pop(key, None)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    return env


def _git(repo: Path, *args: str) -> str:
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


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


def _run(target: Path, *, env_file: Path | None = None, extra_env: dict | None = None):
    env = _clean_env()
    if env_file is not None:
        env["REDACTION_GUARD_ENV"] = str(env_file)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["sh", str(GUARD), str(target)],
        capture_output=True, text=True, env=env,
    )


# --------------------------------------------------------------------------- #
# Fake identifiers. NEVER the real values — see CLAUDE.md "Secrets & safety".
# These are >=6 chars each and chosen not to collide with anything else these
# tests write into a synthetic repo.
# --------------------------------------------------------------------------- #
FAKE_ACCOUNT_ID = "900123456789"
FAKE_POOL_ID = "eu-test-1_FAKEPOOL0X9Z"
FAKE_POOL_SUFFIX = FAKE_POOL_ID.split("_", 1)[1]  # "FAKEPOOL0X9Z"
FAKE_UI_CLIENT_ID = "fakeuiclient0x9z"


def _write_env(path: Path, **overrides: str) -> Path:
    values = {
        "AWS_ACCOUNT_ID": FAKE_ACCOUNT_ID,
        "COGNITO_USER_POOL_ID": FAKE_POOL_ID,
        "COGNITO_UI_CLIENT_ID": FAKE_UI_CLIENT_ID,
    }
    values.update(overrides)
    env_file = path / ".env"
    lines = [f"{k}={v}\n" for k, v in values.items() if v is not None]
    env_file.write_text("".join(lines), encoding="utf-8")
    return env_file


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    _init_repo(r)
    return r


@pytest.fixture()
def fake_env(tmp_path: Path) -> Path:
    envdir = tmp_path / "envhome"
    envdir.mkdir()
    return _write_env(envdir)


def test_script_is_executable():
    assert GUARD.is_file(), f"missing {GUARD}"
    assert os.access(GUARD, os.X_OK), f"{GUARD} is not executable (chmod +x)"


def test_clean_repo_passes(repo: Path, fake_env: Path):
    res = _run(repo, env_file=fake_env)
    assert res.returncode == EXIT_CLEAN, res.stderr
    assert "CLEAN" in res.stdout


def test_found_value_reports_hit_without_leaking_value(repo: Path, fake_env: Path):
    """A tracked file with a seeded value: exit 1, `file:line` reported, but
    the value itself must NEVER appear in stdout or stderr."""
    bad = repo / "config.txt"
    bad.write_text(f"account = {FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(repo, "add", "config.txt")
    _git(repo, "commit", "-m", "oops")

    res = _run(repo, env_file=fake_env)
    assert res.returncode == EXIT_FOUND, res.stdout + res.stderr
    combined = res.stdout + res.stderr
    assert "config.txt:1" in combined
    # Load-bearing: the guard must never echo the secret it found.
    assert FAKE_ACCOUNT_ID not in combined


def test_missing_env_is_error_not_a_pass(repo: Path, tmp_path: Path):
    """No .env findable anywhere: fail closed (2), never a silent pass."""
    empty_home = tmp_path / "no-env-here"
    empty_home.mkdir()
    env = _clean_env()
    env["HOME"] = str(empty_home)
    res = subprocess.run(
        ["sh", str(GUARD), str(repo)],
        capture_output=True, text=True, env=env,
    )
    assert res.returncode == EXIT_ERROR, res.stdout + res.stderr
    assert "could not verify" in res.stderr


def test_missing_required_key_is_error_not_a_pass(repo: Path, tmp_path: Path):
    """.env exists but a required key is empty: fail closed (2)."""
    envdir = tmp_path / "envhome2"
    envdir.mkdir()
    env_file = _write_env(envdir, COGNITO_UI_CLIENT_ID="")
    res = _run(repo, env_file=env_file)
    assert res.returncode == EXIT_ERROR, res.stdout + res.stderr
    assert "COGNITO_UI_CLIENT_ID" in res.stderr


def test_pool_id_suffix_alone_is_caught(repo: Path, fake_env: Path):
    """The partial-leak case: only the suffix after `_` appears, not the
    whole pool id. A naive whole-value grep would miss this."""
    bad = repo / "notes.md"
    bad.write_text(f"pool suffix leaked: {FAKE_POOL_SUFFIX}\n", encoding="utf-8")
    _git(repo, "add", "notes.md")
    _git(repo, "commit", "-m", "leak suffix only")

    res = _run(repo, env_file=fake_env)
    assert res.returncode == EXIT_FOUND, res.stdout + res.stderr
    assert "notes.md:1" in (res.stdout + res.stderr)


def test_scans_index_as_well_as_working_tree(repo: Path, fake_env: Path):
    """A value staged but reverted in the working tree must still be caught
    — the guard scans the INDEX too, not only the checked-out files."""
    target = repo / "staged.txt"
    target.write_text(f"secret={FAKE_UI_CLIENT_ID}\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")
    # Revert the working-tree content WITHOUT re-adding, so HEAD/working tree
    # is clean but the index still holds the bad value.
    target.write_text("nothing to see here\n", encoding="utf-8")

    res = _run(repo, env_file=fake_env)
    assert res.returncode == EXIT_FOUND, res.stdout + res.stderr
    assert "staged.txt" in (res.stdout + res.stderr)


def test_implausibly_short_value_refused(repo: Path, tmp_path: Path):
    """A value under 6 chars would turn the guard into noise; refuse rather
    than grep for it."""
    envdir = tmp_path / "envhome3"
    envdir.mkdir()
    env_file = _write_env(envdir, AWS_ACCOUNT_ID="123")
    res = _run(repo, env_file=env_file)
    assert res.returncode == EXIT_ERROR, res.stdout + res.stderr


# --------------------------------------------------------------------------- #
# Regression pins for the four fail-open paths found by review (SEC-REDACT-1).
# Each pin was confirmed to FAIL against a scratch copy of the guard with the
# corresponding fix reverted, then confirmed to pass again once restored.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "malformed_value,label",
    [
        (f"{FAKE_ACCOUNT_ID}   \n", "trailing_spaces"),
        (f"{FAKE_ACCOUNT_ID}\t\n", "trailing_tab"),
        (f"{FAKE_ACCOUNT_ID} # prod\n", "inline_comment"),
        ("$OTHER_VAR\n", "unexpanded_var"),
    ],
)
def test_malformed_env_value_never_yields_clean_with_leak_present(
    repo: Path, tmp_path: Path, malformed_value: str, label: str
):
    """Fail-open #1: a malformed AWS_ACCOUNT_ID line in .env (trailing
    whitespace, an inline `# comment`, or an unexpanded `$VAR`) must never let
    a real leak through as CLEAN. `env_value()` now strips trailing whitespace
    and `require_well_formed()` dies (2) on anything left outside
    [A-Za-z0-9_-]. This test only pins "never 0" — trailing-space/tab resolve
    to a genuine FOUND(1) once stripped, the comment/$VAR cases resolve to an
    unverifiable ERROR(2) — see the docstring on require_well_formed in the
    script for the reasoning."""
    bad = repo / "config.txt"
    bad.write_text(f"account = {FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(repo, "add", "config.txt")
    _git(repo, "commit", "-m", "leak the account id")

    envdir = tmp_path / f"envhome-malformed-{label}"
    envdir.mkdir()
    env_file = envdir / ".env"
    env_file.write_text(
        f"AWS_ACCOUNT_ID={malformed_value}"
        f"COGNITO_USER_POOL_ID={FAKE_POOL_ID}\n"
        f"COGNITO_UI_CLIENT_ID={FAKE_UI_CLIENT_ID}\n",
        encoding="utf-8",
    )

    res = _run(repo, env_file=env_file)
    assert res.returncode != EXIT_CLEAN, (
        f"[{label}] a malformed .env value must never yield CLEAN with a "
        f"real leak present; got {res.returncode}\n{res.stdout}{res.stderr}"
    )


def test_subdir_target_still_scans_whole_repo(repo: Path, fake_env: Path):
    """Fail-open #2: the pathspec must be the repository ROOT (`:/`), not `.`.
    With `.` the scan covered only the current directory downward, so passing
    a subdirectory as TARGET reported a repo-wide CLEAN while a root-level
    tracked file still leaked."""
    (repo / "AGENT_LOG.md").write_text(f"leak = {FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(repo, "add", "AGENT_LOG.md")
    _git(repo, "commit", "-m", "root-level leak")

    subdir = repo / "app"
    subdir.mkdir()
    (subdir / "clean.py").write_text("nothing to see here\n", encoding="utf-8")
    _git(repo, "add", "app/clean.py")
    _git(repo, "commit", "-m", "clean subdir file")

    res = _run(subdir, env_file=fake_env)
    assert res.returncode == EXIT_FOUND, (
        f"scanning with a subdirectory as TARGET must still catch a "
        f"root-level leak; got {res.returncode}\n{res.stdout}{res.stderr}"
    )
    assert "AGENT_LOG.md:1" in (res.stdout + res.stderr)


def test_corrupt_index_is_error_not_clean(repo: Path, fake_env: Path):
    """Fail-open #3: a `git grep` failure (e.g. a corrupt index) must surface
    as ERROR (2), never be swallowed into CLEAN (0). Pins two historical bugs
    at once: `2>/dev/null || true` on each `git grep`, and running both scans
    inside a `{ scan; scan; } | awk` PIPELINE SUBSHELL, where `die`'s `exit`
    only killed the subshell and awk saw an empty stream — a `git grep`
    failure (exit 128 here) then read back as a clean, empty result."""
    bad = repo / "config.txt"
    bad.write_text(f"account = {FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(repo, "add", "config.txt")
    _git(repo, "commit", "-m", "leak")

    index_path = repo / ".git" / "index"
    original_index = index_path.read_bytes()
    try:
        index_path.write_bytes(b"GARBAGE")
        res = _run(repo, env_file=fake_env)
        assert res.returncode == EXIT_ERROR, (
            f"a corrupt index must surface as ERROR ({EXIT_ERROR}), never "
            f"CLEAN; got {res.returncode}\n{res.stdout}{res.stderr}"
        )
    finally:
        index_path.write_bytes(original_index)

    # Sanity: with the index restored, the underlying leak is still caught —
    # proves the ERROR above was really about the corrupt index, not a repo
    # left broken by this test.
    sanity = _run(repo, env_file=fake_env)
    assert sanity.returncode == EXIT_FOUND, sanity.stdout + sanity.stderr


def test_colon_in_path_reported_with_correct_line_number(repo: Path, fake_env: Path):
    """Output is NUL-delimited (`git grep -z`, `awk -F'\\0'`) rather than
    colon-split, so a path containing a literal colon must still be reported
    with its correct line number rather than being mis-split on the colon."""
    weird_dir = repo / "di:r"
    weird_dir.mkdir()
    weird_file = weird_dir / "f:x.txt"
    weird_file.write_text(f"padding line\naccount = {FAKE_ACCOUNT_ID}\n", encoding="utf-8")
    _git(repo, "add", "di:r/f:x.txt")
    _git(repo, "commit", "-m", "leak in a colon-bearing path")

    res = _run(repo, env_file=fake_env)
    assert res.returncode == EXIT_FOUND, res.stdout + res.stderr
    combined = res.stdout + res.stderr
    assert "di:r/f:x.txt:2" in combined, combined
