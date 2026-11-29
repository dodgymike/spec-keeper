"""CCPLUGIN-5: the plugin skeleton and the hook hard rules H-1 … H-6 (CC_PLUGIN_DEEPDIVE §4.5).

Hooks are exercised through the real shim (``plugins/spec-keeper/bin/speckeeper hook <event>``), fed the synthetic
CCPLUGIN-2 stdin fixtures. No database, no network.
"""
from __future__ import annotations

import ast
import json
import os
import pty
import shutil
import stat
import subprocess
import sys
import threading
import time

import pytest

from tests.plugin import FIXTURES, REPO, load_speckeeper

PLUGIN = REPO / "plugins" / "spec-keeper"
SHIM = PLUGIN / "bin" / "speckeeper"
HOOK_FIXTURES = sorted((FIXTURES / "hooks").glob("stdin-*.json"))
SID = "00000000-0000-4000-8000-00000000a001"
FORK = "00000000-0000-4000-8000-00000000a002"
hooks = load_speckeeper("hooks")
config = load_speckeeper("config")
fsutil = load_speckeeper("fsutil")


def _event(fixture) -> str:
    return json.loads(fixture.read_text(encoding="utf-8"))["hook_event_name"]


@pytest.fixture
def env(tmp_path):
    """A clean hook environment: plugin data dir, an empty project dir (not opted in), and an env file."""
    data = tmp_path / "data"
    data.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    envfile = tmp_path / "sessionstart-hook-0.sh"  # Claude Code gives the path; the HOOK creates the file
    base = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    base.update(CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(proj), CLAUDE_ENV_FILE=str(envfile),
                CLAUDE_PLUGIN_ROOT=str(PLUGIN), HOME=str(tmp_path))
    return {"env": base, "proj": proj, "envfile": envfile, "data": data}


def _opt_in(proj, project="spec-server", api="https://api.example.test"):
    (proj / ".claude").mkdir(exist_ok=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": project, "api": api}))


def _hook(env, event, stdin: bytes, timeout=10):
    t = time.monotonic()
    p = subprocess.run([str(SHIM), "hook", event], input=stdin, capture_output=True, env=env, timeout=timeout)
    return p, time.monotonic() - t


# ----------------------------------------------------------------------------- H-1 / H-2: exit 0, silent
@pytest.mark.parametrize("fixture", HOOK_FIXTURES, ids=lambda p: p.name)
@pytest.mark.parametrize("opted_in", [False, True])
def test_every_hook_fixture_exits_0_and_writes_nothing(env, fixture, opted_in):
    if opted_in:
        _opt_in(env["proj"])
    p, took = _hook(env["env"], _event(fixture), fixture.read_bytes())
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b""
    assert took < 4.0  # inside the 5 s hook timeout even on a heavily loaded host


@pytest.mark.parametrize("stdin", [b"", b"not json", b"[1,2,3]", b"null", b"\xff\xfe\x00", b"{" * 10000,
                                   b'{"hook_event_name": "SessionStart", "session_id": 5}'])
def test_bad_stdin_exits_0_silently(env, stdin):
    _opt_in(env["proj"])
    p, _ = _hook(env["env"], "SessionStart", stdin)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"") and not env["envfile"].exists()


def test_oversized_stdin_is_ignored(env):
    _opt_in(env["proj"])
    big = json.dumps({"hook_event_name": "SessionStart", "session_id": SID, "pad": "x" * (2 * 1024 * 1024)})
    p, _ = _hook(env["env"], "SessionStart", big.encode())
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"") and not env["envfile"].exists()


@pytest.mark.parametrize("args", [[], ["Not-An-Event!"], ["Unknown"], ["SessionStart", "extra"]])
def test_odd_arguments_exit_0_silently(env, args):
    p = subprocess.run([str(SHIM), "hook", *args], input=b"{}", capture_output=True, env=env["env"], timeout=10)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


def test_missing_python_still_exits_0_for_hooks(env, tmp_path):
    bare = dict(env["env"], PATH=str(tmp_path / "empty"))
    p = subprocess.run(["/bin/sh", str(SHIM), "hook", "SessionStart"], input=b"{}", capture_output=True, env=bare,
                       timeout=10)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


def test_handler_exception_is_logged_without_paths(env, monkeypatch, tmp_path):
    _opt_in(env["proj"])
    for k, v in env["env"].items():
        monkeypatch.setenv(k, v)

    def boom(payload, cfg):
        raise ZeroDivisionError(str(tmp_path))

    monkeypatch.setitem(hooks.HANDLERS, "SessionStart", boom)
    hooks.run("SessionStart", {"session_id": SID})
    log = (env["data"] / "log").read_text()
    assert log.split(" ", 1)[1] == "SessionStart error:ZeroDivisionError\n"  # class name only: not even a sanitised message
    assert str(tmp_path) not in log and tmp_path.name not in log


_RUN_MAIN = ("import sys, os; sys.path.insert(0, %r)\n"
             "from speckeeper import hooks\n"
             "%s\n"
             "sys.exit(hooks.main(['SessionStart']))\n")


def _run_main(env, body: str, stdin: bytes = b"{}"):
    code = _RUN_MAIN % (str(PLUGIN / "lib"), body)
    return subprocess.run([sys.executable, "-I", "-c", code], input=stdin, capture_output=True, env=env["env"],
                          timeout=20)


def test_a_handler_that_prints_still_writes_nothing_to_stdout_or_stderr(env):
    """H-2: hook stdout becomes model context. Even a handler that writes (print, raw fd 1, fd 2) must be muted."""
    _opt_in(env["proj"])
    body = ("def noisy(payload, cfg):\n"
            "    print('LEAK-print'); sys.stderr.write('LEAK-err'); os.write(1, b'LEAK-fd1'); os.write(2, b'LEAK-fd2')\n"
            "hooks.HANDLERS['SessionStart'] = noisy")
    p = _run_main(env, body)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


@pytest.mark.parametrize("exc", ["RuntimeError('x')", "KeyboardInterrupt()", "SystemExit(3)"])
def test_main_exits_0_even_when_its_own_steps_raise(env, exc):
    """H-1: the outer net in main(), not only the one inside run(), must hold."""
    body = f"hooks.read_payload = lambda *a, **k: (_ for _ in ()).throw({exc})"
    p = _run_main(env, body)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


# ------------------------------------------------------------------------------------ H-3: never a TTY
def test_tty_stdin_is_never_read(env):
    _opt_in(env["proj"])
    master, slave = pty.openpty()
    try:
        # A complete, valid payload is waiting on the terminal: reading it would export the session id.
        os.write(master, (json.dumps({"hook_event_name": "SessionStart", "session_id": SID}) + "\n").encode())
        t = time.monotonic()
        p = subprocess.run([str(SHIM), "hook", "SessionStart"], stdin=slave, capture_output=True, env=env["env"],
                           timeout=10)
        took = time.monotonic() - t
    finally:
        os.close(slave)
        os.close(master)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"") and took < 4.0
    assert not env["envfile"].exists()


def test_read_payload_returns_at_once_on_a_tty_without_waiting(tmp_path):
    """A pty never reaches EOF, so a hook that tried to read it would sit out the whole wait. The isatty guard
    returns immediately; asserted with a wait of 5 s against a 2 s bound, so a loaded host cannot flip it."""
    master, slave = pty.openpty()
    try:
        os.write(master, b'{"session_id": "x"}\n')
        with os.fdopen(os.dup(slave), "rb", buffering=0) as stream:
            t = time.monotonic()
            assert hooks.read_payload(stream, wait=5.0) == {}
            assert time.monotonic() - t < 2.0
    finally:
        os.close(slave)
        os.close(master)


def test_stdin_that_never_closes_does_not_hang(env):
    """Partial JSON, then silence with the pipe held open: only the select() wait can end this read."""
    _opt_in(env["proj"])
    proc = subprocess.Popen([str(SHIM), "hook", "SessionStart"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env["env"])
    try:
        proc.stdin.write(b'{"hook_event_name": "SessionStart", "session_id": "' + SID.encode() + b'"')
        proc.stdin.flush()
        t = time.monotonic()
        rc = proc.wait(timeout=8)  # stdin is still open here: the hook gave up on its own
        took = time.monotonic() - t
        out, err = proc.stdout.read(), proc.stderr.read()
    finally:
        proc.kill()
        proc.wait()
        for f in (proc.stdin, proc.stdout, proc.stderr):
            f.close()
    assert (rc, out, err) == (0, b"", b"") and took < 4.5
    assert not env["envfile"].exists()


# -------------------------------------------------------------------------------- H-4: inside the budget
def test_watchdog_ends_a_slow_handler_well_inside_the_timeout(env, monkeypatch):
    _opt_in(env["proj"])
    for k, v in env["env"].items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(hooks.HANDLERS, "SessionStart", lambda payload, cfg: time.sleep(30))
    t = time.monotonic()
    hooks.run("SessionStart", {"session_id": SID}, deadline=0.3)
    assert time.monotonic() - t < 1.5
    assert "SessionStart deadline" in (env["data"] / "log").read_text()


def test_default_deadline_is_inside_the_hook_timeout():
    spec = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    timeouts = [h["timeout"] for groups in spec["hooks"].values() for g in groups for h in g["hooks"]]
    assert timeouts and max(timeouts) <= 5 and hooks.DEADLINE_SECONDS + hooks.STDIN_WAIT_SECONDS < min(timeouts)


# ------------------------------------------------------------------- H-5: atomic writes and locking
def test_atomic_write_is_0600_and_never_torn(tmp_path):
    target = tmp_path / "state.json"
    fsutil.atomic_write(str(target), b"A" * 100000)
    assert (target.stat().st_mode & 0o777) == 0o600
    stop, seen = threading.Event(), set()

    def reader():
        while not stop.is_set():
            try:
                seen.add(len(set(target.read_bytes())))
            except FileNotFoundError:
                seen.add("missing")

    t = threading.Thread(target=reader)
    t.start()
    for i in range(200):
        fsutil.atomic_write(str(target), (b"AB"[i % 2:i % 2 + 1]) * 100000)
    stop.set()
    t.join()
    assert seen == {1}  # every read saw one complete file, never a mix or a gap
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]


def _spy_dir_fsync(monkeypatch, fail_open=False, fail_fsync=False):
    events, dir_fds = [], set()
    real_open, real_fsync, real_replace, real_unlink = os.open, os.fsync, os.replace, os.unlink

    def fake_open(p, flags, *a, **k):
        if fail_open and os.path.isdir(p):
            raise OSError("no dir open")
        fd = real_open(p, flags, *a, **k)
        if os.path.isdir(p):
            dir_fds.add(fd)
        return fd

    def fake_fsync(fd):
        if fd in dir_fds:
            events.append("fsync-dir")
            if fail_fsync:
                raise OSError("no dir fsync")
        return real_fsync(fd)

    monkeypatch.setattr(fsutil.os, "open", fake_open)
    monkeypatch.setattr(fsutil.os, "fsync", fake_fsync)
    monkeypatch.setattr(fsutil.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    monkeypatch.setattr(fsutil.os, "unlink", lambda p: (events.append("unlink"), real_unlink(p))[1])
    return events


def test_atomic_write_fsyncs_parent_dir_after_replace(tmp_path, monkeypatch):
    events = _spy_dir_fsync(monkeypatch)
    fsutil.atomic_write(str(tmp_path / "s"), b"x")
    assert events == ["replace", "fsync-dir"]


@pytest.mark.parametrize("kw", [{"fail_open": True}, {"fail_fsync": True}])
def test_atomic_write_survives_a_refused_dir_fsync(tmp_path, monkeypatch, kw):
    target = tmp_path / "s"
    target.write_bytes(b"old")
    events = _spy_dir_fsync(monkeypatch, **kw)
    fsutil.atomic_write(str(target), b"new")
    assert target.read_bytes() == b"new" and (target.stat().st_mode & 0o777) == 0o600
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]
    assert "unlink" not in events  # the post-rename step never runs the cleanup


def test_atomic_write_sync_dir_false_does_no_dir_fsync(tmp_path, monkeypatch):
    events = _spy_dir_fsync(monkeypatch)
    fsutil.atomic_write(str(tmp_path / "s"), b"x", sync_dir=False)
    assert events == ["replace"]
    assert (tmp_path / "s").read_bytes() == b"x" and ((tmp_path / "s").stat().st_mode & 0o777) == 0o600


def test_atomic_write_fsyncs_the_parent_directory(tmp_path, monkeypatch):
    sub = tmp_path / "sub"
    sub.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    synced, real_fsync = [], os.fsync

    def fake_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(os.fstat(fd).st_ino)
        return real_fsync(fd)

    monkeypatch.setattr(fsutil.os, "fsync", fake_fsync)
    fsutil.atomic_write(str(sub / "s"), b"x")
    assert synced == [os.stat(sub).st_ino] and os.stat(sub).st_ino != os.stat(other).st_ino


def test_atomic_write_a_watchdog_interrupt_in_the_dir_fsync_propagates_after_the_rename(tmp_path, monkeypatch):
    class _Interrupt(BaseException):
        """Stands in for hooks._Deadline."""

    target = tmp_path / "s"
    target.write_bytes(b"old")
    events, dir_fds, closed = [], set(), []
    real_open, real_fsync, real_close, real_unlink = os.open, os.fsync, os.close, os.unlink

    def fake_open(p, flags, *a, **k):
        fd = real_open(p, flags, *a, **k)
        if os.path.isdir(p):
            dir_fds.add(fd)
        return fd

    def fake_fsync(fd):
        if fd in dir_fds:
            raise _Interrupt()
        return real_fsync(fd)

    def fake_close(fd):
        if fd in dir_fds:
            closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(fsutil.os, "open", fake_open)
    monkeypatch.setattr(fsutil.os, "fsync", fake_fsync)
    monkeypatch.setattr(fsutil.os, "close", fake_close)
    monkeypatch.setattr(fsutil.os, "unlink", lambda p: (events.append("unlink"), real_unlink(p))[1])
    with pytest.raises(_Interrupt):
        fsutil.atomic_write(str(target), b"new")
    assert target.read_bytes() == b"new" and (target.stat().st_mode & 0o777) == 0o600
    assert "unlink" not in events and not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]
    assert len(dir_fds) == 1 and closed == list(dir_fds)


def test_atomic_write_failure_before_rename_still_cleans_up(tmp_path, monkeypatch):
    target = tmp_path / "s"
    target.write_bytes(b"old")
    events = _spy_dir_fsync(monkeypatch)

    def boom(a, b):
        raise OSError("replace failed")

    monkeypatch.setattr(fsutil.os, "replace", boom)
    with pytest.raises(OSError):
        fsutil.atomic_write(str(target), b"new")
    assert target.read_bytes() == b"old" and events == ["unlink"]
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]


def test_lock_serialises_concurrent_processes(tmp_path):
    counter = tmp_path / "n"
    counter.write_text("0")
    code = (f"import sys; sys.path.insert(0, {str(PLUGIN / 'lib')!r})\n"
            "from speckeeper.fsutil import locked, atomic_write\n"
            f"p = {str(counter)!r}\n"
            "for _ in range(50):\n"
            "    with locked(p):\n"
            "        n = int(open(p).read()); atomic_write(p, str(n + 1).encode())\n")
    procs = [subprocess.Popen([sys.executable, "-I", "-c", code]) for _ in range(6)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    assert counter.read_text() == "300"


def test_data_dir_falls_back_when_plugin_data_is_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    d = fsutil.data_dir()
    assert d == str(tmp_path / "state" / "speckeeper") and (os.stat(d).st_mode & 0o777) == 0o700


# ------------------------------------------------------------------- H-6: nothing private leaves
def test_hook_runtime_has_no_network_and_no_payload_logging():
    for name in ("hooks.py", "config.py", "fsutil.py", "cli.py", "__main__.py"):
        tree = ast.parse((PLUGIN / "lib" / "speckeeper" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] + ([node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                assert not {"socket", "http", "urllib", "ssl", "requests"} & {m.split(".")[0] for m in mods}, name


def test_log_line_carries_only_event_and_code(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(env["data"]))
    hooks.log("SessionStart", "error:/home/someone/secret path")
    line = (env["data"] / "log").read_text().strip()
    assert line.split(" ")[1:] == ["SessionStart", "error:homesomeonesecretpath"]


_LOG_LINE = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ [A-Za-z]{1,32} (error:\w+|deadline)$"


def test_nothing_private_reaches_the_data_dir_on_a_full_run(env):
    """H-6: whatever a real opted-in run records, no payload field, path or command may appear in it."""
    import re
    _opt_in(env["proj"])
    marker = "PRIVATEMARKER7731"
    payload = {"hook_event_name": "SessionStart", "session_id": SID, "cwd": f"/home/{marker}/proj",
               "transcript_path": f"/home/{marker}/t.jsonl", "prompt": marker, "tool_input": {"command": marker}}
    p, _ = _hook(env["env"], "SessionStart", json.dumps(payload).encode())
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")
    # force the error path too, with a path in the exception text
    body = ("def boom(payload, cfg):\n    raise ValueError('/home/%s/secret')\n"
            "hooks.HANDLERS['SessionStart'] = boom" % marker)
    _run_main(env, body, json.dumps(payload).encode())
    for f in env["data"].rglob("*"):
        if f.is_file():
            text = f.read_text(errors="replace")
            assert marker not in text and str(env["proj"]) not in text and SID not in text, f.name
    log = env["data"] / "log"
    for line in (log.read_text().splitlines() if log.exists() else []):
        assert re.match(_LOG_LINE, line), line


# --------------------------------------------------------------------- SessionStart env export
def _session_start(env, fixture="stdin-SessionStart-startup.json"):
    p, _ = _hook(env["env"], "SessionStart", (FIXTURES / "hooks" / fixture).read_bytes())
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


def test_session_start_exports_the_session_id_once(env):
    _opt_in(env["proj"])
    _session_start(env)
    _session_start(env, "stdin-SessionStart-resume.json")
    _session_start(env, "stdin-SessionStart-compact.json")
    assert env["envfile"].read_text() == (f"export SPECKEEPER_SESSION_ID='{SID}'\n"
                                          f"export SPECKEEPER_DATA_DIR='{env['data']}'\n")  # CCPLUGIN-72


def test_fork_appends_its_new_id_and_the_last_export_wins(env):
    _opt_in(env["proj"])
    env["envfile"].write_text("export OTHER=1")  # no trailing newline: a separator is added
    _session_start(env)
    _session_start(env, "stdin-SessionStart-fork.json")
    lines = env["envfile"].read_text().splitlines()
    assert lines == ["export OTHER=1", f"export SPECKEEPER_SESSION_ID='{SID}'",
                     f"export SPECKEEPER_DATA_DIR='{env['data']}'", f"export SPECKEEPER_SESSION_ID='{FORK}'"]
    out = subprocess.run(["/bin/sh", "-c", f". '{env['envfile']}'; printf %s \"$SPECKEEPER_SESSION_ID\""],
                         capture_output=True, text=True, timeout=10).stdout
    assert out == FORK


def test_no_config_means_no_export(env):
    _session_start(env)
    assert not env["envfile"].exists()


def test_the_env_file_is_created_0600_when_missing(env):
    _opt_in(env["proj"])
    _session_start(env)
    assert (env["envfile"].stat().st_mode & 0o777) == 0o600
    assert env["envfile"].read_text() == (f"export SPECKEEPER_SESSION_ID='{SID}'\n"
                                          f"export SPECKEEPER_DATA_DIR='{env['data']}'\n")


def test_a_foreign_line_after_ours_does_not_cause_a_duplicate(env):
    _opt_in(env["proj"])
    _session_start(env)
    with open(env["envfile"], "a") as fh:
        fh.write("export SOMETHING_ELSE=1\n")
    _session_start(env, "stdin-SessionStart-resume.json")
    assert env["envfile"].read_text().count("SPECKEEPER_SESSION_ID") == 1


def test_a_hardlinked_env_file_is_refused(env, tmp_path):
    _opt_in(env["proj"])
    other = tmp_path / "elsewhere"
    other.write_text("")
    os.link(other, env["envfile"])
    _session_start(env)
    assert other.read_text() == ""


def test_a_short_write_is_truncated_back(env, monkeypatch):
    _opt_in(env["proj"])
    for k, v in env["env"].items():
        monkeypatch.setenv(k, v)
    env["envfile"].write_text("export A=1\n")
    real = os.write
    monkeypatch.setattr(hooks.os, "write", lambda fd, b: real(fd, b[:5]))
    hooks.on_session_start({"session_id": SID}, None)
    assert env["envfile"].read_text() == "export A=1\n"


def test_the_shim_runs_without_writing_bytecode(env, tmp_path):
    copy = tmp_path / "plugin-copy"
    shutil.copytree(PLUGIN, copy, ignore=shutil.ignore_patterns("__pycache__"))
    _opt_in(env["proj"])
    p = subprocess.run([str(copy / "bin" / "speckeeper"), "hook", "SessionStart"],
                       input=(FIXTURES / "hooks" / "stdin-SessionStart-startup.json").read_bytes(),
                       capture_output=True, env=env["env"], timeout=20)
    assert p.returncode == 0 and not list(copy.rglob("__pycache__"))


def test_a_symlinked_shim_resolves_the_plugin_lib(env, tmp_path):
    link = tmp_path / "bin" / "speckeeper"
    link.parent.mkdir()
    os.symlink(SHIM, link)
    p = subprocess.run([str(link), "version"], capture_output=True, env=env["env"], timeout=20)
    assert p.returncode == 0 and b"speckeeper" in p.stdout


@pytest.mark.parametrize("variant", ["unset", "relative", "symlink", "directory", "fifo"])
def test_env_file_must_be_a_regular_file(env, tmp_path, variant):
    _opt_in(env["proj"])
    e = dict(env["env"])
    if variant == "unset":
        e.pop("CLAUDE_ENV_FILE")
    elif variant == "relative":
        e["CLAUDE_ENV_FILE"] = "relative-env-file"
    elif variant == "symlink":
        target = tmp_path / "elsewhere"
        target.write_text("")
        os.symlink(target, tmp_path / "link")
        e["CLAUDE_ENV_FILE"] = str(tmp_path / "link")
    elif variant == "fifo":
        os.mkfifo(tmp_path / "pipe")  # open() on a FIFO blocks: only the regular-file guard keeps the hook fast
        e["CLAUDE_ENV_FILE"] = str(tmp_path / "pipe")
    else:
        e["CLAUDE_ENV_FILE"] = str(tmp_path)
    p, took = _hook(e, "SessionStart", (FIXTURES / "hooks" / "stdin-SessionStart-startup.json").read_bytes())
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")
    # declined by the guard, not rescued by the exception net: nothing is logged and the deadline is not hit
    assert not (env["data"] / "log").exists() and took < 2.5
    if variant == "symlink":
        assert (tmp_path / "elsewhere").read_text() == ""


def test_hostile_session_id_is_not_exported(env):
    _opt_in(env["proj"])
    payload = {"hook_event_name": "SessionStart", "session_id": "x'; rm -rf ~; '", "cwd": "/fixture/project"}
    p, _ = _hook(env["env"], "SessionStart", json.dumps(payload).encode())
    assert p.returncode == 0 and not env["envfile"].exists()


# ----------------------------------------------------------------------------------- config discovery
@pytest.mark.parametrize("cfg,ok", [
    ({"project": "spec-server", "api": "https://api.example.test"}, True),
    ({"project": "spec-server", "api": "http://localhost:8080"}, True),
    ({"project": "spec-server", "api": "http://api.example.test"}, False),       # plain http off-box
    ({"project": "spec server", "api": "https://api.example.test"}, False),
    ({"project": "spec-server"}, False),
    ({"project": "spec-server", "api": "https://user:pw@api.example.test"}, False),
    (["not", "an", "object"], False),
])
def test_config_validation(tmp_path, cfg, ok):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "speckeeper.json").write_text(json.dumps(cfg))
    assert (config.load_config(str(tmp_path)) is not None) == ok


def test_config_found_from_cwd_ancestors_and_invalid_stops_the_walk(tmp_path):
    root, sub = tmp_path / "repo", tmp_path / "repo" / "a" / "b"
    sub.mkdir(parents=True)
    (root / ".git").mkdir()
    _opt_in(root)
    cfg = config.load_config(None, str(sub))
    assert cfg is not None and cfg.project == "spec-server" and cfg.api == "https://api.example.test"
    (tmp_path / "repo" / "a" / ".claude").mkdir()
    (tmp_path / "repo" / "a" / ".claude" / "speckeeper.json").write_text("{broken")
    assert config.load_config(None, str(sub)) is None


def test_the_walk_stops_at_the_git_root_and_never_climbs_into_a_shared_parent(tmp_path):
    shared = tmp_path / "shared"
    repo = shared / "repo"
    (repo / ".git").mkdir(parents=True)
    _opt_in(shared)  # planted above the repository
    assert config.load_config(None, str(repo / "sub")) is None


def test_a_group_or_world_writable_config_is_ignored(tmp_path):
    _opt_in(tmp_path)
    cfg = tmp_path / ".claude" / "speckeeper.json"
    cfg.chmod(0o646)  # world-writable
    assert config.load_config(str(tmp_path)) is None
    cfg.chmod(0o664)  # group-writable by the user's own primary group: allowed (umask 002)
    assert config.load_config(str(tmp_path)) is not None
    cfg.chmod(0o644)
    (tmp_path / ".claude").chmod(0o777)
    try:
        assert config.load_config(str(tmp_path)) is None
    finally:
        (tmp_path / ".claude").chmod(0o755)
    assert config.load_config(str(tmp_path)) is not None


def test_oversized_config_is_ignored(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "speckeeper.json").write_text(
        json.dumps({"project": "p", "api": "https://a.test", "pad": "x" * 5000}))
    assert config.load_config(str(tmp_path)) is None


# ------------------------------------------------------------------- manifest, marketplace, release
def test_marketplace_points_at_the_plugin_and_versions_agree():
    market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    entry = [p for p in market["plugins"] if p["name"] == "spec-keeper"]
    assert entry and (REPO / entry[0]["source"]).resolve() == PLUGIN.resolve()
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "spec-keeper"
    assert manifest["version"] == entry[0]["version"] == load_speckeeper("__init__").__version__
    out = subprocess.run([sys.executable, str(REPO / "scripts" / "plugin_release.py"), "--check"],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout


def test_release_bumps_every_declaration_together(tmp_path):
    for rel in (".claude-plugin/marketplace.json", "plugins/spec-keeper/.claude-plugin/plugin.json",
                "plugins/spec-keeper/lib/speckeeper/__init__.py", "scripts/plugin_release.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, tmp_path / rel)
    script = str(tmp_path / "scripts" / "plugin_release.py")
    before = subprocess.run([sys.executable, script, "--check"], capture_output=True, text=True).stdout
    p = subprocess.run([sys.executable, script, "patch"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    old = before.strip().rsplit(" ", 1)[-1]
    a, b, c = (int(x) for x in old.split("."))
    after = subprocess.run([sys.executable, script, "--check"], capture_output=True, text=True)
    assert after.returncode == 0 and after.stdout.strip().endswith(f"{a}.{b}.{c + 1}")


def test_hooks_json_only_calls_the_shim():
    spec = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    for event, groups in spec["hooks"].items():
        for g in groups:
            for h in g["hooks"]:
                assert h["type"] == "command" and h["command"] == "${CLAUDE_PLUGIN_ROOT}/bin/speckeeper"
                assert h["args"] == ["hook", event]


def test_skill_has_frontmatter_and_never_recommends_raw_curl():
    text = (PLUGIN / "skills" / "spec-keeper" / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: spec-keeper\ndescription: ")
    assert "claim-next" in text and "reservations" in text
    for line in text.splitlines():
        if "curl" in line:
            assert "never" in line.lower() or "not" in line.lower(), line
