"""CCPLUGIN-72: the hooks and a ``speckeeper`` CLI run from the Bash tool agree on the data directory.

Claude Code sets ``CLAUDE_PLUGIN_DATA`` for every hook but NOT for the model's Bash commands, so the CLI wrote its
intents to the fallback ``~/.local/state/speckeeper/pending/``, where no hook looked: nothing was ever bound, planned,
spooled or sent. These tests run the hooks WITH ``CLAUDE_PLUGIN_DATA`` and the CLI WITHOUT it, end to end through the
real shim: SessionStart export -> CLI intent -> PostToolUse bind -> plan -> spool put. No network beyond a loopback
stub, no database, ``tmp_path`` only.
"""
from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import threading
import time

import pytest

from tests.plugin import REPO, load_speckeeper
from tests.plugin.test_metrics_hooks import Session

binding = load_speckeeper("binding")
fsutil = load_speckeeper("fsutil")
hooks = load_speckeeper("hooks")
spool = load_speckeeper("spool")

SHIM = REPO / "plugins" / "spec-keeper" / "bin" / "speckeeper"
SID = "00000000-0000-4000-8000-00000000d001"
OTHER = "00000000-0000-4000-8000-00000000d002"
TASK = "00000000-0000-4000-8000-0000000000f1"
TASK2 = "00000000-0000-4000-8000-0000000000f2"


class _Task(http.server.BaseHTTPRequestHandler):
    """``GET .../tasks/<id>``: the task, as the server's ``bind`` lookup returns it."""

    def do_GET(self):  # noqa: N802
        body = json.dumps({"public_id": TASK, "key": "DD-1", "title": "synthetic", "status": "in_progress",
                           "owner": "fixture-agent", "version": 2}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def world(tmp_path):
    """Two project dirs (the CLI's points at the loopback stub; the hooks' at an unapproved https origin, so a
    detached sender a hook starts never sends), a HOME, the hooks' plugin data dir and Claude Code's env-file dir."""
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Task)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    hook_proj, cli_proj = tmp_path / "hook-proj", tmp_path / "cli-proj"
    for proj, api in ((hook_proj, "https://api.example.test"), (cli_proj, "http://127.0.0.1:%d" % srv.server_port)):
        (proj / ".claude").mkdir(parents=True)
        (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "p", "api": api}))
    (tmp_path / "env").mkdir(mode=0o700)
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("CLAUDE_", "SPECKEEPER_")) and k.lower() not in ("http_proxy", "https_proxy",
                                                                                  "all_proxy", "xdg_state_home")}
    base.update(HOME=str(home), SPECKEEPER_AGENT="fixture-agent", NO_PROXY="*")
    data = tmp_path / "plugin-data"
    w = {"tmp": tmp_path, "home": home, "data": data, "envfile": tmp_path / "env" / "sessionstart-hook-0.sh",
         "fallback": home / ".local" / "state" / "speckeeper", "session": Session(tmp_path, sid=SID),
         "hook_env": dict(base, CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(hook_proj),
                          CLAUDE_ENV_FILE=str(tmp_path / "env" / "sessionstart-hook-0.sh")),
         "cli_env": dict(base, CLAUDE_PROJECT_DIR=str(cli_proj)), "cli_proj": cli_proj}
    yield w
    srv.shutdown()
    srv.server_close()


def _hook(w, event, payload):
    p = subprocess.run([str(SHIM), "hook", event], input=json.dumps(payload).encode(), capture_output=True,
                       env=w["hook_env"], timeout=20)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


def _cli(w, *args, source_env_file=True):
    """The CLI as the model's Bash tool runs it: CLAUDE_PLUGIN_DATA unset, Claude Code's env file sourced first."""
    script = ('. "$1"; ' if source_env_file else "") + 'shift; exec "$@"'
    p = subprocess.run(["/bin/sh", "-c", script, "sh", str(w["envfile"]), str(SHIM), *args], capture_output=True,
                       env=w["cli_env"], cwd=str(w["cli_proj"]), timeout=20, text=True)
    assert p.returncode == 0, p.stderr
    (nonce,) = binding.NONCE_RX.findall(p.stdout)
    return p.stdout, nonce


def _post_tool_use(w, stdout):
    s = w["session"]
    _hook(w, "PostToolUse", s.payload("PostToolUse", tool_name="Bash", tool_input={"command": "<synthetic>"},
                                      tool_response={"stdout": stdout, "stderr": "", "interrupted": False}))


def _session_start(w):
    _hook(w, "SessionStart", w["session"].payload("SessionStart", source="startup"))


def _spooled(w, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(w["data"]))
    sp = spool.Spool()
    return [sp._read(r).body for r in sp.run_ids()]


def _pending(d, rec, mtime):
    p = d / "pending"
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = p / (binding.new_nonce() + ".json")
    f.write_text(json.dumps(rec))
    os.chmod(f, 0o600)
    os.utime(f, (mtime, mtime))
    return f


# ------------------------------------------------------------------------------------------------- end to end
def test_datadir_hook_with_plugin_data_and_cli_without_it_bind_plan_and_spool(world, monkeypatch):
    w = world
    _session_start(w)
    text = w["envfile"].read_text()
    assert f"export SPECKEEPER_SESSION_ID='{SID}'\n" in text and f"export SPECKEEPER_DATA_DIR='{w['data']}'\n" in text
    out, nonce = _cli(w, "bind", TASK)
    assert (w["data"] / "pending" / (nonce + ".json")).is_file()       # where the hooks read
    assert not (w["fallback"] / "pending").exists()                    # never the fallback
    t0 = time.time()
    _post_tool_use(w, out)
    (b,) = binding.Bindings(str(w["data"]), SID).all()
    assert (b["task"], b["context"], b["source"], b["unbound_at"]) == (TASK, "main", "explicit", None)
    w["session"].msg("main", t0 + 1, inp=123, out=45)
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    (body,) = _spooled(w, monkeypatch)
    assert body["task_id"] == TASK and sum(u["input"] for u in body["usage"].values()) == 123


def test_datadir_a_cli_that_never_got_the_export_is_still_bound_from_the_fallback(world, monkeypatch):
    """Defence in depth: a session started before the fix (no SPECKEEPER_DATA_DIR in its env file)."""
    w = world
    w["envfile"].write_text(f"export SPECKEEPER_SESSION_ID='{SID}'\n")
    out, nonce = _cli(w, "bind", TASK)
    assert (w["fallback"] / "pending" / (nonce + ".json")).is_file()
    _post_tool_use(w, out)
    (b,) = binding.Bindings(str(w["data"]), SID).all()
    assert (b["task"], b["context"]) == (TASK, "main")
    assert not (w["fallback"] / "pending" / (nonce + ".json")).exists()
    assert not os.listdir(w["fallback"] / "claimed")  # applied, then removed


def test_datadir_another_sessions_or_a_sessionless_fallback_intent_is_never_bound(world):
    w = world
    w["envfile"].write_text(f"export SPECKEEPER_SESSION_ID='{OTHER}'\n")
    out, nonce = _cli(w, "bind", TASK)
    _post_tool_use(w, out)
    assert binding.Bindings(str(w["data"]), SID).all() == []
    assert (w["fallback"] / "pending" / (nonce + ".json")).is_file()  # left for its own session
    w["envfile"].write_text("")
    out, nonce = _cli(w, "bind", TASK)
    _post_tool_use(w, out)
    assert binding.Bindings(str(w["data"]), SID).all() == []
    assert (w["fallback"] / "pending" / (nonce + ".json")).is_file()


def test_datadir_stranded_intents_are_recovered_at_stop_in_write_order_and_nothing_else_is_touched(world):
    """The one-time recovery: this session's intents stranded in the fallback by an older CLI are swept at Stop, in
    the order they were written (a ``completed`` swept before its ``started`` would leave the run open forever)."""
    w = world
    fb, old = w["fallback"], time.time() - 7200
    fb.mkdir(parents=True, mode=0o700)
    # names are random, so directory order is arbitrary; the file times give the write order
    done = _pending(fb, {"event": "completed", "task": TASK, "session": SID, "at": old + 20}, old + 20)
    start = _pending(fb, {"event": "started", "task": TASK, "session": SID, "at": old + 10}, old + 10)
    start2 = _pending(fb, {"event": "started", "task": TASK2, "session": SID, "at": old + 30}, old + 30)
    foreign = _pending(fb, {"event": "started", "task": TASK, "session": OTHER, "at": 1}, time.time() - 3 * 86400)
    nosess = _pending(fb, {"event": "started", "task": TASK, "at": 1}, time.time() - 3 * 86400)
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    bs = binding.Bindings(str(w["data"]), SID).all()
    by_task = {b["task"]: b for b in bs}
    assert len(bs) == 2 and all(b["source"] == "orphaned" and b["context"] == "session" for b in bs)
    assert by_task[TASK]["unbound_at"] is not None and by_task[TASK2]["unbound_at"] is None
    assert not any(p.exists() for p in (done, start, start2))
    assert foreign.exists()  # the fallback is shared: another session's intents wait for that session
    assert not nosess.exists()  # a day-old session-less one no session can ever claim: collected, as in the data dir
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    assert len(binding.Bindings(str(w["data"]), SID).all()) == 2  # once only


def test_datadir_a_stale_recovered_close_never_ends_a_live_run_bound_after_it_was_written(world):
    """Data-reviewer P1: a days-old ``released`` swept from the fallback must not end today's live run of the task."""
    w = world
    fb = w["fallback"]
    fb.mkdir(parents=True, mode=0o700)
    old = time.time() - 3 * 86400
    stale = _pending(fb, {"event": "released", "task": TASK, "session": SID, "at": old}, old)
    s = binding.Bindings(str(w["data"]), SID)
    (live,) = s.apply("main", {"event": "started", "task": TASK})  # bound now, live
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    assert not stale.exists()  # consumed
    (b,) = [b for b in s.all() if b["context"] == "main"]
    assert b["run_id"] == live["run_id"] and b["unbound_at"] is None


def test_datadir_one_ordered_sweep_spans_the_fallback_and_the_data_dir(world, monkeypatch):
    """Reliability P1: an older ``started`` stranded in the fallback and a newer ``completed`` left in the data dir
    are applied in write order, so the binding ends closed (two separate sweeps applied them the other way round)."""
    w = world
    fb = w["fallback"]
    fb.mkdir(parents=True, mode=0o700)
    t = time.time() - 7200
    _pending(fb, {"event": "started", "task": TASK, "session": SID, "at": t}, t)
    _pending(w["data"], {"event": "completed", "task": TASK, "session": SID, "at": t + 60}, t + 60)
    s = binding.Bindings(str(w["data"]), SID)
    # in-process with a generous budget, so a loaded machine cannot make the time budget the thing under test
    assert binding.sweep_orphans(str(w["data"]), s, older_than=600, budget_seconds=30, also_fallback=str(fb)) == 2
    (b,) = s.all()
    assert b["task"] == TASK and b["unbound_at"] is not None
    assert [e["event"] for e in b["events"]] == ["started", "completed"]


def test_datadir_the_sweep_never_follows_directory_order(tmp_path, monkeypatch):
    """Deterministic: listdir returns the REVERSE of write order; the binding still ends closed."""
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    t = time.time() - 7200
    a = _pending(tmp_path, {"event": "started", "task": TASK, "session": SID, "at": t}, t)
    b = _pending(tmp_path, {"event": "completed", "task": TASK, "session": SID, "at": t + 5}, t + 5)
    real = os.listdir
    monkeypatch.setattr(binding.os, "listdir", lambda p: [b.name, a.name] if str(p).endswith("pending") else real(p))
    s = binding.Bindings(str(tmp_path), SID)
    assert binding.sweep_orphans(str(tmp_path), s, older_than=60, budget_seconds=30) == 2
    (x,) = s.all()
    assert x["unbound_at"] is not None and [e["event"] for e in x["events"]] == ["started", "completed"]


def test_datadir_a_hook_killed_mid_claim_in_the_fallback_is_recovered_once(world):
    """Reliability P2-2: an intent claimed into fallback/claimed/ but never applied is applied at the next Stop."""
    w = world
    fb = w["fallback"]
    fb.mkdir(parents=True, mode=0o700)
    f = _pending(fb, {"event": "started", "task": TASK, "session": SID, "at": time.time() - 100}, time.time() - 100)
    rec = binding.claim_intent(str(fb), f.name[:-5], SID, fallback=True)  # ... and the hook dies here
    os.utime(rec["_claimed"], (time.time() - 60, time.time() - 60))
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    (b,) = binding.Bindings(str(w["data"]), SID).all()
    assert (b["task"], b["source"]) == (TASK, "recovered") and not os.listdir(fb / "claimed")


def test_datadir_an_untrusted_fallback_claimed_dir_is_never_recovered(tmp_path, monkeypatch):
    fb = tmp_path / "fb"
    (fb / "claimed").mkdir(parents=True, mode=0o700)
    os.chmod(fb, 0o700)
    p = fb / "claimed" / (binding.new_nonce() + ".1.json")
    p.write_text(json.dumps({"event": "started", "task": TASK, "session": SID}))
    os.utime(p, (1.0, 1.0))
    os.chmod(fb / "claimed", 0o777)
    s = binding.Bindings(str(tmp_path / "data"), SID)
    assert binding.recover_claimed(str(fb), s, fallback=True) == 0 and p.exists() and s.all() == []


def test_datadir_an_intent_swapped_after_the_peek_is_put_back_not_consumed(tmp_path, monkeypatch):
    """Security P2-2: the shared fallback is re-checked after the rename; a record that no longer names this session
    is renamed back to pending/."""
    fb = tmp_path / "fb"
    fb.mkdir(mode=0o700)
    t = time.time() - 900
    f = _pending(fb, {"event": "started", "task": TASK, "session": SID}, t)
    real = binding._read_json
    calls = []

    def swapped(path, cap):
        calls.append(path)
        rec = real(path, cap)
        return rec if len(calls) == 1 else dict(rec, session=None)  # what a same-uid swap would leave

    monkeypatch.setattr(binding, "_read_json", swapped)
    assert binding.claim_intent(str(fb), f.name[:-5], SID, fallback=True) is None
    assert f.exists() and not os.listdir(fb / "claimed")
    assert abs(os.lstat(f).st_mtime - t) < 1e-3  # back with its own write time: its session sweeps it in order


@pytest.mark.parametrize("late", ["recovered", "swept"])
def test_datadir_a_close_from_the_same_bash_call_still_closes_when_applied_late(tmp_path, monkeypatch, late):
    """Reviewer P1 (round 2): ``start`` then ``complete`` in ONE Bash call. The binder applies the start live (bound
    at the CLAIM time, after both were written) and dies before applying the complete. Applied late, the complete
    must still close the run: write time is compared with write time, never with the claim time."""
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    d = str(tmp_path)
    a = binding.write_intent(d, "started", TASK, "p")
    b = binding.write_intent(d, "completed", TASK, "p")
    s = binding.Bindings(d, SID)
    rec = binding.claim_intent(d, a, SID)
    s.apply("main", rec)
    binding.done_intent(rec["_claimed"])
    if late == "recovered":
        rb = binding.claim_intent(d, b, SID)  # ... and the hook dies here
        assert binding.recover_claimed(d, s, older_than=0) == 1 and not os.path.exists(rb["_claimed"])
    else:
        assert binding.sweep_orphans(d, s, older_than=0) == 1
    (x,) = s.all()
    assert x["unbound_at"] is not None and [e["event"] for e in x["events"]] == ["started", "completed"]


# ------------------------------------------------------------------------------------------------ trust rules
@pytest.mark.parametrize("how", ["group-writable", "symlink", "pending-symlink", "pending-world-writable"])
def test_datadir_an_untrusted_fallback_is_never_read(world, how):
    w = world
    fb, real = w["fallback"], w["tmp"] / "elsewhere"
    old = time.time() - 7200
    if how == "symlink":
        real.mkdir(mode=0o700)
        fb.parent.mkdir(parents=True)
        os.symlink(real, fb)
        f = _pending(real, {"event": "started", "task": TASK, "session": SID}, old)
    elif how == "pending-symlink":
        fb.mkdir(parents=True, mode=0o700)
        f = _pending(real, {"event": "started", "task": TASK, "session": SID}, old)
        os.symlink(real / "pending", fb / "pending")
    else:
        fb.mkdir(parents=True, mode=0o700)
        f = _pending(fb, {"event": "started", "task": TASK, "session": SID}, old)
        os.chmod(fb if how == "group-writable" else fb / "pending", 0o770 if how == "group-writable" else 0o777)
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    payload = w["session"].payload("PostToolUse", tool_response={"stdout": "speckeeper-event: " + f.name[:-5],
                                                                 "stderr": ""})
    _hook(w, "PostToolUse", payload)
    assert binding.Bindings(str(w["data"]), SID).all() == [] and f.exists()


@pytest.mark.parametrize("how", ["symlink", "group-writable", "relative", "missing"])
def test_datadir_an_untrusted_exported_data_dir_is_ignored(tmp_path, monkeypatch, how):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    target = {"symlink": tmp_path / "link", "group-writable": real, "relative": "rel/dir",
              "missing": tmp_path / "missing"}[how]
    if how == "symlink":
        os.symlink(real, target)
    if how == "group-writable":
        os.chmod(real, 0o770)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.setenv("SPECKEEPER_DATA_DIR", str(target))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert fsutil.data_dir_path() == str(tmp_path / "state" / "speckeeper")
    os.chmod(real, 0o700)
    monkeypatch.setenv("SPECKEEPER_DATA_DIR", str(real))
    assert fsutil.data_dir_path() == str(real)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "hooks"))  # a hook's own variable always wins
    assert fsutil.data_dir_path() == str(tmp_path / "hooks")


def test_datadir_the_fallback_is_not_consulted_twice_when_it_is_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    (tmp_path / "speckeeper").mkdir(mode=0o700)
    assert fsutil.fallback_dir(str(tmp_path / "speckeeper")) is None
    assert fsutil.fallback_dir(str(tmp_path / "other")) == str(tmp_path / "speckeeper")


@pytest.mark.parametrize("bad", ["/tmp/it's", "/tmp/a\nexport X=1", "/tmp/café"])
def test_datadir_a_data_dir_unsafe_in_the_env_file_is_not_exported(tmp_path, monkeypatch, bad):
    envfile = tmp_path / "sessionstart-hook-0.sh"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(envfile))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", bad)
    monkeypatch.setattr(fsutil, "data_dir", lambda: bad)
    monkeypatch.setattr(fsutil, "trusted_dir", lambda p: True)
    hooks.on_session_start({"session_id": SID}, None)
    assert envfile.read_text() == f"export SPECKEEPER_SESSION_ID='{SID}'\n"


def test_datadir_the_export_is_idempotent_and_sourced_by_sh(tmp_path, monkeypatch):
    data = tmp_path / "plugin data $(x)"  # spaces and shell metacharacters stay literal inside the quotes
    envfile = tmp_path / "sessionstart-hook-0.sh"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(envfile))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(data))
    for _ in range(3):
        hooks.on_session_start({"session_id": SID}, None)
    assert envfile.read_text().count("SPECKEEPER_DATA_DIR") == 1
    assert stat.S_IMODE(os.stat(data).st_mode) == 0o700
    out = subprocess.run(["/bin/sh", "-c", '. "$1"; printf %s "$SPECKEEPER_DATA_DIR"', "sh", str(envfile)],
                         capture_output=True, text=True, timeout=10).stdout
    assert out == str(data)


def _claimed(fb, rec, pid, mtime):
    d = fb / "claimed"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = d / (binding.new_nonce() + ".%d.json" % pid)
    f.write_text(json.dumps(rec))
    os.chmod(f, 0o600)
    os.utime(f, (mtime, mtime))
    return f


def test_datadir_fallback_claimed_leftovers_of_other_sessions_are_never_touched(world):
    """(test-engineer gate) Only this session's leftover in fallback/claimed/ is recovered; others stay, however old."""
    w = world
    fb = w["fallback"]
    fb.mkdir(parents=True, mode=0o700)
    old = time.time() - 7200
    mine = _claimed(fb, {"event": "started", "task": TASK, "session": SID, "at": old}, 99999, old)
    foreign = _claimed(fb, {"event": "started", "task": TASK, "session": OTHER, "at": 1}, 99999, time.time() - 3 * 86400)
    nosess = _claimed(fb, {"event": "started", "task": TASK, "at": 1}, 99999, time.time() - 3 * 86400)
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    bs = binding.Bindings(str(w["data"]), SID).all()
    assert len(bs) == 1 and bs[0]["task"] == TASK
    assert not mine.exists() and foreign.exists() and nosess.exists()


def test_datadir_hook_without_plugin_data_uses_the_fallback_as_its_data_dir(world):
    """(test-engineer gate) With CLAUDE_PLUGIN_DATA unset in the hook too, data dir == fallback: bound once, no error."""
    w = world
    w["hook_env"].pop("CLAUDE_PLUGIN_DATA")
    _session_start(w)
    out, nonce = _cli(w, "bind", TASK)
    assert (w["fallback"] / "pending" / (nonce + ".json")).is_file()
    _post_tool_use(w, out)
    assert [b["task"] for b in binding.Bindings(str(w["fallback"]), SID).all()] == [TASK]
    _hook(w, "Stop", w["session"].payload("Stop", background_tasks=[]))
    assert [b["task"] for b in binding.Bindings(str(w["fallback"]), SID).all()] == [TASK]
    assert not (w["fallback"] / "log").exists() or "error" not in (w["fallback"] / "log").read_text()


def test_datadir_recovered_leftovers_are_applied_in_claim_order_not_directory_order(tmp_path, monkeypatch):
    """(data-reviewer round 2) Two killed hooks leave a ``started`` and its ``completed`` in claimed/; listdir lists
    the close first. They are applied in claim order, so the binding ends closed."""
    t = time.time() - 600
    a = _claimed(tmp_path, {"event": "started", "task": TASK, "session": SID, "at": t}, 1, t)
    b = _claimed(tmp_path, {"event": "completed", "task": TASK, "session": SID, "at": t + 5}, 2, t + 5)
    real = os.listdir
    monkeypatch.setattr(binding.os, "listdir", lambda p: [b.name, a.name] if str(p).endswith("claimed") else real(p))
    s = binding.Bindings(str(tmp_path), SID)
    assert binding.recover_claimed(str(tmp_path), s) == 2
    (x,) = s.all()
    assert x["unbound_at"] is not None and [e["event"] for e in x["events"]] == ["started", "completed"]
