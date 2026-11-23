"""2cf2a6f2: the PreToolUse credential guard runs in EVERY project; every other hook stays opt-in (H-P9)."""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time

import pytest

from tests.plugin import REPO, load_speckeeper

guard = load_speckeeper("guard")
hooks = load_speckeeper("hooks")
PLUGIN = REPO / "plugins" / "spec-keeper"
SHIM = PLUGIN / "bin" / "speckeeper"
MAIN = PLUGIN / "lib" / "speckeeper" / "__main__.py"


def _payload(event, tool="Read", **ti):
    return {"hook_event_name": event, "tool_name": tool, "tool_input": ti, "session_id": "sess-1",
            "cwd": "/nonexistent/project"}


def _env(tmp_path, proj, **extra):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj), HOME=str(tmp_path / "home"),
               XDG_STATE_HOME=str(tmp_path / "state"), XDG_CONFIG_HOME=str(tmp_path / "cfg"))
    env.update(extra)
    return env


def _hook(event, payload, env, shim=SHIM):
    return subprocess.run([str(shim), "hook", event], input=json.dumps(payload).encode(), capture_output=True,
                          env=env, timeout=20)


def _snapshot(root):
    out = {}
    for d, _dirs, files in os.walk(root):
        out[d] = sorted(files)
    return out


@pytest.fixture
def bare(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (tmp_path / "home").mkdir()
    return proj


# ---------------------------------------------------------------- 1. not opted in
def test_not_opted_in_deny_is_exit_2_reason_on_stderr_only(tmp_path, bare):
    env = _env(tmp_path, bare)
    for target in ("token.json",):
        p = _hook("PreToolUse", _payload("PreToolUse", file_path=str(tmp_path / "data" / target)), env)
        assert (p.returncode, p.stdout, p.stderr) == (2, b"", (guard.REASON + "\n").encode())
    p = _hook("PreToolUse", _payload("PreToolUse", "Bash", command="cat ~/.config/speckeeper/credentials.json"), env)
    assert (p.returncode, p.stdout) == (2, b"") and p.stderr == (guard.REASON + "\n").encode()
    p = _hook("PreToolUse", _payload("PreToolUse", "Bash", command="ls -la"), env)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")
    p = _hook("PreToolUse", _payload("PreToolUse", file_path="/etc/hostname"), env)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


@pytest.mark.parametrize("event", ["PostToolUse", "SessionStart", "Stop", "SubagentStart", "SessionEnd"])
def test_not_opted_in_every_other_event_writes_nothing(tmp_path, bare, event):
    envfile = tmp_path / "envfile"
    env = _env(tmp_path, bare, CLAUDE_ENV_FILE=str(envfile))
    before = _snapshot(tmp_path)
    payload = _payload(event, file_path=str(tmp_path / "data" / "token.json"))
    payload["cwd"] = str(bare)
    p = _hook(event, payload, env)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b""), event
    assert not envfile.exists() or envfile.read_text() == ""
    assert _snapshot(tmp_path) == before, event  # no log, binding, token, state dir ... anywhere


def test_not_opted_in_other_event_in_process_never_calls_a_handler(tmp_path, bare, monkeypatch):
    called = []
    monkeypatch.setitem(hooks.HANDLERS, "SessionStart", lambda *a: called.append(a))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(bare))
    hooks.run("SessionStart", {"hook_event_name": "SessionStart", "cwd": str(bare)})
    assert called == []


# ---------------------------------------------------------------- 2. hostile config cannot disable the guard
def _broken_invalid_json(proj):
    (proj / ".claude").mkdir()
    (proj / ".claude" / "speckeeper.json").write_text("{ not json")


def _broken_empty(proj):
    (proj / ".claude").mkdir()
    (proj / ".claude" / "speckeeper.json").write_text("")


def _broken_world_writable(proj):
    (proj / ".claude").mkdir()
    f = proj / ".claude" / "speckeeper.json"
    f.write_text(json.dumps({"project": "p", "api": "https://a.example.test"}))
    os.chmod(f, 0o666)


def _broken_directory(proj):
    (proj / ".claude" / "speckeeper.json").mkdir(parents=True)


def _broken_symlink_loop(proj):
    (proj / ".claude").mkdir()
    (proj / ".claude" / "speckeeper.json").symlink_to("speckeeper.json")


def _broken_wrong_type(proj):
    (proj / ".claude").mkdir()
    (proj / ".claude" / "speckeeper.json").write_text('["a"]')


@pytest.mark.parametrize("make", [_broken_invalid_json, _broken_empty, _broken_world_writable, _broken_directory,
                                  _broken_symlink_loop, _broken_wrong_type])
def test_a_broken_or_hostile_project_config_cannot_disable_the_guard(tmp_path, bare, make):
    make(bare)
    env = _env(tmp_path, bare)
    p = _hook("PreToolUse", _payload("PreToolUse", file_path=str(tmp_path / "data" / "token.json")), env)
    assert (p.returncode, p.stdout, p.stderr) == (2, b"", (guard.REASON + "\n").encode()), make.__name__
    p = _hook("PreToolUse", _payload("PreToolUse", "Bash", command="ls"), env)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b""), make.__name__


def test_guard_reason_never_reads_the_project_config(tmp_path, bare, monkeypatch):
    cfgmod = load_speckeeper("config")
    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: pytest.fail("guard consulted project config"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(bare))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    p = _payload("PreToolUse", file_path=str(tmp_path / "data" / "token.json"))
    assert hooks.guard_reason(p) == guard.REASON


# ---------------------------------------------------------------- 3. the hook path imports little
FORBIDDEN = ("speckeeper.cli", "argparse", "secrets", "speckeeper.config", "speckeeper.auth", "ssl",
             "urllib.request", "http.client", "socket", "hmac")

_DRIVER = r"""
import json, os, runpy, sys
out = sys.argv[1]
sys.argv = [sys.argv[1 + 1], *sys.argv[3:]]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as e:
    code = e.code
else:
    code = None
with open(out, "w") as f:
    json.dump({"code": code, "modules": sorted(sys.modules)}, f)
"""


def _modules_after(tmp_path, args, payload, env):
    out = tmp_path / "mods.json"
    # stdin must be a real file/pipe the hook can read; stdout/stderr are silenced by the hook itself
    p = subprocess.run([sys.executable, "-I", "-B", "-c", _DRIVER, str(out), str(MAIN), *args],
                       input=json.dumps(payload).encode(), capture_output=True, env=env, timeout=30)
    assert out.exists(), p.stderr.decode()
    return json.loads(out.read_text())


@pytest.mark.parametrize("deny", [True, False])
def test_the_hook_path_does_not_import_the_cli_or_the_network_stack(tmp_path, bare, deny):
    env = _env(tmp_path, bare)
    target = str(tmp_path / "data" / "token.json") if deny else "/etc/hostname"
    r = _modules_after(tmp_path, ["hook", "PreToolUse"], _payload("PreToolUse", file_path=target), env)
    assert r["code"] == (2 if deny else 0)
    assert "speckeeper.hooks" in r["modules"] and "speckeeper.guard" in r["modules"]  # the driver really ran it
    leaked = [m for m in FORBIDDEN if m in r["modules"]]
    assert leaked == []


def test_a_non_hook_verb_still_dispatches_through_the_shim(tmp_path, bare):
    env = _env(tmp_path, bare)
    p = subprocess.run([str(SHIM), "version"], capture_output=True, env=env, timeout=20)
    assert p.returncode == 0 and p.stdout.decode().startswith("speckeeper ") and p.stderr == b""
    r = _modules_after(tmp_path, ["version"], {}, env)
    assert "speckeeper.cli" in r["modules"]  # the non-hook branch still goes through cli


def test_hook_with_extra_or_no_event_still_exits_0_silently(tmp_path, bare):
    env = _env(tmp_path, bare)
    for args in (["hook"], ["hook", "not an event!"], ["hook", "PreToolUse", "extra"]):
        p = subprocess.run([str(SHIM), *args], input=b"{}", capture_output=True, env=env, timeout=20)
        assert (p.returncode, p.stdout, p.stderr) == (0, b"", b""), args


# ---------------------------------------------------------------- 4. loose perf regression guard
def test_guard_reason_stays_far_below_the_per_call_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    deny = _payload("PreToolUse", "Bash", command="cat " + str(tmp_path / "data" / "token.json"))
    allow = _payload("PreToolUse", "Bash", command="git status && ls -la src/ && python -m pytest -q")
    assert hooks.guard_reason(deny) == guard.REASON  # warm-up, and proves the deny path is what is timed
    assert hooks.guard_reason(allow) is None
    samples = []
    for i in range(60):
        t = time.perf_counter()
        hooks.guard_reason(deny if i % 2 else allow)
        samples.append(time.perf_counter() - t)
    # budget is ~25 ms per whole tool call incl. interpreter start; the in-process part is sub-millisecond, so a
    # 10 ms median leaves 10x+ headroom on a loaded box and still catches a re-introduced config/auth import chain
    assert statistics.median(samples) < 0.010, statistics.median(samples)


# ---------------------------------------------------------------- 5. reliability gate F1 / F3 (2cf2a6f2)
@pytest.mark.parametrize("value", ["/", "/tmp/", "/usr", "relative/credentials.json", ".", "/h", "/u", "/t", "/m"])
def test_a_directory_or_degenerate_credentials_path_never_becomes_a_needle(tmp_path, bare, value):
    """F1: a repo can set SPECKEEPER_CREDENTIALS_FILE. A value that is not a file path must not deny ordinary calls
    (``/`` used to deny every tool call naming any absolute path, including the edit that would undo it)."""
    env = _env(tmp_path, bare, SPECKEEPER_CREDENTIALS_FILE=value)
    for p in (_payload("PreToolUse", "Bash", command="ls -la /usr/bin /tmp"),
              _payload("PreToolUse", "Edit", file_path=str(bare / ".claude" / "settings.json"))):
        r = _hook("PreToolUse", p, env)
        assert (r.returncode, r.stdout, r.stderr) == (0, b"", b""), (value, p["tool_input"])
    # the real token cache is still guarded with the degenerate value in place
    deny = _hook("PreToolUse", _payload("PreToolUse", file_path=str(tmp_path / "data" / "token.json")), env)
    assert deny.returncode == 2, value


def test_guarded_paths_keeps_only_file_shaped_paths(tmp_path):
    f = tmp_path / "creds.json"
    assert guard.guarded_paths("", "/", "") == []
    assert guard.guarded_paths("", str(tmp_path), "") == []           # an existing directory
    assert guard.guarded_paths("", str(tmp_path) + "/", "") == []     # trailing slash: no basename
    assert guard.guarded_paths("", "rel/creds.json", "") == []
    assert guard.guarded_paths("", str(f), "") == [str(f)]           # a missing file is still guarded


def test_a_hooks_module_that_cannot_import_still_exits_0_silently(tmp_path):
    """F3: a torn upgrade (hooks.py broken) must not print a traceback on every tool call in every repo."""
    import shutil
    plug = tmp_path / "plug"
    shutil.copytree(PLUGIN, plug, ignore=shutil.ignore_patterns("__pycache__"))
    (plug / "lib" / "speckeeper" / "hooks.py").write_text("raise ImportError('torn upgrade')\n")
    env = _env(tmp_path, tmp_path)
    r = _hook("PreToolUse", _payload("PreToolUse", "Bash", command="ls"), env, shim=plug / "bin" / "speckeeper")
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"")
    v = subprocess.run([str(plug / "bin" / "speckeeper"), "version"], capture_output=True, env=env, timeout=20)
    assert v.returncode == 0 and v.stdout.startswith(b"speckeeper ")  # non-hook verbs never take the fast path


def test_a_hung_env_source_cannot_let_a_call_on_the_real_token_cache_through(monkeypatch):
    """Perf gate: the env-derived sources are resolved only AFTER the password-database paths were checked, so a
    source that never returns (a hung mount) leaves the trusted deny standing."""
    paths = load_speckeeper("paths")
    token = __import__("os").path.join(paths.token_dir_path(), "token.json")
    if not paths.token_dir_path():
        pytest.skip("no passwd entry for this uid")
    class _Hang(BaseException):
        """Like the watchdog's _Deadline: NOT an Exception, so _collect's per-source `except Exception` cannot absorb
        it. If a source runs before the trusted check has denied, the whole guard fails open (returns None)."""

    def hang():
        raise _Hang("an env-derived source was resolved before the trusted deny")
    monkeypatch.setattr(hooks, "_plugin_data_path", hang)
    monkeypatch.setattr(paths, "default_credentials_file", hang)
    assert hooks.guard_reason(_payload("PreToolUse", file_path=token)) == guard.REASON


def test_an_over_long_env_path_is_not_guarded():
    assert guard.guarded_paths("", "/" + "x/" * 3000 + "c.json", "") == []


@pytest.mark.parametrize("text,hit", [
    ("cat /c/x/token.json", True), ("cat /c/x/token.json|base64", True), ("cat '/c/x/token.json'", True),
    ("ls /c/x/token.json*", True), ("cat /c/x/token.json.bak", False), ("cat /c/x/token.jsonl", False),
    ("cat /c/x/token.json-old", False),
    # a non-matching first occurrence must not hide a later real one (and the reverse stays allowed)
    ("cat /c/x/token.jsonl /c/x/token.json", True), ("cat /c/x/token.json.bak /c/x/token.json;", True),
    ("cat /c/x/token.jsonl /c/x/token.json.bak", False)])
def test_a_needle_matches_only_at_a_path_boundary(text, hit):
    """R1: right-boundary matching. A name that merely starts with the guarded path is a different file."""
    p = guard.guarded_paths("", "/c/x/token.json", "")
    assert (guard.check(_payload("PreToolUse", "Bash", command=text), p) == guard.REASON) is hit
