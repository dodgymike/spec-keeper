"""CCPLUGIN-9: the metric hooks (Stop, SubagentStop, SessionEnd, task events) and their agent-run v1 bodies.

Every test builds a SYNTHETIC session (invented rows, ``tmp_path`` only) and a private plugin data directory, so no
test reads a real transcript, the real spool or real credentials. The detached sender is never started for real:
``spool.kick`` is replaced by a recorder.
"""
from __future__ import annotations

import json
import os
import time
import uuid

import pytest

from tests.plugin import load_speckeeper

binding = load_speckeeper("binding")
hooks = load_speckeeper("hooks")
metrics = load_speckeeper("metrics")
spool = load_speckeeper("spool")
transcript = load_speckeeper("transcript")
config = load_speckeeper("config")
redact = load_speckeeper("redact")

SID = "00000000-0000-4000-8000-00000000c001"
OTHER = "00000000-0000-4000-8000-00000000c002"
T_MAIN, T_A, T_B, T_C = (str(uuid.UUID(int=0x5000 + i)) for i in range(4))
API = "http://localhost"
CFG = config.Config(project="proj", api=API, path="")
MODEL = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def _private(tmp_path, monkeypatch):
    """A private data dir, no project or env file of the developer's, and a recording kick (never a real sender)."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(data))
    for k in ("SPECKEEPER_TASK", "SPECKEEPER_AGENT", "AGENT_USERNAME", "CLAUDE_ENV_FILE", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(hooks, "_deadline_at", time.monotonic() + 600)  # handlers called directly, not via run()
    kicks = []
    monkeypatch.setattr(spool, "kick", lambda sp=None, popen=None: kicks.append(sp) or True)
    return kicks


def _iso(t):
    return transcript._iso(t)


class Session:
    """A synthetic Claude Code session on disk: ``<dir>/<sid>.jsonl`` plus ``<dir>/<sid>/subagents/agent-*.jsonl``."""

    def __init__(self, root, sid=SID):
        self.sid = sid
        self.dir = root / "projects" / "-synthetic"
        (self.dir / sid / "subagents").mkdir(parents=True, exist_ok=True)
        self.main = str(self.dir / (sid + ".jsonl"))
        open(self.main, "a").close()
        self.n = 0

    def file(self, ctx="main"):
        return self.main if ctx == "main" else str(self.dir / self.sid / "subagents" / f"agent-{ctx}.jsonl")

    def _w(self, ctx, row, newline=True):
        with open(self.file(ctx), "a") as fh:
            fh.write(json.dumps(row) + ("\n" if newline else ""))

    def msg(self, ctx, t, inp=10, out=20, mid=None, model=MODEL, splits=1, newline=True):
        self.n += 1
        mid = mid or f"msg_synthetic_{self.n:05d}"
        for _ in range(splits):  # a split message repeats its usage on every row
            self._w(ctx, {"type": "assistant", "timestamp": _iso(t), "uuid": str(uuid.uuid4()),
                          "message": {"id": mid, "model": model, "role": "assistant",
                                      "usage": {"input_tokens": inp, "output_tokens": out,
                                                "service_tier": "standard", "speed": "standard"}}},
                    newline=newline)
        return mid

    def human(self, t, text="<synthetic correction>", pid=None):
        pid = pid or str(uuid.uuid4())
        self._w("main", {"type": "user", "timestamp": _iso(t), "uuid": str(uuid.uuid4()), "promptId": pid,
                         "origin": {"kind": "human"}, "message": {"role": "user", "content": text}})
        return pid

    def first_prompt(self, ctx, t, text):
        self._w(ctx, {"type": "user", "timestamp": _iso(t), "uuid": str(uuid.uuid4()), "isSidechain": True,
                      "message": {"role": "user", "content": text}})

    def payload(self, event, **kw):
        return {"hook_event_name": event, "session_id": self.sid, "transcript_path": self.main, "cwd": "/synthetic",
                **kw}


def _store(sid=SID):
    return binding.Bindings(os.environ["CLAUDE_PLUGIN_DATA"], sid)


def _sp():
    return spool.Spool()


def _bodies():
    sp = _sp()
    return {rid: sp._read(rid).body for rid in sp.run_ids()}


def _report(s, event="Stop", **kw):
    return metrics.report(event, s.sid, s.main, kw.pop("cfg", CFG), time.monotonic() + 3.0, **kw)


def _totals(paths):
    st = transcript.TranscriptState()
    for p in paths:
        st.consume_all(p)
    return st.summarize()["usage"]


def _sum_usage(bodies, field="input"):
    return sum(u[field] for b in bodies for u in b["usage"].values())


# ------------------------------------------------------------------------------- the acceptance cases
def test_two_parallel_subagents_give_three_runs_whose_sum_is_the_deduped_total(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "bound", "task": T_MAIN}, at=t0)
    st.apply("agentA", {"event": "bound", "task": T_A}, at=t0)
    st.apply("agentB", {"event": "bound", "task": T_B}, at=t0)
    for i in range(5):
        s.msg("main", t0 + 10 + i, inp=100, out=7, splits=3)       # split rows: counted once each
        s.msg("agentA", t0 + 20 + i, inp=1000, out=70, splits=2)
        s.msg("agentB", t0 + 30 + i, inp=10000, out=700)
    assert _report(s, "SessionEnd", force=True, final=True, unthrottled=True) == 3
    bodies = list(_bodies().values())
    assert len(bodies) == 3 and {b["task_id"] for b in bodies} == {T_MAIN, T_A, T_B}
    total = _totals([s.file("main"), s.file("agentA"), s.file("agentB")])
    for f in ("input", "output"):
        assert _sum_usage(bodies, f) == sum(u[f] for u in total.values())
    by_task = {b["task_id"]: b for b in bodies}
    assert _sum_usage([by_task[T_MAIN]]) == 500       # the subagents' usage is never added into the parent run
    assert _sum_usage([by_task[T_A]]) == 5000 and _sum_usage([by_task[T_B]]) == 50000
    assert all(b["status"] == "aborted" and b["seq"] % 2 == 1 for b in bodies)


def test_a_refired_hook_produces_the_identical_body_and_seq(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    s.human(t0 + 9)
    _report(s)
    first = _bodies()
    # replay from scratch: no record of what was reported, no spool, the same transcript
    import shutil
    d = os.environ["CLAUDE_PLUGIN_DATA"]
    for sub in ("runs", "spool", "transcripts"):
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
    _report(s)
    assert _bodies() == first
    (b,) = first.values()
    assert b["seq"] == 2 * (os.path.getsize(s.main) + 1 + 1) and b["human"]["prompt_count"] == 1


def test_a_body_change_always_carries_a_higher_seq(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    _report(s)
    (seq1,) = [b["seq"] for b in _bodies().values()]
    # a blocked event with no new transcript bytes still raises seq, so the spool keeps the new body
    (b,) = st.apply("main", {"event": "blocked", "task": T_MAIN}, at=t0 + 6)
    _report(s, "PostToolUse", event_runs={b["run_id"]}, force=True)
    (body,) = _bodies().values()
    assert body["seq"] > seq1 and body["status"] == "blocked" and body["events"][-1]["event"] == "blocked"


def test_terminal_post_waits_for_a_complete_parse(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    s.msg("main", t0 + 6, newline=False)  # Claude Code is still writing this row: the file is not complete
    (b,) = st.apply("main", {"event": "completed", "task": T_MAIN}, at=t0 + 7)
    _report(s, "PostToolUse", event_runs={b["run_id"]}, force=True)
    (body,) = _bodies().values()
    assert body["status"] == "running" and "completed" not in [e["event"] for e in body["events"]]
    assert body["ended_at"] is None
    with open(s.main, "a") as fh:
        fh.write("\n")
    _report(s)  # any later hook retries it
    (body,) = _bodies().values()
    assert body["status"] == "completed" and body["events"][-1]["event"] == "completed" and body["seq"] % 2 == 1
    assert _sum_usage([body]) == 20
    n = len(_sp().run_ids())
    assert _report(s, force=True) == 0 and len(_sp().run_ids()) == n  # never posted again once terminal


def test_a_spool_failure_never_marks_the_state_reported(tmp_path, monkeypatch):
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    marked = []
    with monkeypatch.context() as m:  # never monkeypatch.undo(): it would drop the private data dir too
        m.setattr(transcript, "mark_reported", lambda *a: marked.append(a) or True)
        for exc in (OSError("disk full"), TimeoutError("spool lock busy")):
            def boom(*a, exc=exc, **k):
                raise exc
            m.setattr(spool, "put_and_kick", boom)
            assert _report(s, force=True) == 0
    assert marked == [] and _sp().run_ids() == []
    real_mark = transcript.mark_reported
    monkeypatch.setattr(transcript, "mark_reported", lambda *a: marked.append(a) or real_mark(*a))
    _report(s, force=True)
    assert len(marked) == 1


@pytest.mark.parametrize("where,exc", [("update_state", OSError), ("update_state", TimeoutError),
                                       ("merged", OSError), ("consumed", OSError)])
def test_parser_errors_are_logged_by_code_and_nothing_is_spooled(tmp_path, monkeypatch, where, exc):
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)

    def boom(*a, **k):
        raise exc("/synthetic/secret/path")
    target = transcript if where == "update_state" else transcript.SessionState
    monkeypatch.setattr(target, where, boom)
    assert _report(s) == 0 and _sp().run_ids() == []
    log = open(os.path.join(os.environ["CLAUDE_PLUGIN_DATA"], "log")).read()
    assert "secret" not in log and exc.__name__ in log


def test_stop_and_session_end_queue_terminal_posts_and_start_the_sender(tmp_path, _private):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    st.apply("main", {"event": "completed", "task": T_MAIN}, at=t0 + 6)
    hooks.on_stop(s.payload("Stop", background_tasks=[]), CFG)
    (body,) = _bodies().values()
    assert body["status"] == "completed" and _private
    _private.clear()
    st.apply("main", {"event": "started", "task": T_A}, at=t0 + 7)
    s.msg("main", t0 + 8)
    hooks.on_stop(s.payload("SessionEnd", reason="other"), CFG)
    statuses = sorted(b["status"] for b in _bodies().values())
    assert statuses == ["aborted", "completed"] and _private


def test_session_end_aborts_and_resume_reopens_with_a_new_run(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    hooks.on_stop(s.payload("SessionEnd", reason="other"), CFG)
    (old,) = _bodies().values()
    assert old["status"] == "aborted" and old["events"][-1]["event"] == "aborted"
    hooks.on_session_start_all(s.payload("SessionStart", source="resume"), CFG)
    hooks.on_session_start_all(s.payload("SessionStart", source="resume"), CFG)  # re-fired: opens nothing more
    open_ = [b for b in st.all() if b["unbound_at"] is None]
    assert len(open_) == 1 and open_[0]["task"] == T_MAIN and open_[0]["run_id"] != old["run_id"]


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork", "something-new"])
def test_every_session_start_source_is_handled(tmp_path, monkeypatch, source):
    env = tmp_path / "sessionstart-hook-0.sh"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env))
    s = Session(tmp_path)
    hooks.on_session_start_all(s.payload("SessionStart", source=source), CFG)
    assert env.read_text() == "export SPECKEEPER_SESSION_ID='%s'\n" % SID


def test_subagent_stop_reads_the_normalised_agent_transcript(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_A, "agent": "feature-runner"}, at=t0)  # awaits the worker
    _store().adopt("a1b2c3d4e5f6a7b8c", "feature-runner", at=t0 + 1)
    s.first_prompt("a1b2c3d4e5f6a7b8c", t0 + 2, "<synthetic subagent prompt>")
    s.msg("a1b2c3d4e5f6a7b8c", t0 + 3, inp=321)
    odd = s.file("a1b2c3d4e5f6a7b8c").replace("/subagents/", "/./subagents//")
    assert metrics.normalise_agent_transcript(s.main, "a1b2c3d4e5f6a7b8c", odd) == s.file("a1b2c3d4e5f6a7b8c")
    hooks.on_subagent_stop(s.payload("SubagentStop", agent_id="a1b2c3d4e5f6a7b8c", agent_type="feature-runner",
                                     agent_transcript_path=odd), CFG)
    (body,) = _bodies().values()
    assert body["task_id"] == T_A and body["agent_label"] == "feature-runner" and _sum_usage([body]) == 321
    assert body["prompt"] == {k: v for k, v in redact.fingerprint("<synthetic subagent prompt>").items()}


def test_the_compaction_subagent_stop_is_skipped(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    hooks.on_subagent_stop(s.payload("SubagentStop", agent_id="a1c1c1c1c1c1c1c1c", agent_type="",
                                     agent_transcript_path=s.file("a1c1c1c1c1c1c1c1c")), CFG)
    assert _sp().run_ids() == [] and "a1c1c1c1c1c1c1c1c" not in _store().snapshot().get("seen", {})


def test_the_run_is_bound_to_the_agent_the_api_call_named(tmp_path, monkeypatch):
    """spec-keeper (a subagent) claims for feature-runner: the run is feature-runner's, not spec-keeper's."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.adopt("aspeckeeper0000001", "spec-keeper", at=t0 - 5)
    st.apply("aspeckeeper0000001", {"event": "started", "task": T_A, "agent": "feature-runner"}, at=t0,
             context_agent="spec-keeper")
    s.msg("aspeckeeper0000001", t0 + 1, inp=5)
    st.adopt("aworker00000000001", "feature-runner", at=t0 + 2)
    s.msg("aworker00000000001", t0 + 3, inp=7)
    _report(s, force=True)
    bodies = [b for b in _bodies().values() if b["task_id"] == T_A]
    assert len(bodies) == 1 and bodies[0]["agent_label"] == "feature-runner" and _sum_usage(bodies) == 7


def test_an_unbound_subagent_of_a_bound_parent_is_a_child_run(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    (pb,) = st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("aexplore0000000001", "Explore", at=t0 + 1)
    s.msg("main", t0 + 2, inp=11)
    s.msg("aexplore0000000001", t0 + 3, inp=13)
    _report(s, force=True)
    by = {b["parent_run_id"]: b for b in _bodies().values()}
    child, parent = by[pb["run_id"]], by[None]
    assert child["task_id"] == T_MAIN and _sum_usage([child]) == 13 and _sum_usage([parent]) == 11


def test_parallel_tasks_in_one_context_go_to_an_unattributed_run(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_A}, at=t0)
    s.msg("main", t0 + 5, inp=1)
    st.apply("main", {"event": "started", "task": T_B}, at=t0 + 10)
    s.msg("main", t0 + 15, inp=100)   # both open: neither task's run gets it
    st.apply("main", {"event": "completed", "task": T_A}, at=t0 + 20)
    s.msg("main", t0 + 25, inp=10000)
    _report(s, force=True)
    bodies = list(_bodies().values())
    by = {b["task_id"]: b for b in bodies}
    assert _sum_usage([by[T_A]]) == 1 and _sum_usage([by[T_B]]) == 10000 and _sum_usage([by[None]]) == 100
    assert by[None]["status"] == "completed" and by[T_A]["status"] == "completed"
    assert _sum_usage(bodies) == 10101


def test_runs_are_throttled_except_on_a_final_stop(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    hooks.on_stop(s.payload("Stop", background_tasks=[{"type": "subagent"}]), CFG)
    (seq1,) = [b["seq"] for b in _bodies().values()]
    s.msg("main", t0 + 6)
    hooks.on_stop(s.payload("Stop", background_tasks=[{"type": "subagent"}]), CFG)
    assert [b["seq"] for b in _bodies().values()] == [seq1]   # within a minute: waits
    hooks.on_stop(s.payload("Stop", background_tasks=[]), CFG)
    assert [b["seq"] for b in _bodies().values()] != [seq1]   # nothing left running: posted now


def test_a_killed_session_is_re_parsed_at_the_next_session_start_and_never_ended(tmp_path):
    killed = Session(tmp_path, OTHER)
    t0 = time.time() - 3600
    _store(OTHER).apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    killed.msg("main", t0 + 5, inp=3)
    metrics.report("Stop", OTHER, killed.main, CFG, time.monotonic() + 3, now=time.time() - 120)
    killed.msg("main", t0 + 9, inp=4)  # written after its last hook; then SIGKILL, no SessionEnd
    s = Session(tmp_path)
    hooks.on_session_start_all(s.payload("SessionStart", source="startup"), CFG)
    (body,) = _bodies().values()
    assert body["status"] == "running" and _sum_usage([body]) == 7


def test_prompts_are_hash_only_and_no_text_reaches_the_data_dir(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    marker = "PRIVATEPROMPTMARKER4417"
    s.human(t0 - 5, text=marker)
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    _report(s, force=True)
    (body,) = _bodies().values()
    assert body["prompt"] == redact.fingerprint(marker) and set(body["prompt"]) == {"sha256", "length"}
    for root, _, files in os.walk(os.environ["CLAUDE_PLUGIN_DATA"]):
        for f in files:
            assert marker not in open(os.path.join(root, f), errors="replace").read(), f


def test_hooks_write_nothing_and_exit_quietly_without_a_transcript(tmp_path):
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=time.time())
    for ev, h in (("Stop", hooks.on_stop), ("SessionEnd", hooks.on_stop), ("SubagentStop", hooks.on_subagent_stop)):
        h({"hook_event_name": ev, "session_id": SID, "transcript_path": "/elsewhere/not-this-session.jsonl",
           "agent_id": "a1", "agent_type": "x"}, CFG)
    assert _sp().run_ids() == []


def test_an_unbound_session_never_parses(tmp_path, monkeypatch):
    s = Session(tmp_path)
    s.msg("main", time.time())
    monkeypatch.setattr(transcript, "update_state", lambda *a, **k: pytest.fail("parsed an unbound session"))
    hooks.on_stop(s.payload("Stop", background_tasks=[]), CFG)


# ------------------------------------------------------------------------------- against the real server
def test_every_body_is_accepted_by_the_ingestion_route(tmp_path, client, project):
    """The bodies these hooks build are valid agent-run v1 on BOTH backends (unknown keys would be a 422)."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    s.human(t0 - 5, text="<synthetic prompt>")
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("aexplore0000000001", "Explore", at=t0 + 1)
    s.first_prompt("aexplore0000000001", t0 + 1, "<synthetic subagent prompt>")
    s.msg("main", t0 + 2, splits=2)
    s.msg("aexplore0000000001", t0 + 3, inp=300000)  # a long-context request
    st.apply("main", {"event": "blocked", "task": T_MAIN}, at=t0 + 4)
    s.human(t0 + 5)
    st.apply("main", {"event": "completed", "task": T_MAIN}, at=t0 + 6)
    st.apply("main", {"event": "started", "task": T_A}, at=t0 + 7)
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True, cfg=config.Config(project, API, ""))
    bodies = list(_bodies().values())
    # main's two tasks, and the unbound subagent's child run of the first; no empty child run of the second
    assert sorted((b["task_id"], b["parent_run_id"] is not None) for b in bodies) == sorted(
        [(T_MAIN, False), (T_A, False), (T_MAIN, True)])
    r = client.post(f"/api/v1/projects/{project}/agent-runs/batch", json={"runs": bodies})
    assert r.status_code == 200, r.get_json()
    codes = [x["status_code"] for x in r.get_json()["results"]]
    assert codes == [201] * 3, r.get_json()
    assert any("|long" in k for b in bodies for k in b["usage"])


def test_the_real_shim_spools_a_stop_and_writes_nothing(tmp_path):
    """End to end through ``bin/speckeeper hook Stop``: exit 0, empty stdout and stderr, one run queued."""
    import subprocess
    from tests.plugin import REPO
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "proj",
                                                                 "api": "https://api.example.test"}))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    env.update(CLAUDE_PLUGIN_DATA=os.environ["CLAUDE_PLUGIN_DATA"], CLAUDE_PROJECT_DIR=str(proj), HOME=str(tmp_path))
    shim = REPO / "plugins" / "spec-keeper" / "bin" / "speckeeper"
    p = subprocess.run([str(shim), "hook", "Stop"], input=json.dumps(s.payload("Stop", background_tasks=[])).encode(),
                       capture_output=True, env=env, timeout=20)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")
    (body,) = _bodies().values()
    assert body["task_id"] == T_MAIN and body["status"] == "running"


def test_a_subagent_that_was_idle_through_the_parent_binding_gets_no_child_run(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.adopt("aearly000000000001", "Explore", at=t0 - 100)
    s.msg("aearly000000000001", t0 - 90, inp=9)   # finished long before main bound anything
    os.utime(s.file("aearly000000000001"), (t0 - 90, t0 - 90))
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 1)
    _report(s, force=True)
    assert [b["parent_run_id"] for b in _bodies().values()] == [None]
