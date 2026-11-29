"""CCPLUGIN-10: the durable local outbox and its batched, detached sender.

Unit tests use a fake client (no network); the round-trip tests post through the REAL Spec Server app on both
backends (``client`` fixture, routed by ``flask_opener``), so "a retry never double-counts" is checked against the
server's own SET-with-seq rule, not a mock of it. The detached-sender test starts the real ``bin/speckeeper`` hook
against a loopback server that never answers."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.plugin import PLUGIN_LIB, REPO, load_speckeeper
from tests.plugin.flask_opener import make_opener

spool = load_speckeeper("spool")
api = load_speckeeper("api")
API = "https://api.example.test"
LOCAL = "http://localhost"
CLASS = "claude-opus-5-5|normal|standard|base"
SHIM = REPO / "plugins" / "spec-keeper" / "bin" / "speckeeper"


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(seq=10, status="running", rid=None, inp=100, **kw):
    b = {"contract": "agent-run/1", "run_id": rid or str(uuid.uuid4()), "seq": seq, "status": status,
         "started_at": _iso(datetime.now(timezone.utc) - timedelta(minutes=30)),
         "usage": {CLASS: {"input": inp, "output": 50}}}
    if status in spool.TERMINAL:
        b["ended_at"] = _iso(datetime.now(timezone.utc))
    b.update(kw)
    return b


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def _private_data_dir(tmp_path, monkeypatch):
    """Backstop: any sender a test starts resolves its spool through ``CLAUDE_PLUGIN_DATA``, so point that at a
    temporary directory. A test must never drain a developer's real spool with a real token."""
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))


@pytest.fixture
def sp(tmp_path):
    return spool.Spool(str(tmp_path / "spool"), clock=Clock(time.time()))


class FakeClient:
    """Answers ``request`` with ``reply(runs)`` -> (status, data, headers), or raises what it returns."""
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply or (lambda runs: (200, {"results": [
            {"index": i, "run_id": r["run_id"], "status_code": 201, "seq": r["seq"], "status": r["status"],
             "applied": True, "prompt_stored": False} for i, r in enumerate(runs)]}, {}))

    def request(self, method, path, body=None, headers=None, query=None):
        self.calls.append((method, path, body))
        out = self.reply(body["runs"])
        if isinstance(out, BaseException):
            raise out
        return out


def _per_run(codes):
    def reply(runs):
        return 200, {"results": [{"index": i, "run_id": r["run_id"], "status_code": c, **(
            {"code": "internal"} if c == 500 else {})} for i, (r, c) in enumerate(zip(runs, codes))]}, {}
    return reply


# --------------------------------------------------------------------------------------- coalescing
def test_put_keeps_only_the_newest_state_per_run(sp):
    rid = str(uuid.uuid4())
    assert sp.put(API, "proj", run(4, rid=rid, inp=1))
    assert sp.put(API, "proj", run(9, rid=rid, inp=2))
    assert sp.put(API, "proj", run(9, rid=rid, inp=2))          # equal seq: the same state, a no-op
    assert not sp.put(API, "proj", run(6, rid=rid, inp=3))      # lower seq never replaces a higher one
    assert sp.run_ids() == [rid]
    e = sp._read(rid)
    assert (e.seq, e.body["usage"][CLASS]["input"]) == (9, 2)


def test_put_skips_the_entry_dir_fsync_in_atomic_write_and_syncs_the_root_itself(sp, monkeypatch):
    fs = load_speckeeper("fsutil")
    order, real_w, real_d = [], fs.atomic_write, spool._fsync_dir

    def spy_w(p, d, mode=0o600, **kw):
        order.append(("write", p, kw))
        return real_w(p, d, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", spy_w)
    monkeypatch.setattr(spool, "_fsync_dir", lambda p: order.append(("fsync", p, None)) or real_d(p))
    rid = str(uuid.uuid4())
    assert sp.put(API, "proj", run(4, rid=rid))
    entry = sp._path(rid)
    w = [i for i, e in enumerate(order) if e[0] == "write" and e[1] == entry]
    assert len(w) == 1 and order[w[0]][2].get("sync_dir") is False
    assert any(e[:2] == ("fsync", sp.root) for e in order[w[0] + 1:])


def test_seq_only_goes_up_across_a_drain(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(8, rid=rid))
    sp.send_due(client_for=lambda a, p: FakeClient())
    assert sp.run_ids() == []
    assert not sp.put(API, "proj", run(5, rid=rid))             # a stale hook after the drain
    assert sp.put(API, "proj", run(8, rid=rid)) and sp.run_ids() == []  # the acknowledged state: nothing to send
    assert sp.put(API, "proj", run(12, rid=rid)) and sp.run_ids() == [rid]


@pytest.mark.parametrize("body", [
    {"contract": "agent-run/2", "run_id": str(uuid.uuid4()), "seq": 1, "status": "running"},
    {"contract": "agent-run/1", "run_id": "../../etc/passwd", "seq": 1, "status": "running"},
    {"contract": "agent-run/1", "run_id": str(uuid.uuid4()).upper(), "seq": 1, "status": "running"},
    {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": True, "status": "running"},
    {"contract": "agent-run/1", "run_id": str(uuid.uuid4()), "seq": -1, "status": "running"},
    "not a dict",
])
def test_put_refuses_invalid_bodies(sp, body):
    assert not sp.put(API, "proj", body)
    assert sp.run_ids() == [] and sp.dropped() == 0


@pytest.mark.parametrize("api_base,project", [("ftp://x", "proj"), ("http://evil.example", "proj"),
                                              (API, "../x"), (API, "")])
def test_put_refuses_an_invalid_target(sp, api_base, project):
    assert not sp.put(api_base, project, run())
    assert sp.run_ids() == []


def test_a_body_over_the_server_cap_is_refused_and_counted(sp):
    big = run(errors={"tool_errors": {f"T{i:05d}": 1 for i in range(6000)}})
    assert not sp.put(API, "proj", big)
    assert sp.run_ids() == [] and sp.dropped() == 1


def test_files_are_private_and_never_torn(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(rid=rid))
    assert os.stat(sp.root).st_mode & 0o777 == 0o700
    assert os.stat(sp._path(rid)).st_mode & 0o777 == 0o600
    assert not [n for n in os.listdir(sp.root) if n.startswith(".tmp-")]


# ------------------------------------------------------------------------------------------ size cap
def _aged(sp, *specs):
    """Queue runs (terminal?) with increasing ages; returns their ids, oldest first."""
    ids = []
    for i, terminal in enumerate(specs):
        rid = str(uuid.uuid4())
        assert sp.put(API, "proj", run(status="completed" if terminal else "running", rid=rid))
        t = 1_000_000 + i
        os.utime(sp._path(rid), (t, t))
        ids.append(rid)
    return ids


def test_cap_drops_the_oldest_non_terminal_first(sp, monkeypatch):
    monkeypatch.setattr(spool, "MAX_ENTRIES", 3)
    t0, n1, n2 = _aged(sp, True, False, False)
    assert sp.put(API, "proj", run(status="completed"))
    ids = set(sp.run_ids())
    assert t0 in ids and n1 not in ids and n2 in ids and len(ids) == 3
    assert sp.dropped() == 1


def test_cap_never_drops_a_terminal_for_a_non_terminal(sp, monkeypatch):
    monkeypatch.setattr(spool, "MAX_ENTRIES", 2)
    t0, t1 = _aged(sp, True, True)
    newcomer = run()
    assert not sp.put(API, "proj", newcomer)
    assert set(sp.run_ids()) == {t0, t1} and sp.dropped() == 1


def test_cap_with_only_terminals_drops_the_oldest_terminal_for_a_terminal(sp, monkeypatch):
    monkeypatch.setattr(spool, "MAX_ENTRIES", 2)
    t0, t1 = _aged(sp, True, True)
    new = run(status="released")
    assert sp.put(API, "proj", new)
    assert set(sp.run_ids()) == {t1, new["run_id"]} and sp.dropped() == 1


def test_updating_a_queued_run_never_triggers_the_cap(sp, monkeypatch):
    monkeypatch.setattr(spool, "MAX_ENTRIES", 2)
    a, b = _aged(sp, False, False)
    assert sp.put(API, "proj", run(seq=99, rid=a))
    assert set(sp.run_ids()) == {a, b} and sp.dropped() == 0


# -------------------------------------------------------------------------------------- sender logic
def test_batches_hold_at_most_25_runs_and_group_by_target(sp):
    for _ in range(60):
        sp.put(API, "proj", run())
    for _ in range(3):
        sp.put(API, "other", run())
    sizes = sorted(len(b) for b in sp.batches(sp.due()))
    assert sizes == [3, 10, 25, 25]
    for b in sp.batches(sp.due()):
        assert len({(e.api, e.project) for e in b}) == 1


def test_batches_respect_the_byte_cap(sp):
    pad = {"tool_errors": {f"T{i:04d}": 1 for i in range(2500)}}  # ~40 KiB per run
    for _ in range(10):
        assert sp.put(API, "proj", run(errors=pad))
    for b in sp.batches(sp.due()):
        # measured as api.Client SENDS it (json.dumps defaults, with spaces), not compact (reviewer P1)
        assert len(json.dumps({"runs": [e.body for e in b]}).encode()) <= spool.MAX_BATCH_BYTES


def test_terminal_runs_are_sent_first(sp):
    _aged(sp, False, False)
    t = run(status="aborted")
    sp.put(API, "proj", t)
    assert sp.due()[0].run_id == t["run_id"]


def test_a_newer_state_written_during_a_send_is_kept(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(4, rid=rid))

    def reply(runs):
        assert sp.put(API, "proj", run(6, rid=rid))   # a hook fires while the batch is in flight
        return FakeClient().reply(runs)
    sp.send_due(client_for=lambda a, p: FakeClient(reply))
    assert sp._read(rid).seq == 6
    c = FakeClient()
    sp.send_due(client_for=lambda a, p: c)
    assert [r["seq"] for r in c.calls[0][2]["runs"]] == [6] and sp.run_ids() == []


def test_per_run_outcomes_follow_the_spool_table(sp):
    bodies = [run() for _ in range(8)]
    for b in bodies:
        sp.put(API, "proj", b)
    order = [e.run_id for e in sp.due()]
    codes = [201, 200, 503, 404, 409, 422, 500, 413]
    sp.send_due(client_for=lambda a, p: FakeClient(_per_run(codes)))
    left = sp.run_ids()
    assert left == [order[2]]                       # only the 503 is kept, for a retry
    assert sp.dropped() == 5                        # 404, 409, 422, 500 internal, 413
    assert sp._state()["retry"][order[2]][0] == 1


def test_a_mismatched_result_is_retried_not_drained(sp):
    sp.put(API, "proj", run())

    def reply(runs):
        return 200, {"results": [{"index": 0, "run_id": str(uuid.uuid4()), "status_code": 201}]}, {}
    sp.send_due(client_for=lambda a, p: FakeClient(reply))
    assert len(sp.run_ids()) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_401_or_403_pauses_and_keeps_the_spool(sp, status):
    sp.put(API, "proj", run())
    sp.put(API, "other", run())
    refused = FakeClient(lambda runs: api.ApiError(status, "x", "no"))
    ok = FakeClient()
    sp.send_due(client_for=lambda a, p: refused if p == "proj" else ok)
    assert len(refused.calls) == 1 and len(ok.calls) == 1   # a pause stops only its own target
    assert sp.run_ids() and len(sp.run_ids()) == 1 and sp.paused(API, "proj") and not sp.paused(API, "other")
    assert sp.due() == []
    assert not spool.kick(sp, popen=lambda *a, **k: pytest.fail("kicked while paused"))
    sp.clock.t += spool.PAUSE_SECONDS + 1
    assert [e.project for e in sp.due()] == ["proj"]


def test_an_auth_error_pauses(sp):
    auth = load_speckeeper("auth")
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: auth.AuthError("Missing agent auth config")))
    assert sp.paused(API, "proj") and len(sp.run_ids()) == 1


def test_a_waf_page_backs_off_and_never_pauses(sp):
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(403, "waf_block", "x", waf=True)))
    assert not sp.paused(API, "proj") and len(sp.run_ids()) == 1 and sp.due() == [] and sp.dropped() == 0


@pytest.mark.parametrize("err", [api.ApiError(503, None, "busy", "5"), api.ApiError(429, None, "slow", "30"),
                                 api.ApiError(0, "network", "down"), api.ApiError(502, "maybe_applied", "x"),
                                 api.ApiError(0, "maybe_applied", "x")])
def test_transient_failures_back_off(sp, err):
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: err))
    assert len(sp.run_ids()) == 1 and sp.dropped() == 0 and not sp.paused(API, "proj")
    assert sp.due() == []                            # backed off
    attempts, at, _seq = next(iter(sp._state()["retry"].values()))
    assert attempts == 1 and at > sp.clock()
    if err.retry_after:
        assert at - sp.clock() >= float(err.retry_after)
    sp.clock.t = at + 1
    assert len(sp.due()) == 1


def test_backoff_grows_and_is_capped(sp):
    sp.put(API, "proj", run())
    err = api.ApiError(503, None, "busy")
    delays = []
    for _ in range(12):
        sp.clock.t += 10_000
        before = sp.clock()
        sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: err))
        delays.append(next(iter(sp._state()["retry"].values()))[1] - before)
    assert delays[3] > delays[0]
    assert max(delays) <= spool.BACKOFF_MAX_SECONDS


def test_a_whole_request_404_is_retried_slowly_not_dropped(sp):
    """A gone project and a server without the route (a plugin newer than the deploy) look alike: never drop."""
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(404, None, "x")))
    assert len(sp.run_ids()) == 1 and sp.dropped() == 0
    assert next(iter(sp._state()["retry"].values()))[1] - sp.clock() >= spool.BACKOFF_MAX_SECONDS


@pytest.mark.parametrize("status", [400, 409, 422])
def test_whole_request_permanent_errors_drop(sp, status):
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(status, None, "x")))
    assert sp.run_ids() == [] and sp.dropped() == 1


def test_an_unusable_origin_is_kept_and_backed_off(sp):
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: None)
    assert len(sp.run_ids()) == 1 and sp.due() == [] and sp.dropped() == 0


def test_default_client_never_sends_a_token_to_an_unapproved_origin(monkeypatch):
    auth = load_speckeeper("auth")
    monkeypatch.setattr(auth, "approved_origin", lambda a, *x, **k: None)
    assert spool.default_client("https://evil.example", "proj") is None
    c = spool.default_client("http://127.0.0.1:9", "proj")
    assert c is not None and c.tokens is None


def test_runs_unsent_for_a_week_are_dropped(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(rid=rid))
    old = sp.clock() - spool.MAX_AGE_SECONDS - 10
    os.utime(sp._path(rid), (old, old))
    assert sp.due() == [] and sp.run_ids() == [] and sp.dropped() == 1


def test_stale_temp_files_are_swept(sp):
    p = os.path.join(sp.root, ".tmp-abandoned")
    open(p, "w").close()
    fresh = os.path.join(sp.root, ".tmp-inflight")
    open(fresh, "w").close()
    old = sp.clock() - spool.TMP_SWEEP_AGE_SECONDS - 1
    os.utime(p, (old, old))
    os.utime(fresh, (sp.clock(), sp.clock()))
    assert sp.sweep_tmp() == 1 and not os.path.exists(p) and os.path.exists(fresh)


def test_a_tampered_entry_is_discarded(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(rid=rid))
    with open(sp._path(rid), "w") as fh:
        fh.write('{"v": 1, "api": "https://api.example.test", "project": "proj", "seq": 1, "body": {}}')
    assert sp.due() == [] and sp.run_ids() == []


def test_a_symlinked_entry_or_lock_is_refused(sp, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"v": 1}))
    rid = str(uuid.uuid4())
    os.symlink(target, sp._path(rid))
    assert sp._read(rid) is None and target.exists()
    lock = os.path.join(sp.root, spool.LOCK_NAME)
    os.symlink(tmp_path / "victim", lock)
    with pytest.raises(OSError):
        sp.put(API, "proj", run())
    assert not (tmp_path / "victim").exists()


def test_the_store_lock_is_bounded(sp):
    with spool.bounded_lock(os.path.join(sp.root, spool.LOCK_NAME), 1):
        t = time.monotonic()
        with pytest.raises(TimeoutError):
            sp.put(API, "proj", run(), lock_timeout=0.2)
        assert time.monotonic() - t < 1.0


def test_kick_starts_nothing_when_empty_or_a_sender_runs(sp):
    calls = []
    assert not spool.kick(sp, popen=lambda *a, **k: calls.append(a))
    sp.put(API, "proj", run())
    with spool.bounded_lock(os.path.join(sp.root, spool.SENDER_LOCK_NAME), 0, nonblocking=True):
        assert not spool.kick(sp, popen=lambda *a, **k: calls.append(a))
    assert calls == []
    assert spool.kick(sp, popen=lambda *a, **k: calls.append((a, k)))
    (argv,), kw = calls[0]
    assert argv[-1] == "spool-send" and "-I" in argv
    assert kw["start_new_session"] and kw["close_fds"] and kw["cwd"] == "/"
    assert {kw["stdin"], kw["stdout"], kw["stderr"]} == {subprocess.DEVNULL}


def test_a_second_sender_exits_at_once(sp):
    with spool.bounded_lock(os.path.join(sp.root, spool.SENDER_LOCK_NAME), 0, nonblocking=True):
        t = time.monotonic()
        assert spool.sender_main(root=sp.root) == 0
        assert time.monotonic() - t < 1.0


# ------------------------------------------------------------------- round trip against the real server
@pytest.fixture
def real(client, project):
    calls = []
    c = api.Client(LOCAL, project, token_provider=None, opener=make_opener(client, calls))
    c.calls = calls
    return c


def _stored(app, project, rid):
    with app.app_context():
        return app.storage.get_agent_run(project, rid)


def test_round_trip_batches_and_drains(sp, app, real, project):
    bodies = [run(seq=3) for _ in range(30)]
    for b in bodies:
        assert sp.put(LOCAL, project, b)
    assert sp.send_due(client_for=lambda a, p: real) == (30, 30)
    assert sp.run_ids() == []
    batch_calls = [c for c in real.calls if c["path"].endswith("/agent-runs/batch")]
    assert [len(json.loads(c["body"])["runs"]) for c in batch_calls] == [25, 5]
    for b in bodies:
        assert _stored(app, project, b["run_id"]) is not None


def test_a_crash_between_send_and_settle_loses_nothing_and_never_double_counts(sp, app, real, project):
    rid = str(uuid.uuid4())
    sp.put(LOCAL, project, run(seq=5, rid=rid, inp=700))
    batch = sp.batches(sp.due())[0]
    sp.send_batch(batch, real)          # the post landed, then the sender was killed before settle()
    again = spool.Spool(sp.root, clock=sp.clock)   # a new sender process
    assert again.run_ids() == [rid]
    assert again.send_due(client_for=lambda a, p: real) == (1, 1)
    assert again.run_ids() == []
    results = [json.loads(c["body"]) for c in real.calls]
    assert len(results) == 2
    stored = _stored(app, project, rid)
    assert stored["seq"] == 5 and stored["usage"][CLASS]["input"] == 700   # SET, not 1400


def test_a_newer_total_replaces_the_older_one_on_the_server(sp, app, real, project):
    rid = str(uuid.uuid4())
    sp.put(LOCAL, project, run(seq=5, rid=rid, inp=100))
    sp.send_due(client_for=lambda a, p: real)
    sp.put(LOCAL, project, run(seq=9, rid=rid, inp=250))
    sp.send_due(client_for=lambda a, p: real)
    stored = _stored(app, project, rid)
    assert stored["seq"] == 9 and stored["usage"][CLASS]["input"] == 250


def test_a_frozen_run_is_dropped_not_retried(sp, app, real, project):
    rid = str(uuid.uuid4())
    sp.put(LOCAL, project, run(seq=5, rid=rid, status="completed"))
    sp.send_due(client_for=lambda a, p: real)
    sp.put(LOCAL, project, run(seq=7, rid=rid))       # a producer bug: a higher seq after the terminal post
    sp.send_due(client_for=lambda a, p: real)
    assert sp.run_ids() == [] and sp.dropped() == 1
    assert _stored(app, project, rid)["seq"] == 5


def test_an_unknown_project_is_kept_and_backed_off(sp, real, project):
    gone = api.Client(LOCAL, "no-such-project", None, opener=real._open)
    sp.put(LOCAL, "no-such-project", run())
    sp.send_due(client_for=lambda a, p: gone)
    assert len(sp.run_ids()) == 1 and sp.dropped() == 0 and sp.due() == []


# -------------------------------------------------------------------------- the detached sender, for real
class HangingServer:
    """Accepts connections and never answers, so a sender that reaches it blocks."""
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.accepted = threading.Event()
        self.conns = []
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            self.accepted.set()

    def close(self):
        for c in self.conns:
            c.close()
        self.sock.close()


def test_the_hook_releases_its_stdio_at_once_while_the_detached_sender_works(tmp_path):
    srv = HangingServer()
    pid = None
    try:
        proj = tmp_path / "proj"
        (proj / ".claude").mkdir(parents=True)
        base = f"http://127.0.0.1:{srv.port}"
        (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "proj", "api": base}))
        data = tmp_path / "data"
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
               "CLAUDE_PLUGIN_DATA": str(data), "CLAUDE_PROJECT_DIR": str(proj)}
        sp = spool.Spool(str(data / "spool"))
        assert sp.put(base, "proj", run())
        payload = json.dumps({"session_id": "s-1", "hook_event_name": "SessionStart", "source": "startup",
                              "cwd": str(proj)}).encode()
        t0 = time.monotonic()
        p = subprocess.Popen([str(SHIM), "hook", "SessionStart"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, cwd=str(proj))
        out, err = p.communicate(payload, timeout=10)   # returns only when stdout AND stderr are closed by ALL holders
        elapsed = time.monotonic() - t0
        assert p.returncode == 0 and out == b"" and err == b""
        assert elapsed < 1.0, f"hook held its stdio for {elapsed:.2f}s"
        # ...while the sender it started is still alive, connected to the server that never answers
        assert srv.accepted.wait(10), "the detached sender never reached the server"
        raw = (data / "spool" / spool.SENDER_LOCK_NAME).read_text().strip()
        pid = int(raw)
        assert spool.sender_running(sp.root)
        assert os.getsid(pid) == pid                      # setsid: its own session
        for fd in (0, 1, 2):
            assert os.readlink(f"/proc/{pid}/fd/{fd}") == "/dev/null"
        links = [os.readlink(f"/proc/{pid}/fd/{f}") for f in os.listdir(f"/proc/{pid}/fd")]
        assert not [x for x in links if x.startswith("pipe:")]  # none of the hook's pipes was inherited
        assert len(sp.run_ids()) == 1                     # not answered yet: still spooled
    finally:
        srv.close()
        if pid:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


def test_kick_itself_detaches_the_sender_from_a_caller_whose_stdio_is_live(tmp_path):
    """The hook already points its own stdout/stderr at /dev/null, so the test above cannot tell whether ``kick``
    detaches the child. Here the caller's stdio are live pipes (as the CLI's would be): if the sender inherited any
    of them, ``communicate`` would wait for the sender, which is blocked on a server that never answers."""
    srv = HangingServer()
    data = tmp_path / "data"
    try:
        base = f"http://127.0.0.1:{srv.port}"
        sp = spool.Spool(str(data / "spool"))
        assert sp.put(base, "proj", run())
        code = ("import sys; sys.path.insert(0, %r); from speckeeper import spool; "
                "print('kicked', spool.kick(spool.Spool(%r)), flush=True)") % (str(PLUGIN_LIB), sp.root)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
               "CLAUDE_PLUGIN_DATA": str(data)}
        t0 = time.monotonic()
        p = subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env)
        try:
            out, _ = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            pytest.fail("the caller's stdio was held open by the detached sender")
        assert out == b"kicked True\n"
        assert time.monotonic() - t0 < 1.0
        assert srv.accepted.wait(10)
    finally:
        srv.close()
        with __import__("contextlib").suppress(Exception):
            pid = int((data / "spool" / spool.SENDER_LOCK_NAME).read_text().strip())
            os.kill(pid, 9)


# ------------------------------------------------------------------------ concurrency across processes
def _put_worker(root, rid, seqs, go):
    sp = spool.Spool(root)
    go.wait(10)
    for s in seqs:
        # a generous lock timeout: this checks that concurrent writers serialise, not the hook's 1 s budget (a slow
        # fsync on a loaded box made the default time out once; security round 2)
        sp.put(API, "proj", run(seq=s, rid=rid, inp=s), lock_timeout=30)


def test_concurrent_processes_putting_one_run_leave_the_max_seq(sp):
    import multiprocessing as mp
    ctx = mp.get_context("fork")
    rid = str(uuid.uuid4())
    go = ctx.Event()
    # each process writes an interleaved slice of 1..120, in a scrambled order: the max (120) is in one of them
    slices = [[(i * 7 + k * 13) % 120 + 1 for i in range(30)] for k in range(4)]
    allseqs = {s for sl in slices for s in sl}
    procs = [ctx.Process(target=_put_worker, args=(sp.root, rid, sl, go)) for sl in slices]
    for p in procs:
        p.start()
    go.set()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    e = sp._read(rid)
    assert e is not None and e.seq == max(allseqs)
    assert e.body["usage"][CLASS]["input"] == e.seq          # the file is one whole state, not a mix
    assert sp.run_ids() == [rid]
    assert not [n for n in os.listdir(sp.root) if n.startswith(".tmp-")]


def test_concurrent_processes_putting_distinct_runs_lose_none(sp):
    import multiprocessing as mp
    ctx = mp.get_context("fork")
    go = ctx.Event()
    rids = [str(uuid.uuid4()) for _ in range(40)]
    procs = [ctx.Process(target=_put_worker, args=(sp.root, r, [3], go)) for r in rids]
    for p in procs:
        p.start()
    go.set()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    assert sorted(sp.run_ids()) == sorted(rids)


# ------------------------------------------------------------------------------- sender_main loop
@pytest.fixture
def fake_sender(monkeypatch):
    c = FakeClient()
    monkeypatch.setattr(spool, "default_client", lambda a, p: c)
    return c


def test_sender_main_drains_and_releases_its_lock(sp, fake_sender):
    for _ in range(30):
        sp.put(API, "proj", run())
    seen = []
    inner = fake_sender.reply

    def reply(runs):
        seen.append(spool.sender_running(sp.root))   # held while it works...
        return inner(runs)
    fake_sender.reply = reply
    assert spool.sender_main(budget=20, root=sp.root) == 0
    assert sp.run_ids() == [] and seen == [True, True]
    assert [len(c[2]["runs"]) for c in fake_sender.calls] == [25, 5]
    assert not spool.sender_running(sp.root)         # ...and released at exit
    assert (open(os.path.join(sp.root, spool.SENDER_LOCK_NAME)).read().strip() or "0").isdigit()


def test_sender_main_rechecks_after_releasing_its_lock(sp, fake_sender, monkeypatch):
    sp.put(API, "proj", run())
    late = run()
    real_lock, state = spool.bounded_lock, {"n": 0}

    @__import__("contextlib").contextmanager
    def lock(path, timeout, nonblocking=False):
        with real_lock(path, timeout, nonblocking) as fd:
            yield fd
        if path.endswith(spool.SENDER_LOCK_NAME) and state["n"] == 0:
            state["n"] = 1
            assert sp.put(API, "proj", late)         # queued while the sender was finishing, lock now free
    monkeypatch.setattr(spool, "bounded_lock", lock)
    assert spool.sender_main(budget=20, root=sp.root) == 0
    assert sp.run_ids() == []                        # the late run was picked up by round 2, not left waiting
    sent = [r["run_id"] for c in fake_sender.calls for r in c[2]["runs"]]
    assert late["run_id"] in sent


def test_sender_main_stops_at_the_round_limit(sp, monkeypatch):
    """Even if every round finds new work, it ends after SENDER_ROUNDS (never loops forever)."""
    c = FakeClient()
    monkeypatch.setattr(spool, "default_client", lambda a, p: c)
    sp.put(API, "proj", run())
    real_lock = spool.bounded_lock

    @__import__("contextlib").contextmanager
    def lock(path, timeout, nonblocking=False):
        with real_lock(path, timeout, nonblocking) as fd:
            yield fd
        if path.endswith(spool.SENDER_LOCK_NAME):
            sp.put(API, "proj", run())
    monkeypatch.setattr(spool, "bounded_lock", lock)
    assert spool.sender_main(budget=30, root=sp.root) == 0
    assert len(c.calls) == spool.SENDER_ROUNDS
    assert len(sp.run_ids()) == 1


def test_sender_main_waits_for_a_run_that_is_due_within_the_budget(sp, fake_sender):
    sp.put(API, "proj", run())
    fails = {"n": 1}
    inner = fake_sender.reply

    def reply(runs):
        if fails["n"]:
            fails["n"] -= 1
            return api.ApiError(503, None, "busy")
        return inner(runs)
    fake_sender.reply = reply
    import random
    random.seed(1)
    old = spool.BACKOFF_BASE_SECONDS
    spool.BACKOFF_BASE_SECONDS = 0.2
    try:
        t = time.monotonic()
        assert spool.sender_main(budget=10, root=sp.root) == 0
    finally:
        spool.BACKOFF_BASE_SECONDS = old
    assert sp.run_ids() == [] and len(fake_sender.calls) == 2
    assert time.monotonic() - t < 5


def test_sender_main_does_not_wait_for_a_retry_beyond_its_budget(sp, fake_sender):
    sp.put(API, "proj", run())
    fake_sender.reply = lambda runs: api.ApiError(503, None, "busy", "3000")
    t = time.monotonic()
    assert spool.sender_main(budget=2, root=sp.root) == 0
    assert time.monotonic() - t < 1.5                # returned at once instead of sleeping ~50 minutes
    assert len(sp.run_ids()) == 1 and len(fake_sender.calls) == 1


def test_sender_main_with_an_exhausted_budget_sends_nothing(sp, fake_sender):
    sp.put(API, "proj", run())
    assert spool.sender_main(budget=0, root=sp.root) == 0
    assert fake_sender.calls == [] and len(sp.run_ids()) == 1


def test_sender_main_pauses_on_401_and_never_raises(sp, fake_sender):
    sp.put(API, "proj", run())
    fake_sender.reply = lambda runs: api.ApiError(401, "unauthorized", "no")
    assert spool.sender_main(budget=5, root=sp.root) == 0
    assert sp.paused(API, "proj") and len(fake_sender.calls) == 1 and len(sp.run_ids()) == 1


def test_sender_main_swallows_an_unexpected_error(sp, monkeypatch):
    sp.put(API, "proj", run())
    monkeypatch.setattr(spool, "default_client", lambda a, p: (_ for _ in ()).throw(RuntimeError("boom")))
    assert spool.sender_main(budget=5, root=sp.root) == 0
    assert len(sp.run_ids()) == 1


def test_the_cli_spool_send_verb_runs_the_sender_and_prints_nothing(tmp_path):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
           "CLAUDE_PLUGIN_DATA": str(tmp_path / "data")}
    p = subprocess.run([str(SHIM), "spool-send"], env=env, capture_output=True, timeout=20, cwd=str(tmp_path))
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b""


# ----------------------------------------------------------------- 503 on the whole batch / per-run 5xx
def test_a_whole_batch_503_with_retry_after_backs_off_every_run_in_it(sp):
    for _ in range(3):
        sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(503, None, "busy", "120")))
    st = sp._state()
    assert len(sp.run_ids()) == 3 and sp.dropped() == 0 and not sp.paused(API, "proj")
    assert len(st["retry"]) == 3
    for attempts, at, _seq in st["retry"].values():
        assert attempts == 1 and at - sp.clock() >= 120
    sp.clock.t += 119
    assert sp.due() == []
    sp.clock.t += 5000
    assert len(sp.due()) == 3


def test_retry_after_is_capped_and_a_date_form_is_ignored(sp):
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(503, None, "x", "99999999")))
    at = next(iter(sp._state()["retry"].values()))[1]
    assert at - sp.clock() <= spool.RETRY_AFTER_MAX_SECONDS + 1
    sp2 = spool.Spool(sp.root + "2", clock=sp.clock)
    sp2.put(API, "proj", run())
    sp2.send_due(client_for=lambda a, p: FakeClient(
        lambda runs: api.ApiError(503, None, "x", "Wed, 21 Oct 2026 07:28:00 GMT")))
    at2 = next(iter(sp2._state()["retry"].values()))[1]
    assert 0 < at2 - sp.clock() <= spool.BACKOFF_BASE_SECONDS


def test_a_non_internal_per_run_500_is_retried_not_dropped(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(rid=rid))

    def reply(runs):
        return 200, {"results": [{"index": 0, "run_id": rid, "status_code": 500, "code": "storage_unavailable"}]}, {}
    sp.send_due(client_for=lambda a, p: FakeClient(reply))
    assert sp.run_ids() == [rid] and sp.dropped() == 0


def test_a_retry_is_not_cleared_by_a_failure_of_a_different_seq(sp):
    """A newer state written while the old one failed is sent immediately (no inherited backoff)."""
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(2, rid=rid))
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(503, None, "x")))
    assert sp.due() == []
    assert sp.put(API, "proj", run(3, rid=rid))
    assert [e.seq for e in sp.due()] == [3]


def test_a_server_5xx_never_blocks_a_hook_kick(sp):
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(503, None, "x")))
    t = time.monotonic()
    spool.kick(sp, popen=lambda *a, **k: None)
    assert time.monotonic() - t < 0.5 and len(sp.run_ids()) == 1


# ------------------------------------------------------------------- SessionStart end to end, empty spool
def test_session_start_with_an_empty_spool_starts_no_process(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "proj", "api": "http://127.0.0.1:9"}))
    data = tmp_path / "data"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
           "CLAUDE_PLUGIN_DATA": str(data), "CLAUDE_PROJECT_DIR": str(proj)}
    payload = json.dumps({"session_id": "s-1", "hook_event_name": "SessionStart", "source": "startup",
                          "cwd": str(proj)}).encode()
    p = subprocess.run([str(SHIM), "hook", "SessionStart"], input=payload, env=env, capture_output=True,
                       timeout=20, cwd=str(proj))
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b""
    assert not (data / "spool" / spool.SENDER_LOCK_NAME).exists()   # no sender was ever started or probed


def test_flush_spool_calls_kick_and_survives_its_failure(monkeypatch, tmp_path):
    hooks = load_speckeeper("hooks")
    seen = []
    monkeypatch.setattr(spool, "kick", lambda *a, **k: seen.append(1) or True)
    hooks._flush_spool()
    assert seen == [1]

    def boom(*a, **k):
        raise TimeoutError("busy")
    monkeypatch.setattr(spool, "kick", boom)
    hooks._flush_spool()                                # a spool failure never fails the hook



# ------------------------------------------------------------------------------ gate round 1 regressions
def test_a_crash_after_acking_but_before_unlinking_never_lets_a_lower_seq_back_in(sp, monkeypatch):
    """Reliability P1: settle saves ``acked`` BEFORE it removes the file. Killed between the two, a stale lower seq
    is still refused and the leftover file is removed by the next ``due``, not re-sent."""
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(5, rid=rid))
    monkeypatch.setattr(sp, "_unlink", lambda ids: None)    # the kill point: state saved, files not removed
    sp.send_due(client_for=lambda a, p: FakeClient())
    monkeypatch.undo()
    assert sp.run_ids() == [rid] and sp._state()["acked"][rid] == 5
    assert not sp.put(API, "proj", run(4, rid=rid))          # seq only goes up, even after the crash
    c = FakeClient()
    assert sp.due() == [] and sp.run_ids() == []             # the acknowledged leftover is removed, not re-sent
    sp.send_due(client_for=lambda a, p: c)
    assert c.calls == []


def test_a_cap_drop_is_counted_before_the_file_goes(sp, monkeypatch):
    monkeypatch.setattr(spool, "MAX_ENTRIES", 1)
    _aged(sp, False)
    order = []
    real_unlink, real_save = sp._unlink, sp._save_state
    monkeypatch.setattr(sp, "_unlink", lambda ids: (order.append("unlink"), real_unlink(ids)))
    monkeypatch.setattr(sp, "_save_state", lambda st: (order.append("save"), real_save(st)))
    assert sp.put(API, "proj", run(status="completed"))
    assert order.index("save") < order.index("unlink") and sp.dropped() == 1


def test_a_whole_batch_413_is_split_never_dropped(sp):
    for _ in range(6):
        sp.put(API, "proj", run())

    def reply(runs):
        if len(runs) > 2:
            return api.ApiError(413, None, "too big")
        return FakeClient().reply(runs)
    c = FakeClient(reply)
    assert sp.send_due(client_for=lambda a, p: c) == (6, 6)
    assert sp.run_ids() == [] and sp.dropped() == 0
    assert max(len(call[2]["runs"]) for call in c.calls if len(call[2]["runs"]) <= 2) <= 2


def test_a_single_run_413_is_retried_slowly_never_dropped(sp):
    """``put`` caps a run at the server's own 64 KiB, so only an edge can 413 one: an edge that 413s everything must
    not drain the spool (reliability round 2, N2)."""
    sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(413, None, "too big")))
    assert len(sp.run_ids()) == 1 and sp.dropped() == 0
    assert next(iter(sp._state()["retry"].values()))[1] - sp.clock() >= spool.BACKOFF_MAX_SECONDS


def test_an_edge_that_413s_everything_drops_nothing(sp):
    for _ in range(25):
        sp.put(API, "proj", run())
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(413, None, "too big")))
    assert len(sp.run_ids()) == 25 and sp.dropped() == 0


def test_large_runs_never_draw_a_413_from_the_real_server(sp, app, real, project):
    pad = {"tool_errors": {f"T{i:04d}": 1 for i in range(64)}, "gate_rounds": {
        f"g{i}": {"changes_requested": 1, "approved": 1} for i in range(16)}}
    big = [run(seq=3, errors=pad, events=[{"event": "started", "at": _iso(datetime.now(timezone.utc)),
                                           "event_id": f"e{j}"} for j in range(64)]) for _ in range(25)]
    for b in big:
        assert sp.put(LOCAL, project, b)
    assert sp.send_due(client_for=lambda a, p: real) == (25, 25)
    assert sp.dropped() == 0 and sp.run_ids() == []
    for c in real.calls:
        assert len(c["body"]) <= 256 * 1024


def test_put_and_kick_starts_a_sender_for_a_newer_state_of_a_backed_off_run(sp, monkeypatch):
    """Reliability round 2, N1: a terminal state queued after a failed post must be due at once, so the kick in the
    same hook starts a sender instead of leaving it for the next session. ``Popen`` is faked: a test never starts a
    real sender (reviewer and security, round 3)."""
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(1, rid=rid))
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(503, None, "busy", "600")))
    assert not sp.anything_due()
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    assert spool.put_and_kick(API, "proj", run(2, rid=rid, status="completed"), spool=sp)
    assert len(started) == 1 and started[0][0][-1] == "spool-send"
    assert sp.anything_due() and sp.next_due_at() <= sp.clock()


def test_a_newer_state_never_inherits_an_older_backoff(sp):
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(5, rid=rid))
    sp.send_due(client_for=lambda a, p: FakeClient(lambda runs: api.ApiError(503, None, "busy", "600")))
    assert sp.due() == []
    sp.put(API, "proj", run(7, rid=rid))
    assert [e.seq for e in sp.due()] == [7]


def test_batches_holding_a_terminal_run_go_first_across_targets(sp):
    a_n = run()
    sp.put(API, "a", a_n)
    os.utime(sp._path(a_n["run_id"]), (1, 1))
    sp.put(API, "a", run(status="completed"))
    sp.put(API, "b", run(status="completed"))
    sp.put(API, "c", run())
    bs = Spool_batches = sp.batches(sp.due())
    flags = [any(e.terminal for e in b) for b in Spool_batches]
    assert flags == sorted(flags, reverse=True) and len(bs) == 3


def test_a_directory_named_like_a_run_is_never_listed_or_polled(sp):
    os.mkdir(sp._path(str(uuid.uuid4())))
    assert sp.run_ids() == [] and not sp.anything_due() and sp.next_due_at() is None


def test_the_spool_root_must_be_a_real_directory(tmp_path):
    real_dir = tmp_path / "elsewhere"
    real_dir.mkdir()
    link = tmp_path / "spool"
    os.symlink(real_dir, link)
    with pytest.raises(OSError):
        spool.Spool(str(link))


def test_a_loose_spool_root_is_tightened(tmp_path):
    root = tmp_path / "spool"
    root.mkdir(mode=0o755)
    os.chmod(root, 0o755)
    spool.Spool(str(root))
    assert os.stat(root).st_mode & 0o777 == 0o700


def test_the_sender_ignores_environment_proxies(monkeypatch):
    import urllib.request
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:3128")
    c = spool.default_client("http://127.0.0.1:9", "proj")
    handlers = c._open.__self__.handlers
    assert not [h for h in handlers if isinstance(h, urllib.request.ProxyHandler) and h.proxies]
    assert [h for h in handlers if isinstance(h, api._NoRedirect)]


@pytest.mark.parametrize("base", ["http://evil.example", "http://10.0.0.1:8080", "ftp://x", "https://u:p@x.test"])
def test_default_client_checks_the_target_itself(base, monkeypatch):
    auth = load_speckeeper("auth")
    monkeypatch.setattr(auth, "approved_origin", lambda a, *x, **k: None)
    assert spool.default_client(base, "proj") is None


def test_put_and_kick_starts_the_sender_in_the_same_call(sp, monkeypatch):
    started = []
    monkeypatch.setattr(spool, "kick", lambda s, popen=None: started.append(s.root) or True)
    assert spool.put_and_kick(API, "proj", run(), spool=sp)
    assert started == [sp.root]
    assert not spool.put_and_kick(API, "proj", {"contract": "nope"}, spool=sp) and started == [sp.root]


def test_put_and_kick_survives_a_failed_kick(sp, monkeypatch):
    monkeypatch.setattr(spool, "kick", lambda s, popen=None: (_ for _ in ()).throw(OSError("fork failed")))
    assert spool.put_and_kick(API, "proj", run(), spool=sp) and len(sp.run_ids()) == 1


def test_the_sender_clears_its_hard_cap_alarm(sp):
    import signal
    spool.sender_main(budget=0, root=sp.root)
    assert signal.alarm(0) == 0


def test_a_terminal_state_the_server_already_froze_drains_without_counting_a_drop(sp):
    """CCPLUGIN-9 (reliability gate): a terminal state re-queued after a hook was killed between its spool write
    and its own record draws 409 run_frozen; it is drained, not counted in ``dropped``."""
    rid = str(uuid.uuid4())
    sp.put(API, "proj", run(seq=9, rid=rid, status="completed"))
    frozen = FakeClient(lambda runs: (200, {"results": [{"index": 0, "run_id": rid, "status_code": 409,
                                                         "code": "run_frozen"}]}, {}))
    sp.send_due(client_for=lambda a, p: frozen)
    assert sp.run_ids() == [] and sp.dropped() == 0
    sp.put(API, "proj", run(seq=11, rid=rid))  # an OPEN state refused as frozen is still a counted drop
    sp.send_due(client_for=lambda a, p: frozen)
    assert sp.run_ids() == [] and sp.dropped() == 1
