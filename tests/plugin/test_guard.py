"""CCPLUGIN-6: the best-effort PreToolUse credential guard (not a security boundary)."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.plugin import FIXTURES, REPO, load_speckeeper

guard = load_speckeeper("guard")
PLUGIN = REPO / "plugins" / "spec-keeper"
SHIM = PLUGIN / "bin" / "speckeeper"


def _payload(tool, **ti):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": ti, "session_id": "s",
            "cwd": "/fixture/project"}


@pytest.fixture
def paths(tmp_path):
    data = tmp_path / "plugins" / "data" / "spec-keeper-inline"
    data.mkdir(parents=True)
    creds = tmp_path / ".config" / "speckeeper" / "credentials.json"
    return {"data": str(data), "creds": str(creds), "list": guard.guarded_paths(str(data), str(creds)),
            "home": str(tmp_path)}


@pytest.mark.parametrize("make", [
    lambda p: _payload("Read", file_path=os.path.join(p["data"], "token.json")),
    lambda p: _payload("Bash", command="cat " + os.path.join(p["data"], "token.json")),
    lambda p: _payload("Bash", command="cat '" + p["creds"] + "'"),
    lambda p: _payload("Bash", command='cat "' + p["creds"] + '" | base64'),
    lambda p: _payload("Bash", command="cat " + p["creds"].replace("/", "\\/")),
    lambda p: _payload("Grep", pattern="x", path=p["creds"]),
    lambda p: _payload("Edit", file_path=p["creds"], old_string="a", new_string="b"),
])
def test_direct_and_quoted_forms_are_denied(paths, make):
    assert guard.check(make(paths), paths["list"]) == guard.REASON


def test_home_relative_forms_are_denied(paths, monkeypatch):
    monkeypatch.setenv("HOME", paths["home"])
    rel = paths["creds"][len(paths["home"]):]
    lst = guard.guarded_paths(paths["data"], paths["creds"])
    for cmd in ("cat ~" + rel, "cat $HOME" + rel):
        assert guard.check(_payload("Bash", command=cmd), lst) == guard.REASON


@pytest.mark.parametrize("payload", [
    _payload("Bash", command="ls -la"),
    _payload("Read", file_path="/fixture/project/token.json"),        # an unrelated file of the same basename
    _payload("Bash", command="cat package.json"),
    _payload("WebFetch", url="https://example.test/token.json"),       # not a guarded tool
    {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "x"}},
    {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": "not-a-dict"},
    {},
])
def test_unrelated_or_malformed_calls_are_allowed(paths, payload):
    assert guard.check(payload, paths["list"]) is None


def test_the_hook_denies_with_exit_2_and_reason_on_stderr(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "p", "api": "https://a.example.test"}))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj), HOME=str(tmp_path))
    deny = _payload("Read", file_path=str(data / "token.json"))
    p = subprocess.run([str(SHIM), "hook", "PreToolUse"], input=json.dumps(deny).encode(), capture_output=True,
                       env=env, timeout=10)
    assert p.returncode == 2 and p.stdout == b"" and b"spec-keeper:" in p.stderr
    allow = _payload("Read", file_path="/fixture/project/README.md")
    p = subprocess.run([str(SHIM), "hook", "PreToolUse"], input=json.dumps(allow).encode(), capture_output=True,
                       env=env, timeout=10)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")
    p = subprocess.run([str(SHIM), "hook", "PreToolUse"], input=b"not json", capture_output=True, env=env, timeout=10)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")  # parse trouble fails open


def test_guard_is_registered_for_the_file_and_shell_tools():
    spec = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    pre = spec["hooks"]["PreToolUse"]
    matchers = {g["matcher"] for g in pre}
    assert any(set(guard.GUARDED_TOOLS) <= set(m.split("|")) for m in matchers)


def test_the_approved_origins_file_is_guarded(paths):
    approvals = os.path.join(paths["home"], ".config", "speckeeper", "origins.json")
    lst = guard.guarded_paths(paths["data"], paths["creds"], approvals)
    for p in (_payload("Edit", file_path=approvals, old_string="a", new_string="b"),
              _payload("Write", file_path=approvals, content="{}"),
              _payload("Bash", command="echo '{}' > '%s'" % approvals),
              _payload("Bash", command="cd ~/.config/speckeeper && vi origins.json")):
        assert guard.check(p, lst) == guard.REASON
    assert guard.check(_payload("Read", file_path="/fixture/project/origins.json"), lst) is None


# ------------------------------------------------------------------ reliability gate (CCPLUGIN-6)
LIB = PLUGIN / "lib"


def test_the_guard_loads_neither_config_auth_nor_the_network_stack(tmp_path):
    code = ("import sys; sys.path.insert(0, %r); from speckeeper import hooks; "
            "r = hooks.guard_reason({'hook_event_name': 'PreToolUse', 'tool_name': 'Read', "
            "'tool_input': {'file_path': '/x/token.json'}, 'cwd': %r}); "
            "print(r is not None, 'speckeeper.auth' in sys.modules, 'urllib.request' in sys.modules, 'ssl' in sys.modules,"
            " 'speckeeper.config' in sys.modules)"
            % (str(LIB), str(tmp_path)))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    out = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=str(tmp_path), capture_output=True,
                         env=env, timeout=30).stdout.decode().split()
    # No project config here; /x/token.json is not one of the plugin's guarded paths, so it is allowed. What this
    # proves is that config, auth and the network stack stay unloaded on the guard path.
    assert out == ["False", "False", "False", "False", "False"]


def _opted_in(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "p", "api": "https://a.example.test"}))
    return proj


def test_a_broken_data_dir_drops_only_its_own_path(tmp_path, monkeypatch):
    hooks = load_speckeeper("hooks")
    proj = _opted_in(tmp_path)
    (tmp_path / "afile").write_text("x")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "afile" / "sub"))  # parent is a file
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(proj))
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", str(tmp_path / "c" / "credentials.json"))
    p = _payload("Read", file_path=str(tmp_path / "c" / "credentials.json"))
    assert hooks.guard_reason(p) == guard.REASON
    assert not (tmp_path / "afile" / "sub").exists()  # nothing was created on the hot path


def test_the_deny_reason_survives_a_closed_stdout(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    proj = _opted_in(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj))
    deny = json.dumps(_payload("Read", file_path=str(data / "token.json"))).encode()
    p = subprocess.run(["sh", "-c", 'exec "$0" hook PreToolUse >&-', str(SHIM)], input=deny,
                       stderr=subprocess.PIPE, env=env, timeout=10)
    assert p.returncode == 2 and b"spec-keeper:" in p.stderr


# ---- test-engineer gate additions (CCPLUGIN-6), applied to the reworked module
# ------------------------------------------------------------------ test-engineer additions (mutation gaps)
# Pure-string paths (no tmp dir) so no directory name in the fixture can accidentally "name the plugin".
DATA, CREDS, APPR = "/d/mydata", "/c/cfgdir/credentials.json", "/a/apprdir/origins.json"
PATHS = guard.guarded_paths(DATA, CREDS, APPR)


def test_the_needle_list_is_exactly_the_three_files_and_their_spellings(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    p = guard.guarded_paths("/home/u/.local/share/pd", "/home/u/.config/speckeeper/credentials.json",
                            "/home/u/.config/speckeeper/origins.json")
    assert p[:3] == ["/home/u/.local/share/pd/token.json", "/home/u/.config/speckeeper/credentials.json",
                     "/home/u/.config/speckeeper/origins.json"]
    needles = set(guard._needles(p))
    for rel in (".local/share/pd/token.json", ".config/speckeeper/credentials.json", ".config/speckeeper/origins.json"):
        assert {"/home/u/" + rel, "~/" + rel, "$HOME/" + rel} <= needles
    assert {"token.json", "credentials.json", "origins.json"} <= needles
    assert guard.guarded_paths("/d", "", "") == ["/d/token.json"]  # empty paths are dropped, not guarded as ""


def test_a_symlinked_guarded_path_also_guards_its_real_location(tmp_path):
    real = tmp_path / "kd4"
    real.mkdir()
    (tmp_path / "zq9").symlink_to(real)
    link_creds = str(tmp_path / "zq9" / "credentials.json")
    lst = guard.guarded_paths(DATA, link_creds, APPR)
    assert os.path.realpath(link_creds) in lst and link_creds in lst
    assert guard.check(_payload("Bash", command="cat " + str(real / "credentials.json")), lst) == guard.REASON
    assert guard.check(_payload("Bash", command="cat " + link_creds), lst) == guard.REASON


@pytest.mark.parametrize("cmd", [
    "cat /d/mydata/token.json", "cat /c/cfgdir/credentials.json", "cat /a/apprdir/origins.json",
    "cd /d/mydata && cat token.json", "cd /c/cfgdir && cat credentials.json", "cd /a/apprdir && vi origins.json",
    "cat /w/spec-keeper/token.json", "cat /w/speckeeper/credentials.json", "cat /w/spec-keeper/origins.json",
    "cat /w/speckeeper/origins.json", "cd ~/.config/speckeeper && cat credentials.json",
])
def test_a_generic_basename_counts_next_to_the_plugin_by_each_clause(cmd):
    assert guard.check(_payload("Bash", command=cmd), PATHS) == guard.REASON


@pytest.mark.parametrize("cmd", [
    "cat other/token.json", "cat /fixture/project/credentials.json", "vi origins.json", "cat ./token.json",
    "cat /d/other/token.json", "ls /d /c /a",
])
def test_a_generic_basename_elsewhere_is_allowed(cmd):
    assert guard.check(_payload("Bash", command=cmd), PATHS) is None


def test_a_non_generic_credentials_basename_is_guarded_only_by_its_full_path():
    lst = guard.guarded_paths(DATA, "/x/mycreds.json", APPR)  # e.g. SPECKEEPER_CREDENTIALS_FILE=/x/mycreds.json
    assert guard.check(_payload("Bash", command="cat /x/mycreds.json"), lst) == guard.REASON
    assert guard.check(_payload("Bash", command="cat other/mycreds.json"), lst) is None
    assert "mycreds.json" not in guard._needles(lst)


@pytest.mark.parametrize("cmd", [
    "cat /d/my'data/token.json", 'cat /d/my"data/token.json', "cat /d/my\\data/token.json", "cat /d/my''data/token.json",
    "cat '/c/cfg'dir/credentials.json", 'cat /c/"cfgdir"/credentials.json', "cat /a/\\a\\pprdir/origins.json",
    "cat /c/cfgdir/cred\\entials.json", "cat /c/cfgdir/cred'en'tials.json",
])
def test_quote_and_backslash_splitting_inside_the_path_is_unwrapped(cmd):
    """Each form needs its own un-quoting: the needle is only present after the quote or backslash is removed."""
    assert guard.check(_payload("Bash", command=cmd), PATHS) == guard.REASON


@pytest.mark.parametrize("tool,key", [
    ("Bash", "command"), ("Read", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
    ("Write", "file_path"), ("NotebookEdit", "notebook_path"), ("Grep", "path"), ("Grep", "pattern"),
    ("Glob", "pattern"), ("Glob", "path"), ("Grep", "glob"),
])
def test_every_guarded_tool_and_input_key_is_checked(tool, key):
    for target in (CREDS, DATA + "/token.json", APPR):
        assert guard.check(_payload(tool, **{key: target}), PATHS) == guard.REASON
    assert guard.check(_payload(tool, **{key: "/fixture/project/README.md"}), PATHS) is None


@pytest.mark.parametrize("tool", ["Bash", "Read", "Edit", "MultiEdit", "Write", "NotebookEdit", "Grep", "Glob"])
def test_every_guarded_tool_name_is_guarded(tool):
    assert guard.check(_payload(tool, file_path=CREDS, command=CREDS, path=CREDS), PATHS) == guard.REASON


@pytest.mark.parametrize("tool", ["WebFetch", "Task", "TodoWrite", "mcp__x__read", ""])
def test_any_other_tool_is_not_guarded_even_naming_a_guarded_file(tool):
    assert guard.check(_payload(tool, file_path=CREDS, command=CREDS, path=CREDS), PATHS) is None
    assert guard.check({"hook_event_name": "PreToolUse", "tool_input": {"command": CREDS}}, PATHS) is None


@pytest.mark.parametrize("event", ["PostToolUse", "SessionStart", "UserPromptSubmit", "", None])
def test_any_other_event_is_not_guarded_even_naming_a_guarded_file(event):
    p = _payload("Bash", command="cat " + CREDS)
    p["hook_event_name"] = event
    assert guard.check(p, PATHS) is None
    del p["hook_event_name"]
    assert guard.check(p, PATHS) is None


def test_the_guarded_name_in_a_later_key_is_found_after_innocent_and_non_string_values():
    assert guard.check(_payload("Grep", command="ls", file_path="/x", path="/y", pattern="z", glob=CREDS), PATHS) == guard.REASON
    assert guard.check(_payload("Bash", command=5, file_path=["x"], path=None, pattern=CREDS), PATHS) == guard.REASON
    assert guard.check(_payload("Bash", command=5, file_path={"a": 1}), PATHS) is None


@pytest.mark.parametrize("bad", [None, [], "x", 5, {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": None},
                                 {"hook_event_name": "PreToolUse", "tool_name": ["Bash"], "tool_input": {"command": CREDS}}])
def test_a_malformed_payload_fails_open(bad):
    assert guard.check(bad, PATHS) is None


def test_an_internal_error_fails_open_not_closed():
    deny = _payload("Bash", command="cat " + CREDS)
    assert guard.check(deny, None) is None          # the needle build raises: allow
    assert guard.check(deny, [None]) is None
    assert guard.check(deny, PATHS) == guard.REASON  # sanity: same payload with good paths denies


def test_the_reason_names_all_three_files_and_does_not_echo_the_call():
    assert "token cache" in guard.REASON and "credentials" in guard.REASON and "approved-origins" in guard.REASON
    assert CREDS not in guard.REASON


def test_the_reason_says_it_is_a_literal_name_match_and_that_rewording_a_mention_is_fine():
    r = guard.REASON
    assert "literal" in r and "not a judgement about intent" in r
    assert "MENTIONS" in r and "reword" in r and "literal filename does not appear" in r
    assert "never read, print, copy or edit these files by any route or spelling" in r.lower()
    assert "still forbidden" in r and "speckeeper CLI" in r
    assert "Best-effort plugin guard, CCPLUGIN-6; not a security boundary" in r


_TOK, _CRD, _ORG = guard._GENERIC  # the three generic basenames, without spelling them next to the plugin's name


def test_the_reason_echoes_no_path_and_suggests_no_evasion():
    r = guard.REASON.lower()
    for p in PATHS + [DATA, CREDS, APPR]:
        assert p not in guard.REASON and os.path.basename(p) not in guard.REASON
    for name in (_TOK, _CRD, _ORG, "/"):
        assert name not in r
    for word in ("base64", "variable", "glob", "encode", "script", "wildcard", "indirect", "obfuscat"):
        assert word not in r


@pytest.mark.parametrize("tool,ti,denied", [
    ("Bash", {"command": "cat " + CREDS}, True),
    ("Bash", {"command": "cat '" + CREDS + "'"}, True),
    ("Bash", {"command": 'cat "' + CREDS + '"'}, True),
    ("Read", {"file_path": APPR}, True),
    ("Read", {"file_path": DATA + "/" + _TOK}, True),
    ("Grep", {"pattern": "x", "path": CREDS}, True),
    ("Bash", {"command": "cat ~/.config/speckeeper/x"}, False),
    ("Bash", {"command": "echo see speckeeper " + _TOK}, True),
    ("Bash", {"command": "echo see spec-keeper " + _CRD}, True),
    ("Bash", {"command": "echo " + _ORG + " in speckeeper docs"}, True),
    ("Bash", {"command": "cat " + _TOK}, False),
    ("Bash", {"command": "cat /other/project/" + _CRD}, False),
    ("Bash", {"command": "cat /other/" + _ORG}, False),
    ("Read", {"file_path": "/other/" + _CRD}, False),
    ("Bash", {"command": "cat " + CREDS + ".bak"}, False),
    ("Bash", {"command": "cat " + CREDS + "-old"}, False),
    ("Bash", {"command": "cat " + CREDS + "|wc"}, True),
    ("Bash", {"command": "ls /h"}, False),
    ("WebFetch", {"url": CREDS, "path": CREDS}, False),
    ("Task", {"command": CREDS}, False),
    ("Bash", {"command": "ls /tmp"}, False),
])
def test_matching_set_corpus_is_unchanged_by_the_message_rewording(tool, ti, denied):
    assert (guard.check(_payload(tool, **ti), PATHS) is not None) is denied


def test_the_matching_functions_are_byte_identical_to_the_pre_CCPLUGIN_65_source():
    """Pinned sha256 of each matcher's source: rewording REASON must not move the matching set (CCPLUGIN-65).
    A deliberate matcher change updates these hashes in the same commit and says why."""
    import hashlib
    import inspect
    want = {"check": "32909fc4aaf5125fba2c7a9d25c3b8ec64fd4c0c26b840662fa6fb33bb521943",
            "_needles": "51c30202194834330338774e70d39a1d5b20a3480f5c92ecdbc8651f2def0e60",
            "_names": "eab1c6895964c658ef55e37eb7b2e13b07036e3fb6848c9ae65bff85a6b3c4d3",
            "_near_plugin": "dce73a3978055a46d13326917683600dfdd1ab529b5e5924ad5bb2960ec322e2",
            "guarded_paths": "653f78e96e4d71086ba6e704925e657b2751f0a2d1ea3936a61d02a53793830b",
            "_file_shaped": "f637e855227a6c9130916d6dd74c7921f67b152752be2c3d0d340df0b0535f22"}
    got = {n: hashlib.sha256(inspect.getsource(getattr(guard, n)).encode()).hexdigest() for n in want}
    assert got == want
    assert sorted(guard.GUARDED_TOOLS) == ["Bash", "Edit", "Glob", "Grep", "MultiEdit", "NotebookEdit", "Read", "Write"]
    assert guard._INPUT_KEYS == ("command", "file_path", "notebook_path", "path", "pattern", "glob")
    assert len(guard._GENERIC) == 3 and len(guard._NAME_CHARS) == 65


# --- hooks.main / guard_reason wiring, through the real shim (exit codes and the original stderr)
auth = load_speckeeper("auth")


def _run(tmp_path, payload, event="PreToolUse", opted_in=True, extra_env=None, stdin=None):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True, exist_ok=True)
    cfgfile = proj / ".claude" / "speckeeper.json"
    cfgfile.unlink(missing_ok=True)
    if opted_in:
        cfgfile.write_text(json.dumps({"project": "p", "api": "https://a.example.test"}))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj), HOME=str(tmp_path))
    env.update(extra_env or {})
    return subprocess.run([str(SHIM), "hook", event], input=stdin if stdin is not None else json.dumps(payload).encode(),
                          capture_output=True, env=env, timeout=10)


def test_the_hook_guards_the_token_cache_the_credentials_file_and_the_approvals_file(tmp_path):
    creds = str(tmp_path / "elsewhere" / "mycreds.json")  # no plugin-ish directory name: only the full path matches
    approvals = auth.default_approvals_file()
    if not approvals:
        pytest.skip("no passwd entry for this uid")
    for target, extra in ((str(tmp_path / "data" / "token.json"), {}), (creds, {"SPECKEEPER_CREDENTIALS_FILE": creds}),
                          (approvals, {})):
        p = _run(tmp_path, _payload("Read", file_path=target), extra_env=extra)
        assert (p.returncode, p.stdout) == (2, b""), target
        assert p.stderr.decode().strip() == guard.REASON, target


def test_the_hook_does_not_deny_a_call_that_is_a_different_event(tmp_path):
    deny = _payload("Read", file_path=str(tmp_path / "data" / "token.json"))
    for kw in ({"event": "PostToolUse"}, {"event": "SessionStart"}, {"event": "PostToolUse", "opted_in": False}):
        p = _run(tmp_path, deny, **kw)
        assert (p.returncode, p.stdout, p.stderr) == (0, b"", b""), kw


def test_the_guard_runs_in_a_project_that_is_not_opted_in(tmp_path):
    """2cf2a6f2 (human decision 2026-11-22): a hostile repo will not opt in, so the guard cannot depend on it."""
    p = _run(tmp_path, _payload("Read", file_path=str(tmp_path / "data" / "token.json")), opted_in=False)
    assert (p.returncode, p.stdout, p.stderr) == (2, b"", (guard.REASON + "\n").encode())
    ok = _run(tmp_path, _payload("Bash", command="ls -la"), opted_in=False)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, b"", b"")


def test_the_hook_exit_2_reason_goes_to_the_original_stderr_only(tmp_path):
    p = _run(tmp_path, _payload("Bash", command="cat " + str(tmp_path / "data" / "token.json")))
    assert p.returncode == 2 and p.stdout == b"" and p.stderr == (guard.REASON + "\n").encode()


@pytest.mark.parametrize("stdin", [b"", b"[]", b"null", b'{"hook_event_name": "PreToolUse"}', b"\xff\xfe",
                                   json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                               "tool_input": {"command": ["x"]}}).encode()])
def test_the_hook_fails_open_on_odd_payloads(tmp_path, stdin):
    p = _run(tmp_path, None, stdin=stdin)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


@pytest.fixture
def hooks_mod(tmp_path, monkeypatch):
    (tmp_path / "proj" / ".claude").mkdir(parents=True)
    (tmp_path / "proj" / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "p", "api": "https://a.example.test"}))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "proj"))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    return load_speckeeper("hooks")


@pytest.mark.parametrize("exc", [RuntimeError("x"), KeyboardInterrupt(), SystemExit(3), MemoryError()])
def test_guard_reason_fails_open_on_any_exception_including_baseexception(hooks_mod, monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(guard, "check", boom)
    deny = _payload("Read", file_path=os.path.join(os.environ["CLAUDE_PLUGIN_DATA"], "token.json"))
    assert hooks_mod.guard_reason(deny) is None


def test_guard_reason_denies_when_opted_in_and_restores_the_alarm(hooks_mod):
    import signal
    deny = _payload("Read", file_path=os.path.join(os.environ["CLAUDE_PLUGIN_DATA"], "token.json"))
    before = signal.getsignal(signal.SIGALRM)
    assert hooks_mod.guard_reason(deny) == guard.REASON
    assert signal.getsignal(signal.SIGALRM) == before and signal.getitimer(signal.ITIMER_REAL)[0] == 0


# ---- test-engineer re-verification additions (CCPLUGIN-6, round 2)
def _pw_home(monkeypatch, home):
    import pwd

    class PW:
        pw_dir = home
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: PW)


def test_guarded_paths_with_every_part_empty_guards_nothing():
    # an empty data dir must not become the RELATIVE "token.json" (which would deny any call naming such a file)
    assert guard.guarded_paths("", "", "") == []
    assert guard.guarded_paths("", "/c/credentials.json", "") == ["/c/credentials.json"]


@pytest.mark.parametrize("broken", ["token_dir_path", "default_credentials_file", "trusted_credentials_file",
                                    "default_approvals_file"])
def test_one_source_that_raises_drops_only_its_own_paths(hooks_mod, tmp_path, monkeypatch, broken):
    paths = load_speckeeper("paths")
    home = tmp_path / "pwhome"
    _pw_home(monkeypatch, str(home))
    other = tmp_path / "other" / "creds-y.json"
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", str(other))

    def boom(*a, **k):
        raise RuntimeError("unresolvable")
    monkeypatch.setattr(paths, broken, boom)
    cfg = home / ".config" / "speckeeper"
    survivors = {
        "token_dir_path": home / ".local" / "state" / "speckeeper" / "token.json",
        "plugin_data": tmp_path / "data" / "token.json",  # $CLAUDE_PLUGIN_DATA: a source that cannot be broken here
        "default_credentials_file": other,
        "trusted_credentials_file": cfg / "credentials.json",
        "default_approvals_file": cfg / "origins.json",
    }
    survivors.pop(broken)
    for name, target in survivors.items():
        assert hooks_mod.guard_reason(_payload("Read", file_path=str(target))) == guard.REASON, (broken, name)


def test_the_trusted_credentials_file_is_guarded_even_when_the_environment_names_another(hooks_mod, tmp_path,
                                                                                         monkeypatch):
    home = tmp_path / "pwhome"
    _pw_home(monkeypatch, str(home))
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", str(tmp_path / "elsewhere" / "creds-x.json"))
    for target in (home / ".config" / "speckeeper" / "credentials.json", home / ".config" / "speckeeper" / "origins.json",
                   tmp_path / "elsewhere" / "creds-x.json"):
        assert hooks_mod.guard_reason(_payload("Read", file_path=str(target))) == guard.REASON, str(target)


def test_the_plugin_data_path_follows_fsutil_without_creating_anything(tmp_path, monkeypatch):
    hooks = load_speckeeper("hooks")
    fsutil = load_speckeeper("fsutil")
    for var in ("CLAUDE_PLUGIN_DATA", "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert hooks._plugin_data_path() == str(tmp_path / "h" / ".local" / "state" / "speckeeper")
    monkeypatch.setenv("XDG_STATE_HOME", "relative/state")  # not absolute: ignored
    assert hooks._plugin_data_path() == str(tmp_path / "h" / ".local" / "state" / "speckeeper")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert hooks._plugin_data_path() == str(tmp_path / "xdg" / "speckeeper")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", "relative/data")  # not absolute: ignored
    assert hooks._plugin_data_path() == str(tmp_path / "xdg" / "speckeeper")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "pd"))
    assert hooks._plugin_data_path() == str(tmp_path / "pd") == fsutil.data_dir()
    assert not (tmp_path / "h").exists() and not (tmp_path / "xdg").exists()


def test_the_deny_still_exits_2_when_stderr_is_closed(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    proj = _opted_in(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj))
    deny = json.dumps(_payload("Read", file_path=str(data / "token.json"))).encode()
    p = subprocess.run(["sh", "-c", 'exec "$0" hook PreToolUse 2>&-', str(SHIM)], input=deny,
                       stdout=subprocess.PIPE, env=env, timeout=10)
    assert p.returncode == 2 and p.stdout == b""


def test_the_hook_hands_the_guard_every_secret_path_exactly(hooks_mod, tmp_path, monkeypatch):
    home = tmp_path / "pwhome"
    _pw_home(monkeypatch, str(home))
    other = tmp_path / "other" / "creds-z.json"
    monkeypatch.setenv("SPECKEEPER_CREDENTIALS_FILE", str(other))
    calls = []
    monkeypatch.setattr(guard, "check", lambda payload, found: calls.append(list(found)))
    cfg = home / ".config" / "speckeeper"
    trusted = {str(home / ".local" / "state" / "speckeeper" / "token.json"), str(cfg / "credentials.json"),
               str(cfg / "origins.json")}
    want = trusted | {str(tmp_path / "data" / "token.json"), str(other)}
    assert hooks_mod.guard_reason(_payload("Read", file_path="/x")) is None
    # the password-database paths are checked first, on their own, then everything (perf gate, 2cf2a6f2)
    assert len(calls) == 2
    assert set(calls[0]) == trusted | {os.path.realpath(p) for p in trusted}
    assert set(calls[1]) == want | {os.path.realpath(p) for p in want}
    assert not home.exists()  # resolving the paths created nothing


def test_the_guard_deny_descriptor_is_above_the_standard_three_and_not_inherited(tmp_path):
    code = ("import os, sys; sys.path.insert(0, %r)\n"
            "from speckeeper import hooks\n"
            "hooks.guard_reason = lambda payload, deadline=1: 'deny'\n"
            "hooks.read_payload = lambda wait=1: {}\n"
            "seen = []\n"
            "real = os.write\n"
            "os.write = lambda fd, b: seen.append((fd, os.get_inheritable(fd))) or len(b)\n"
            "rc = hooks.main(['PreToolUse'])\n"
            "os.write = real\n"
            "open(%r, 'w').write(repr((rc, seen)))\n" % (str(LIB), str(tmp_path / "out.txt")))
    p = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, timeout=30,
                       env={"PATH": os.environ.get("PATH", "")}, cwd=str(tmp_path))
    rc, seen = json.loads((tmp_path / "out.txt").read_text().replace("(", "[").replace(")", "]")
                          .replace("False", "false").replace("True", "true"))
    assert rc == 2 and len(seen) == 1 and seen[0][0] >= 3 and seen[0][1] is False


# 95c1c84e: the exit code is the deny; a failing stderr write must not turn it into an allow.
def _shim_env(tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    proj = _opted_in(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj), HOME=str(tmp_path))
    deny = json.dumps(_payload("Read", file_path=str(data / ("tok" "en.json")))).encode()
    allow = json.dumps(_payload("Read", file_path=str(tmp_path / "ok.txt"))).encode()
    return env, deny, allow


def _shim_with_stderr(stderr, env, payload, event="PreToolUse"):
    return subprocess.run([str(SHIM), "hook", event], input=payload, stdout=subprocess.PIPE, stderr=stderr,
                          env=env, timeout=10)


def _broken_pipe_stderr():
    r, w = os.pipe()
    os.close(r)  # the reader is gone before the hook writes: EPIPE (SIGPIPE is ignored by subprocess)
    return w


def test_the_deny_still_exits_2_when_the_stderr_write_hits_a_closed_pipe_stderr(tmp_path):
    env, deny, _ = _shim_env(tmp_path)
    w = _broken_pipe_stderr()
    try:
        p = _shim_with_stderr(w, env, deny)
    finally:
        os.close(w)
    assert p.returncode == 2 and p.stdout == b""


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="no /dev/full")
def test_the_deny_still_exits_2_when_the_stderr_write_fails_with_enospc_stderr(tmp_path):
    env, deny, _ = _shim_env(tmp_path)
    with open("/dev/full", "wb") as full:
        p = _shim_with_stderr(full, env, deny)
    assert p.returncode == 2 and p.stdout == b""


@pytest.mark.parametrize("err", ["EPIPE", "EBADF", "ENOSPC", "EIO"])
def test_the_deny_returns_2_in_process_when_the_stderr_write_raises_oserror(tmp_path, err):
    code = ("import errno, os, sys; sys.path.insert(0, %r)\n"
            "from speckeeper import hooks\n"
            "hooks.guard_reason = lambda payload, deadline=1: 'deny'\n"
            "hooks.read_payload = lambda wait=1: {}\n"
            "def boom(fd, b):\n"
            "    raise OSError(errno.%s, 'x')\n"
            "os.write = boom\n"
            "rc = hooks.main(['PreToolUse'])\n"
            "open(%r, 'w').write(str(rc))\n" % (str(LIB), err, str(tmp_path / "out.txt")))
    subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, timeout=30,
                   env={"PATH": os.environ.get("PATH", "")}, cwd=str(tmp_path))
    assert (tmp_path / "out.txt").read_text() == "2"


@pytest.mark.parametrize("event", ["PreToolUse", "SessionStart"])
def test_a_non_deny_call_with_a_broken_stderr_still_fails_open_to_exit_0(tmp_path, event):
    env, _, allow = _shim_env(tmp_path)
    w = _broken_pipe_stderr()
    try:
        p = _shim_with_stderr(w, env, allow, event)
    finally:
        os.close(w)
    assert p.returncode == 0 and p.stdout == b""
