"""CCPLUGIN-8: session/subagent -> task bindings and deterministic run ids. No network, no database."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys

import pytest

from tests.plugin import FIXTURES, REPO, load_speckeeper

B = load_speckeeper("binding")
SID = "00000000-0000-4000-8000-00000000a001"
TASK = "00000000-0000-4000-8000-0000000000e1"
TASK2 = "00000000-0000-4000-8000-0000000000e2"


def _hook(name):
    return json.loads((FIXTURES / "hooks" / name).read_text(encoding="utf-8"))


def test_context_comes_from_agent_id_or_main():
    assert B.context_of(_hook("stdin-PostToolUse-Bash-subagent.json")) == "a0f0f0f0f0f0f0f01"
    assert B.context_of(_hook("stdin-PostToolUse-Bash.json")) == "main"
    assert B.context_of({"agent_id": "../../etc"}) == "main"


@pytest.mark.parametrize("where", ["stdout", "stdout-merged-stderr", "error"])
def test_nonce_is_found_in_stdout_merged_stderr_or_failure_error(where):
    n = B.new_nonce()
    line = f"speckeeper-event: {n}"
    if where == "error":
        payload = dict(_hook("stdin-PostToolUseFailure-Bash.json"), error=f"Exit code 4\n{line}")
    else:
        out = line if where == "stdout" else "some output\n" + line
        payload = dict(_hook("stdin-PostToolUse-Bash.json"), tool_response={"stdout": out, "stderr": ""})
    assert B.find_nonces(payload) == [n]


def test_redirected_and_background_calls_carry_no_nonce():
    assert B.find_nonces(_hook("stdin-PostToolUse-Bash-background.json")) == []


def test_an_intent_is_claimed_exactly_once(tmp_path):
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    assert B.claim_intent(str(tmp_path), n)["task"] == TASK
    assert B.claim_intent(str(tmp_path), n) is None
    assert B.claim_intent(str(tmp_path), "../" + n) is None


def test_run_id_is_deterministic_and_increments_per_rebinding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    b1 = s.apply("main", {"event": "started", "task": TASK}, at=1.0)[0]
    assert b1["run_id"] == B.run_id(SID, "main", TASK, 1)
    assert s.apply("main", {"event": "started", "task": TASK}, at=2.0)[0]["run_id"] == b1["run_id"]  # re-fired
    s.apply("main", {"event": "released", "task": TASK}, at=3.0)
    b2 = s.apply("main", {"event": "started", "task": TASK}, at=4.0)[0]
    assert b2["nth"] == 2 and b2["run_id"] == B.run_id(SID, "main", TASK, 2) != b1["run_id"]


def test_completed_closes_every_open_binding_of_the_task_and_never_opens_one(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("spec-keeper-ctx", {"event": "started", "task": TASK}, at=1.0)   # claimed on the worker's behalf
    s.apply("worker-ctx", {"event": "bound", "task": TASK}, at=2.0)          # the worker binds itself
    assert s.apply("unrelated-ctx", {"event": "completed", "task": TASK2}, at=3.0) == []
    closed = s.apply("spec-keeper-ctx", {"event": "completed", "task": TASK}, at=4.0)
    assert {b["context"] for b in closed} == {"spec-keeper-ctx", "worker-ctx"}
    assert all(b["unbound_at"] == 4.0 for b in s.all() if b["task"] == TASK)
    assert not any(b["task"] == TASK2 for b in s.all())


def test_blocked_keeps_the_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    s.apply("main", {"event": "blocked", "task": TASK}, at=2.0)
    (b,) = s.open_for("main")
    assert [e["event"] for e in b["events"]] == ["started", "blocked"]


def _bind_many(args):
    data, ctx, n = args
    sys.path.insert(0, str(REPO / "plugins" / "spec-keeper" / "lib"))
    from speckeeper import binding
    s = binding.Bindings(data, SID)
    for i in range(n):
        s.apply(ctx, {"event": "started", "task": f"00000000-0000-4000-8000-{i:012x}"}, at=float(i))
    return True


def test_parallel_subagents_never_lose_or_cross_a_binding(tmp_path):
    ctxs = [f"a{i:016x}" for i in range(6)]
    with mp.get_context("spawn").Pool(6) as pool:
        assert all(pool.map(_bind_many, [(str(tmp_path), c, 25) for c in ctxs]))
    bs = B.Bindings(str(tmp_path), SID).all()
    assert len(bs) == 6 * 25
    for c in ctxs:
        mine = [b for b in bs if b["context"] == c]
        assert len(mine) == 25 and all(b["run_id"] == B.run_id(SID, c, b["task"], 1) for b in mine)


def test_stale_unclaimed_intents_are_swept_as_orphaned(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    p = tmp_path / "pending" / (n + ".json")
    os.utime(p, (1.0, 1.0))
    s = B.Bindings(str(tmp_path), SID)
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1000.0) == 1
    (b,) = s.all()
    assert b["source"] == "orphaned" and b["context"] == "session"
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1000.0) == 0


# ------------------------------------------------------------------------ end to end through the shim
SHIM = REPO / "plugins" / "spec-keeper" / "bin" / "speckeeper"


def _env(tmp_path, sid=SID):
    import subprocess  # noqa: F401
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True, exist_ok=True)
    (proj / ".claude" / "speckeeper.json").write_text(json.dumps({"project": "p", "api": "https://a.example.test"}))
    e = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "SPECKEEPER_"))}
    e.update(CLAUDE_PLUGIN_DATA=str(tmp_path / "data"), CLAUDE_PROJECT_DIR=str(proj), HOME=str(tmp_path),
             SPECKEEPER_SESSION_ID=sid)
    return e


def _fire(env, event, payload):
    import subprocess
    p = subprocess.run([str(SHIM), "hook", event], input=json.dumps(payload).encode(), capture_output=True,
                       env=env, timeout=20)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


def test_post_tool_use_binds_the_subagent_context_that_ran_the_cli(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path / "data"), "bound", TASK, "p")
    payload = dict(_hook("stdin-PostToolUse-Bash-subagent.json"),
                   tool_response={"stdout": f"{{}}\nspeckeeper-event: {n}", "stderr": ""})
    _fire(env, "PostToolUse", payload)
    (b,) = B.Bindings(str(tmp_path / "data"), SID).all()
    assert b["context"] == "a0f0f0f0f0f0f0f01" and b["task"] == TASK and b["source"] == "explicit"  # a `bind` verb


def test_a_failing_cli_call_still_binds_via_post_tool_use_failure(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path / "data"), "started", TASK, "p")
    payload = dict(_hook("stdin-PostToolUseFailure-Bash.json"), error=f"Exit code 4\nspeckeeper-event: {n}")
    _fire(env, "PostToolUseFailure", payload)
    (b,) = B.Bindings(str(tmp_path / "data"), SID).all()
    assert b["context"] == "main"


def test_another_sessions_intent_is_never_bound_or_swept_here(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", "00000000-0000-4000-8000-00000000a0ff")
    n = B.write_intent(str(tmp_path / "data"), "started", TASK, "p")
    payload = dict(_hook("stdin-PostToolUse-Bash.json"), tool_response={"stdout": f"speckeeper-event: {n}",
                                                                         "stderr": ""})
    _fire(env, "PostToolUse", payload)
    assert B.Bindings(str(tmp_path / "data"), SID).all() == []


def test_stop_sweeps_this_sessions_stale_orphans(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path / "data"), "started", TASK, "p")
    os.utime(tmp_path / "data" / "pending" / (n + ".json"), (1.0, 1.0))
    _fire(env, "Stop", _hook("stdin-Stop.json"))
    (b,) = B.Bindings(str(tmp_path / "data"), SID).all()
    assert b["source"] == "orphaned"


# ------------------------------------------------------------ agent-bus review: bind by the named agent
def test_a_claim_on_the_workers_behalf_waits_and_the_worker_adopts_it(tmp_path):
    # spec-keeper (a subagent) runs claim-next naming feature-runner, before the worker exists
    s = B.Bindings(str(tmp_path), SID)
    (w,) = s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "feature-runner"}, at=1.0,
                   context_agent="spec-keeper")
    assert w["context"] == B.AWAITING and w["agent"] == "feature-runner" and w["run_id"] is None
    assert s.open_for("ctx-sk") == []  # the claiming context never binds itself
    assert s.adopt("ctx-other", "reviewer", at=2.0) == []  # a different agent type does not adopt
    (b,) = s.adopt("ctx-fr", "feature-runner", at=3.0)
    assert b["context"] == "ctx-fr" and b["task"] == TASK and b["run_id"] == B.run_id(SID, "ctx-fr", TASK, 1)
    assert b["bound_at"] == 1.0 and b["source"] == "adopted"
    assert s.adopt("ctx-fr", "feature-runner", at=4.0) == []  # idempotent: a re-fired SubagentStart adopts nothing


def test_the_worker_claiming_for_itself_binds_its_own_context(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (b,) = s.apply("ctx-fr", {"event": "started", "task": TASK, "agent": "feature-runner"}, at=1.0,
                   context_agent="feature-runner")
    assert b["context"] == "ctx-fr"


def test_an_explicit_bind_takes_over_a_waiting_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "worker-x"}, at=1.0, context_agent="spec-keeper")
    (b,) = s.apply("ctx-w", {"event": "bound", "task": TASK, "agent": "spec-keeper"}, at=2.0,
                   context_agent="something-else")
    assert b["context"] == "ctx-w" and b["source"] == "explicit"
    assert s.adopt("ctx-x", "worker-x", at=3.0) == []  # the waiting binding is gone


def test_completed_or_released_closes_waiting_bindings_too(tmp_path):
    for ev in ("completed", "released"):
        s = B.Bindings(str(tmp_path / ev), SID)
        s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "fr"}, at=1.0, context_agent="sk")
        s.apply("ctx-a", {"event": "started", "task": TASK}, at=2.0)
        closed = s.apply("ctx-sk", {"event": ev, "task": TASK, "agent": "fr"}, at=3.0, context_agent="sk")
        assert {b["context"] for b in closed} == {B.AWAITING, "ctx-a"}
        assert all(b["unbound_at"] == 3.0 for b in s.all())
        assert s.adopt("ctx-fr", "fr", at=4.0) == []


def test_a_completed_event_in_an_unbound_context_never_opens_a_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    assert s.apply("ctx-z", {"event": "completed", "task": TASK, "agent": "fr"}, at=1.0, context_agent="fr") == []
    assert s.all() == []


def test_an_intent_carries_the_agent_and_a_128_bit_nonce(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server", {"agent": "feature-runner"})
    assert len(n) == 32 and int(n, 16) >= 0
    p = tmp_path / "pending" / (n + ".json")
    assert (p.stat().st_mode & 0o777) == 0o600
    rec = B.claim_intent(str(tmp_path), n)
    assert rec["agent"] == "feature-runner" and rec["session"] == SID


@pytest.mark.parametrize("bad", [{"event": "started"}, {"event": "nope", "task": TASK},
                                 {"event": "started", "task": TASK, "agent": "a b"},
                                 {"event": "started", "task": TASK, "session": "../x"}, [1, 2]])
def test_a_malformed_intent_is_consumed_and_ignored(tmp_path, bad):
    d = tmp_path / "pending"
    d.mkdir(mode=0o700)
    n = B.new_nonce()
    (d / (n + ".json")).write_text(json.dumps(bad))
    (d / (n + ".json")).chmod(0o600)
    assert B.claim_intent(str(tmp_path), n) is None and not (d / (n + ".json")).exists()


def _claim_race(args):
    data, n = args
    sys.path.insert(0, str(REPO / "plugins" / "spec-keeper" / "lib"))
    from speckeeper import binding
    return binding.claim_intent(data, n) is not None


def test_an_intent_is_claimed_by_exactly_one_of_many_racing_hooks(tmp_path):
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    with mp.get_context("spawn").Pool(8) as pool:
        wins = pool.map(_claim_race, [(str(tmp_path), n)] * 32)
    assert sum(wins) == 1


def test_subagent_start_adopts_through_the_shim(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path / "data"), "started", TASK, "p", {"agent": "general-purpose"})
    sk = dict(_hook("stdin-PostToolUse-Bash-subagent.json"), agent_id="askeeper000000001", agent_type="spec-keeper",
              tool_response={"stdout": "speckeeper-event: %s" % n, "stderr": ""})
    _fire(env, "PostToolUse", sk)
    (w,) = B.Bindings(str(tmp_path / "data"), SID).all()
    assert w["context"] == B.AWAITING
    _fire(env, "SubagentStart", _hook("stdin-SubagentStart.json"))  # agent_type general-purpose
    bs = B.Bindings(str(tmp_path / "data"), SID).all()
    assert [b["context"] for b in bs if b["unbound_at"] is None] == ["a0f0f0f0f0f0f0f01"]


def test_speckeeper_task_binds_the_main_context_at_session_start(tmp_path):
    env = _env(tmp_path)
    env["SPECKEEPER_TASK"] = TASK
    env["CLAUDE_ENV_FILE"] = str(tmp_path / "envfile")
    _fire(env, "SessionStart", _hook("stdin-SessionStart-startup.json"))
    (b,) = B.Bindings(str(tmp_path / "data"), SID).all()
    assert b["context"] == B.MAIN and b["source"] == "explicit" and b["task"] == TASK


@pytest.mark.parametrize("blob", ['{"bindings": [{"task": "t", "context": "main"}]}', '{"bindings": 3}', "[]", "x"])
def test_a_corrupt_store_restarts_empty_and_never_raises(tmp_path, blob):
    s = B.Bindings(str(tmp_path), SID)
    with open(s.path, "w") as fh:
        fh.write(blob)
    os.chmod(s.path, 0o600)
    assert s.all() == []
    assert s.apply("main", {"event": "started", "task": TASK}, at=1.0)[0]["context"] == "main"



# ------------------------------------------------------------------ security gate (CCPLUGIN-8)
OTHER = "00000000-0000-4000-8000-00000000a0ff"


def test_another_session_that_sees_a_nonce_never_consumes_the_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    assert B.claim_intent(str(tmp_path), n, OTHER) is None  # session B read A's log
    assert (tmp_path / "pending" / (n + ".json")).exists()
    assert B.claim_intent(str(tmp_path), n, SID)["task"] == TASK  # A still binds it


def test_an_intent_with_no_session_is_never_swept(tmp_path, monkeypatch):
    monkeypatch.delenv("SPECKEEPER_SESSION_ID", raising=False)
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    os.utime(tmp_path / "pending" / (n + ".json"), (1.0, 1.0))
    s = B.Bindings(str(tmp_path), SID)
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1000.0) == 0 and s.all() == []
    assert (tmp_path / "pending" / (n + ".json")).exists()


def test_event_lists_are_capped_and_open_bindings_survive_the_trim(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "MAX_BINDINGS", 3)
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    for i in range(B.MAX_EVENTS_PER_BINDING + 50):
        s.apply("main", {"event": "note", "task": TASK}, at=2.0 + i)
    for i in range(5):  # closed bindings beyond the cap are trimmed, the open one stays
        t = "00000000-0000-4000-8000-%012x" % (100 + i)
        s.apply("c%d" % i, {"event": "started", "task": t}, at=1.0)
        s.apply("c%d" % i, {"event": "completed", "task": t}, at=2.0)
    bs = s.all()
    (open_,) = [b for b in bs if b["unbound_at"] is None]
    assert open_["task"] == TASK and len(open_["events"]) == B.MAX_EVENTS_PER_BINDING and len(bs) == 3



# ------------------------------------------------------------------ reviewer gate (CCPLUGIN-8)
def test_two_waiting_claims_are_never_adopted_by_type_alone(tmp_path):
    # parallel spawns fire SubagentStart concurrently and unordered: adopting "in spawn order" could cross them
    s = B.Bindings(str(tmp_path), SID)
    s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "fr"}, at=1.0, context_agent="sk")
    s.apply("ctx-sk", {"event": "started", "task": TASK2, "agent": "fr"}, at=2.0, context_agent="sk")
    assert s.adopt("fr-1", "fr", at=3.0) == [] and s.adopt("fr-2", "fr", at=3.0) == []
    (b1,) = s.apply("fr-2", {"event": "bound", "task": TASK2}, at=4.0)  # each worker binds explicitly
    (b2,) = s.apply("fr-1", {"event": "bound", "task": TASK}, at=4.0)
    assert (b1["context"], b2["context"]) == ("fr-2", "fr-1")
    assert not [b for b in s.all() if b["context"] == B.AWAITING and b["unbound_at"] is None]


def test_only_a_first_sighting_adopts(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    assert s.adopt("fr-1", "fr", at=1.0) == []  # seen, nothing waiting
    s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "fr"}, at=2.0, context_agent="sk")
    assert s.adopt("fr-1", "fr", at=3.0) == []  # a later sighting of an old worker never takes a new claim
    assert s.adopt("fr-2", "fr", at=4.0)[0]["context"] == "fr-2"


def test_a_claim_made_after_a_first_sighting_is_not_adopted_by_it(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "fr"}, at=10.0, context_agent="sk")
    assert s.adopt("fr-early", "fr", at=5.0) == []  # it was seen before the claim existed


def test_an_explicit_bind_takes_over_a_wrongly_adopted_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "fr"}, at=1.0, context_agent="sk")
    assert s.adopt("fr-wrong", "fr", at=2.0)[0]["context"] == "fr-wrong"
    s.apply("fr-right", {"event": "bound", "task": TASK}, at=3.0)
    assert [b["context"] for b in s.all() if b["task"] == TASK and b["unbound_at"] is None] == ["fr-right"]


def test_main_binds_itself_only_for_its_own_slug(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (w,) = s.apply(B.MAIN, {"event": "started", "task": TASK, "agent": "feature-runner"}, at=1.0)
    assert w["context"] == B.AWAITING  # an orchestrator claiming for a worker stays unbound
    (b,) = s.apply(B.MAIN, {"event": "started", "task": TASK2, "agent": "feature-runner"}, at=2.0,
                   context_agent="feature-runner")  # a headless run whose SPECKEEPER_AGENT is the named agent
    assert b["context"] == B.MAIN


def test_run_for_own_child_and_unattributed(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    assert s.run_for(B.MAIN) is None
    (m,) = s.apply(B.MAIN, {"event": "bound", "task": TASK}, at=1.0)
    s.adopt("child-1", "general-purpose", at=2.0)  # seen; parent recorded as main
    own = s.run_for(B.MAIN)
    assert own == {"run_id": m["run_id"], "task": TASK, "parent_run_id": None, "attribution": "own"}
    child = s.run_for("child-1")
    assert child["attribution"] == "child" and child["task"] == TASK and child["parent_run_id"] == m["run_id"]
    assert child["run_id"] == s.run_for("child-1")["run_id"] != m["run_id"]  # deterministic, distinct
    s.apply(B.MAIN, {"event": "bound", "task": TASK2}, at=3.0)
    for ctx in (B.MAIN, "child-1"):
        u = s.run_for(ctx)
        assert u["attribution"] == "unattributed" and u["task"] is None
    (c,) = s.apply("child-1", {"event": "bound", "task": TASK}, at=4.0)
    assert s.run_for("child-1")["attribution"] == "own"


def test_session_end_closes_bindings_no_worker_adopted(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("ctx-sk", {"event": "started", "task": TASK, "agent": "never-spawned"}, at=1.0, context_agent="sk")
    assert s.close_unadopted(at=2.0) == 1
    (b,) = s.all()
    assert b["source"] == "unadopted" and b["unbound_at"] == 2.0


def test_stop_uses_a_longer_orphan_age_than_session_end(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    import time as _t
    n = B.write_intent(str(tmp_path / "data"), "started", TASK, "p")
    age = _t.time() - 120  # older than the SessionEnd age, younger than the Stop age
    os.utime(tmp_path / "data" / "pending" / (n + ".json"), (age, age))
    env = _env(tmp_path)
    _fire(env, "Stop", _hook("stdin-Stop.json"))
    assert B.Bindings(str(tmp_path / "data"), SID).all() == []
    _fire(env, "SessionEnd", _hook("stdin-SessionEnd.json"))
    (b,) = B.Bindings(str(tmp_path / "data"), SID).all()
    assert b["source"] == "orphaned"


def test_a_refired_session_start_never_reopens_the_explicit_task(tmp_path):
    env = _env(tmp_path)
    env["SPECKEEPER_TASK"] = TASK
    env["CLAUDE_ENV_FILE"] = str(tmp_path / "envfile")
    _fire(env, "SessionStart", _hook("stdin-SessionStart-startup.json"))
    B.Bindings(str(tmp_path / "data"), SID).apply(B.MAIN, {"event": "completed", "task": TASK}, at=9e9)
    _fire(env, "SessionStart", _hook("stdin-SessionStart-resume.json"))
    bs = B.Bindings(str(tmp_path / "data"), SID).all()
    assert len(bs) == 1 and bs[0]["unbound_at"] is not None


def _adopt_race(args):
    data, ctx = args
    sys.path.insert(0, str(REPO / "plugins" / "spec-keeper" / "lib"))
    from speckeeper import binding
    return [b["task"] for b in binding.Bindings(data, SID).adopt(ctx, "fr", at=100.0)]


@pytest.mark.parametrize("n_waiting", [1, 2])
def test_racing_adopters_never_cross_or_duplicate_a_binding(tmp_path, n_waiting):
    s = B.Bindings(str(tmp_path), SID)
    for i in range(n_waiting):
        s.apply("ctx-sk", {"event": "started", "task": [TASK, TASK2][i], "agent": "fr"}, at=1.0 + i,
                context_agent="sk")
    with mp.get_context("spawn").Pool(6) as pool:
        got = pool.map(_adopt_race, [(str(tmp_path), "fr-%d" % i) for i in range(12)])
    adopted = [t for g in got for t in g]
    assert adopted == ([TASK] if n_waiting == 1 else [])  # one adopter, or none when ambiguous
    opened = [b for b in B.Bindings(str(tmp_path), SID).all() if b["context"].startswith("fr-")]
    assert len(opened) == len(adopted)



# ------------------------------------------------------------------ reliability gate (CCPLUGIN-8)
def test_a_trim_never_reuses_a_run_id(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "MAX_BINDINGS", 2)
    s = B.Bindings(str(tmp_path), SID)
    ids = set()
    for i in range(6):
        (b,) = s.apply("main", {"event": "started", "task": TASK}, at=float(i))
        ids.add(b["run_id"])
        s.apply("main", {"event": "released", "task": TASK}, at=float(i) + 0.5)
        s.apply("x%d" % i, {"event": "started", "task": TASK2}, at=float(i))  # pushes old ones out of the trim
    assert len(ids) == 6


def test_a_corrupt_store_is_kept_aside_not_overwritten(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    with open(s.path, "w") as fh:
        fh.write("{ not json")
    os.chmod(s.path, 0o600)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    aside = [p for p in os.listdir(s.dir) if ".corrupt-" in p]
    assert len(aside) == 1 and open(os.path.join(s.dir, aside[0])).read() == "{ not json"


def test_a_hook_killed_after_claiming_leaves_an_intent_that_is_recovered(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    rec = B.claim_intent(str(tmp_path), n, SID)  # ... and then the watchdog fires before apply()
    assert os.path.exists(rec["_claimed"])
    os.utime(rec["_claimed"], (1.0, 1.0))
    s = B.Bindings(str(tmp_path), SID)
    assert B.recover_claimed(str(tmp_path), s, now=1000.0) == 1
    (b,) = s.all()
    assert b["task"] == TASK and b["source"] == "recovered" and os.listdir(tmp_path / "claimed") == []


def test_the_sweep_is_not_starved_by_other_sessions_and_collects_their_old_intents(tmp_path, monkeypatch):
    d = tmp_path / "pending"
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", OTHER)
    for _ in range(1500):
        p = d / (B.write_intent(str(tmp_path), "started", TASK, "p") + ".json")
        os.utime(p, (1.0, 1.0))
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    mine = []
    for _ in range(20):
        n = B.write_intent(str(tmp_path), "started", TASK2, "p")
        os.utime(d / (n + ".json"), (1.0, 1.0))
        mine.append(n)
    s = B.Bindings(str(tmp_path), SID)
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=200000.0, budget_seconds=30) == 20
    assert len(os.listdir(d)) == 0  # the dead session's day-old intents were collected


# ------------------------------------------------------------------ security re-gate (CCPLUGIN-8)
def test_a_lock_free_reader_never_moves_a_store_aside(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    monkeypatch.setattr(B, "_read_json", lambda *a, **k: None)  # e.g. EMFILE
    assert s.all() == [] and s.run_for("main") is None
    assert not [p for p in os.listdir(s.dir) if ".corrupt-" in p]
    monkeypatch.undo()
    assert s.all()[0]["task"] == TASK


@pytest.mark.parametrize("drop", ["unbound_at", "run_id"])
def test_a_binding_missing_a_key_is_treated_as_corrupt_not_as_a_crash(tmp_path, drop):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    d = json.loads(open(s.path).read())
    del d["bindings"][0][drop]
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    assert s.apply("main", {"event": "started", "task": TASK2}, at=2.0)[0]["task"] == TASK2



def test_main_uses_the_same_agent_fallback_as_the_cli(tmp_path, monkeypatch):
    hooks = load_speckeeper("hooks")
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)
    monkeypatch.setenv("AGENT_USERNAME", "feature-runner")
    assert hooks._context_agent(B, {}, B.MAIN) == "feature-runner"
    monkeypatch.setenv("SPECKEEPER_AGENT", "other-slug")
    assert hooks._context_agent(B, {}, B.MAIN) == "other-slug"
    assert hooks._context_agent(B, {"agent_type": "reviewer"}, "ctx-1") == "reviewer"



# ------------------------------------------------------------------ reliability re-gate (CCPLUGIN-8)
def test_a_live_claim_of_an_old_intent_is_never_recovered_from_under_its_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    os.utime(tmp_path / "pending" / (n + ".json"), (1.0, 1.0))  # the Bash command ran a long time
    rec = B.claim_intent(str(tmp_path), n, SID)  # a hook has it and is about to apply it
    s = B.Bindings(str(tmp_path), SID)
    assert B.recover_claimed(str(tmp_path), s) == 0 and os.path.exists(rec["_claimed"])


def test_the_explicit_task_is_not_reopened_after_its_binding_was_trimmed(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "MAX_BINDINGS", 1)
    env = _env(tmp_path)
    env["SPECKEEPER_TASK"] = TASK
    env["CLAUDE_ENV_FILE"] = str(tmp_path / "envfile")
    _fire(env, "SessionStart", _hook("stdin-SessionStart-startup.json"))
    s = B.Bindings(str(tmp_path / "data"), SID)
    s.apply(B.MAIN, {"event": "completed", "task": TASK}, at=9e9)
    s.apply("x", {"event": "started", "task": TASK2}, at=9e9)  # trims the closed main binding away
    assert not [b for b in s.all() if b["task"] == TASK]
    _fire(env, "SessionStart", _hook("stdin-SessionStart-resume.json"))
    assert not [b for b in s.all() if b["task"] == TASK and b["unbound_at"] is None]


# ---- test-engineer gate additions (CCPLUGIN-8), applied to the reworked binder


# ================================================================ test-engineer gate additions (CCPLUGIN-8)
def _payload(stdout="", stderr="", **kw):
    return dict(_hook("stdin-PostToolUse-Bash.json"), tool_response={"stdout": stdout, "stderr": stderr}, **kw)


def test_context_and_agent_type_reject_non_id_shapes():
    assert B.context_of({"agent_id": "a1b2"}) == "a1b2"
    assert B.context_of({"agent_id": 7}) == "main" and B.context_of({}) == "main"
    assert B.context_of({"agent_id": "bad id"}) == "main" and B.context_of({"agent_id": ""}) == "main"
    assert B.agent_type_of({"agent_type": "feature-runner"}) == "feature-runner"
    assert B.agent_type_of({"agent_type": "a b"}) is None and B.agent_type_of({"agent_type": 3}) is None
    assert B.agent_type_of({"agent_id": "a1"}) is None and B.agent_type_of({}) is None


def test_find_nonces_is_line_anchored():
    n, m = B.new_nonce(), B.new_nonce()
    for text in (f'{{"title": "speckeeper-event: {n}"}}', f"x speckeeper-event: {n}", f"speckeeper-event: {n} trailing",
                 f"speckeeper-event: {n}0", f"speckeeper-event: {n[:-1]}"):
        assert B.find_nonces(_payload(stdout=text)) == [], text
    # a real line among decoys, in the middle of the text: MULTILINE
    assert B.find_nonces(_payload(stdout=f"a speckeeper-event: {n}\nspeckeeper-event: {m}\nmore")) == [m]


def test_find_nonces_reads_stdout_stderr_and_error_and_dedupes():
    a, b, c = B.new_nonce(), B.new_nonce(), B.new_nonce()
    p = _payload(stdout=f"speckeeper-event: {a}\nspeckeeper-event: {a}", stderr=f"speckeeper-event: {b}")
    assert B.find_nonces(p) == [a, b]
    assert B.find_nonces(_payload(stderr=f"speckeeper-event: {b}")) == [b]
    assert B.find_nonces(dict(p, error=f"speckeeper-event: {c}")) == [a, b, c]
    assert B.find_nonces({"tool_response": "not a dict", "error": 5}) == []


def test_find_nonces_looks_only_at_the_last_64_kib_and_caps_at_16():
    n = B.new_nonce()
    line = f"speckeeper-event: {n}"
    assert B.find_nonces(_payload(stdout=line + "\n" + "x" * 70000)) == []                    # beyond the tail
    assert B.find_nonces(_payload(stdout="x" * 70000 + "\n" + line)) == [n]                   # inside the tail
    assert B.find_nonces(_payload(stdout=line + "\n" + "x" * (65536 - len(line) - 2) + "\n")) == [n]  # edge kept
    ns = [B.new_nonce() for _ in range(40)]
    got = B.find_nonces(_payload(stdout="\n".join(f"speckeeper-event: {x}" for x in ns)))
    assert got == ns[:16]
    exactly = ns[:16]
    assert B.find_nonces(_payload(stdout="\n".join(f"speckeeper-event: {x}" for x in exactly))) == exactly
    assert len(B.find_nonces(_payload(stdout="\n".join(f"speckeeper-event: {x}" for x in ns[:17])))) == 16


def test_claim_intent_consumes_the_pending_file_and_leaves_no_claimed_residue(tmp_path):
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    rec = B.claim_intent(str(tmp_path), n)
    assert rec is not None and not (tmp_path / "pending" / (n + ".json")).exists()
    # the claimed copy is kept until the binding is saved (reliability gate), then removed by done_intent
    assert os.listdir(tmp_path / "claimed") == [os.path.basename(rec["_claimed"])]
    B.done_intent(rec["_claimed"])
    assert os.listdir(tmp_path / "claimed") == []


@pytest.mark.parametrize("bad", ["", "x" * 32, "A" * 32, "a" * 31, "a" * 33, "a" * 32 + "\n", "a" * 32 + "/../x", 7, None])
def test_claim_intent_rejects_non_nonce_names(tmp_path, bad):
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    assert B.claim_intent(str(tmp_path), bad) is None
    assert (tmp_path / "pending" / (n + ".json")).exists()


def _put_intent(tmp_path, rec):
    d = tmp_path / "pending"
    d.mkdir(mode=0o700, exist_ok=True)
    n = B.new_nonce()
    (d / (n + ".json")).write_text(json.dumps(rec))
    (d / (n + ".json")).chmod(0o600)
    return n


@pytest.mark.parametrize("bad", [
    {"event": "started", "task": 5}, {"event": "started", "task": "bad task"}, {"event": "started", "task": ""},
    {"event": "started", "task": TASK, "session": 5}, {"event": "started", "task": TASK, "session": "bad id"},
    {"event": "started", "task": TASK, "agent": 5}, {"event": "started", "task": TASK, "agent": ""},
    {"event": "started", "task": TASK, "at": "yesterday"}, {"event": "started", "task": TASK, "at": True},
    {"event": "started", "task": TASK, "at": [1]}, {"event": 5, "task": TASK}, "str", None])
def test_every_malformed_intent_shape_is_rejected(tmp_path, bad):
    n = _put_intent(tmp_path, bad)
    assert B.claim_intent(str(tmp_path), n) is None
    assert not (tmp_path / "pending" / (n + ".json")).exists()


def test_a_well_formed_intent_with_every_optional_field_is_accepted(tmp_path):
    for rec in ({"event": "note", "task": TASK}, {"event": "started", "task": TASK, "session": SID,
                                                  "agent": "a.b:c@d-e", "at": 12}, {"event": "bound", "task": TASK, "at": 1.5}):
        got = B.claim_intent(str(tmp_path), _put_intent(tmp_path, rec))
        assert {k: v for k, v in got.items() if k not in ("_claimed", "_written")} == rec  # private keys


@pytest.mark.parametrize("task", ["../x", "a b", "", "x" * 129])
def test_write_intent_refuses_bad_shapes(tmp_path, task):
    with pytest.raises(ValueError):
        B.write_intent(str(tmp_path), "started", task, "p")
    with pytest.raises(ValueError):
        B.write_intent(str(tmp_path), "nope", TASK, "p")
    with pytest.raises(ValueError):
        B.write_intent(str(tmp_path), "started", TASK, task)


def _good(**kw):
    return dict(context="main", agent=None, task=TASK, nth=1, run_id="r", bound_at=1.0, unbound_at=None,
                source="cli", events=[], **kw)


@pytest.mark.parametrize("field,val", [("task", 5), ("context", 5), ("nth", "1"), ("events", {}), ("bound_at", "x"),
                                       ("unbound_at", "x"), ("agent", 5), ("source", 5)])
def test_a_binding_with_one_wrongly_typed_field_voids_the_store(tmp_path, field, val):
    s = B.Bindings(str(tmp_path), SID)
    good = _good()
    for blob in ({"bindings": [good]}, {"bindings": [dict(good, **{field: val})]},
                 {"bindings": [good, dict(good, **{field: val})]}, {"bindings": ["x"]}):
        with open(s.path, "w") as fh:
            json.dump(blob, fh)
        os.chmod(s.path, 0o600)
        want = [good] if blob == {"bindings": [good]} else []
        assert s.all() == want


def test_a_binding_missing_a_required_key_voids_the_store(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    for key in ("task", "context", "nth", "events", "bound_at", "source"):
        b = _good()
        del b[key]
        with open(s.path, "w") as fh:
            json.dump({"bindings": [b]}, fh)
        os.chmod(s.path, 0o600)
        assert s.all() == [], key
    with open(s.path, "w") as fh:
        json.dump({"bindings": [_good()]}, fh)
    assert len(s.all()) == 1


def test_the_store_keeps_only_the_newest_MAX_BINDINGS(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "MAX_BINDINGS", 5)
    s = B.Bindings(str(tmp_path), SID)
    for i in range(8):  # closed bindings: the oldest are trimmed first
        s.apply("main", {"event": "started", "task": f"t{i}"}, at=float(i))
        s.apply("main", {"event": "completed", "task": f"t{i}"}, at=float(i) + 0.5)
    assert [b["task"] for b in s.all()] == [f"t{i}" for i in range(3, 8)]
    s.apply("main", {"event": "started", "task": "t8"}, at=9.0)  # an open one is never trimmed
    assert [b["task"] for b in s.all()] == [f"t{i}" for i in range(4, 9)]


def test_a_rejected_intent_changes_nothing(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    assert s.apply("main", {"event": "nope", "task": TASK}) == []
    assert s.apply("main", {"event": "started", "task": "../x"}) == []
    assert s.apply("main", {"event": "started", "task": 5}) == []
    assert s.apply("main", {"event": "started"}) == []
    assert s.all() == [] and not os.path.exists(s.path)


def test_closing_only_touches_open_bindings_of_that_task(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "started", "task": TASK}, at=1.0)
    s.apply("c2", {"event": "started", "task": TASK2}, at=1.5)
    s.apply("c3", {"event": "started", "task": TASK, "agent": "w"}, at=2.0, context_agent="sk")  # awaiting
    first = s.apply("c1", {"event": "completed", "task": TASK}, at=3.0)
    assert len(first) == 2 and {b["context"] for b in first} == {"c1", B.AWAITING}
    assert all(b["events"][-1] == {"event": "completed", "at": 3.0} for b in first)
    again = s.apply("c1", {"event": "released", "task": TASK}, at=4.0)   # already closed: nothing to close
    assert again == []
    by = {b["context"]: b for b in s.all()}
    assert by["c1"]["unbound_at"] == 3.0 and by["c1"]["events"][-1] == {"event": "completed", "at": 3.0}
    assert by["c2"]["unbound_at"] is None and by["c2"]["events"] == [{"event": "started", "at": 1.5}]
    assert by[B.AWAITING]["unbound_at"] == 3.0


def test_closing_hits_all_three_kinds_at_once_and_records_the_event(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "started", "task": TASK}, at=1.0)
    s.apply("c2", {"event": "bound", "task": TASK}, at=2.0)
    s.apply("c3", {"event": "started", "task": TASK, "agent": "w"}, at=3.0, context_agent="sk")
    closed = s.apply("c9", {"event": "released", "task": TASK}, at=5.0)
    assert len(closed) == 3
    for b in s.all():
        assert b["unbound_at"] == 5.0 and b["events"][-1] == {"event": "released", "at": 5.0}


@pytest.mark.parametrize("ev", ["blocked", "unblocked", "note"])
def test_keeping_events_annotate_every_open_binding_of_the_task_only(tmp_path, ev):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "started", "task": TASK}, at=1.0)
    s.apply("c2", {"event": "started", "task": TASK2}, at=1.0)
    s.apply("c3", {"event": "started", "task": TASK}, at=1.0)
    s.apply("c3", {"event": "released", "task": TASK}, at=1.5)      # closes c1 and c3 (every binding of the task)
    s.apply("c1", {"event": "started", "task": TASK}, at=1.8)       # c1 re-binds: nth 2
    touched = s.apply("c1", {"event": ev, "task": TASK}, at=2.0)
    assert [(b["context"], b["nth"]) for b in touched] == [("c1", 2)]
    by = {(b["context"], b["nth"]): b for b in s.all()}
    assert by[("c1", 2)]["events"][-1] == {"event": ev, "at": 2.0} and by[("c1", 2)]["unbound_at"] is None
    assert [e["event"] for e in by[("c2", 1)]["events"]] == ["started"]
    assert by[("c3", 1)]["events"][-1]["event"] == "released"       # closed: not annotated
    assert by[("c1", 1)]["events"][-1]["event"] == "released"
    assert s.apply("c1", {"event": ev, "task": "nothing-here"}, at=3.0) == [] and len(s.all()) == 4  # never opens


@pytest.mark.parametrize("ev", ["blocked", "unblocked", "note"])
def test_a_keeping_event_with_no_binding_opens_none(tmp_path, ev):
    s = B.Bindings(str(tmp_path), SID)
    assert s.apply("main", {"event": ev, "task": TASK}, at=1.0) == [] and s.all() == []


def test_opening_a_binding_in_a_context_records_the_event_and_returns_it(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (b,) = s.apply("c1", {"event": "started", "task": TASK, "agent": "w"}, at=7.0, context_agent="w")
    assert b["events"] == [{"event": "started", "at": 7.0}] and b["agent"] == "w" and b["source"] == "cli"
    assert b["unbound_at"] is None and b["bound_at"] == 7.0 and b["nth"] == 1
    assert s.all() == [b]


def test_context_without_agent_type_binds_with_the_named_agent_slug(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (b,) = s.apply(B.MAIN, {"event": "started", "task": TASK, "agent": "feature-runner"}, at=1.0)
    assert b["agent"] == "feature-runner"
    (b2,) = s.apply("c2", {"event": "started", "task": TASK2}, at=1.0, context_agent="feature-runner")  # agent None
    assert b2["context"] == "c2" and b2["agent"] == "feature-runner"
    (b3,) = s.apply("c3", {"event": "started", "task": "t3"}, at=1.0)  # no agent anywhere
    assert b3["agent"] is None and b3["context"] == "c3"


def test_a_subagent_that_is_not_the_named_agent_waits_even_with_a_task_of_its_own(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "started", "task": TASK, "agent": "a"}, at=1.0, context_agent="a")
    (w,) = s.apply("c1", {"event": "started", "task": TASK2, "agent": "b"}, at=2.0, context_agent="a")
    assert w["context"] == B.AWAITING and w["agent"] == "b"
    assert [b["task"] for b in s.open_for("c1")] == [TASK]
    assert s.apply("c1", {"event": "started", "task": TASK2, "agent": "a"}, at=3.0, context_agent="a")[0]["context"] == "c1"


def test_waiting_bindings_for_one_task_are_kept_per_agent(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "x"}, at=1.0, context_agent="sk-type")
    s.apply("sk", {"event": "started", "task": TASK, "agent": "y"}, at=2.0, context_agent="sk-type")
    aw = [b for b in s.all() if b["context"] == B.AWAITING]
    assert [b["agent"] for b in aw] == ["x", "y"] and all(b["nth"] == i + 1 for i, b in enumerate(aw))
    assert s.adopt("cy", "y", at=3.0)[0]["task"] == TASK
    assert [b["agent"] for b in s.all() if b["context"] == B.AWAITING and b["unbound_at"] is None] == ["x"]


def test_a_refired_waiting_claim_does_not_create_a_second_waiting_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    rec = {"event": "started", "task": TASK, "agent": "w"}
    s.apply("sk", rec, at=1.0, context_agent="sk-type")
    (again,) = s.apply("sk", rec, at=2.0, context_agent="sk-type")
    assert len(s.all()) == 1 and again["nth"] == 1
    assert [e["event"] for e in s.all()[0]["events"]] == ["started", "started"]


def test_refiring_the_same_hook_reproduces_the_same_run_id_and_one_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    rec = {"event": "started", "task": TASK, "agent": "w"}
    ids = {s.apply("ctx-1", rec, at=1.0 + i, context_agent="w")[0]["run_id"] for i in range(5)}
    assert ids == {B.run_id(SID, "ctx-1", TASK, 1)} and len(s.all()) == 1
    # a different store object over the same data dir (a new hook process) agrees
    assert B.Bindings(str(tmp_path), SID).apply("ctx-1", rec, at=9.0, context_agent="w")[0]["run_id"] in ids
    assert len(B.Bindings(str(tmp_path), SID).all()) == 1


def test_run_id_depends_on_every_component():
    base = B.run_id(SID, "c", TASK, 1)
    assert len({base, B.run_id("s2", "c", TASK, 1), B.run_id(SID, "c2", TASK, 1), B.run_id(SID, "c", TASK2, 1),
                B.run_id(SID, "c", TASK, 2)}) == 5
    import uuid
    assert base == str(uuid.uuid5(B.NS_SPECKEEPER, f"{SID}|c|{TASK}|1"))


def test_nth_counts_per_context_and_per_task(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "started", "task": TASK}, at=1.0)
    s.apply("c1", {"event": "completed", "task": TASK}, at=2.0)
    s.apply("c1", {"event": "started", "task": TASK2}, at=3.0)
    s.apply("c2", {"event": "started", "task": TASK}, at=4.0)
    assert s.apply("c1", {"event": "started", "task": TASK}, at=5.0)[0]["nth"] == 2
    by = {(b["context"], b["task"], b["nth"]) for b in s.all()}
    assert by == {("c1", TASK, 1), ("c1", TASK2, 1), ("c2", TASK, 1), ("c1", TASK, 2)}


def test_a_waiting_binding_has_no_run_id_and_an_adopted_one_does(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (w,) = s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    assert w["run_id"] is None
    (b,) = s.adopt("cw", "w", at=2.0)
    assert b["run_id"] == B.run_id(SID, "cw", TASK, 1)


def test_explicit_bind_takes_over_only_waiting_bindings_of_its_own_task(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    s.apply("sk", {"event": "started", "task": TASK2, "agent": "w"}, at=1.5, context_agent="sk-type")
    s.apply("cw", {"event": "bound", "task": TASK}, at=2.0, context_agent="w")
    aw = {b["task"]: b for b in s.all() if b["context"] == B.AWAITING}
    assert aw[TASK]["unbound_at"] == 2.0
    assert aw[TASK]["events"][-1] == {"event": "taken-over-explicitly", "at": 2.0, "by": "cw"}
    assert aw[TASK2]["unbound_at"] is None
    # a closed waiting binding is not re-closed / re-stamped by a later bind of the same task
    s.apply("cz", {"event": "bound", "task": TASK}, at=9.0)
    aw = {b["task"]: b for b in s.all() if b["context"] == B.AWAITING}
    assert aw[TASK]["events"] == [{"event": "started", "at": 1.0},
                                  {"event": "taken-over-explicitly", "at": 2.0, "by": "cw"}]


def test_an_explicit_bind_in_a_context_ignores_the_named_agent_and_is_idempotent(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (b,) = s.apply("cw", {"event": "bound", "task": TASK, "agent": "other"}, at=1.0, context_agent="w")
    assert b["context"] == "cw" and b["source"] == "explicit"
    (b2,) = s.apply("cw", {"event": "bound", "task": TASK}, at=2.0, context_agent="w")
    assert b2["nth"] == 1 and len(s.all()) == 1
    # a `started` into a context that already holds the task adds an event to the open binding, source untouched
    s.apply("cw", {"event": "started", "task": TASK}, at=3.0)
    assert s.all()[0]["source"] == "explicit" and len(s.all()) == 1


def test_open_binding_lookup_is_scoped_to_context_task_and_openness(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "started", "task": TASK}, at=1.0)
    s.apply("c1", {"event": "released", "task": TASK}, at=2.0)
    s.apply("c1", {"event": "started", "task": TASK}, at=3.0)       # closed one must not be reused
    s.apply("c1", {"event": "started", "task": TASK2}, at=4.0)      # other task must not be reused
    s.apply("c2", {"event": "started", "task": TASK2}, at=5.0)      # other context must not be reused
    assert [(b["context"], b["task"], b["nth"]) for b in s.all()] == [
        ("c1", TASK, 1), ("c1", TASK, 2), ("c1", TASK2, 1), ("c2", TASK2, 1)]
    assert s.all()[0]["unbound_at"] == 2.0 and s.all()[0]["events"][-1]["event"] == "released"


def test_adopt_declines_for_main_none_and_when_the_context_already_has_an_open_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    assert s.adopt(B.MAIN, "w", at=2.0) == [] and s.adopt("cn", None, at=2.0) == []
    s.apply("cw", {"event": "started", "task": TASK2}, at=3.0)  # cw holds a binding before it is first seen
    assert s.adopt("cw", "w", at=4.0) == []
    assert any(b["context"] == B.AWAITING and b["unbound_at"] is None for b in s.all())
    s.apply("cw", {"event": "completed", "task": TASK2}, at=5.0)
    assert s.adopt("cw", "w", at=6.0) == []  # already seen: a finished worker never adopts later
    s.apply("cy", {"event": "started", "task": "t3"}, at=7.0)  # another context's binding does not block
    assert s.adopt("cz", "w", at=9.0)[0]["task"] == TASK


def test_adopt_matches_the_agent_type_and_only_waiting_open_bindings(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c-main", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="w")  # a real binding
    s.apply("sk", {"event": "started", "task": TASK2, "agent": "w"}, at=2.0, context_agent="sk-type")
    s.apply("sk", {"event": "completed", "task": TASK2}, at=3.0)                    # closed waiting binding
    assert s.adopt("cw", "w", at=4.0) == []                                          # nothing waiting, open
    s.apply("sk", {"event": "started", "task": "t3", "agent": "x"}, at=5.0, context_agent="sk-type")
    assert s.adopt("cw", "w", at=6.0) == []                                          # wrong agent
    assert s.adopt("cx", "x", at=7.0)[0]["task"] == "t3"


def test_adopt_takes_the_single_waiting_claim_and_keeps_its_bound_at(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK2, "agent": "w"}, at=10.0, context_agent="sk-type")
    (b,) = s.adopt("cw1", "w", at=100.0)
    assert b["task"] == TASK2 and b["bound_at"] == 10.0 and b["events"] == [{"event": "started", "at": 10.0}]
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=50.0, context_agent="sk-type")
    s.apply("sk", {"event": "started", "task": "t3", "agent": "w"}, at=30.0, context_agent="sk-type")
    assert s.adopt("cw2", "w", at=101.0) == []  # two waiting: ambiguous, never by order


def test_adopt_closes_the_waiting_binding_and_records_who_took_it(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    (b,) = s.adopt("cw", "w", at=2.0)
    (w,) = [x for x in s.all() if x["context"] == B.AWAITING]
    assert w["unbound_at"] == 2.0 and w["events"][-1] == {"event": "adopted", "at": 2.0, "by": "cw"}
    assert b["source"] == "adopted" and b["agent"] == "w" and b["unbound_at"] is None
    assert [x for x in s.all() if x["context"] == "cw"] == [b]          # persisted
    s.apply("sk", {"event": "completed", "task": TASK}, at=3.0)           # completing now closes the adopted one
    assert s.open_for("cw") == []


def test_adopt_is_persisted_and_two_racing_adopters_never_share_a_waiting_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": "t0", "agent": "w"}, at=0.0, context_agent="sk-type")
    with mp.get_context("spawn").Pool(6) as pool:
        got = pool.map(_adopt_one, [(str(tmp_path), f"cw{i}") for i in range(6)])
    assert sorted(t for t in got if t) == ["t0"]  # exactly one adopter
    assert len([b for b in B.Bindings(str(tmp_path), SID).all() if b["context"].startswith("cw")]) == 1


def _adopt_one(args):
    data, ctx = args
    sys.path.insert(0, str(REPO / "plugins" / "spec-keeper" / "lib"))
    from speckeeper import binding
    r = binding.Bindings(data, SID).adopt(ctx, "w")
    return r[0]["task"] if r else None


def test_concurrent_claims_and_closes_on_one_session_lose_nothing(tmp_path):
    ctxs = [f"a{i:016x}" for i in range(4)]
    with mp.get_context("spawn").Pool(4) as pool:
        pool.map(_bind_many, [(str(tmp_path), c, 10) for c in ctxs])
        pool.map(_close_many, [(str(tmp_path), 10)] * 4)
    bs = B.Bindings(str(tmp_path), SID).all()
    assert len(bs) == 40 and all(b["unbound_at"] is not None for b in bs)
    assert all(sum(1 for e in b["events"] if e["event"] == "completed") >= 1 for b in bs)


def _close_many(args):
    data, n = args
    sys.path.insert(0, str(REPO / "plugins" / "spec-keeper" / "lib"))
    from speckeeper import binding
    s = binding.Bindings(data, SID)
    for i in range(n):
        s.apply("closer", {"event": "completed", "task": f"00000000-0000-4000-8000-{i:012x}"}, at=100.0 + i)
    return True


def test_sweep_respects_age_boundary_session_and_malformed_files(tmp_path, monkeypatch):
    d = str(tmp_path)
    s = B.Bindings(d, SID)
    sessionless = B.write_intent(d, "started", "t-none", "p", {"agent": "w"})  # never swept (security gate)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    mine = B.write_intent(d, "started", TASK, "p", {"agent": "w"})
    fresh = B.write_intent(d, "started", TASK2, "p")
    other = _put_intent(tmp_path, {"event": "started", "task": "t3", "session": "other-session"})
    junk = _put_intent(tmp_path, "not a dict")
    (tmp_path / "pending" / "notanonce.json").write_text("{}")
    (tmp_path / "pending" / (B.new_nonce() + ".txt")).write_text("{}")
    for n in (mine, other, junk, sessionless):
        os.utime(tmp_path / "pending" / (n + ".json"), (100.0, 100.0))
    os.utime(tmp_path / "pending" / (fresh + ".json"), (150.5, 150.5))  # age 59.5 at now=210: too young
    edge = B.write_intent(d, "started", "t-edge", "p")
    os.utime(tmp_path / "pending" / (edge + ".json"), (150.0, 150.0))  # age exactly 60 == older_than: swept
    assert B.sweep_orphans(d, s, older_than=60.0, now=210.0) == 2
    assert sorted(b["task"] for b in s.all()) == sorted(["t-edge", TASK])
    b = [x for x in s.all() if x["task"] == TASK][0]
    assert b["context"] == B.SESSION and b["source"] == "orphaned" and b["agent"] is None
    for n in (other, fresh, sessionless):
        assert (tmp_path / "pending" / (n + ".json")).exists()
    assert not (tmp_path / "pending" / (mine + ".json")).exists()
    assert B.sweep_orphans(d, s, older_than=60.0, now=211.0) == 1  # fresh is now 60.5 s old
    assert B.sweep_orphans(d, s, older_than=60.0, now=300.0) == 0


def test_sweep_uses_the_sweep_time_and_the_session_of_the_store(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    d = str(tmp_path)
    n = B.write_intent(d, "started", TASK, "p", {"agent": "feature-runner"})
    os.utime(tmp_path / "pending" / (n + ".json"), (1.0, 1.0))
    s = B.Bindings(d, SID)
    assert B.sweep_orphans(d, s, now=10_000.0) == 1
    (b,) = s.all()
    assert b["context"] == B.SESSION and b["agent"] is None and b["source"] == "orphaned"  # agent stripped
    assert b["bound_at"] == 10_000.0  # the sweep time, never the intent's own `at` (security gate)
    assert B.Bindings(d, "other-session").all() == []
    n2 = B.write_intent(d, "completed", TASK, "p")  # a swept `completed` closes, never opens
    os.utime(tmp_path / "pending" / (n2 + ".json"), (1.0, 1.0))
    assert B.sweep_orphans(d, s, now=10_000.0) == 1
    assert s.all()[0]["unbound_at"] is not None and len(s.all()) == 1


def test_sweep_without_a_pending_dir_is_zero_and_caps_the_scan(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    assert B.sweep_orphans(str(tmp_path), s) == 0
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    for i in range(3):
        B.write_intent(str(tmp_path), "note", TASK, "p")
    for f in (tmp_path / "pending").iterdir():
        os.utime(f, (1.0, 1.0))
    assert B.sweep_orphans(str(tmp_path), s, now=1e6) == 3


# ----------------------------------------------------------- hook handlers through the shim
def _data(tmp_path):
    return str(tmp_path / "data")


def _fire_cli(tmp_path, monkeypatch, event, rec_event, payload_extra=None, base="stdin-PostToolUse-Bash.json",
              extra=None, sid=SID):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", sid)
    n = B.write_intent(_data(tmp_path), rec_event, TASK, "p", extra)
    payload = dict(_hook(base), tool_response={"stdout": f"speckeeper-event: {n}", "stderr": ""},
                   **(payload_extra or {}))
    _fire(env, event, payload)
    return env, n


def test_a_subagent_that_is_the_named_agent_binds_itself_through_the_shim(tmp_path, monkeypatch):
    _fire_cli(tmp_path, monkeypatch, "PostToolUse", "started", {"agent_id": "ax1", "agent_type": "feature-runner"},
              extra={"agent": "feature-runner"})
    (b,) = B.Bindings(_data(tmp_path), SID).all()
    assert b["context"] == "ax1" and b["agent"] == "feature-runner"


def test_a_subagent_that_is_not_the_named_agent_leaves_a_waiting_binding_through_the_shim(tmp_path, monkeypatch):
    _fire_cli(tmp_path, monkeypatch, "PostToolUse", "started", {"agent_id": "ax1", "agent_type": "spec-keeper"},
              extra={"agent": "feature-runner"})
    (b,) = B.Bindings(_data(tmp_path), SID).all()
    assert b["context"] == B.AWAITING and b["agent"] == "feature-runner"


def test_a_sessionless_intent_is_bound_by_the_session_that_sees_it(tmp_path):
    env = _env(tmp_path)
    env.pop("SPECKEEPER_SESSION_ID")
    n = B.write_intent(_data(tmp_path), "started", TASK, "p")   # test process may carry a session id: strip it
    p = tmp_path / "data" / "pending" / (n + ".json")
    rec = json.loads(p.read_text())
    rec.pop("session", None)
    p.write_text(json.dumps(rec))
    _fire(env, "PostToolUse", dict(_hook("stdin-PostToolUse-Bash.json"),
                                   tool_response={"stdout": f"speckeeper-event: {n}", "stderr": ""}))
    (b,) = B.Bindings(_data(tmp_path), SID).all()
    assert b["task"] == TASK and b["context"] == "main"


def test_a_payload_with_no_session_id_binds_nothing_and_keeps_the_intent(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(_data(tmp_path), "started", TASK, "p")
    payload = dict(_hook("stdin-PostToolUse-Bash.json"), tool_response={"stdout": f"speckeeper-event: {n}", "stderr": ""})
    payload.pop("session_id")
    _fire(env, "PostToolUse", payload)
    assert (tmp_path / "data" / "pending" / (n + ".json")).exists()
    assert not (tmp_path / "data" / "bindings").exists() or B.Bindings(_data(tmp_path), SID).all() == []


def test_two_nonces_in_one_call_are_both_bound_and_a_replay_is_a_noop(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n1 = B.write_intent(_data(tmp_path), "started", TASK, "p")
    n2 = B.write_intent(_data(tmp_path), "started", TASK2, "p")
    payload = dict(_hook("stdin-PostToolUse-Bash.json"),
                   tool_response={"stdout": f"speckeeper-event: {n1}\nspeckeeper-event: {n2}", "stderr": ""})
    _fire(env, "PostToolUse", payload)
    _fire(env, "PostToolUse", payload)          # re-fired hook: intents already claimed
    bs = B.Bindings(_data(tmp_path), SID).all()
    assert sorted(b["task"] for b in bs) == sorted([TASK, TASK2])
    assert all(b["run_id"] == B.run_id(SID, "main", b["task"], 1) and len(b["events"]) == 1 for b in bs)


def test_a_post_tool_use_from_a_waiting_agent_adopts_even_without_a_nonce(tmp_path, monkeypatch):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    B.Bindings(_data(tmp_path), SID).apply("sk", {"event": "started", "task": TASK, "agent": "feature-runner"},
                                          at=1.0, context_agent="spec-keeper")
    _fire(env, "PostToolUse", dict(_hook("stdin-PostToolUse-Bash-subagent.json"), agent_id="afr1",
                                   agent_type="feature-runner"))
    assert [(b["context"], b["task"]) for b in B.Bindings(_data(tmp_path), SID).all() if b["unbound_at"] is None] \
        == [("afr1", TASK)]
    # a main-context call never adopts
    B.Bindings(_data(tmp_path), SID).apply("sk", {"event": "started", "task": TASK2, "agent": "feature-runner"},
                                          at=2.0, context_agent="spec-keeper")
    _fire(env, "PostToolUse", _hook("stdin-PostToolUse-Bash.json"))
    assert any(b["context"] == B.AWAITING and b["unbound_at"] is None for b in B.Bindings(_data(tmp_path), SID).all())


def test_subagent_start_with_no_session_id_or_no_agent_type_adopts_nothing(tmp_path, monkeypatch):
    env = _env(tmp_path)
    B.Bindings(_data(tmp_path), SID).apply("sk", {"event": "started", "task": TASK, "agent": "general-purpose"},
                                          at=1.0, context_agent="spec-keeper")
    p = _hook("stdin-SubagentStart.json")
    _fire(env, "SubagentStart", {k: v for k, v in p.items() if k != "session_id"})
    _fire(env, "SubagentStart", {k: v for k, v in p.items() if k != "agent_type"})
    _fire(env, "SubagentStart", dict(p, agent_id="main"))        # "main" IS the main context: never adopts
    bs = B.Bindings(_data(tmp_path), SID).all()
    assert [b["context"] for b in bs if b["unbound_at"] is None] == [B.AWAITING]


def test_subagent_start_adopts_under_its_own_agent_id(tmp_path):
    env = _env(tmp_path)
    B.Bindings(_data(tmp_path), SID).apply("sk", {"event": "started", "task": TASK, "agent": "general-purpose"},
                                          at=1.0, context_agent="spec-keeper")
    _fire(env, "SubagentStart", _hook("stdin-SubagentStart.json"))
    (b,) = [b for b in B.Bindings(_data(tmp_path), SID).all() if b["source"] == "adopted"]
    assert b["context"] == "a0f0f0f0f0f0f0f01" and b["run_id"] == B.run_id(SID, "a0f0f0f0f0f0f0f01", TASK, 1)
    _fire(env, "SubagentStart", _hook("stdin-SubagentStart.json"))      # re-fired: same single binding
    assert len([b for b in B.Bindings(_data(tmp_path), SID).all() if b["source"] == "adopted"]) == 1


@pytest.mark.parametrize("fixture", ["stdin-Stop.json", "stdin-SessionEnd.json"])
def test_stop_and_session_end_both_sweep_and_need_a_session_id(tmp_path, monkeypatch, fixture):
    env = _env(tmp_path)
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(_data(tmp_path), "started", TASK, "p")
    pend = tmp_path / "data" / "pending" / (n + ".json")
    os.utime(pend, (1.0, 1.0))  # older than both the Stop and the SessionEnd ages
    ev = "Stop" if fixture == "stdin-Stop.json" else "SessionEnd"
    p = _hook(fixture)
    _fire(env, ev, {k: v for k, v in p.items() if k != "session_id"})
    assert pend.exists()  # no session id: nothing swept
    _fire(env, ev, p)
    assert not pend.exists() and B.Bindings(_data(tmp_path), SID).all()[0]["source"] == "orphaned"


def test_session_start_without_speckeeper_task_binds_nothing_and_rejects_a_bad_task(tmp_path):
    env = _env(tmp_path)
    env["CLAUDE_ENV_FILE"] = str(tmp_path / "envfile")
    _fire(env, "SessionStart", _hook("stdin-SessionStart-startup.json"))
    assert "SPECKEEPER_SESSION_ID" in (tmp_path / "envfile").read_text()    # on_session_start still ran
    assert not (tmp_path / "data" / "bindings").exists() or B.Bindings(_data(tmp_path), SID).all() == []
    env["SPECKEEPER_TASK"] = "../../evil task"
    _fire(env, "SessionStart", _hook("stdin-SessionStart-startup.json"))
    assert B.Bindings(_data(tmp_path), SID).all() == []


def test_session_start_task_binding_is_idempotent_on_resume(tmp_path):
    env = _env(tmp_path)
    env["SPECKEEPER_TASK"] = TASK
    env["CLAUDE_ENV_FILE"] = str(tmp_path / "envfile")
    for _ in range(2):
        _fire(env, "SessionStart", _hook("stdin-SessionStart-startup.json"))
    (b,) = B.Bindings(_data(tmp_path), SID).all()
    assert b["run_id"] == B.run_id(SID, "main", TASK, 1) and b["events"][0]["event"] == "bound"


def test_the_dispatch_table_wires_every_binder_event():
    H = load_speckeeper("hooks")
    assert H.HANDLERS["PostToolUse"] is H.on_post_tool_use and H.HANDLERS["PostToolUseFailure"] is H.on_post_tool_use
    assert H.HANDLERS["SubagentStart"] is H.on_subagent_start
    assert H.HANDLERS["Stop"] is H.on_stop and H.HANDLERS["SessionEnd"] is H.on_stop
    assert H.HANDLERS["SessionStart"] is H.on_session_start_all


def test_claim_intent_will_not_follow_a_path_alias_to_a_real_pending_file(tmp_path):
    n = B.write_intent(str(tmp_path), "started", TASK, "spec-server")
    for alias in ("../pending/" + n, "./" + n, "x" + n, n + "x", n.upper()):
        assert B.claim_intent(str(tmp_path), alias) is None
        assert (tmp_path / "pending" / (n + ".json")).exists()
    assert B.claim_intent(str(tmp_path), n) is not None


def test_the_hook_stamps_the_binding_with_the_claim_time_not_the_intents(tmp_path):
    import time as _t
    env = _env(tmp_path)
    d = tmp_path / "data" / "pending"
    d.mkdir(parents=True, mode=0o700)
    n = B.new_nonce()
    (d / (n + ".json")).write_text(json.dumps({"event": "started", "task": TASK, "project": "p", "at": 1234.5,
                                               "session": SID}))
    (d / (n + ".json")).chmod(0o600)
    before = _t.time()
    _fire(env, "PostToolUse", _payload_with(n))
    (b,) = B.Bindings(_data(tmp_path), SID).all()
    assert b["bound_at"] >= before - 1 and b["bound_at"] != 1234.5  # a forged "at" never orders anything


def _payload_with(n):
    return dict(_hook("stdin-PostToolUse-Bash.json"), tool_response={"stdout": f"speckeeper-event: {n}", "stderr": ""})

import time  # noqa: E402


# ------------------------------------------------ recover_claimed / claim_intent residue (test-engineer re-gate)
def _claimed(tmp_path, rec=None, *, name=None, mtime=None, raw=None):
    """A leftover in claimed/: what a hook killed between claiming and saving leaves behind."""
    d = tmp_path / "claimed"
    d.mkdir(mode=0o700, exist_ok=True)
    n = B.new_nonce()
    p = d / (name or f"{n}.4242.json")
    p.write_text(raw if raw is not None else json.dumps(rec))
    p.chmod(0o600)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_recovery_applies_the_leftover_to_the_session_context_with_the_agent_stripped(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    p = _claimed(tmp_path, {"event": "started", "task": TASK, "session": SID, "agent": "w", "at": 5.0}, mtime=1.0)
    assert B.recover_claimed(str(tmp_path), s, now=500.0) == 1 and not p.exists()
    (b,) = s.all()
    assert (b["context"], b["agent"], b["source"], b["bound_at"]) == (B.SESSION, None, "recovered", 500.0)
    assert b["events"] == [{"event": "started", "at": 500.0}]  # the recovery time, never the intent's own "at"


def test_recovery_returns_the_number_recovered_and_removes_each_file(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    for t in (TASK, TASK2):
        _claimed(tmp_path, {"event": "started", "task": t, "session": SID}, mtime=1.0)
    assert B.recover_claimed(str(tmp_path), s, now=500.0) == 2
    assert os.listdir(tmp_path / "claimed") == [] and len(s.all()) == 2
    assert B.recover_claimed(str(tmp_path), s, now=501.0) == 0


def test_recovery_age_boundary_and_default_threshold(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    rec = {"event": "started", "task": TASK, "session": SID}
    young = _claimed(tmp_path, rec, mtime=90.5)       # age 9.5 < 10: a live hook may still be applying it
    assert B.recover_claimed(str(tmp_path), s, now=100.0) == 0 and young.exists()
    edge = _claimed(tmp_path, rec, mtime=90.0)         # age exactly 10 == the default threshold: recovered
    assert B.recover_claimed(str(tmp_path), s, now=100.0) == 1 and not edge.exists() and young.exists()
    assert B.recover_claimed(str(tmp_path), s, older_than=0.0, now=100.0) == 1   # explicit threshold honoured
    old = _claimed(tmp_path, rec, mtime=1.0)           # `now` defaults to the wall clock
    assert B.recover_claimed(str(tmp_path), s) == 1 and not old.exists()


def test_recovery_leaves_foreign_sessionless_and_malformed_leftovers_until_a_day_old(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    foreign = {"event": "started", "task": TASK, "session": "other-session"}
    cases = [_claimed(tmp_path, foreign), _claimed(tmp_path, {"event": "started", "task": TASK}),
             _claimed(tmp_path, raw="{ nope"), _claimed(tmp_path, {"event": "bogus", "task": TASK, "session": SID})]
    for p in cases:
        os.utime(p, (1000.0, 1000.0))
    assert B.recover_claimed(str(tmp_path), s, now=1000.0 + 86400.0) == 0      # age exactly 1 day: kept
    assert all(p.exists() for p in cases) and s.all() == []
    assert B.recover_claimed(str(tmp_path), s, now=1000.0 + 86400.5) == 0      # older than a day: collected
    assert not any(p.exists() for p in cases)
    mid = _claimed(tmp_path, foreign, mtime=1000.0)
    assert B.recover_claimed(str(tmp_path), s, now=1000.0 + 5000.0) == 0 and mid.exists()  # young garbage stays


def test_recovery_only_looks_at_well_named_files(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    n = B.new_nonce()
    rec = {"event": "started", "task": TASK, "session": SID}
    for name in (f"{n}.json", f"{n}.4242.txt", f"{'z' * 32}.4242.json", f"{n}.4242.json.bak", "x.json", f"{n}.1.2.json"):
        _claimed(tmp_path, rec, name=name, mtime=1.0)
    assert B.recover_claimed(str(tmp_path), s, now=500.0) == 0
    assert s.all() == [] and len(os.listdir(tmp_path / "claimed")) == 6


def test_recovery_without_a_claimed_dir_is_zero(tmp_path):
    assert B.recover_claimed(str(tmp_path), B.Bindings(str(tmp_path), SID), now=1.0) == 0


def test_recovery_holds_the_file_under_our_own_pid_with_a_fresh_mtime_while_applying(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    n = B.new_nonce()
    _claimed(tmp_path, {"event": "started", "task": TASK, "session": SID}, name=f"{n}.4242.json", mtime=1.0)
    seen = {}
    real = s.apply

    def spy(*a, **k):
        names = os.listdir(tmp_path / "claimed")
        seen["names"] = names
        seen["age"] = time.time() - os.lstat(tmp_path / "claimed" / names[0]).st_mtime
        return real(*a, **k)
    s.apply = spy
    assert B.recover_claimed(str(tmp_path), s, now=time.time()) == 1
    assert seen["names"] == [f"{n}.{os.getpid()}.json"] and seen["age"] < 5  # a concurrent recoverer skips it


def test_a_malformed_claim_is_consumed_and_the_claimed_name_carries_our_pid(tmp_path):
    d = tmp_path / "pending"
    d.mkdir(mode=0o700)
    n = B.new_nonce()
    (d / (n + ".json")).write_text(json.dumps({"event": "bogus", "task": TASK}))
    (d / (n + ".json")).chmod(0o600)
    assert B.claim_intent(str(tmp_path), n, SID) is None
    assert os.listdir(tmp_path / "claimed") == []  # not left for recovery to re-read forever
    n2 = B.write_intent(str(tmp_path), "started", TASK, "p")
    rec = B.claim_intent(str(tmp_path), n2)
    assert os.path.basename(rec["_claimed"]) == f"{n2}.{os.getpid()}.json"


def test_done_intent_tolerates_anything_that_is_not_a_removable_path(tmp_path):
    B.done_intent(None)
    B.done_intent(12)
    B.done_intent(str(tmp_path / "missing"))


def _store_with(tmp_path, mutate):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    d = json.loads(open(s.path).read())
    mutate(d)
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    return s


def _bind(d):
    return d["bindings"][0]


@pytest.mark.parametrize("mutate", [
    lambda d: _bind(d).pop("run_id"), lambda d: _bind(d).update(run_id=5), lambda d: _bind(d).pop("unbound_at"),
    lambda d: _bind(d).update(unbound_at="x"), lambda d: _bind(d).update(events=[1]),
    lambda d: _bind(d).update(events={}), lambda d: _bind(d).update(agent=7), lambda d: _bind(d).update(source=None),
    lambda d: _bind(d).update(nth="1"), lambda d: _bind(d).update(bound_at="1"), lambda d: _bind(d).update(task=1),
    lambda d: _bind(d).update(context=None), lambda d: d.update(seen=[]), lambda d: d.update(seen={"c": "x"}),
    lambda d: d.update(nth=[]), lambda d: d.update(nth={"main|t": "1"}), lambda d: d.update(bindings={}),
], ids=["no-run_id", "run_id-int", "no-unbound_at", "unbound_at-str", "events-nondict-item", "events-dict",
        "agent-int", "source-none", "nth-str", "bound_at-str", "task-int", "context-none", "seen-list",
        "seen-nondict-value", "nth-list", "nth-nonint-value", "bindings-dict"])
def test_every_malformed_store_shape_reads_empty_lock_free_and_is_moved_aside_by_a_lock_holder(tmp_path, mutate):
    s = _store_with(tmp_path, mutate)
    assert s.all() == [] and s.counts() == {} and s.run_for("main") is None
    assert not [p for p in os.listdir(s.dir) if ".corrupt-" in p]  # a reader never moves it
    s.apply("main", {"event": "started", "task": TASK2}, at=2.0)
    assert [b["task"] for b in s.all()] == [TASK2]
    assert len([p for p in os.listdir(s.dir) if ".corrupt-" in p]) == 1  # the writer did, keeping the evidence


def test_a_valid_store_with_extra_unknown_keys_and_old_files_without_seen_or_nth_still_loads(tmp_path):
    s = _store_with(tmp_path, lambda d: (d.pop("seen"), d.pop("nth"), d.update(future="x")))
    assert [b["task"] for b in s.all()] == [TASK] and s.counts() == {}
    s.apply("main", {"event": "completed", "task": TASK}, at=2.0)
    assert not [p for p in os.listdir(s.dir) if ".corrupt-" in p]


# ------------------------------------------------ _save: caps and trimming; _load: reset ownership
def _fat_store(tmp_path, monkeypatch, n_closed, *, first_open=False, cap=20000):
    monkeypatch.setattr(B, "MAX_STORE_BYTES", cap)
    s = B.Bindings(str(tmp_path), SID)
    for i in range(n_closed):
        t = f"t{i:03d}"
        s.apply("main", {"event": "started", "task": t, "agent": "a" * 150}, at=float(i), context_agent="a" * 150)
        if not (first_open and i == 0):
            s.apply("main", {"event": "completed", "task": t}, at=float(i) + 0.5)
    return s


def test_the_byte_cap_drops_the_oldest_closed_bindings_until_the_file_is_under_three_quarters_of_the_cap(tmp_path, monkeypatch):
    s = _fat_store(tmp_path, monkeypatch, 120)
    size = os.path.getsize(s.path)
    assert size <= 20000 * 3 // 4                      # never the full cap, never a truncated blob
    tasks = [b["task"] for b in s.all()]
    assert tasks and tasks[-1] == "t119" and tasks == sorted(tasks)   # the NEWEST survive, in order
    assert "t000" not in tasks and len(tasks) > 10                    # trimmed only as far as needed
    assert json.loads(open(s.path).read())["bindings"]                # still valid JSON


def test_the_byte_cap_never_drops_an_open_binding_and_does_not_spin_when_only_open_ones_remain(tmp_path, monkeypatch):
    s = _fat_store(tmp_path, monkeypatch, 120, first_open=True)       # the OLDEST binding stays open
    tasks = [b["task"] for b in s.all()]
    assert tasks[0] == "t000" and s.all()[0]["unbound_at"] is None
    # opens alone exceed the cap: _save must stop rather than spin or drop an open binding
    s2 = B.Bindings(str(tmp_path / "o"), SID)
    d = {"bindings": [], "seen": {}, "nth": {}}
    for i in range(30):
        s2._open_binding(d["bindings"], "main", f"o{i:02d}", float(i), "cli", "a" * 150, d)
    monkeypatch.setattr(B, "MAX_STORE_BYTES", 2000)
    s2._save(d)
    assert len(d["bindings"]) == 30 and os.path.getsize(s2.path) > 2000


def test_the_event_cap_keeps_the_newest_events_of_a_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "MAX_EVENTS_PER_BINDING", 5)
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=0.0)
    for i in range(1, 9):
        s.apply("main", {"event": "note", "task": TASK}, at=float(i))
    assert [e["at"] for e in s.all()[0]["events"]] == [4.0, 5.0, 6.0, 7.0, 8.0]
    s.apply("main", {"event": "completed", "task": TASK}, at=9.0)
    assert [e["at"] for e in s.all()[0]["events"]] == [5.0, 6.0, 7.0, 8.0, 9.0]


def test_more_open_bindings_than_the_cap_keep_every_open_one_and_drop_all_closed(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    for t in ("c1", "c2", "c3"):
        s.apply("main", {"event": "started", "task": t}, at=1.0)
        s.apply("main", {"event": "completed", "task": t}, at=2.0)
    for t in ("o1", "o2", "o3", "o4", "o5"):
        s.apply("main", {"event": "started", "task": t}, at=3.0)
    monkeypatch.setattr(B, "MAX_BINDINGS", 3)                        # now 5 open + 3 closed against a cap of 3
    s.apply("main", {"event": "note", "task": "o1"}, at=4.0)
    assert [b["task"] for b in s.all()] == ["o1", "o2", "o3", "o4", "o5"]
    monkeypatch.setattr(B, "MAX_BINDINGS", 4)                        # 4 slots: 3 open leave room for ONE closed
    s.apply("main", {"event": "completed", "task": "o1"}, at=5.0)
    s.apply("main", {"event": "completed", "task": "o2"}, at=6.0)
    assert [b["task"] for b in s.all()] == ["o2", "o3", "o4", "o5"]  # o1 (older closed) trimmed, o2 kept


def test_an_oversize_store_file_is_corrupt_not_loaded(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    d = json.loads(open(s.path).read())
    d["bindings"][0]["agent"] = "x" * (4 * 1024 * 1024 + 100)
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    assert s.all() == []


@pytest.mark.parametrize("op", ["apply", "adopt", "close_unadopted"])
def test_every_locked_writer_moves_a_corrupt_store_aside_even_when_it_has_nothing_to_write(tmp_path, op):
    s = B.Bindings(str(tmp_path), SID)
    with open(s.path, "w") as fh:
        fh.write("{ not json")
    os.chmod(s.path, 0o600)
    if op == "apply":
        s.apply("main", {"event": "note", "task": TASK}, at=1.0)       # a note opens nothing: nothing to save
    elif op == "adopt":
        s.adopt("cw", "w", at=1.0)
    else:
        assert s.close_unadopted(at=1.0) == 0
    aside = [p for p in os.listdir(s.dir) if ".corrupt-" in p]
    assert len(aside) == 1 and open(os.path.join(s.dir, aside[0])).read() == "{ not json"
    if op == "close_unadopted":
        assert not os.path.exists(s.path)                              # moved (renamed), not copied


# ------------------------------------------------ apply(): takeover scope, nth continuity, agent label
def test_an_explicit_bind_in_the_context_that_adopted_keeps_its_own_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    assert s.adopt("cw", "w", at=2.0)[0]["source"] == "adopted"
    (b,) = s.apply("cw", {"event": "bound", "task": TASK}, at=3.0)
    own = [x for x in s.all() if x["context"] == "cw"]
    assert own == [b] and b["unbound_at"] is None and b["nth"] == 1
    assert [e["event"] for e in b["events"]] == ["started", "bound"]      # no takeover of itself


def test_an_explicit_bind_never_takes_over_another_contexts_explicit_or_cli_binding(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "bound", "task": TASK}, at=1.0)                # explicit
    s.apply("c2", {"event": "started", "task": TASK}, at=2.0)              # cli, its own
    s.apply("c3", {"event": "bound", "task": TASK}, at=3.0)
    by = {b["context"]: b for b in s.all()}
    assert by["c1"]["unbound_at"] is None and by["c2"]["unbound_at"] is None and by["c3"]["unbound_at"] is None
    assert all(e["event"] != "taken-over-explicitly" for b in s.all() for e in b["events"])


def test_the_run_ordinal_continues_from_the_bindings_present_when_the_durable_counter_is_absent(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    for at in (1.0, 3.0):
        s.apply("main", {"event": "started", "task": TASK}, at=at)
        s.apply("main", {"event": "completed", "task": TASK}, at=at + 1)
    d = json.loads(open(s.path).read())
    d.pop("nth")                                                           # a store written before the counter
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    (b,) = s.apply("main", {"event": "started", "task": TASK}, at=9.0)
    assert b["nth"] == 3 and b["run_id"] == B.run_id(SID, "main", TASK, 3)
    assert s.counts() == {f"main|{TASK}": 3}


def test_an_explicit_bind_labels_the_binding_with_the_agent_it_names_not_the_contexts_type(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    (b,) = s.apply("cw", {"event": "bound", "task": TASK, "agent": "named"}, at=1.0, context_agent="ctype")
    assert b["agent"] == "named"
    (b2,) = s.apply("cw", {"event": "bound", "task": TASK2}, at=2.0, context_agent="ctype")
    assert b2["agent"] == "ctype"


# ------------------------------------------------ keeping events, adopt() guards, first-sighting record
def test_keeping_events_reach_every_open_binding_of_the_task_in_every_context(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("c1", {"event": "bound", "task": TASK}, at=1.0)
    s.apply("c2", {"event": "started", "task": TASK}, at=2.0)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=3.0, context_agent="sk-type")  # waiting
    s.apply("c3", {"event": "started", "task": TASK2}, at=3.5)                                         # other task
    touched = s.apply("c1", {"event": "blocked", "task": TASK}, at=4.0)
    assert sorted(b["context"] for b in touched) == [B.AWAITING, "c1", "c2"]
    for b in s.all():
        assert [e["event"] for e in b["events"]][-1] == ("blocked" if b["task"] == TASK else "started")
    assert s.apply("c9", {"event": "note", "task": "unknown"}, at=5.0) == []          # nothing to keep: no binding opened


@pytest.mark.parametrize("ctx", [B.MAIN, B.AWAITING, B.SESSION])
def test_adopt_is_never_for_the_reserved_contexts(tmp_path, ctx):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    assert s.adopt(ctx, "w", at=2.0) == []
    assert json.loads(open(s.path).read())["seen"] == {}                   # not even recorded as sighted
    assert [b["context"] for b in s.all()] == [B.AWAITING]


def test_a_context_that_was_already_sighted_returns_before_taking_the_lock(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    assert s.adopt("cw", "w", at=1.0) == []                                # sighted, nothing waiting
    import sys as _sys
    fsutil = _sys.modules["speckeeper.fsutil"]

    def boom(*a, **k):
        raise AssertionError("the fast path must not lock")
    monkeypatch.setattr(fsutil, "locked", boom)
    assert s.adopt("cw", "w", at=2.0) == []


def test_the_first_sighting_is_rechecked_under_the_lock_against_a_racing_duplicate(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    assert s.adopt("cw", "w", at=1.0) == []                                # first sighting: nothing waiting
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=2.0, context_agent="sk-type")
    real, calls = s._load, []

    def stale_fast_path(may_reset=False):                                  # the racer read the file before the first
        if not calls:                                                      # adopter wrote its sighting
            calls.append(1)
            return {"bindings": [], "seen": {}, "nth": {}}
        return real(may_reset=may_reset)
    s._load = stale_fast_path
    assert s.adopt("cw", "w", at=3.0) == []                                # it still must not adopt a later claim
    assert [b["context"] for b in s.all()] == [B.AWAITING]


def test_the_first_sighting_records_when_by_whom_and_under_which_parent(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.adopt("cw", "w", at=2.5, parent="cp")
    assert json.loads(open(s.path).read())["seen"] == {"cw": {"at": 2.5, "parent": "cp", "agent": "w", "start": True}}
    s.adopt("cn", None, at=3.5)                                            # no agent type: still sighted, parent main
    assert json.loads(open(s.path).read())["seen"]["cn"] == {"at": 3.5, "parent": "main", "agent": None, "start": True}


def test_a_claim_made_at_the_very_instant_of_the_sighting_is_adoptable(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=5.0, context_agent="sk-type")
    assert s.adopt("cw", "w", at=5.0)[0]["task"] == TASK                   # bound_at == at: made before, not after


def test_adopting_persists_the_run_ordinal_and_never_pairs_a_typeless_context_with_a_typeless_claim(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    s.adopt("cw", "w", at=2.0)
    assert s.counts() == {f"cw|{TASK}": 1, f"awaiting|{TASK}": 1}
    d = json.loads(open(s.path).read())                                    # a hand-made waiting claim with no agent
    d["bindings"].append(dict(d["bindings"][0], agent=None, task=TASK2, unbound_at=None, run_id=None, events=[]))
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    assert s.adopt("cn", None, at=3.0) == []


def test_the_unattributed_run_id_is_per_context_and_independent_of_the_tasks_bound(tmp_path):
    import uuid
    s = B.Bindings(str(tmp_path), SID)
    s.apply("cw", {"event": "started", "task": TASK}, at=1.0)
    s.apply("cw", {"event": "started", "task": TASK2}, at=2.0)
    want = str(uuid.uuid5(B.NS_SPECKEEPER, f"{SID}|cw|unattributed"))
    r = s.run_for("cw")
    assert r["attribution"] == "unattributed" and r["task"] is None and r["run_id"] == want
    assert r["run_id"] not in {b["run_id"] for b in s.all()}
    s.adopt("kid", None, at=3.0, parent="cw")                               # a child of a parent bound to two tasks
    k = s.run_for("kid")
    assert k["attribution"] == "unattributed" and k["task"] is None and k["parent_run_id"] is None
    assert k["run_id"] == str(uuid.uuid5(B.NS_SPECKEEPER, f"{SID}|kid|unattributed")) != want


def test_a_child_runs_id_is_its_own_and_names_the_parent_run(tmp_path):
    import uuid
    s = B.Bindings(str(tmp_path), SID)
    (p,) = s.apply("cp", {"event": "started", "task": TASK}, at=1.0)
    s.adopt("k1", None, at=2.0, parent="cp")
    s.adopt("k2", None, at=2.0, parent="cp")
    r1, r2 = s.run_for("k1"), s.run_for("k2")
    assert r1 == {"run_id": str(uuid.uuid5(B.NS_SPECKEEPER, f"{SID}|k1|{TASK}|child")), "task": TASK,
                  "parent_run_id": p["run_id"], "attribution": "child"}
    assert r2["run_id"] == str(uuid.uuid5(B.NS_SPECKEEPER, f"{SID}|k2|{TASK}|child")) != r1["run_id"] != p["run_id"]


def test_closed_bindings_never_attribute_usage(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("cw", {"event": "started", "task": TASK}, at=1.0)
    s.apply("cw", {"event": "completed", "task": TASK}, at=2.0)
    s.apply("cw", {"event": "started", "task": TASK2}, at=3.0)
    r = s.run_for("cw")
    assert r["attribution"] == "own" and r["task"] == TASK2                # one open, one closed: not "several"
    s.apply("cw", {"event": "completed", "task": TASK2}, at=4.0)
    assert s.run_for("cw") is None                                         # none open: nothing to attribute
    s.adopt("kid", None, at=5.0, parent="cw")
    assert s.run_for("kid") is None                                        # the parent's closed runs are not its own


def test_close_unadopted_only_closes_open_waiting_bindings_and_records_why(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")    # adopted below
    s.apply("sk", {"event": "started", "task": TASK2, "agent": "x"}, at=1.5, context_agent="sk-type")   # completed
    s.apply("sk", {"event": "started", "task": "t3", "agent": "y"}, at=1.6, context_agent="sk-type")    # stays waiting
    s.apply("c1", {"event": "started", "task": "t4"}, at=1.7)                                            # open, not waiting
    s.adopt("cw", "w", at=2.0)
    s.apply("sk", {"event": "completed", "task": TASK2}, at=2.5)
    before = {(b["context"], b["task"]): json.loads(json.dumps(b)) for b in s.all() if b["task"] != "t3"}
    assert s.close_unadopted(at=9.0) == 1
    by = {(b["context"], b["task"]): b for b in s.all()}
    w = by[(B.AWAITING, "t3")]
    assert (w["unbound_at"], w["source"]) == (9.0, "unadopted") and w["events"][-1] == {"event": "unadopted", "at": 9.0}
    assert {k: v for k, v in by.items() if k != (B.AWAITING, "t3")} == before    # nothing else touched
    assert by[(B.AWAITING, TASK)]["source"] == "cli" and by[(B.AWAITING, TASK2)]["source"] == "cli"
    assert by[("c1", "t4")]["unbound_at"] is None
    assert s.close_unadopted(at=10.0) == 0


# ------------------------------------------------ sweep_orphans: GC boundary, time budget, name filter, lost race
def _pending(tmp_path, rec, *, name=None, mtime=None):
    d = tmp_path / "pending"
    d.mkdir(mode=0o700, exist_ok=True)
    p = d / (name or (B.new_nonce() + ".json"))
    p.write_text(json.dumps(rec))
    p.chmod(0o600)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_the_sweep_collects_another_sessions_intent_only_once_it_is_over_a_day_old(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    rec = {"event": "started", "task": TASK, "session": "other"}
    edge = _pending(tmp_path, rec, mtime=1000.0)
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1000.0 + 86400.0) == 0 and edge.exists()
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1000.0 + 86401.0) == 0 and not edge.exists()
    young = _pending(tmp_path, rec, mtime=1000.0)
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1000.0 + 50000.0) == 0 and young.exists()


def test_the_sweep_ignores_files_that_are_not_nonce_json_even_when_old_and_foreign(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    foreign = {"event": "started", "task": TASK, "session": "other"}
    keep = [_pending(tmp_path, foreign, name="notanonce.json", mtime=1.0),
            _pending(tmp_path, foreign, name=B.new_nonce() + ".txt", mtime=1.0),
            _pending(tmp_path, foreign, name=B.new_nonce() + ".json.tmp", mtime=1.0)]
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1e7) == 0
    assert all(p.exists() for p in keep)


def test_the_sweep_stops_at_its_time_budget_and_leaves_the_rest_for_the_next_one(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    for _ in range(10):
        _pending(tmp_path, {"event": "started", "task": TASK, "session": SID}, mtime=1.0)
    ticks = iter(range(100))
    with monkeypatch.context() as m:
        m.setattr(B.time, "monotonic", lambda: float(next(ticks)))
        assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1e6, budget_seconds=3.5) == 3
    assert len(os.listdir(tmp_path / "pending")) == 7
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1e6, budget_seconds=-1) == 0   # budget already spent
    assert len(os.listdir(tmp_path / "pending")) == 7
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1e6) == 7                      # default budget: all


def test_the_sweep_skips_an_intent_another_hook_claimed_first(tmp_path, monkeypatch):
    s = B.Bindings(str(tmp_path), SID)
    _pending(tmp_path, {"event": "started", "task": TASK, "session": SID}, mtime=1.0)
    monkeypatch.setattr(B, "claim_intent", lambda *a, **k: None)             # lost the rename race
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1e6) == 0 and s.all() == []


# ------------------------------------------------ pinned limits, the sweep's defaults, the Stop/SessionEnd split
def test_the_documented_limits_are_the_ones_in_force():
    assert (B.ORPHAN_AFTER_SECONDS, B.STOP_ORPHAN_AFTER_SECONDS) == (60.0, 600.0)
    assert (B.MAX_BINDINGS, B.MAX_EVENTS_PER_BINDING, B.MAX_STORE_BYTES) == (2000, 200, 4 * 1024 * 1024)


def test_a_store_just_under_four_mebibytes_still_loads(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=1.0)
    d = json.loads(open(s.path).read())
    d["bindings"][0]["agent"] = "x" * (3 * 1024 * 1024 + 512 * 1024)
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    assert [b["task"] for b in s.all()] == [TASK]


def test_two_hundred_and_one_events_keep_two_hundred_and_two_thousand_and_one_bindings_keep_two_thousand(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    s.apply("main", {"event": "started", "task": TASK}, at=0.0)
    for i in range(1, 201):
        s.apply("main", {"event": "note", "task": TASK}, at=float(i))
    evs = s.all()[0]["events"]
    assert len(evs) == 200 and evs[0]["at"] == 1.0 and evs[-1]["at"] == 200.0
    d = {"bindings": [], "seen": {}, "nth": {}}
    for i in range(2001):
        b = s._open_binding(d["bindings"], "main", f"x{i}", float(i), "cli", None, d)
        b["unbound_at"] = float(i)
    s._save(d)
    got = json.loads(open(s.path).read())["bindings"]
    assert len(got) == 2000 and got[0]["task"] == "x1" and got[-1]["task"] == "x2000"


def test_the_sweep_defaults_to_the_session_end_age(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    rec = {"event": "started", "task": TASK, "session": SID}
    young, old = _pending(tmp_path, rec, mtime=1000.0 - 59.0), _pending(tmp_path, rec, mtime=1000.0 - 61.0)
    assert B.sweep_orphans(str(tmp_path), s, now=1000.0) == 1
    assert young.exists() and not old.exists()


def test_a_swept_intent_leaves_no_claimed_residue(tmp_path):
    s = B.Bindings(str(tmp_path), SID)
    _pending(tmp_path, {"event": "started", "task": TASK, "session": SID}, mtime=1.0)
    assert B.sweep_orphans(str(tmp_path), s, older_than=60, now=1e6) == 1
    assert os.listdir(tmp_path / "claimed") == []


def test_stop_sweeps_after_ten_minutes_and_session_end_after_one(tmp_path, monkeypatch):
    import time as _t
    hooks = load_speckeeper("hooks")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    rec = {"event": "started", "task": TASK, "session": SID}
    now = _t.time()
    young_stop = _pending(tmp_path, rec, mtime=now - 590)
    hooks.on_stop({"session_id": SID, "hook_event_name": "Stop"}, None)
    assert young_stop.exists() and B.Bindings(str(tmp_path), SID).all() == []        # 590 s < the Stop age
    old_stop = _pending(tmp_path, rec, mtime=now - 610)
    hooks.on_stop({"session_id": SID, "hook_event_name": "Stop"}, None)
    assert not old_stop.exists() and young_stop.exists()                              # 610 s > it
    assert [b["source"] for b in B.Bindings(str(tmp_path), SID).all()] == ["orphaned"]
    young_end = _pending(tmp_path, rec, mtime=now - 50)
    hooks.on_stop({"session_id": SID, "hook_event_name": "SessionEnd"}, None)
    assert young_end.exists() and not young_stop.exists()                             # 590 s > 60 s: swept at the end
    hooks.on_stop({"session_id": SID, "hook_event_name": "SessionEnd"}, None)
    assert young_end.exists()                                                         # 50 s < the SessionEnd age


def test_an_invalid_agent_env_names_no_context_agent(tmp_path, monkeypatch):
    hooks = load_speckeeper("hooks")
    monkeypatch.delenv("AGENT_USERNAME", raising=False)
    for bad in ("has space", "-lead", "a/b", "x" * 201, ""):
        monkeypatch.setenv("SPECKEEPER_AGENT", bad)
        assert hooks._context_agent(B, {}, B.MAIN) is None
    monkeypatch.setenv("SPECKEEPER_AGENT", "ok.agent:1@x-y_z")
    assert hooks._context_agent(B, {}, B.MAIN) == "ok.agent:1@x-y_z"


# ------------------------------------------------ hooks called in-process: session scoping and residue
def _post(sid, *nonces, **extra):
    out = "".join(f"speckeeper-event: {n}\n" for n in nonces)
    return dict({"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_response": {"stdout": out, "stderr": ""}}, **extra)


def test_a_post_tool_use_binds_removes_the_claimed_copy_and_survives_a_nonce_nobody_wrote(tmp_path, monkeypatch):
    hooks = load_speckeeper("hooks")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    monkeypatch.delenv("SPECKEEPER_AGENT", raising=False)
    monkeypatch.delenv("AGENT_USERNAME", raising=False)
    n = B.write_intent(str(tmp_path), "started", TASK, "p")
    hooks.on_post_tool_use(_post(SID, "0" * 32, n), None)                   # the first nonce has no intent: skipped
    assert [b["task"] for b in B.Bindings(str(tmp_path), SID).all()] == [TASK]
    assert os.listdir(tmp_path / "claimed") == [] and os.listdir(tmp_path / "pending") == []


def test_a_post_tool_use_never_consumes_or_binds_another_sessions_intent(tmp_path, monkeypatch):
    hooks = load_speckeeper("hooks")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", "other-session")
    n = B.write_intent(str(tmp_path), "started", TASK, "p")
    hooks.on_post_tool_use(_post(SID, n), None)
    assert os.listdir(tmp_path / "pending") == [n + ".json"]
    assert B.Bindings(str(tmp_path), SID).all() == []
    # defence in depth: even if the claim step handed one over, a foreign record is never applied
    foreign = {"event": "started", "task": TASK, "session": "other-session", "_claimed": None}
    monkeypatch.setattr(B, "claim_intent", lambda *a, **k: dict(foreign))
    hooks.on_post_tool_use(_post(SID, n), None)
    assert B.Bindings(str(tmp_path), SID).all() == []


@pytest.mark.parametrize("hook", ["on_post_tool_use", "on_subagent_start", "on_stop"])
def test_a_hook_without_a_valid_session_id_touches_nothing(tmp_path, monkeypatch, hook):
    hooks = load_speckeeper("hooks")
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    n = B.write_intent(str(tmp_path), "started", TASK, "p")
    os.utime(tmp_path / "pending" / (n + ".json"), (1.0, 1.0))
    for sid in (None, "../x", 5):
        payload = dict(_post(sid, n), agent_id="a1", agent_type="w", hook_event_name="SessionEnd")
        getattr(hooks, hook)(payload, None)
    assert os.listdir(tmp_path / "pending") == [n + ".json"]
    assert not (tmp_path / "bindings").exists() or os.listdir(tmp_path / "bindings") == []


# ------------------------------------------------ Stop vs SessionEnd, recovery at Stop, SPECKEEPER_TASK guard
def _hook_env(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("SPECKEEPER_SESSION_ID", SID)
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    for k in ("SPECKEEPER_AGENT", "AGENT_USERNAME", "SPECKEEPER_TASK"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return load_speckeeper("hooks")


def test_only_session_end_closes_the_unadopted_and_a_nameless_stop_is_a_stop(tmp_path, monkeypatch):
    hooks = _hook_env(tmp_path, monkeypatch)
    s = B.Bindings(str(tmp_path), SID)
    s.apply("sk", {"event": "started", "task": TASK, "agent": "w"}, at=1.0, context_agent="sk-type")
    hooks.on_stop({"session_id": SID, "hook_event_name": "Stop"}, None)
    hooks.on_stop({"session_id": SID}, None)
    assert s.all()[0]["unbound_at"] is None                                  # still waiting for its worker
    hooks.on_stop({"session_id": SID, "hook_event_name": "SessionEnd"}, None)
    (b,) = s.all()
    assert b["unbound_at"] is not None and b["source"] == "unadopted"


def test_a_stop_hook_recovers_this_sessions_claimed_leftovers(tmp_path, monkeypatch):
    import time as _t
    hooks = _hook_env(tmp_path, monkeypatch)
    n = B.write_intent(str(tmp_path), "started", TASK, "p")
    rec = B.claim_intent(str(tmp_path), n, SID)                             # the hook died right here
    os.utime(rec["_claimed"], (_t.time() - 60, _t.time() - 60))
    hooks.on_stop({"session_id": SID, "hook_event_name": "Stop"}, None)
    (b,) = B.Bindings(str(tmp_path), SID).all()
    assert b["source"] == "recovered" and os.listdir(tmp_path / "claimed") == []


def test_speckeeper_task_binds_main_once_as_explicit_and_only_for_an_id_shaped_task(tmp_path, monkeypatch):
    hooks = _hook_env(tmp_path, monkeypatch, SPECKEEPER_TASK=TASK)
    hooks.on_session_start_all({"session_id": SID}, None)
    (b,) = B.Bindings(str(tmp_path), SID).all()
    assert (b["context"], b["task"], b["source"], b["events"][0]["event"]) == (B.MAIN, TASK, "explicit", "bound")
    for bad in ("../x", "a b", "x" * 200, "-x"):
        monkeypatch.setenv("SPECKEEPER_TASK", bad)
        hooks.on_session_start_all({"session_id": SID}, None)
    assert [x["task"] for x in B.Bindings(str(tmp_path), SID).all()] == [TASK]


def test_speckeeper_task_is_judged_per_context_and_per_task_not_by_any_binding(tmp_path, monkeypatch):
    hooks = _hook_env(tmp_path, monkeypatch, SPECKEEPER_TASK=TASK)
    s = B.Bindings(str(tmp_path), SID)
    s.apply("cw", {"event": "started", "task": TASK}, at=1.0)                # another context's binding of the task
    s.apply(B.MAIN, {"event": "started", "task": TASK2}, at=2.0)             # main's binding of another task
    hooks.on_session_start_all({"session_id": SID}, None)
    assert sorted((b["context"], b["task"]) for b in s.all()) == sorted(
        [("cw", TASK), (B.MAIN, TASK2), (B.MAIN, TASK)])


def test_speckeeper_task_stays_unopened_for_a_legacy_store_that_has_the_binding_but_no_counter(tmp_path, monkeypatch):
    hooks = _hook_env(tmp_path, monkeypatch, SPECKEEPER_TASK=TASK)
    s = B.Bindings(str(tmp_path), SID)
    s.apply(B.MAIN, {"event": "started", "task": TASK}, at=1.0)
    s.apply(B.MAIN, {"event": "completed", "task": TASK}, at=2.0)
    d = json.loads(open(s.path).read())
    d.pop("nth")
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    assert s.counts() == {}
    hooks.on_session_start_all({"session_id": SID}, None)
    assert len(s.all()) == 1 and s.all()[0]["unbound_at"] is not None


def test_speckeeper_task_stays_unopened_when_the_binding_was_trimmed_but_the_counter_remembers(tmp_path, monkeypatch):
    hooks = _hook_env(tmp_path, monkeypatch, SPECKEEPER_TASK=TASK)
    s = B.Bindings(str(tmp_path), SID)
    s.apply(B.MAIN, {"event": "started", "task": TASK}, at=1.0)
    s.apply(B.MAIN, {"event": "completed", "task": TASK}, at=2.0)
    d = json.loads(open(s.path).read())
    d["bindings"] = []                                                       # trimmed away; nth kept
    with open(s.path, "w") as fh:
        json.dump(d, fh)
    hooks.on_session_start_all({"session_id": SID}, None)
    assert s.all() == [] and s.counts() == {f"main|{TASK}": 1}
