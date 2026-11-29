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
    assert env.read_text() == "export SPECKEEPER_SESSION_ID='%s'\nexport SPECKEEPER_DATA_DIR='%s'\n" % (
        SID, os.environ["CLAUDE_PLUGIN_DATA"])  # CCPLUGIN-72: the CLI in Bash writes where the hooks read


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


# ------------------------------------------------------------------------------- negative / edge cases (test gate)
def test_more_than_64_events_keep_the_newest_and_a_monotonic_seq(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 1)
    _report(s)
    (seq1,) = [b["seq"] for b in _bodies().values()]
    for i in range(35):
        st.apply("main", {"event": "blocked", "task": T_MAIN}, at=t0 + 10 + 2 * i)
        (b,) = st.apply("main", {"event": "unblocked", "task": T_MAIN}, at=t0 + 11 + 2 * i)
    _report(s, "PostToolUse", event_runs={b["run_id"]}, force=True)
    (body,) = _bodies().values()
    assert len(body["events"]) <= metrics.MAX_EVENTS and body["events"][-1]["event"] == "unblocked"
    assert body["seq"] > seq1 and len({e["event_id"] for e in body["events"]}) == len(body["events"])
    first = dict(body)
    _report(s, "PostToolUse", event_runs={b["run_id"]}, force=True)  # re-fired with 70+ events on file: identical
    assert list(_bodies().values()) == [first] and len(first["events"]) == metrics.MAX_EVENTS


def test_a_shard_error_mid_run_posts_the_earlier_runs_and_never_marks_reported(tmp_path, monkeypatch):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.apply("agentA", {"event": "bound", "task": T_A}, at=t0)
    s.msg("main", t0 + 5, inp=1)
    s.msg("agentA", t0 + 6, inp=2)
    real_merged, marked = transcript.SessionState.merged, []

    def merged(self, files, *a, **k):
        if files and str(files[0]).endswith("agent-agentA.jsonl"):
            raise OSError("/synthetic/secret/shard")
        return real_merged(self, files, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(transcript.SessionState, "merged", merged)
        m.setattr(transcript, "mark_reported", lambda *a: marked.append(a) or True)
        n = _report(s, force=True)
    assert marked == [] and n == len(_sp().run_ids()) and n < 2
    assert "secret" not in open(os.path.join(os.environ["CLAUDE_PLUGIN_DATA"], "log")).read()
    _report(s, force=True)  # the shard is back: the next hook completes the set
    assert {b["task_id"] for b in _bodies().values()} == {T_MAIN, T_A}


def test_concurrent_hooks_of_one_session_lose_nothing_and_match_a_serial_run(tmp_path):
    import shutil
    import threading
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.apply("agentA", {"event": "bound", "task": T_A}, at=t0)
    for i in range(10):
        s.msg("main", t0 + 5 + i, inp=3)
        s.msg("agentA", t0 + 5 + i, inp=5)
    errors, gate = [], threading.Barrier(6)

    def hook():
        try:
            gate.wait(5)
            _report(s, force=True)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=hook) for _ in range(6)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert errors == []
    got = _bodies()
    assert len(got) == 2 and {b["task_id"] for b in got.values()} == {T_MAIN, T_A}
    assert sorted(_sum_usage([b]) for b in got.values()) == [30, 50]  # never doubled, never lost
    d = os.environ["CLAUDE_PLUGIN_DATA"]
    for sub in ("runs", "spool", "transcripts"):
        shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
    _report(s, force=True)
    assert _bodies() == got  # same bodies and seqs as one serial hook


def test_a_blocked_event_posts_without_new_bytes_and_a_terminal_run_stays_frozen_on_replay(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    st.apply("main", {"event": "completed", "task": T_MAIN}, at=t0 + 6)
    _report(s, force=True)
    (done,) = _bodies().values()
    assert done["status"] == "completed" and done["seq"] % 2 == 1
    s.msg("main", t0 + 7)           # later bytes never reopen or re-post a terminal run
    assert _report(s, force=True) == 0
    assert list(_bodies().values()) == [done]


# ------------------------------------------------------------------------------- round 2 (gate findings)
def test_a_child_run_survives_its_subagent_binding_a_task_of_its_own(tmp_path):
    """Reviewer P1-1: the subagent's own binding only cuts a gap in its child run; nothing is lost."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("aworker00000000002", "Explore", at=t0 + 1)
    s.msg("aworker00000000002", t0 + 5, inp=100)            # child of T_MAIN
    _report(s, force=True)
    st.apply("aworker00000000002", {"event": "bound", "task": T_A}, at=t0 + 20)
    s.msg("aworker00000000002", t0 + 25, inp=1000)          # its own task
    _report(s, force=True)  # between its own bind and its completion: the child run must stay open
    child = [b for b in _bodies().values() if b["parent_run_id"]]
    assert [b["status"] for b in child] == ["running"]
    st.apply("aworker00000000002", {"event": "completed", "task": T_A}, at=t0 + 30)
    _report(s, force=True)
    s.msg("aworker00000000002", t0 + 35, inp=10000)         # child of T_MAIN again
    s.msg("main", t0 + 36, inp=1)
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True)
    bodies = list(_bodies().values())
    child = [b for b in bodies if b["parent_run_id"]]
    assert len(child) == 1 and _sum_usage(child) == 10100 and child[0]["status"] == "aborted"
    assert _sum_usage(bodies) == 11101


def test_seq_keeps_rising_past_the_event_caps(tmp_path):
    """Reviewer P1-2: past 64 body events and past the store's 200-event trim, an event with no new bytes still
    raises seq, and the ids of events already sent never move."""
    s = Session(tmp_path)
    t0 = time.time() - 6000
    st = _store()
    (b,) = st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 1)
    for i in range(210):
        st.apply("main", {"event": "blocked" if i % 2 else "unblocked", "task": T_MAIN}, at=t0 + 2 + i)
    _report(s, force=True)
    (first,) = _bodies().values()
    ids = {e["at"]: e["event_id"] for e in first["events"]}
    st.apply("main", {"event": "blocked", "task": T_MAIN}, at=t0 + 400)
    _report(s, "Stop")  # no event_runs: an event however applied is a must
    (body,) = _bodies().values()
    assert body["seq"] > first["seq"] and body["status"] == "blocked" and len(body["events"]) == metrics.MAX_EVENTS
    assert all(ids[e["at"]] == e["event_id"] for e in body["events"] if e["at"] in ids)


def test_many_runs_all_drain_and_the_fast_path_arms(tmp_path):
    """Performance P0-1: with far more runs than one hook may post, every run is posted within a bounded number of
    hooks, a human prompt outside a stopped child's window never re-posts it, and the sidecar is armed at the end."""
    s = Session(tmp_path)
    t0 = time.time() - 6000
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    n = 30
    for i in range(n):
        ctx = "asub%014d" % i
        st.adopt(ctx, "Explore", at=t0 + 10 * i)
        s.msg(ctx, t0 + 10 * i + 1, inp=1)
        st.mark_stopped(ctx, at=t0 + 10 * i + 2)
    s.msg("main", t0 + 999, inp=1)
    for _ in range(n // metrics.MAX_RUNS_PER_CALL + 2):
        _report(s, unthrottled=True)
    bodies = _bodies()
    assert len(bodies) == n + 1 and all(b["status"] == "completed" for b in bodies.values() if b["parent_run_id"])
    assert _sum_usage(bodies.values()) == n + 1
    seqs = {k: b["seq"] for k, b in bodies.items()}
    s.human(t0 + 1000)  # after every child stopped: only the main run's body changes
    _report(s, unthrottled=True)
    changed = [k for k, b in _bodies().items() if b["seq"] != seqs[k]]
    assert len(changed) == 1 and _bodies()[changed[0]]["parent_run_id"] is None
    _report(s, unthrottled=True)
    assert os.path.exists(metrics.state_path(os.environ["CLAUDE_PLUGIN_DATA"], SID) + transcript.STAT_SUFFIX)


def test_plan_is_linear_in_bindings_times_subagents(tmp_path):
    """Reliability P1-1: 200 sequential main bindings with one stopped subagent each plans 400 runs, quickly."""
    st = _store()
    t0 = time.time() - 100000
    for i in range(200):
        task = str(uuid.UUID(int=0x9000 + i))
        st.apply("main", {"event": "started", "task": task}, at=t0 + 100 * i)
        st.adopt("asub%014d" % i, "Explore", at=t0 + 100 * i + 1)
        st.mark_stopped("asub%014d" % i, at=t0 + 100 * i + 50)
        st.apply("main", {"event": "completed", "task": task}, at=t0 + 100 * i + 90)
    doc = st.snapshot()
    t = time.monotonic()
    runs = metrics.plan(doc, SID)
    took = time.monotonic() - t
    assert len(runs) == 400 and took < 1.0, (len(runs), took)  # quadratic took 3 s+


def test_a_terminal_run_that_never_completes_is_posted_terminal_after_bounded_tries(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("main", t0 + 5)
    s.msg("main", t0 + 6, newline=False)  # never finished
    st.apply("main", {"event": "completed", "task": T_MAIN}, at=t0 + 7)
    for _ in range(metrics.MAX_TERMINAL_ATTEMPTS + 1):
        _report(s, force=True)
    (body,) = _bodies().values()
    assert body["status"] == "completed"
    _report(s, force=True)
    assert len(_sp().run_ids()) == 1


def test_two_unbound_subagents_under_a_bound_main_sum_to_the_total(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    for ctx, inp in (("asubaaaaaaaaaaaaa", 300), ("asubbbbbbbbbbbbbb", 4000)):
        st.adopt(ctx, "Explore", at=t0 + 1)
        s.msg(ctx, t0 + 2, inp=inp, splits=2)
    s.msg("main", t0 + 3, inp=20, splits=3)
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True)
    bodies = list(_bodies().values())
    total = _totals([s.file("main"), s.file("asubaaaaaaaaaaaaa"), s.file("asubbbbbbbbbbbbbb")])
    assert len(bodies) == 3 and _sum_usage(bodies) == sum(u["input"] for u in total.values()) == 4320
    assert sorted(_sum_usage([b]) for b in bodies if b["parent_run_id"]) == [300, 4000]


def test_only_resume_reopens_aborted_tasks(tmp_path):
    s = Session(tmp_path)
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=time.time() - 60)
    st.abort_open()
    for source in ("startup", "clear", "compact", "fork"):
        hooks.on_session_start_all(s.payload("SessionStart", source=source), CFG)
    assert not [b for b in st.all() if b["unbound_at"] is None]


def _killed(tmp_path, sid, inp, age=3600):
    k = Session(tmp_path, sid)
    t0 = time.time() - age
    _store(sid).apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    k.msg("main", t0 + 5, inp=inp)
    metrics.report("Stop", sid, k.main, CFG, time.monotonic() + 3, now=time.time() - 120)
    k.msg("main", t0 + 9, inp=inp)
    return k


def test_the_sweep_rotates_past_sessions_with_nothing_new(tmp_path):
    sids = ["00000000-0000-4000-8000-00000000d00%d" % i for i in range(4)]
    for i, sid in enumerate(sids):
        _killed(tmp_path, sid, inp=10 ** i)
    me = Session(tmp_path)
    for _ in range(2):
        hooks.on_session_start_all(me.payload("SessionStart", source="startup"), CFG)
    assert sorted(_sum_usage([b]) for b in _bodies().values()) == [2, 20, 200, 2000]


def test_the_sweep_survives_a_planted_session_and_forgets_expired_ones(tmp_path):
    d = os.environ["CLAUDE_PLUGIN_DATA"]
    bad = "00000000-0000-4000-8000-00000000e001"
    _killed(tmp_path, bad, inp=1)
    p = os.path.join(d, "bindings", bad + ".json")
    doc = json.load(open(p))
    doc["bindings"][0]["bound_at"] = float("nan")  # json writes NaN; a planted, non-finite time
    open(p, "w").write(json.dumps(doc))
    _killed(tmp_path, OTHER, inp=5)
    old = "00000000-0000-4000-8000-00000000e002"
    _killed(tmp_path, old, inp=7)
    past = time.time() - metrics.META_MAX_AGE_SECONDS - 10
    for f in (os.path.join(d, "runs", old + ".json"), os.path.join(d, "bindings", old + ".json"),
              os.path.join(str(tmp_path), "projects", "-synthetic", old + ".jsonl")):
        os.utime(f, (past, past))
    live = "00000000-0000-4000-8000-00000000e003"  # expired record, but its bindings were written recently
    _killed(tmp_path, live, inp=9)
    os.utime(os.path.join(d, "runs", live + ".json"), (past, past))
    me = Session(tmp_path)
    hooks.on_session_start_all(me.payload("SessionStart", source="startup"), CFG)
    assert 10 in [_sum_usage([b]) for b in _bodies().values()]   # the good session was swept
    assert not os.path.exists(os.path.join(d, "runs", old + ".json"))
    assert not os.path.exists(os.path.join(d, "transcripts", old + ".state"))
    assert os.path.exists(os.path.join(d, "runs", live + ".json"))  # may still be resumed: kept


def test_a_symlinked_transcript_of_a_planted_session_is_never_read(tmp_path):
    d = os.environ["CLAUDE_PLUGIN_DATA"]
    k = _killed(tmp_path, OTHER, inp=5)
    secret = tmp_path / "secret.jsonl"
    os.replace(k.main, secret)
    os.symlink(secret, k.main)
    me = Session(tmp_path)
    before = {r: b["seq"] for r, b in _bodies().items()}
    hooks.on_session_start_all(me.payload("SessionStart", source="startup"), CFG)
    assert {r: b["seq"] for r, b in _bodies().items()} == before and d


def test_labels_are_rechecked_where_the_body_is_built():
    st = transcript.TranscriptState()
    st.messages = {"m1": [100.0, "/home/someone/model", [1, 0, 0, 0, 0, 0, 0, 0], "123456789012", "fast", False]}
    (key,) = metrics._usage(st, [[0.0, metrics.INF]])
    assert key == "other|fast|other|base"


# ------------------------------------------------------------------------------- round 3 (gate findings)
def test_a_resumed_subagent_is_a_new_child_run_and_nothing_is_lost(tmp_path):
    """Reviewer round 2 #1: stop, resume, stop again; the second segment is its own child run."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("aresumed000000001", "Explore", at=t0 + 1)
    s.msg("aresumed000000001", t0 + 5, inp=10)
    st.mark_stopped("aresumed000000001", at=t0 + 10)
    _report(s, "SubagentStop", contexts={"aresumed000000001"})
    first = [b for b in _bodies().values() if b["parent_run_id"]]
    assert [(b["status"], _sum_usage([b])) for b in first] == [("completed", 10)]
    s.msg("aresumed000000001", t0 + 40, inp=200)              # resumed
    hooks.on_post_tool_use(s.payload("PostToolUse", agent_id="aresumed000000001", agent_type="Explore",
                                     tool_response={"stdout": ""}), CFG)   # its first hook after the stop
    assert st.snapshot()["seen"]["aresumed000000001"]["resumes"]
    s.msg("aresumed000000001", t0 + 45, inp=3000)
    st.mark_stopped("aresumed000000001", at=t0 + 50)
    _report(s, "SubagentStop", contexts={"aresumed000000001"})
    s.msg("aresumed000000001", t0 + 70, inp=40000)            # resumed again with no tool call before its stop
    st.mark_stopped("aresumed000000001", at=t0 + 80)
    _report(s, "SubagentStop", contexts={"aresumed000000001"})
    child = sorted(_sum_usage([b]) for b in _bodies().values() if b["parent_run_id"])
    assert child == [10, 3200, 40000]


def test_a_missed_subagent_start_keeps_the_usage_before_its_stop(tmp_path):
    """Reviewer round 2 #2: a context first seen at its SubagentStop is not clipped to [stop, stop + slack)."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("amissed0000000001", t0 + 5, inp=77)
    hooks.on_subagent_stop(s.payload("SubagentStop", agent_id="amissed0000000001", agent_type="Explore",
                                     agent_transcript_path=s.file("amissed0000000001")), CFG)
    child = [b for b in _bodies().values() if b["parent_run_id"]]
    assert [(b["status"], _sum_usage([b])) for b in child] == [("completed", 77)]


def test_a_cleanly_stopped_child_is_not_reported_aborted_by_a_later_session_end(tmp_path):
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("aclean00000000001", "Explore", at=t0 + 1)
    s.msg("aclean00000000001", t0 + 5, inp=3)
    st.mark_stopped("aclean00000000001", at=t0 + 10)   # no hook posts it before SessionEnd
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True)
    by = {bool(b["parent_run_id"]): b["status"] for b in _bodies().values()}
    assert by == {True: "completed", False: "aborted"}


def test_the_run_record_cap_never_forgets_a_run_still_in_the_plan(tmp_path, monkeypatch):
    """Performance round 2 P0-1: past MAX_META_RUNS every run is still posted exactly once and the sidecar arms."""
    monkeypatch.setattr(metrics, "MAX_META_RUNS", 20)
    s = Session(tmp_path)
    t0 = time.time() - 6000
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    n = 30
    for i in range(n):
        ctx = "acap%014d" % i
        st.adopt(ctx, "Explore", at=t0 + 10 * i)
        s.msg(ctx, t0 + 10 * i + 1, inp=1)
        st.mark_stopped(ctx, at=t0 + 10 * i + 2)
    s.msg("main", t0 + 999, inp=1)
    puts = []
    real = spool.put_and_kick
    monkeypatch.setattr(spool, "put_and_kick", lambda *a, **k: puts.append(a[2]["run_id"]) or real(*a, **k))
    for _ in range(n // metrics.MAX_RUNS_PER_CALL + 3):
        _report(s, unthrottled=True)
    assert len(_bodies()) == n + 1 and len(puts) == len(set(puts)) == n + 1
    assert os.path.exists(metrics.state_path(os.environ["CLAUDE_PLUGIN_DATA"], SID) + transcript.STAT_SUFFIX)
    before = len(puts)
    _report(s, unthrottled=True)
    assert len(puts) == before  # a no-op hook queues nothing


def test_a_session_that_ends_with_a_backlog_is_drained_by_later_sweeps(tmp_path):
    """Performance round 2 P1-1: runs due but not handled at SessionEnd keep the session open for the sweep."""
    k = Session(tmp_path, OTHER)
    t0 = time.time() - 6000
    st = _store(OTHER)
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    n = 100
    for i in range(n):
        ctx = "ablog%013d" % i
        st.adopt(ctx, "Explore", at=t0 + 10 * i)
        k.msg(ctx, t0 + 10 * i + 1, inp=1)
        st.mark_stopped(ctx, at=t0 + 10 * i + 2)
    metrics.report("SessionEnd", OTHER, k.main, CFG, time.monotonic() + 3, force=True, final=True,
                   unthrottled=True, now=time.time() - 120)
    assert 0 < len(_bodies()) < n + 1
    me = Session(tmp_path)
    # the parser reads at most 16 files per call (transcript.MAX_SHARDS_PER_CALL), so a 100-file backlog needs
    # several sweeps; each one keeps the session open until it is drained
    for _ in range(n // transcript.MAX_SHARDS_PER_CALL + 2):
        hooks.on_session_start_all(me.payload("SessionStart", source="startup"), CFG)
    bodies = _bodies()
    assert len(bodies) == n + 1 and all(b["status"] in ("completed", "aborted") for b in bodies.values())


def test_a_subagent_first_seen_at_a_tool_call_keeps_its_earlier_rows(tmp_path):
    """Reliability round 2 N-1b: a first sighting at PostToolUse is not the subagent's start."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    s.msg("alate000000000001", t0 + 5, inp=100)
    hooks.on_post_tool_use(s.payload("PostToolUse", agent_id="alate000000000001", agent_type="Explore",
                                     tool_response={"stdout": ""}), CFG)
    s.msg("alate000000000001", time.time(), inp=100)
    _report(s, "SubagentStop", contexts={"alate000000000001"})
    assert sorted(_sum_usage([b]) for b in _bodies().values() if b["parent_run_id"]) == [200]


def test_a_killed_session_with_more_due_runs_than_one_hook_is_recovered_by_the_sweep(tmp_path):
    """Reliability round 2 N-2: 12 subagents, the last hook is a Stop, then SIGKILL; the sweep recovers them all."""
    k = Session(tmp_path, OTHER)
    t0 = time.time() - 6000
    st = _store(OTHER)
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    for i in range(12):
        ctx = "akill%013d" % i
        st.adopt(ctx, "Explore", at=t0 + 10 * i)
        k.msg(ctx, t0 + 10 * i + 1, inp=1)
        st.mark_stopped(ctx, at=t0 + 10 * i + 2)
    metrics.report("Stop", OTHER, k.main, CFG, time.monotonic() + 3, now=time.time() - 120)
    assert metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], OTHER).load()["open"] > 0
    me = Session(tmp_path)
    for _ in range(3):
        hooks.on_session_start_all(me.payload("SessionStart", source="startup"), CFG)
    assert _sum_usage([b for b in _bodies().values() if b["parent_run_id"]]) == 12


def test_plan_of_the_largest_binding_store_is_fast(tmp_path):
    """Reliability round 2 P3-c: MAX_BINDINGS sequential main bindings plan with a sweep line."""
    doc = {"bindings": [], "seen": {}, "nth": {}}
    t0 = time.time() - 10 ** 6
    for i in range(binding.MAX_BINDINGS):
        task = str(uuid.UUID(int=0xA000 + i))
        doc["bindings"].append({"context": "main", "agent": None, "task": task, "nth": 1,
                                "run_id": binding.run_id(SID, "main", task, 1), "bound_at": t0 + 10 * i,
                                "unbound_at": t0 + 10 * i + 5, "source": "cli",
                                "events": [{"event": "started", "at": t0 + 10 * i}]})
    t = time.monotonic()
    runs = metrics.plan(doc, SID)
    assert len(runs) == binding.MAX_BINDINGS and time.monotonic() - t < 1.0  # quadratic took 1.5 s+ idle



def test_a_resumed_subagent_still_running_has_an_open_child_run(tmp_path):
    """Pins the tail-segment rule of ``_segments``: after a hook saw a stopped subagent active again, the open
    segment exists and its usage is reported as a running child run (before its next stop)."""
    s = Session(tmp_path)
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("aresumed000000002", "Explore", at=t0 + 1)
    s.msg("aresumed000000002", t0 + 5, inp=10)
    st.mark_stopped("aresumed000000002", at=t0 + 10)
    _report(s, "SubagentStop", contexts={"aresumed000000002"})
    s.msg("aresumed000000002", t0 + 40, inp=200)
    hooks.on_post_tool_use(s.payload("PostToolUse", agent_id="aresumed000000002", agent_type="Explore",
                                     tool_response={"stdout": ""}), CFG)
    s.msg("aresumed000000002", t0 + 45, inp=3000)
    _report(s, force=True)  # no second stop yet
    child = sorted((b["status"], _sum_usage([b])) for b in _bodies().values() if b["parent_run_id"])
    assert child == [("completed", 10), ("running", 3200)]


# ------------------------------------------------------------------------------- round 4 (gate findings)
def test_folding_old_stops_never_loses_a_segment(tmp_path, monkeypatch):
    """Reviewer round 3: past MAX_STOPS the oldest stops fold, and segment numbers (run ids) never shift."""
    monkeypatch.setattr(binding, "MAX_STOPS", 3)
    s = Session(tmp_path)
    t0 = time.time() - 6000
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt("afold000000000001", "Explore", at=t0 + 1)
    total = 0
    for i in range(6):
        if i:
            hooks.on_post_tool_use(s.payload("PostToolUse", agent_id="afold000000000001", agent_type="Explore",
                                             tool_response={"stdout": ""}), CFG)
        s.msg("afold000000000001", t0 + 100 * i + 5, inp=10 ** i)
        total += 10 ** i
        st.mark_stopped("afold000000000001", at=t0 + 100 * i + 10)
        _report(s, "SubagentStop", contexts={"afold000000000001"})
    assert st.snapshot()["seen"]["afold000000000001"]["folded"] == 3
    assert _sum_usage([b for b in _bodies().values() if b["parent_run_id"]]) == total == 111111


def test_a_missed_subagent_start_never_makes_planning_quadratic(tmp_path):
    """Reliability round 3 P1: 400 sequential main bindings, every subagent first seen late (no SubagentStart)."""
    st = _store()
    t0 = time.time() - 100000
    for i in range(400):
        task = str(uuid.UUID(int=0xB000 + i))
        st.apply("main", {"event": "started", "task": task}, at=t0 + 100 * i)
        ctx = "amiss%013d" % i
        st.adopt(ctx, "Explore", at=t0 + 100 * i + 30, start=False, first=t0 + 100 * i + 1)
        st.mark_stopped(ctx, at=t0 + 100 * i + 50)
        st.apply("main", {"event": "completed", "task": task}, at=t0 + 100 * i + 90)
    doc = st.snapshot()
    t = time.monotonic()
    runs = metrics.plan(doc, SID)
    assert len(runs) == 800 and time.monotonic() - t < 1.0  # quadratic took 5 s+
    seen_only = {"bindings": doc["bindings"], "nth": doc["nth"],
                 "seen": {c: {k: v for k, v in e.items() if k != "first"} for c, e in doc["seen"].items()}}
    # no first row known: an hour's lookback, so about 36 parent bindings each here: linear, never all 400
    assert len(metrics.plan(seen_only, SID)) < 400 * 40


def test_a_resumed_subagent_does_not_get_a_run_per_binding_of_its_idle_gap(tmp_path):
    """Performance round 3/4: the segment after a resume starts at the first row written after the stop (measured),
    not at the old stop and not a fixed lookback, so the idle gap's bindings get no child runs."""
    s = Session(tmp_path)
    ctx = "aidle000000000001"
    st = _store()
    t0 = time.time() - 10 ** 6
    st.adopt(ctx, "Explore", at=t0)
    s.msg(ctx, t0 + 5)
    f = s.file(ctx)
    st.mark_stopped(ctx, at=t0 + 10, size=os.path.getsize(f))
    for i in range(300):  # main works through 300 tasks while the subagent sits stopped
        task = str(uuid.UUID(int=0xC000 + i))
        st.apply("main", {"event": "started", "task": task}, at=t0 + 1000 * (i + 1))
        st.apply("main", {"event": "completed", "task": task}, at=t0 + 1000 * (i + 1) + 900)
    s.msg(ctx, t0 + 1000 * 300 + 50)  # resumed: its first row
    st.adopt(ctx, "Explore", at=t0 + 1000 * 300 + 100, note_active=True,
             first_after=lambda off: metrics.first_row_ts(f, off))
    children = [r for r in metrics.plan(st.snapshot(), SID) if r.kind == "child"]
    assert len(children) <= 3


def test_long_work_before_the_first_tool_call_after_a_resume_is_kept(tmp_path):
    """Reliability round 4 P2: the resume is only SEEN at its first Bash call; rows written well before that
    (45 minutes of other work here) still belong to the resumed segment."""
    s = Session(tmp_path)
    ctx = "alongwork00000001"
    t0 = time.time() - 600
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt(ctx, "Explore", at=t0 + 1)
    s.msg(ctx, t0 + 5, inp=5)
    hooks.on_subagent_stop(s.payload("SubagentStop", agent_id=ctx, agent_type="Explore",
                                     agent_transcript_path=s.file(ctx)), CFG)   # stops now
    t1 = time.time() + 60
    for i in range(10):
        s.msg(ctx, t1 + 300 * i, inp=1000)   # resumed: 45 minutes of non-Bash work before its first Bash call
    os.utime(s.file(ctx), (t1 + 2700, t1 + 2700))  # its mtime is its last row's time, as in a real session
    hooks.on_post_tool_use(s.payload("PostToolUse", agent_id=ctx, agent_type="Explore",
                                     tool_response={"stdout": ""}), CFG)   # the first Bash call
    _report(s, force=True)
    assert sorted(_sum_usage([b]) for b in _bodies().values() if b["parent_run_id"]) == [5, 10000]


def test_segment_starts_never_move_across_a_fold_with_long_idle_gaps(tmp_path, monkeypatch):
    """Reviewer round 4 P2: with gaps longer than any lookback, every (k, start) stays put across the resume that
    follows a fold."""
    monkeypatch.setattr(binding, "MAX_STOPS", 3)
    st = _store()
    ctx = "afoldgap000000001"
    t0 = time.time() - 10 ** 6
    st.adopt(ctx, "Explore", at=t0)
    seen = []
    for i in range(6):
        if i:
            st.adopt(ctx, "Explore", at=t0 + 20000 * i, note_active=True)   # resumed after a 5 h gap
        st.mark_stopped(ctx, at=t0 + 20000 * i + 100)
        seen.append({k: (lo, hi) for k, lo, hi in metrics._segments(st.snapshot()["seen"], ctx)})
    for before, after in zip(seen, seen[1:]):
        for k in set(before) & set(after):
            assert before[k] == after[k], k


def test_the_run_record_is_never_written_past_what_load_accepts(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "MAX_META_BYTES", 4096)
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    m.update({str(uuid.UUID(int=i)): {"posted": 1.0, "bytes": 1} for i in range(10)}, {})
    m.update({str(uuid.UUID(int=1000 + i)): {"bytes": 1} for i in range(200)}, {},
             keep={str(uuid.UUID(int=i)) for i in range(10)})
    d = m.load()
    assert os.path.getsize(m.path) <= 4096 and all(str(uuid.UUID(int=i)) in d["runs"] for i in range(10))


def test_a_planted_transcript_path_never_stops_the_sweep_cleanup(tmp_path):
    """Security round 3 P2: a NUL in a record's transcript must not stop expiry for good."""
    d = os.environ["CLAUDE_PLUGIN_DATA"]
    past = time.time() - metrics.META_MAX_AGE_SECONDS - 10
    for i, t in enumerate(("/x/\x00/evil.jsonl", "/etc/hostname")):
        sid = "00000000-0000-4000-8000-00000000f00%d" % i
        m = metrics.Meta(d, sid)
        m.update({}, {"transcript": t, "open": 1})
        os.utime(m.path, (past, past))
    metrics.sweep(SID, time.monotonic() + 5)
    assert not [f for f in os.listdir(os.path.join(d, "runs"))
                if f.startswith("00000000-0000-4000-8000-00000000f") and f.endswith(".json")]


def test_a_resume_time_at_or_before_the_last_stop_is_ignored():
    """Mutation: dropping the `at <= last stop` guard in Bindings._note_resumed."""
    st = _store()
    ctx = "araceresume00001"
    t0 = time.time() - 10 ** 5
    st.adopt(ctx, "Explore", at=t0)
    st.mark_stopped(ctx, at=t0 + 100)
    st.adopt(ctx, "Explore", at=t0 + 50, note_active=True)    # a hook that raced the stop
    st.adopt(ctx, "Explore", at=t0 + 100, note_active=True)   # exactly at the stop
    s = st.snapshot()["seen"][ctx]
    assert not s.get("resumes")
    assert [k for k, _, _ in metrics._segments(st.snapshot()["seen"], ctx)] == [0]
    st.adopt(ctx, "Explore", at=t0 + 200, note_active=True)   # a real resume still counts
    assert st.snapshot()["seen"][ctx]["resumes"] == [t0 + 200]


def test_every_kept_segment_keeps_its_own_resume_time_past_the_fold(monkeypatch):
    """Mutation: capping resumes at MAX_STOPS instead of MAX_STOPS + 1 (the segment right after the fold loses its)."""
    monkeypatch.setattr(binding, "MAX_STOPS", 3)
    st = _store()
    ctx = "aresumecap00001"
    gap = 2 * metrics.SEGMENT_LOOKBACK            # longer than the lookback, so the fallback start is the resume's
    t0 = time.time() - 10 ** 6
    st.adopt(ctx, "Explore", at=t0)
    for i in range(6):
        if i:
            st.adopt(ctx, "Explore", at=t0 + gap * i, note_active=True)   # no first_after: the fallback path
        st.mark_stopped(ctx, at=t0 + gap * i + 100)
    st.adopt(ctx, "Explore", at=t0 + gap * 6, note_active=True)
    for k, lo, _hi in metrics._segments(st.snapshot()["seen"], ctx):
        if k:
            assert lo == t0 + gap * k - metrics.SEGMENT_LOOKBACK, k


def test_meta_update_reports_when_it_had_to_drop_a_closed_run(monkeypatch):
    """Mutation: Meta.update always returning True."""
    monkeypatch.setattr(metrics, "MAX_META_BYTES", 4096)
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    assert m.update({str(uuid.UUID(int=1)): {"bytes": 1}}, {}) is True
    big = {str(uuid.UUID(int=i)): {"terminal": True} for i in range(300)}
    assert m.update(big, {}, keep=set(big)) is False
    assert os.path.getsize(m.path) <= 4096


# ------------------------------------------------------------------------------- CCPLUGIN-39 (open-tail bound)
def _open_tail_doc(tails, nb, spacing=100.0):
    """``nb`` sequential main bindings and ``tails`` subagents that stopped once and were resumed near the start and
    never stopped again (killed or interrupted): every tail's open segment overlaps nearly every binding."""
    doc = {"bindings": [], "seen": {}, "nth": {}}
    t0 = time.time() - 10 ** 6
    for i in range(nb):
        task = str(uuid.UUID(int=0xA000 + i))
        doc["bindings"].append({"context": "main", "agent": None, "task": task, "nth": 1,
                                "run_id": binding.run_id(SID, "main", task, 1), "bound_at": t0 + spacing * i,
                                "unbound_at": t0 + spacing * i + spacing * 0.9, "source": "cli",
                                "events": [{"event": "started", "at": t0 + spacing * i}]})
    for j in range(tails):
        ctx, at = "atail%013d" % j, t0 + 10 * j + 1
        stop = at + 5
        doc["seen"][ctx] = {"at": at, "parent": "main", "agent": "Explore", "start": True, "stops": [stop],
                            "stop_bytes": {repr(stop): 100}, "resumes": [stop + 20],
                            "seg_starts": {repr(stop): stop + 10}}
    return doc, t0


def test_100_open_tails_at_2000_bindings_plan_under_a_second():
    """CCPLUGIN-39 acceptance: an open tail fans out only inside its activity window (it was about 200,000 child
    runs and 4-7 s, past the hook watchdog)."""
    doc, _ = _open_tail_doc(100, binding.MAX_BINDINGS)
    last = {c: s["resumes"][-1] + 30 for c, s in doc["seen"].items()}   # each tail's last write
    t = time.monotonic()
    runs = metrics.plan(doc, SID, activity=last.get)
    took = time.monotonic() - t
    per_tail = metrics.OPEN_SEGMENT_GRACE_SECONDS / 100 + 3          # bindings 100 s apart inside the window
    child = [r for r in runs if r.kind == "child"]
    assert took < 1.0 and len(child) <= 100 * (per_tail + 1), (took, len(child))
    open_child = [r for r in child if r.soft is not None]
    assert open_child and all(not r.terminal for r in open_child if r.windows[-1][1] >= r.soft
                              and r.binding["unbound_at"] is None)
    assert all(r.windows[-1][1] <= last[r.context] + metrics.OPEN_SEGMENT_GRACE_SECONDS for r in open_child)


def test_without_any_activity_time_an_open_tail_is_still_bounded_by_what_the_store_saw():
    doc, _ = _open_tail_doc(20, 2000)
    child = [r for r in metrics.plan(doc, SID) if r.kind == "child"]
    assert len(child) < 20 * (metrics.OPEN_SEGMENT_GRACE_SECONDS / 100 + 4)


def test_open_tails_inside_their_window_plan_exactly_as_unbounded_ones():
    """'CCPLUGIN-9 behaviour unchanged with few tails': for tails written within the grace of every binding, the
    bounded plan has the same runs, statuses, ends and windows as a plan with no bound at all."""
    doc, t0 = _open_tail_doc(5, 15)
    last = {c: t0 + 1500.0 for c in doc["seen"]}                # written until after the last binding closed

    def shape(runs):
        return sorted((r.run_id, r.kind, r.status, r.ended_at, r.parent_run_id,
                       tuple((a, "open" if r.soft is not None and b >= r.soft else b) for a, b in r.windows))
                      for r in runs)

    bounded = metrics.plan(doc, SID, activity=last.get)
    old = metrics.OPEN_SEGMENT_GRACE_SECONDS
    try:
        metrics.OPEN_SEGMENT_GRACE_SECONDS = 1e12
        unbounded = metrics.plan(doc, SID, activity=last.get)
    finally:
        metrics.OPEN_SEGMENT_GRACE_SECONDS = old
    assert shape(bounded) == shape(unbounded) and len(bounded) > 15


def _tail_session(tmp_path, gaps):
    """A tail stopped and resumed at t0, then idle; main works through tasks starting at ``t0 + g`` for each ``g``
    in ``gaps`` (the last one never closes). Returns (session, store, ctx, file, t0, tasks)."""
    s = Session(tmp_path)
    ctx, st, g = "aidletail00000001", _store(), metrics.OPEN_SEGMENT_GRACE_SECONDS
    t0 = time.time() - 12 * g
    tasks = [str(uuid.UUID(int=0xD000 + i)) for i in range(len(gaps))]
    st.apply("main", {"event": "started", "task": tasks[0]}, at=t0 + gaps[0])
    st.adopt(ctx, "Explore", at=t0 + gaps[0] + 1)
    s.msg(ctx, t0 + gaps[0] + 5, inp=1)
    f = s.file(ctx)
    st.mark_stopped(ctx, at=t0 + gaps[0] + 10, size=os.path.getsize(f))
    s.msg(ctx, t0 + gaps[0] + 20, inp=10)          # resumed, then idle: no SubagentStop ever again
    st.adopt(ctx, "Explore", at=t0 + gaps[0] + 30, note_active=True,
             first_after=lambda off: metrics.first_row_ts(f, off))
    os.utime(f, (t0 + gaps[0] + 20, t0 + gaps[0] + 20))   # its mtime is its last row's time, as in a real session
    for i, task in enumerate(tasks):
        if i:
            st.apply("main", {"event": "started", "task": task}, at=t0 + gaps[i])
        if i + 1 < len(tasks):
            st.apply("main", {"event": "completed", "task": task}, at=t0 + gaps[i + 1] - 60)
    return s, st, ctx, f, t0, tasks


def _write(s, f, ctx, t, inp):
    s.msg(ctx, t, inp=inp)
    os.utime(f, (t, t))


def test_an_idle_open_tail_gets_no_run_past_its_window_and_later_activity_extends_it(tmp_path):
    """CCPLUGIN-39 decision: an idle tail fans out only up to the grace after its last activity, the run at the
    bound stays open, later activity lands in the run of the binding open at the time, and nothing is counted
    twice; seq never falls."""
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s, st, ctx, f, t0, tasks = _tail_session(tmp_path, [0, 0.5 * g, 3 * g, 5 * g, 7 * g])
    rid = {r.binding["task"]: r for r in metrics.plan(st.snapshot(), SID,
                                                       activity=lambda c: metrics._mtime(s.file(c)))
           if r.kind == "child" and r.context == ctx}
    assert set(rid) == {tasks[0], tasks[1]}         # tasks 2-4 began past the window: no child run planned
    _report(s, force=True, unthrottled=True)
    child = [b for b in _bodies().values() if b["parent_run_id"]]
    assert sorted(_sum_usage([b]) for b in child) == [1, 10]           # segment 0 and the resumed segment
    _write(s, f, ctx, t0 + 7 * g + 100, 100)       # wakes inside task 4 (still open)
    _report(s, force=True, unthrottled=True)
    _write(s, f, ctx, t0 + 7 * g + 200, 1000)
    first = {b["run_id"]: b["seq"] for b in _bodies().values()}
    _report(s, force=True, unthrottled=True)
    bodies = _bodies()
    child = [b for b in bodies.values() if b["parent_run_id"]]
    last = [b for b in child if b["task_id"] == tasks[4]]
    assert len(last) == 1 and last[0]["status"] == "running" and _sum_usage(last) == 1100
    assert _sum_usage(child) == sum(u["input"] for u in _totals([f]).values()) == 1111   # nothing twice
    assert all(bodies[r]["seq"] >= q for r, q in first.items())
    # once it wrote again, the tasks between its rows are inside its span: wall time only, closed, as unbounded
    assert {b["task_id"] for b in child} == set(tasks)
    assert all(b["status"] == "completed" and not b["usage"] for b in child if b["task_id"] in tasks[1:4])


def test_a_child_whose_parent_closed_past_the_bound_ends_at_the_close_with_its_status(tmp_path):
    """The open bound never leaves a child of a CLOSED parent open: it ends at the parent's close, aborted when
    that close was a SessionEnd abort (as in CCPLUGIN-9), and is posted terminal."""
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s, st, ctx, f, t0, tasks = _tail_session(tmp_path, [0, 0.5 * g])
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True)
    child = [b for b in _bodies().values() if b["parent_run_id"]]
    ended = [r for r in metrics.plan(st.snapshot(), SID, activity=lambda c: metrics._mtime(s.file(c)))
             if r.kind == "child" and r.binding["task"] == tasks[1]]
    assert ended and ended[0].terminal and ended[0].status == "aborted"
    assert ended[0].ended_at == st.snapshot()["bindings"][-1]["unbound_at"]
    assert sorted((b["task_id"] == tasks[0], b["status"], _sum_usage([b])) for b in child) == [
        (True, "completed", 1), (True, "completed", 10)]   # task 1's child had no activity: never posted


def test_an_unattributed_stretch_at_the_bound_stays_open():
    """Two parent bindings open across the bound: the unattributed run that reaches it is not ended there."""
    t0 = time.time() - 10 ** 5
    doc = {"bindings": [], "nth": {}, "seen": {"apar0000000000001": {"at": t0, "parent": "main", "agent": "Explore",
                                                                    "start": True}}}
    for i in range(2):
        task = str(uuid.UUID(int=0xE000 + i))
        doc["bindings"].append({"context": "main", "agent": None, "task": task, "nth": 1,
                                "run_id": binding.run_id(SID, "main", task, 1), "bound_at": t0 - 10,
                                "unbound_at": None, "source": "cli", "events": [{"event": "started", "at": t0 - 10}]})
    (un,) = [r for r in metrics.plan(doc, SID, activity=lambda c: t0 + 50)
             if r.kind == "unattributed" and r.context != "main"]
    assert not un.terminal and un.ended_at is None and un.windows[-1][1] == un.soft == t0 + 50 + \
        metrics.OPEN_SEGMENT_GRACE_SECONDS


def test_rows_written_while_the_parser_reads_are_planned_into_their_window(tmp_path, monkeypatch):
    """A tail idle past its window that writes DURING the hook (after its mtime was read for the plan): the row the
    parser reads is counted, because the plan is redone with the new mtime (mutation: dropping the re-plan)."""
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s, st, ctx, f, t0, tasks = _tail_session(tmp_path, [0])   # main's one task stays open throughout
    _report(s, force=True, unthrottled=True)
    real = transcript.update_state

    def racing(*a, **k):
        _write(s, f, ctx, t0 + 3 * g + 100, 500)     # far past the window planned a moment ago
        return real(*a, **k)

    monkeypatch.setattr(transcript, "update_state", racing)
    _report(s, force=True, unthrottled=True)
    monkeypatch.setattr(transcript, "update_state", real)
    _report(s, force=True, unthrottled=True)          # nothing new: the run is not due again
    child = sorted((_sum_usage([b]), b["status"]) for b in _bodies().values() if b["parent_run_id"])
    assert child == [(1, "completed"), (510, "running")]   # the resumed segment's one open child run


def test_meta_update_serialises_the_record_once():
    """CCPLUGIN-39: the record that fits is encoded once (it was three times per call)."""
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    m.update({str(uuid.UUID(int=i)): {"posted": 1.0, "bytes": 1} for i in range(50)}, {})
    calls = []
    real = json.dumps
    try:
        metrics.json.dumps = lambda *a, **k: calls.append(1) or real(*a, **k)
        m.update({str(uuid.UUID(int=1)): {"posted": 2.0}}, {"updated": 1.0})
    finally:
        metrics.json.dumps = real
    assert len(calls) == 1


def test_a_hook_at_its_deadline_with_a_60k_closed_and_12k_open_record_still_writes_it(tmp_path, monkeypatch):
    """CCPLUGIN-39 acceptance: the time reserved for the run record grows with its size, so a hook whose posts use
    up its 3 s still writes a 5 MB record before the watchdog. The write is slowed to the CCPLUGIN-9 gate's
    measured 0.6 s per 5 MB on top of the real one, and every post takes 120 ms (mutation: a fixed reserve)."""
    monkeypatch.setattr(metrics, "MAX_META_RUNS", 10 ** 6)
    d = os.environ["CLAUDE_PLUGIN_DATA"]
    s = Session(tmp_path)
    t0 = time.time() - 6000
    st = _store()
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    n = 30
    for i in range(n):
        ctx = "adead%013d" % i
        st.adopt(ctx, "Explore", at=t0 + 10 * i)
        s.msg(ctx, t0 + 10 * i + 1, inp=1)
        st.mark_stopped(ctx, at=t0 + 10 * i + 2)
    closed = {str(uuid.UUID(int=i)): {"terminal": True} for i in range(60000)}
    opened = {str(uuid.UUID(int=10 ** 6 + i)): {"posted": 1.7e9 + i, "bytes": 123456 + i, "prompts": 3,
                                                "events": 2, "attempts": 0, "dropped0": 0, "dropped_delta": 0,
                                                "prompt": {"sha256": "ab" * 32, "length": 1234}}
              for i in range(12000)}
    m = metrics.Meta(d, SID)
    m.update(dict(closed, **opened), {}, keep=set(closed) | set(opened))
    assert os.path.getsize(m.path) > 5 * 10 ** 6
    for _ in range(n // transcript.MAX_SHARDS_PER_CALL + 2):  # parsed beforehand: this hook's time goes to posts
        transcript.update_state(metrics.state_path(d, SID), s.main, deadline_at=time.monotonic() + 60, force=True,
                                priority=[s.main])
    real_put = spool.put_and_kick
    fs = load_speckeeper("fsutil")
    real_write = fs.atomic_write
    finished = []

    def slow_put(*a, **k):
        time.sleep(0.12)
        return real_put(*a, **k)

    def slow_write(path, data, mode=0o600, **kw):
        if path == m.path:
            time.sleep(0.6 * len(data) / 5e6)
        real_write(path, data, mode, **kw)
        if path == m.path:
            finished.append(time.monotonic())

    monkeypatch.setattr(spool, "put_and_kick", slow_put)
    monkeypatch.setattr(fs, "atomic_write", slow_write)
    deadline = time.monotonic() + 3.0
    queued = metrics.report("SessionEnd", SID, s.main, CFG, deadline, force=True, final=True, unthrottled=True)
    assert finished and finished[-1] <= deadline, (finished, deadline)
    assert 0 < queued < n + 1  # the reserve stopped the posts early, and the record holds what was queued
    after = metrics.Meta(d, SID).load()["runs"]
    assert sum(1 for b in _bodies().values() if after.get(b["run_id"], {}).get("posted")
               or after.get(b["run_id"], {}).get("terminal")) == queued


def test_a_still_writing_tail_that_writes_during_the_parse_is_planned_once(tmp_path, monkeypatch):
    """Performance gate: a write inside the planned bound never re-plans (mutation: re-planning on any mtime
    change), and its row is still counted."""
    s = Session(tmp_path)
    ctx, st = "awriting000000001", _store()
    t0 = time.time() - 600
    st.apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    st.adopt(ctx, "Explore", at=t0 + 1)
    f = s.file(ctx)
    _write(s, f, ctx, t0 + 5, 1)
    real_update, real_plan = transcript.update_state, metrics.plan
    plans = []

    def racing(*a, **k):
        _write(s, f, ctx, t0 + 300, 20)
        return real_update(*a, **k)

    monkeypatch.setattr(transcript, "update_state", racing)
    monkeypatch.setattr(metrics, "plan", lambda *a, **k: plans.append(1) or real_plan(*a, **k))
    _report(s, force=True, unthrottled=True)
    assert len(plans) == 1
    assert [_sum_usage([b]) for b in _bodies().values() if b["parent_run_id"]] == [21]


def test_the_write_reserve_never_exceeds_what_the_record_can_be(monkeypatch):
    """Security P3: a planted sparse run record reserves at most a MAX_META_BYTES write."""
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    with open(m.path, "wb") as fh:
        fh.truncate(10 ** 10)
    m.load()
    assert m.size == metrics.MAX_META_BYTES


def test_an_unattributed_stretch_of_a_dead_tail_is_aborted_at_session_end(tmp_path):
    """Reviewer gate P1-1: two parent bindings open while the tail goes quiet; SessionEnd's abort hours later
    still ends its unattributed run as aborted, as in CCPLUGIN-9."""
    s = Session(tmp_path)
    ctx, st, g = "adeadpair00000001", _store(), metrics.OPEN_SEGMENT_GRACE_SECONDS
    t0 = time.time() - 10 * g
    st.apply("main", {"event": "started", "task": T_A}, at=t0)
    st.apply("main", {"event": "started", "task": T_B}, at=t0)
    st.adopt(ctx, "Explore", at=t0 + 1)
    f = s.file(ctx)
    _write(s, f, ctx, t0 + 5, 7)                   # then killed: no SubagentStop
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True)
    un = [b for b in _bodies().values() if b["agent_label"] == "Explore" and not b["parent_run_id"]]
    assert [(b["status"], _sum_usage([b])) for b in un] == [("aborted", 7)]
    assert metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID).load()["open"] == 0


def test_a_stretch_past_the_bound_ends_where_the_unbounded_plan_would_end_it():
    """The stretch is replayed past the bound: later bindings that keep two open carry it on (still open), and it
    ends at the first point with fewer than two open (reliability gate round 2: a later binding no longer pins it)."""
    t0, g = time.time() - 10 ** 5, metrics.OPEN_SEGMENT_GRACE_SECONDS

    def doc_of(spans):
        doc = {"bindings": [], "nth": {}, "seen": {"apar0000000000002": {"at": t0, "parent": "main",
                                                                        "agent": "Explore", "start": True}}}
        for i, (a, z) in enumerate(spans):
            task = str(uuid.UUID(int=0xE100 + i))
            doc["bindings"].append({"context": "main", "agent": None, "task": task, "nth": 1,
                                    "run_id": binding.run_id(SID, "main", task, 1), "bound_at": a, "unbound_at": z,
                                    "source": "cli", "events": [{"event": "started", "at": a}]})
        (un,) = [r for r in metrics.plan(doc, SID, activity=lambda c: t0 + 50)
                 if r.kind == "unattributed" and r.context != "main"]
        return un

    pair = [(t0 - 10, t0 + 3 * g), (t0 - 10, t0 + 3 * g)]
    assert not doc_of(pair + [(t0 + 2 * g, None), (t0 + 2.5 * g, None)]).terminal      # two still open after 3 g
    un = doc_of(pair + [(t0 + 2 * g, None)])                                            # one left at 3 g
    assert un.terminal and un.ended_at == t0 + 3 * g
    un = doc_of(pair + [(t0 + 2 * g, t0 + 4 * g), (t0 + 3.5 * g, t0 + 5 * g)])          # the next opens too late
    assert un.terminal and un.ended_at == t0 + 3 * g
    un = doc_of(pair + [(t0 + 2 * g, t0 + 4 * g), (t0 + 2.5 * g, t0 + 5 * g)])          # carried on, then ends
    assert un.terminal and un.ended_at == t0 + 4 * g
    un = doc_of([(t0 - 10, t0 + g), (t0 - 10, t0 + 3 * g)])                            # ends at the first close
    assert un.terminal and un.ended_at == t0 + g
    assert not doc_of([(t0 - 10, None), (t0 - 10, None)]).terminal


def test_a_stretch_of_the_subagents_own_bindings_ends_when_one_of_them_closes():
    """Past the bound, the context's OWN bindings decide while it has any: one left open is its own run, even with
    two parent bindings open (mutation: counting the parent's as well)."""
    t0, g, ctx = time.time() - 10 ** 5, metrics.OPEN_SEGMENT_GRACE_SECONDS, "aownpair000000001"
    doc = {"bindings": [], "nth": {}, "seen": {ctx: {"at": t0 - 20, "parent": "main", "agent": "Explore",
                                                     "start": True}}}
    for i, (c, z) in enumerate((("main", None), ("main", None), (ctx, t0 + 3 * g), (ctx, None))):
        task = str(uuid.UUID(int=0xE200 + i))
        doc["bindings"].append({"context": c, "agent": None, "task": task, "nth": 1,
                                "run_id": binding.run_id(SID, c, task, 1), "bound_at": t0 - 10, "unbound_at": z,
                                "source": "cli", "events": [{"event": "started", "at": t0 - 10}]})
    (un,) = [r for r in metrics.plan(doc, SID, activity=lambda c: t0 + 50)
             if r.kind == "unattributed" and r.context == ctx]
    assert un.terminal and un.ended_at == t0 + 3 * g


def test_a_dead_tail_stretch_is_aborted_at_session_end_after_later_tasks(tmp_path):
    """Reliability gate round 2 (probe p3b): main bound more tasks after the tail went quiet; SessionEnd still
    ends the tail's unattributed run as aborted and the session closes."""
    s = Session(tmp_path)
    ctx, st, g = "adeadpair00000002", _store(), metrics.OPEN_SEGMENT_GRACE_SECONDS
    t0 = time.time() - 10 * g
    st.apply("main", {"event": "started", "task": T_A}, at=t0)
    st.apply("main", {"event": "started", "task": T_B}, at=t0)
    st.adopt(ctx, "Explore", at=t0 + 1)
    _write(s, s.file(ctx), ctx, t0 + 5, 7)
    st.apply("main", {"event": "started", "task": T_C}, at=t0 + 2 * g)
    _report(s, "SessionEnd", force=True, final=True, unthrottled=True)
    un = [b for b in _bodies().values() if b["agent_label"] == "Explore" and not b["parent_run_id"]]
    assert [(b["status"], _sum_usage([b])) for b in un] == [("aborted", 7)]
    assert metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID).load()["open"] == 0


def test_a_touched_back_tail_never_shrinks_its_window_or_lowers_seq(tmp_path):
    """Reliability gate P2-1: an mtime moved back (a copy, a restore) or a deleted file keeps the largest activity
    a hook saw, so no window shrinks, no seq falls and the hook stays clean."""
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s, st, ctx, f, t0, tasks = _tail_session(tmp_path, [0])
    for i in range(5):
        s.human(t0 + 3 * g + 100 + i)                  # prompts in main, inside the window once it is extended
    _write(s, f, ctx, t0 + 3 * g + 50, 100)
    _report(s, force=True, unthrottled=True)
    before = {r: b["seq"] for r, b in _bodies().items()}
    os.utime(f, (t0 + 20, t0 + 20))                  # touched back to its first resume
    s.msg("main", t0 + 3 * g + 200)                  # something new in main, so the hook has work
    res = {}
    metrics.report("Stop", SID, s.main, CFG, time.monotonic() + 3.0, force=True, unthrottled=True, outcome=res)
    after = _bodies()
    assert all(after[r]["seq"] >= q for r, q in before.items()) and res["clean"]
    act = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID).load()["act"]
    assert act == {ctx: t0 + 3 * g + 50}               # the largest seen, not the touched-back mtime
    os.unlink(f)                                       # deleted: the kept time still bounds the same plan
    planned = {r.run_id for r in metrics.plan(st.snapshot(), SID, activity=lambda c: act.get(c))}
    assert set(before) <= planned


def test_a_planted_far_future_activity_time_is_clamped(tmp_path, monkeypatch):
    """A persisted activity time is never used, or kept, later than a minute past the hook's clock (a forward clock
    glitch or a planted record would otherwise pin a window that fans out to every binding again)."""
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s, st, ctx, f, t0, tasks = _tail_session(tmp_path, [0])
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    with open(m.path, "w") as fh:                    # planted directly: update() itself would clamp it
        json.dump({"v": 1, "runs": {}, "done": [], "act": {ctx: 1e15}}, fh)
    assert m.load()["act"] == {ctx: 1e15}
    used, real = [], metrics.plan
    monkeypatch.setattr(metrics, "plan", lambda doc, sid, activity=None: used.append(activity(ctx))
                        or real(doc, sid, activity=activity))
    _write(s, f, ctx, t0 + 3 * g, 5)
    _report(s, force=True, unthrottled=True)
    assert used and all(t <= time.time() + metrics.ACT_FUTURE_SECONDS for t in used)
    assert m.load()["act"][ctx] <= time.time() + metrics.ACT_FUTURE_SECONDS


# ------------------------------------------------------------------------------- CCPLUGIN-39 (test-engineer gate additions)
@pytest.mark.parametrize("seen,own,activity,expect", [
    ({}, [], None, 100.0),                                           # lo alone: the segment's start
    ({"at": 500.0}, [], None, 500.0),                                # the sighting
    ({"first": 600.0}, [], None, 600.0),                             # the first row
    ({"resumes": [200.0, 700.0]}, [], None, 700.0),                  # the latest resume
    ({}, [{"bound_at": 800.0}, {"bound_at": 300.0}], None, 800.0),   # the start of a binding of its own
    ({}, [], lambda c: 900.0, 900.0),                                # the transcript's last write
    ({"at": 500.0, "first": 600.0, "resumes": [700.0]}, [{"bound_at": 800.0}], lambda c: 400.0, 800.0),   # max, not min
    ({"at": 500.0}, [], lambda c: None, 500.0),                      # unknown activity is ignored
    ({"at": 500.0}, [], lambda c: float("nan"), 500.0),              # ...and so is a non-finite one
])
def test_open_bound_is_the_grace_after_the_latest_observed_activity(seen, own, activity, expect):
    ctx = "aopenbound0000001"
    assert metrics._open_bound({ctx: seen}, ctx, 100.0, own, activity) == expect + metrics.OPEN_SEGMENT_GRACE_SECONDS


def test_open_bound_is_unbounded_only_when_nothing_was_observed():
    assert metrics._open_bound({}, "aopenbound0000001", float("-inf"), [], None) == float("inf")


def test_mtime_never_follows_a_symlink(tmp_path):
    target, link = tmp_path / "target", tmp_path / "link"
    target.write_text("x")
    os.utime(target, (1000.0, 1000.0))
    link.symlink_to(target)
    assert metrics._mtime(str(link)) == os.lstat(link).st_mtime != 1000.0
    assert metrics._mtime(str(tmp_path / "absent")) is None


def test_a_main_binding_open_for_hours_counts_every_row_of_the_main_transcript(tmp_path):
    """The grace bounds an open SUBAGENT segment only: main is attributed to its open binding to the end."""
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s = Session(tmp_path)
    t0 = time.time() - 6 * g
    _store().apply("main", {"event": "started", "task": T_MAIN}, at=t0)
    for i in range(4):
        s.msg("main", t0 + (1 + 1.5 * i) * g, inp=10 ** i)          # rows 1.0 g ... 5.5 g after the binding opened
    _report(s, force=True, unthrottled=True)
    (main,) = [b for b in _bodies().values() if not b["parent_run_id"]]
    assert _sum_usage([main]) == 1111 and main["status"] == "running"


def test_seq_of_the_open_run_rises_with_each_hook_that_changes_it(tmp_path):
    g = metrics.OPEN_SEGMENT_GRACE_SECONDS
    s, st, ctx, f, t0, tasks = _tail_session(tmp_path, [0, 0.5 * g])
    seqs = []
    for k in range(3):
        _write(s, f, ctx, t0 + 0.6 * g + 10 * k, 100 * (k + 1))     # inside task 1: lands in its open run
        _report(s, force=True, unthrottled=True)
        (open_run,) = [b for b in _bodies().values() if b["parent_run_id"] and b["task_id"] == tasks[1]]
        seqs.append(open_run["seq"])
    assert seqs == sorted(set(seqs)) and len(seqs) == 3


def test_plan_never_bounds_the_main_context(tmp_path):
    t0 = time.time() - 10 ** 5
    task = str(uuid.UUID(int=0xF000))
    doc = {"bindings": [{"context": "main", "agent": None, "task": task, "nth": 1,
                         "run_id": binding.run_id(SID, "main", task, 1), "bound_at": t0, "unbound_at": None,
                         "source": "cli", "events": []}], "seen": {}, "nth": {}}
    for act in (None, lambda c: t0):
        (r,) = metrics.plan(doc, SID, activity=act)
        assert r.windows == [[t0, float("inf")]] and r.soft is None


def test_concurrent_hooks_never_lower_a_kept_activity_time():
    """A hook that read an older record (it raced another) merges its activity times by max under the lock."""
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    t = time.time()
    m.update({}, {"act": {"aconc000000000001": t - 100, "aconc000000000002": t - 900}})
    m.update({}, {"act": {"aconc000000000001": t - 500, "aconc000000000002": t - 50}})
    assert m.load()["act"] == {"aconc000000000001": t - 100, "aconc000000000002": t - 50}
    m.update({}, {"act": {"aconc000000000002": t - 60}})   # a context no longer open is dropped
    assert m.load()["act"] == {"aconc000000000002": t - 50}


def test_the_shared_parent_sweep_matches_the_replay_on_random_layouts():
    """Performance gate round 3: the per-parent sweep that answers every tail is the replay's answer, on random
    layouts with zero-length, open-ended and inverted bindings and starts and closes exactly at the bound."""
    import random
    rng = random.Random(39)
    for _ in range(3000):
        bs = []
        for i in range(rng.randint(0, 12)):
            a = float(rng.randint(0, 30))
            z = rng.choice([None, a, a - 1, a + rng.randint(1, 15)])
            bs.append({"bound_at": a, "unbound_at": z, "i": i})
        bound = float(rng.randint(0, 30))
        # open over the plan's last window before the bound: a close exactly at the bound is still open there
        par_open = [b for b in bs if b["bound_at"] < bound
                    and (b["unbound_at"] is None or b["unbound_at"] >= bound)]
        ov = metrics._Overlap(bs)
        want = metrics._stretch_replay([], par_open, bound, [], ov)
        assert metrics._stretch_close([], par_open, bound, [], ov) == want, (bs, bound)


def test_a_busy_main_with_many_dead_tails_plans_fast():
    """Performance gate round 3: main keeps two or three bindings open across 2,000 of them, and 100 dead tails each
    have a stretch at their bound; each stretch walks to the end, once per parent, not once per tail."""
    t0 = time.time() - 10 ** 6
    doc = {"bindings": [], "seen": {}, "nth": {}}
    for i in range(binding.MAX_BINDINGS):
        task = str(uuid.UUID(int=0xA000 + i))
        doc["bindings"].append({"context": "main", "agent": None, "task": task, "nth": 1,
                                "run_id": binding.run_id(SID, "main", task, 1), "bound_at": t0 + 100 * i,
                                "unbound_at": t0 + 100 * i + 250, "source": "cli", "events": []})
    for j in range(100):
        doc["seen"]["adeadwalk%09d" % j] = {"at": t0 + 150 + j, "parent": "main", "agent": "Explore", "start": True}
    t = time.monotonic()
    runs = metrics.plan(doc, SID, activity=lambda c: None)
    took = time.monotonic() - t
    un = [r for r in runs if r.kind == "unattributed" and r.context != "main"]
    assert un and all(r.terminal and r.ended_at == t0 + 100 * 1999 + 150 for r in un), un[:1]
    assert took < 1.0, took


# ------------------------------------------------------------------------------- CCPLUGIN-39 (test-engineer gate round 2)
def _stretch_doc(parents, own=()):  # own: (bound_at, unbound_at) of the subagent itself
    """A subagent context seen at T0 (never stopped), plus the given (bound_at, unbound_at) bindings of main and
    of the subagent itself. Times are whole numbers so every boundary below is exact."""
    t0 = 1.0e9
    doc = {"bindings": [], "nth": {}, "seen": {"apar0000000000002": {"at": t0, "parent": "main", "agent": "Explore",
                                                                    "start": True}}}
    for i, (ctx, a, z) in enumerate([("main", a, z) for a, z in parents] + [("apar0000000000002", a, z) for a, z in own]):
        task = str(uuid.UUID(int=0xE200 + i))
        doc["bindings"].append({"context": ctx, "agent": None, "task": task, "nth": 1,
                                "run_id": binding.run_id(SID, ctx, task, 1), "bound_at": a, "unbound_at": z,
                                "source": "cli", "events": [{"event": "started", "at": a}]})
    return t0, doc


def _stretch(doc, t0):
    (un,) = [r for r in metrics.plan(doc, SID, activity=lambda c: t0 + 50)
             if r.kind == "unattributed" and r.context != "main"]
    return un


G = metrics.OPEN_SEGMENT_GRACE_SECONDS


def test_a_stretch_ends_at_the_close_that_leaves_fewer_than_two_bindings_open():
    """Three parent bindings: the stretch ends at the SECOND close (one left), not the first or the last."""
    t0 = 1.0e9
    t0, doc = _stretch_doc([(t0 - 10, t0 + 2 * G + z) for z in (0, 100, 5000)])
    un = _stretch(doc, t0)
    assert un.terminal and un.ended_at == t0 + 2 * G + 100


def test_a_stretch_with_one_binding_still_open_ends_at_the_only_close():
    """Two bindings, one closed and one never: one open binding no longer makes an unattributed stretch."""
    t0 = 1.0e9
    t0, doc = _stretch_doc([(t0 - 10, t0 + 2 * G), (t0 - 10, None)])
    un = _stretch(doc, t0)
    assert un.terminal and un.ended_at == t0 + 2 * G


def test_a_stretch_with_two_bindings_still_open_stays_open():
    t0 = 1.0e9
    t0, doc = _stretch_doc([(t0 - 10, t0 + 2 * G), (t0 - 10, None), (t0 - 10, None)])
    assert not _stretch(doc, t0).terminal


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_parent_bindings_beginning_around_the_bound_carry_the_stretch_only_while_two_are_open(delta):
    """The bound is the activity plus the grace (T0 + 50 + G here). Parent bindings that begin just before, exactly
    at or after it are replayed as the unbounded plan would: two of them carry the stretch past the pair's close to
    their own close; one alone does not (a single open binding is a child run). (Rewritten from the round-2 carry-on
    rule, which kept the stretch open for any later start; the replay is exact.)"""
    t0 = 1.0e9
    end, at = t0 + 3 * G, t0 + 50 + G + delta
    t0, doc = _stretch_doc([(t0 - 10, end), (t0 - 10, end), (at, end + 500), (at, end + 900)])
    un = _stretch(doc, t0)
    assert un.terminal and un.ended_at == end + 500
    t0, doc = _stretch_doc([(t0 - 10, end), (t0 - 10, end), (at, None)])
    un = _stretch(doc, t0)
    assert un.terminal and un.ended_at == end
    t0, doc = _stretch_doc([(t0 - 10, end), (t0 - 10, end), (at, None), (at, None)])
    assert not _stretch(doc, t0).terminal


def test_a_parent_binding_beginning_exactly_when_the_stretch_ends_does_not_carry_it():
    t0 = 1.0e9
    end = t0 + 3 * G
    t0, doc = _stretch_doc([(t0 - 10, end), (t0 - 10, end), (end, None)])
    un = _stretch(doc, t0)
    assert un.terminal and un.ended_at == end


def test_activity_map_keeps_only_well_formed_entries():
    """The persisted ``act`` is untrusted input (a planted or damaged record): only context-named finite numbers stay."""
    ok = "aactmap000000001"
    raw = {ok: 12.5, "n": 3, "../escape": 1.0, "": 2.0, "x" * 129: 1.0, 7: 1.0, "nan0": float("nan"),
           "inf0": float("inf"), "str0": "9", "bool0": True, "none0": None, "list0": [1]}
    assert metrics._activity_map(raw) == {ok: 12.5, "n": 3.0}
    for bad in (None, [], [ok], "x", 5, True):
        assert metrics._activity_map(bad) == {}


@pytest.mark.parametrize("old,new,expect", [
    (None, None, False),                                  # the file is gone: nothing moved
    (None, 5.0, True),                                    # no bound was planned from the file: any write needs one
    (1000.0, None, False),
    (1000.0, 1000.0, False),
    (1000.0, 1000.0 + G, False),                          # at the planned bound exactly: its rows are inside
    (1000.0, 1000.0 + G + 0.001, True),                   # a write past it
    (1000.0, 1000.0 - 50, False),                         # touched back
])
def test_replan_needed_only_for_a_write_past_the_planned_bound(old, new, expect):
    assert metrics._replan_needed(old, new) is expect


def test_the_clamp_on_a_kept_activity_time_is_about_a_minute():
    """Pins the margin itself (the test above only compares against the constant it mutates)."""
    m = metrics.Meta(os.environ["CLAUDE_PLUGIN_DATA"], SID)
    ctx, now = "aclamp0000000001", time.time()
    m.update({}, {"act": {ctx: now + 3600}})
    kept = m.load()["act"][ctx]
    assert now <= kept <= time.time() + 61


