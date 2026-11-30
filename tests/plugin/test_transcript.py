"""CCPLUGIN-3: the offline transcript parser (plugins/spec-keeper/lib/speckeeper/transcript.py).

Runs against the synthetic CCPLUGIN-2 fixtures (tests/plugin/fixtures/transcripts) and small transcripts built in
tmp_path. No database, no network, no real transcript.
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone

import pytest

from tests.plugin import FIXTURES, load_speckeeper

T = load_speckeeper("transcript")
TRANS = FIXTURES / "transcripts"
SID = "00000000-0000-4000-8000-00000000a001"
FORK = "00000000-0000-4000-8000-00000000a002"
TORN = "00000000-0000-4000-8000-00000000a003"
MAIN = TRANS / f"{SID}.jsonl"
P6 = "00000000-0000-4000-8000-0000000000c6"
SUB = TRANS / SID / "subagents" / "agent-a0f0f0f0f0f0f0f01.jsonl"
FORK_PATH = TRANS / f"{FORK}.jsonl"


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _parse(*paths, **kw):
    st = T.TranscriptState()
    for p in paths:
        st.consume_all(str(p))
    return st, st.summarize(**kw)


# ------------------------------------------------------------------ usage dedupe (L1 acceptance)
def test_message_split_across_rows_is_counted_once():
    st, s = _parse(MAIN)
    opus = s["usage"]["claude-opus-5-5"]
    # 4 unique opus messages written as 3+2+1+2 = 8 rows; each row repeats the same usage.
    assert opus["api_calls"] == 4
    assert opus["output"] == 400 + 120 + 60 + 300
    assert opus["cache_read"] == 11000 + 23000 + 23500 + 24000
    # A naive per-row sum over-counts; the parser must not.
    naive = 0
    for line in MAIN.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("type") == "assistant" and row["message"]["model"] == "claude-opus-5-5":
            naive += row["message"]["usage"]["output_tokens"]
    assert naive > opus["output"]
    assert naive == 400 * 3 + 120 * 2 + 60 + 300 * 2


def test_last_row_of_a_message_wins(tmp_path):
    f = tmp_path / "t.jsonl"
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z", out=10), _asst("m1", "2026-11-21T10:00:01.000Z", out=25)]
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    _, s = _parse(f)
    assert s["usage"]["claude-opus-5-5"]["output"] == 25 and s["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_per_model_breakdown_fields_and_subagent_transcript():
    _, s = _parse(MAIN, SUB)
    haiku = s["usage"]["claude-haiku-5-5"]
    # main: one refusal message (5 out); subagent: two messages (200 + 30 out), one split across 3 rows
    assert haiku["api_calls"] == 3 and haiku["output"] == 235 and haiku["thinking"] == 50
    assert haiku["cache_write_1h"] == 9000 and haiku["cache_read"] == 24100 + 9000
    opus = s["usage"]["claude-opus-5-5"]
    assert opus["thinking"] == 240 and opus["thinking"] <= opus["output"]  # thinking is a SUBSET of output
    assert opus["cache_write_5m"] == 500 and opus["cache_write_1h"] == 12800
    assert opus["web_search_requests"] == 1 and opus["web_fetch_requests"] == 0
    assert opus["tiers"] == {"standard": 4} and opus["speeds"] == {"standard": 4}
    assert set(opus) == set(T.USAGE_FIELDS) | {"api_calls", "tiers", "speeds"}


def test_tiers_and_speeds_are_counted_per_message(tmp_path):
    f = tmp_path / "t.jsonl"
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m2", "2026-11-21T10:00:01.000Z"),
            _asst("m2", "2026-11-21T10:00:01.500Z")]
    rows[0]["message"]["usage"].update(speed="fast", service_tier="priority")
    rows[1]["message"]["usage"].update(speed="standard", service_tier="standard")
    rows[2]["message"]["usage"].update(speed="standard", service_tier="standard")
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    _, s = _parse(f)
    u = s["usage"]["claude-opus-5-5"]
    assert u["speeds"] == {"fast": 1, "standard": 1} and u["tiers"] == {"priority": 1, "standard": 1}


def test_api_error_rows_are_counted_as_errors_never_as_usage():
    _, s = _parse(MAIN)
    assert "<synthetic>" not in s["usage"]
    assert s["errors"]["api_errors"] == 1 and s["errors"]["api_errors_by_code"] == {"rate_limit": 1}
    assert s["errors"]["refusals"] == 1


def test_fork_replay_is_counted_once_across_files_and_excluded_by_window():
    st, both = _parse(MAIN, FORK_PATH)
    _, main_only = _parse(MAIN)
    # Same message ids in both files: only the fork's one NEW message is added.
    assert both["usage"]["claude-opus-5-5"]["api_calls"] == main_only["usage"]["claude-opus-5-5"]["api_calls"] + 1
    # A fork's own run (its own state, windowed from its bound time) sees only the new message.
    fork_state = T.TranscriptState()
    fork_state.consume_all(str(FORK_PATH))
    s = fork_state.summarize(since=_epoch("2026-11-21T11:00:00.000Z"))
    assert s["usage"] == {"claude-opus-5-5": s["usage"]["claude-opus-5-5"]}
    assert s["usage"]["claude-opus-5-5"]["api_calls"] == 1 and s["human"]["prompt_count"] == 0


# ------------------------------------------------------------------------ human prompts and errors
def test_only_origin_human_non_meta_rows_are_human_prompts():
    _, s = _parse(MAIN)
    # Present in the fixture but NOT human: the headless sdk prompt (no origin), a meta row, a task-notification,
    # a peer row, a compact summary and an interrupt marker.
    assert s["human"]["prompt_count"] == 1
    assert s["human"]["prompt_ids"] == ["00000000-0000-4000-8000-0000000000b3"]


def test_task_notification_and_peer_rows_are_not_human(tmp_path):
    f = tmp_path / "t.jsonl"
    rows = [
        _user("u1", "2026-11-21T10:00:00.000Z", origin={"kind": "task-notification"}, promptId="p1"),
        _user("u2", "2026-11-21T10:00:01.000Z", origin={"kind": "peer"}, promptId="p2"),
        _user("u3", "2026-11-21T10:00:02.000Z", origin={"kind": "coordinator"}, promptId="p3"),
        _user("u4", "2026-11-21T10:00:03.000Z", origin={"kind": "human"}, isMeta=True, promptId="p4"),
        _user("u5", "2026-11-21T10:00:04.000Z", promptSource="sdk", promptId="p5"),
        _user("u6", "2026-11-21T10:00:05.000Z", origin={"kind": "human"}, promptId=P6),
        _user("u7", "2026-11-21T10:00:06.000Z", origin={"kind": "human"}, promptId=P6),  # same prompt, 2nd row
    ]
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    _, s = _parse(f)
    assert s["human"]["prompt_count"] == 1 and s["human"]["prompt_ids"] == [P6]


def test_interrupts_denials_and_tool_errors_are_counted_separately():
    _, s = _parse(MAIN, SUB)
    assert s["human"]["interrupts"] == 1
    assert s["human"]["tool_denials"] == 1 and s["human"]["tool_denials_by_kind"] == {"user-rejected": 1}
    # main: one real Bash error (the denied call's is_error does NOT count); subagent: one Bash error
    assert s["errors"]["tool_errors"] == {"Bash": 2}


def test_tool_error_before_its_tool_use_is_resolved_later(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text(json.dumps(_user("u1", "2026-11-21T10:00:01.000Z", content=[
        {"type": "tool_result", "tool_use_id": "toolu_fixture_0099", "is_error": True, "content": "x"}])) + "\n")
    b.write_text(json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_fixture_0099", "Edit"))) + "\n")
    st = T.TranscriptState()
    st.consume_all(str(a))
    assert st.summarize()["errors"]["tool_errors"] == {"unknown": 1}
    st.consume_all(str(b))
    assert st.summarize()["errors"]["tool_errors"] == {"Edit": 1}


# ----------------------------------------------------------------------------------- active time
def test_active_time_subtracts_human_wait_and_idle_gaps(tmp_path):
    f = tmp_path / "t.jsonl"
    rows = [
        _asst("m1", "2026-11-21T10:00:00.000Z"),
        _asst("m2", "2026-11-21T10:01:00.000Z"),       # +60 s active
        _asst("m3", "2026-11-21T10:11:00.000Z"),       # +600 s gap > 5 min, no human prompt: idle
        _asst("m4", "2026-11-21T10:12:00.000Z"),       # +60 s active
        _user("u1", "2026-11-21T10:15:00.000Z", origin={"kind": "human"}, promptId="p1"),  # 180 s human wait
        _asst("m5", "2026-11-21T10:16:00.000Z"),       # +60 s active
    ]
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    _, s = _parse(f)
    assert s["wall_seconds"] == 960
    assert s["idle_seconds"] == 600 and s["human_wait_seconds"] == 180 and s["active_seconds"] == 180
    assert s["active_seconds"] + s["idle_seconds"] + s["human_wait_seconds"] == s["wall_seconds"]


def test_active_time_on_the_fixture_session():
    _, s = _parse(MAIN)
    # The correction at 10:10:00 follows the last activity at 10:00:17: 583 s of human wait.
    assert s["human_wait_seconds"] == 583 and s["idle_seconds"] == 0
    assert s["active_seconds"] == s["wall_seconds"] - 583


def test_parallel_files_do_not_double_count_time(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text("".join(json.dumps(_asst(f"a{i}", f"2026-11-21T10:0{i}:00.000Z")) + "\n" for i in range(4)))
    b.write_text("".join(json.dumps(_asst(f"b{i}", f"2026-11-21T10:0{i}:30.000Z")) + "\n" for i in range(3)))
    _, s = _parse(a, b)
    assert s["wall_seconds"] == 180 and s["active_seconds"] == 180


def test_window_filters_usage_prompts_and_time():
    st = T.TranscriptState()
    st.consume_all(str(MAIN))
    s = st.summarize(since=_epoch("2026-11-21T10:05:00.000Z"))
    assert s["usage"]["claude-opus-5-5"]["api_calls"] == 1  # only msg_fixture_0004 is after the bind
    assert s["human"]["prompt_count"] == 1 and s["human"]["interrupts"] == 0 and s["errors"]["tool_errors"] == {}
    s2 = st.summarize(until=_epoch("2026-11-21T10:05:00.000Z"))
    assert s2["human"]["prompt_count"] == 0 and s2["usage"]["claude-opus-5-5"]["api_calls"] == 3


# -------------------------------------------------------------------------- incremental reading
def test_incremental_small_budget_equals_one_shot():
    one = _parse(MAIN)[1]
    st = T.TranscriptState()
    calls = 0
    while not st.consume(str(MAIN), max_bytes=700):
        calls += 1
    assert calls > 3
    many = st.summarize()
    one.pop("counters"), many.pop("counters")
    assert many == one


def test_torn_last_line_is_never_consumed_until_complete(tmp_path):
    f = tmp_path / "torn.jsonl"
    shutil.copy(TRANS / f"{TORN}.jsonl", f)
    st = T.TranscriptState()
    st.consume_all(str(f))
    raw = f.read_bytes()
    assert st.offsets[str(f)] == raw.rfind(b"\n") + 1 < len(raw)
    assert st.counters["bad_lines"] == 0
    # Claude Code finishes writing the line: the next call picks it up.
    lines = (TRANS / f"{SID}.jsonl").read_text(encoding="utf-8").splitlines()
    last_complete = raw[: raw.rfind(b"\n") + 1]
    torn_row = json.loads(json.dumps(json.loads(lines[0])))
    f.write_bytes(last_complete + json.dumps(dict(torn_row, uuid="00000000-0000-4000-8000-fa00000000aa")).encode() + b"\n")
    st.consume_all(str(f))
    assert st.offsets[str(f)] == f.stat().st_size


def test_state_round_trips_through_json_and_resumes():
    st = T.TranscriptState()
    st.consume(str(MAIN), max_bytes=2000)
    restored = T.TranscriptState.from_json(st.to_json())
    restored.consume_all(str(MAIN))
    a, b = restored.summarize(), _parse(MAIN)[1]
    a.pop("counters"), b.pop("counters")
    assert a == b


def test_corrupt_or_foreign_state_starts_fresh():
    for bad in ("", "not json", "[]", json.dumps({"v": 999, "offsets": {"x": 5}})):
        st = T.TranscriptState.from_json(bad)
        assert st.offsets == {} and st.messages == {}


def test_rewritten_shorter_file_is_reread_without_double_counting(tmp_path):
    f = tmp_path / "t.jsonl"
    shutil.copy(MAIN, f)
    st = T.TranscriptState()
    st.consume_all(str(f))
    before = st.summarize()["usage"]
    f.write_text("\n".join(f.read_text(encoding="utf-8").splitlines()[:5]) + "\n")
    st.consume_all(str(f))
    assert st.counters["resets"] == 1 and st.summarize()["usage"] == before


def test_missing_file_is_a_no_op():
    st = T.TranscriptState()
    assert st.consume("/fixture/does-not-exist.jsonl") is True and st.offsets == {}


def test_bulky_rows_are_skipped_without_decoding(tmp_path):
    f = tmp_path / "t.jsonl"
    blob = {"type": "api-request", "payload": "x" * 50000}
    f.write_text(json.dumps(blob, separators=(",", ":")) + "\n" + json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")
    st, s = _parse(f)
    assert st.counters["skipped_rows"] == 1 and s["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_a_single_line_longer_than_the_budget_still_progresses(tmp_path):
    f = tmp_path / "t.jsonl"
    big = _asst("m1", "2026-11-21T10:00:00.000Z")
    big["message"]["content"] = [{"type": "text", "text": "y" * 5000}]
    f.write_text(json.dumps(big) + "\n" + json.dumps(_asst("m2", "2026-11-21T10:00:01.000Z")) + "\n")
    st = T.TranscriptState()
    for _ in range(10):
        if st.consume(str(f), max_bytes=100):
            break
    assert st.summarize()["usage"]["claude-opus-5-5"]["api_calls"] == 2


# ---------------------------------------------------------------------- tolerance and privacy
def test_unknown_rows_keys_and_garbage_are_tolerated(tmp_path):
    f = tmp_path / "t.jsonl"
    row = _asst("m1", "2026-11-21T10:00:00.000Z")
    row["message"]["usage"]["future_usage_counter"] = 7
    row["brandNewTopLevelKey"] = {"x": 1}
    f.write_text("not json\n[1,2]\n" + json.dumps({"type": "a-new-row-kind"}) + "\n" + json.dumps(row) + "\n")
    st, s = _parse(f)
    assert st.counters["bad_lines"] == 2
    assert s["unknown_usage_keys"] == ["future_usage_counter"]
    assert s["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_reports_the_claude_code_version_and_parser_version():
    _, s = _parse(MAIN)
    assert s["cc_version"] == "2.1.329" and s["parser_version"] == T.PARSER_VERSION


def test_summary_and_state_carry_no_text():
    st, s = _parse(MAIN, SUB, FORK_PATH)
    blob = json.dumps(s) + st.to_json()
    assert "<synthetic" not in blob and "/fixture/project" not in json.dumps(s)
    assert "[Request interrupted" not in blob and "SPKERR" not in blob


def test_subagent_discovery_and_meta_are_minimal():
    paths = T.subagent_transcripts(str(MAIN))
    assert [p.rsplit("/", 1)[-1] for p in paths] == ["agent-a0f0f0f0f0f0f0f01.jsonl"]
    meta = T.read_subagent_meta(paths[0])
    assert meta == {"agentType": "general-purpose", "toolUseId": "toolu_fixture_0004", "spawnDepth": 1,
                    "finished": True}
    assert T.subagent_transcripts("/fixture/none.jsonl") == [] and T.read_subagent_meta("/fixture/none.jsonl") == {}


# ----------------------------------------------------------------- gate fixes (reviewer P2s)
def _write(tmp_path, rows, name="t.jsonl"):
    f = tmp_path / name
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return f


def test_time_identity_holds_exactly_on_the_reported_integers(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.100Z"), _asst("m2", "2026-11-21T10:00:00.800Z"),
            _user("u1", "2026-11-21T10:00:01.400Z", origin={"kind": "human"}, promptId="p1")]
    _, s = _parse(_write(tmp_path, rows))
    assert s["active_seconds"] + s["human_wait_seconds"] + s["idle_seconds"] == s["wall_seconds"]
    assert s["started_at"] == "2026-11-21T10:00:00.100Z" and s["last_activity_at"] == "2026-11-21T10:00:01.400Z"


def test_far_earlier_out_of_order_row_is_not_active_time(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m0", "2026-11-21T09:00:00.000Z"),
            _asst("m2", "2026-11-21T10:00:10.000Z")]
    _, s = _parse(_write(tmp_path, rows))
    assert s["wall_seconds"] == 10 and s["active_seconds"] == 10


def test_timestampless_or_usageless_last_row_keeps_the_message(tmp_path):
    first = _asst("m1", "2026-11-21T10:00:00.000Z", out=50)
    no_ts = json.loads(json.dumps(first)); no_ts.pop("timestamp")
    no_usage = json.loads(json.dumps(first)); no_usage["message"].pop("usage")
    st, _ = _parse(_write(tmp_path, [first, no_ts, no_usage]))
    s = st.summarize(since=_epoch("2026-11-21T09:00:00.000Z"))
    assert s["usage"]["claude-opus-5-5"]["output"] == 50 and s["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_inner_corruption_in_saved_state_starts_fresh():
    st = T.TranscriptState.from_json(json.dumps({"v": T.PARSER_VERSION, "messages": {"x": [1]}, "offsets": {"a": 3}}))
    assert st.messages == {} and st.offsets == {}


def test_a_prompt_exactly_at_since_is_not_a_correction(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"),
            _user("u1", "2026-11-21T10:00:05.000Z", origin={"kind": "human"}, promptId="p1"),
            _user("u2", "2026-11-21T10:00:06.000Z", origin={"kind": "human"}, promptId=P6)]
    st, _ = _parse(_write(tmp_path, rows))
    s = st.summarize(since=_epoch("2026-11-21T10:00:05.000Z"))
    assert s["human"]["prompt_ids"] == [P6]


def test_free_text_never_rides_out_in_a_label_or_id(tmp_path):
    row = _asst("m1", "2026-11-21T10:00:00.000Z", model="please fix the login bug", tool=("toolu_x1", "rm -rf the repo"))
    row["version"] = "2.1.329 secret note"
    err = _user("u1", "2026-11-21T10:00:01.000Z", content=[
        {"type": "tool_result", "tool_use_id": "toolu_x1", "is_error": True, "content": "x"}])
    bad_pid = _user("u2", "2026-11-21T10:00:02.000Z", origin={"kind": "human"}, promptId="a prompt id with spaces")
    st, s = _parse(_write(tmp_path, [row, err, bad_pid]))
    assert set(s["usage"]) == {"other"} and s["errors"]["tool_errors"] == {"other": 1}
    # The odd promptId falls back to the row uuid ("u2"): COUNTED, but not uuid-shaped, so never listed.
    assert s["cc_version"] is None and s["human"]["prompt_count"] == 1 and s["human"]["prompt_ids"] == []
    assert "login" not in json.dumps(s) + st.to_json() and "rm -rf" not in st.to_json()


def test_tool_names_are_pruned_once_the_result_arrives():
    st, _ = _parse(MAIN, SUB)
    assert st.tool_names == {}


@pytest.mark.parametrize("bad", [{"counters": {}}, {"offsets": {"/fixture/x.jsonl": "3"}},
                                 {"human": {"p1": "x"}}, {"messages": {"m": [None, "m", {}, "s", "s", False]}},
                                 {"activity": {"f": [[1, True]]}}, {"tool_errors": {"t": [None]}},
                                 {"activity": {"p": [[1e20, False, 1e20]]}}, {"human": {"p": -5}},
                                 {"messages": {"m": [1e30, "m", [0] * 8, "s", "s", False]}}])
def test_any_malformed_saved_state_restores_fresh_and_keeps_working(bad, tmp_path):
    st = T.TranscriptState.from_json(json.dumps({"v": T.PARSER_VERSION, **bad}))
    assert st.messages == {} and st.offsets == {} and st.human == {}
    st.consume_all(str(MAIN))
    assert st.summarize(since=0.0)["usage"]


def test_a_replayed_error_result_is_counted_once(tmp_path):
    a = _write(tmp_path, [_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_r1", "Bash")),
                          _user("u1", "2026-11-21T10:00:01.000Z", content=[
                              {"type": "tool_result", "tool_use_id": "toolu_r1", "is_error": True, "content": "x"}])],
               "a.jsonl")
    b = _write(tmp_path, [_user("u1", "2026-11-21T10:00:01.000Z", content=[
        {"type": "tool_result", "tool_use_id": "toolu_r1", "is_error": True, "content": "x"}])], "b.jsonl")
    st, s = _parse(a, b)
    assert s["errors"]["tool_errors"] == {"Bash": 1} and st.tool_names == {} and st.pending_errors == {}


def test_result_before_its_tool_use_leaves_nothing_tracked(tmp_path):
    a = _write(tmp_path, [_user("u1", "2026-11-21T10:00:01.000Z", content=[
        {"type": "tool_result", "tool_use_id": "toolu_q1", "is_error": True, "content": "x"}])], "a.jsonl")
    b = _write(tmp_path, [_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_q1", "Edit"))], "b.jsonl")
    st, s = _parse(a, b)
    assert s["errors"]["tool_errors"] == {"Edit": 1} and st.tool_names == {} and st.pending_errors == {}


@pytest.mark.parametrize("model,label", [
    ("arn:aws:bedrock:eu-west-1:111122223333:application-inference-profile/abcd1234", "abcd1234"),
    ("arn:aws:bedrock:eu-west-1:111122223333:inference-profile", "other"),
    ("model-111122223333", "other"),
    ("claude-opus-5-5", "claude-opus-5-5"),
])
def test_arn_and_account_id_never_ride_out_in_a_model_label(tmp_path, model, label):
    _, s = _parse(_write(tmp_path, [_asst("m1", "2026-11-21T10:00:00.000Z", model=model)]))
    assert list(s["usage"]) == [label] and "111122223333" not in json.dumps(s)


@pytest.mark.parametrize("name,label", [
    ("Bash", "Bash"), ("mcp__acme_private_server__deploy", "mcp"), ("src/app/secret_plan.py", "other"),
    ("someone@example.test", "other"), ("api.example.test", "other"), ("fix the login bug", "other"),
    ("Tool\u0661", "other")])
def test_tool_names_are_strictly_shaped(tmp_path, name, label):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_t1", name)),
            _user("u1", "2026-11-21T10:00:01.000Z", content=[
                {"type": "tool_result", "tool_use_id": "toolu_t1", "is_error": True, "content": "x"}])]
    _, s = _parse(_write(tmp_path, rows))
    assert s["errors"]["tool_errors"] == {label: 1}


@pytest.mark.parametrize("model,label", [("home/someone/clients/acme", "other"), ("Claude Opus", "other"),
                                         ("claude-opus-5-5", "claude-opus-5-5")])
def test_model_labels_are_strictly_shaped(tmp_path, model, label):
    _, s = _parse(_write(tmp_path, [_asst("m1", "2026-11-21T10:00:00.000Z", model=model)]))
    assert list(s["usage"]) == [label]


def test_non_ascii_version_is_ignored(tmp_path):
    row = _asst("m1", "2026-11-21T10:00:00.000Z")
    row["version"] = "\u0661\u0662.\u0663"
    _, s = _parse(_write(tmp_path, [row]))
    assert s["cc_version"] is None


def test_every_summary_map_is_capped(tmp_path):
    rows = []
    for i in range(60):
        rows.append(_asst(f"m{i}", "2026-11-21T10:00:00.000Z", model=f"model-{i}", tool=(f"toolu_c{i}", f"Tool{i}")))
        rows.append(_user(f"u{i}", "2026-11-21T10:00:01.000Z", content=[
            {"type": "tool_result", "tool_use_id": f"toolu_c{i}", "is_error": True, "content": "x"}]))
    _, s = _parse(_write(tmp_path, rows))
    assert len(s["usage"]) == T.MAX_KEYS_PER_MAP and s["usage"]["other"]["api_calls"] == 60 - (T.MAX_KEYS_PER_MAP - 1)
    assert len(s["errors"]["tool_errors"]) == T.MAX_KEYS_PER_MAP and sum(s["errors"]["tool_errors"].values()) == 60


def test_subagent_meta_values_are_shape_checked(tmp_path):
    t = tmp_path / "agent-a1.jsonl"
    t.write_text("")
    (tmp_path / "agent-a1.meta.json").write_text(json.dumps(
        {"agentType": "fix the login bug at /home/someone/x", "toolUseId": "see ~/.ssh/id", "spawnDepth": 9999,
         "finished": "yes", "description": "<synthetic>"}))
    assert T.read_subagent_meta(str(t)) == {"agentType": "other", "spawnDepth": 64}
    assert T.read_subagent_meta(str(tmp_path / "agent-a1.meta.json")) == {}  # only a .jsonl path is accepted
    (tmp_path / "agent-a1.meta.json").write_text(json.dumps({"agentType": "x" * 10, "pad": "y" * 70000}))
    assert T.read_subagent_meta(str(t)) == {}  # oversize meta


def test_subagent_discovery_skips_symlinks_and_directories(tmp_path):
    main = tmp_path / "s.jsonl"
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-real.jsonl").write_text("")
    (sub / "agent-dir.jsonl").mkdir()
    os.symlink(tmp_path / "s.jsonl", sub / "agent-link.jsonl")
    assert [p.rsplit("/", 1)[-1] for p in T.subagent_transcripts(str(main))] == ["agent-real.jsonl"]


def test_deeply_nested_row_is_a_bad_line_not_a_stall(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text("[" * 200000 + "]" * 200000 + "\n" + json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")
    st, s = _parse(f)
    assert st.counters["bad_lines"] == 1 and s["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_oversize_line_is_skipped_by_a_resumable_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "MAX_LINE_BYTES", 5000)
    f = tmp_path / "t.jsonl"
    big = json.dumps({"type": "user", "pad": "z" * 20000})
    with open(f, "w") as fh:
        fh.write(big[:12000])  # still being written: no newline yet
    st = T.TranscriptState()
    assert st.consume(str(f), max_bytes=1000) is False or st.skipping
    for _ in range(50):
        st.consume(str(f), max_bytes=1000)
    assert st.offsets.get(str(f), 0) == 0 and st.skipping[str(f)] == 12000
    with open(f, "a") as fh:
        fh.write(big[12000:] + "\n" + json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")
    for _ in range(50):
        if st.consume(str(f), max_bytes=1000):
            break
    assert st.counters["oversize_lines"] == 1 and st.skipping == {}
    assert st.summarize()["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_bulky_row_longer_than_the_budget_is_skipped_without_loading(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(json.dumps({"type": "api-request", "p": "q" * 50000}, separators=(",", ":")) + "\n"
                 + json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")
    st = T.TranscriptState()
    for _ in range(200):
        if st.consume(str(f), max_bytes=4096):
            break
    assert st.counters["oversize_lines"] == 1 and st.summarize()["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_unreadable_or_non_regular_paths_are_no_ops(tmp_path):
    st = T.TranscriptState()
    assert st.consume(str(tmp_path)) is True
    f = tmp_path / "t.jsonl"
    f.write_text("{}\n")
    f.chmod(0)
    try:
        assert st.consume(str(f)) is True
    finally:
        f.chmod(0o600)


# ------------------------------------------------------------------- performance (gate targets)
def _timed_time_model(n):
    import time as _t
    st = T.TranscriptState()
    t0 = 1_800_000_000.0
    st.activity["/fixture/a.jsonl"] = [[t0 + i * 1000.0, i % 4 == 0 and i > 0, t0 + i * 1000.0 + 100.0]
                                       for i in range(n)]
    best = None
    for _ in range(5):
        begin = _t.process_time()  # CPU time of this process: immune to being descheduled on a loaded host
        out = st._time(None, None)
        took = _t.process_time() - begin
        best = took if best is None else min(best, took)
    return best, out


def test_time_model_is_linear_at_20k_segments_and_5k_human_gaps():
    """Target (performance-reviewer): <= 20 ms at 20k segments x 5k human gaps on an idle host. Asserted as
    SCALING so a loaded CI host cannot flake it: 10x the input must cost far less than the 100x of a quadratic."""
    small, _ = _timed_time_model(2000)
    big, (wall, human, idle, _, _) = _timed_time_model(20000)
    assert round(human) == 4999 * 900 and round(idle) == (19999 - 4999) * 900
    assert big < 40 * max(small, 5e-3), (small, big)  # a quadratic is ~100x; the floor absorbs a lucky-fast small run
    assert big < 2.0, big  # absolute backstop: the quadratic version took 61 s here


def test_restore_is_cheap_relative_to_json_decoding():
    import time as _t
    st = T.TranscriptState()
    for i in range(20000):
        st.messages[f"msg_{i}"] = [1_800_000_000.0 + i, "claude-opus-5-5", [1, 2, 0, 0, 0, 3, 0, 0], "standard",
                                   "standard", False]
    blob = st.to_json()
    base = took = float("inf")
    for _ in range(5):  # best of 5 on CPU time: a descheduled sample cannot fail the test
        b = _t.process_time(); json.loads(blob); base = min(base, _t.process_time() - b)
        b = _t.process_time(); restored = T.TranscriptState.from_json(blob); took = min(took, _t.process_time() - b)
    assert len(restored.messages) == 20000
    assert took < 4 * base + 0.05, (took, base)  # target <= 2x json.loads; bounded loosely for noisy hosts


def test_usage_is_stored_positionally_to_keep_the_state_small():
    st, _ = _parse(MAIN)
    per_msg = len(json.dumps(st.messages)) / len(st.messages)
    assert per_msg < 120 and all(isinstance(v[2], list) for v in st.messages.values())


def test_one_budget_is_shared_across_every_file(tmp_path):
    files = []
    for n in range(5):
        f = tmp_path / f"f{n}.jsonl"
        f.write_text("".join(json.dumps(_asst(f"m{n}_{i}", "2026-11-21T10:00:00.000Z")) + "\n" for i in range(50)))
        files.append(str(f))
    total = sum(os.path.getsize(f) for f in files)
    st = T.TranscriptState()
    budget = T.Budget(max_bytes=total // 3, seconds=60)
    assert st.consume_many(files, budget) is False
    read = sum(st.offsets.values())
    assert 0 < read <= total // 3 and budget.exhausted()
    s = st.summarize()
    assert s["complete"] is False and s["behind_bytes"] == total - read
    while not st.consume_many(files, T.Budget(max_bytes=total // 3, seconds=60)):
        pass
    s = st.summarize()
    assert s["complete"] is True and s["behind_bytes"] == 0 and s["usage"]["claude-opus-5-5"]["api_calls"] == 250


def test_budget_deadline_stops_between_lines(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text("".join(json.dumps(_asst(f"m{i}", "2026-11-21T10:00:00.000Z")) + "\n" for i in range(100)))
    ticks = iter(range(10**6))
    budget = T.Budget(max_bytes=10**9, seconds=5, clock=lambda: float(next(ticks)))
    st = T.TranscriptState()
    st.consume(str(f), budget=budget)
    assert 0 < len(st.messages) < 100 and st.offsets[str(f)] < f.stat().st_size  # stopped early, on a line edge
    st.consume_all(str(f))
    assert len(st.messages) == 100


@pytest.mark.parametrize("const", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_in_saved_state_restore_fresh(const):
    blob = '{"v": %d, "activity": {"p": [[%s, false, %s]]}}' % (T.PARSER_VERSION, const, const)
    st = T.TranscriptState.from_json(blob)
    assert st.activity == {} and st.summarize()["wall_seconds"] == 0


def test_a_long_subagent_line_is_not_starved_by_a_growing_main_file(tmp_path):
    main = tmp_path / "main.jsonl"
    sub = tmp_path / "sub.jsonl"
    main.write_text("")
    big = _asst("s_big", "2026-11-21T10:00:00.000Z")
    big["message"]["content"] = [{"type": "text", "text": "<synthetic>" + "y" * 3000}]
    sub.write_text(json.dumps(big) + "\n" + json.dumps(_asst("s_after", "2026-11-21T10:00:01.000Z")) + "\n")
    st = T.TranscriptState()
    for i in range(20):
        with open(main, "a") as fh:  # the main transcript gains a row before every hook
            fh.write(json.dumps(_asst(f"m{i}", "2026-11-21T10:00:00.000Z")) + "\n")
        st.consume_many([str(main), str(sub)], T.Budget(max_bytes=2048, seconds=60))
    assert {"s_big", "s_after"} <= set(st.messages) and st.deferred == {}


def test_a_long_bulky_row_in_a_later_file_is_skipped_with_any_budget(tmp_path):
    main, sub = tmp_path / "main.jsonl", tmp_path / "sub.jsonl"
    main.write_text(json.dumps(_asst("m0", "2026-11-21T10:00:00.000Z")) + "\n")
    sub.write_text(json.dumps({"type": "api-request", "p": "q" * 20000}, separators=(",", ":")) + "\n"
                   + json.dumps(_asst("s1", "2026-11-21T10:00:00.000Z")) + "\n")
    st = T.TranscriptState()
    for _ in range(40):
        if st.consume_many([str(main), str(sub)], T.Budget(max_bytes=4096, seconds=60)):
            break
    assert "s1" in st.messages and st.counters["oversize_lines"] == 1


def test_stale_skip_scan_after_a_rewrite_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "MAX_LINE_BYTES", 1000)
    f = tmp_path / "t.jsonl"
    f.write_text('{"type":"user","pad":"' + "z" * 5000)  # oversize line still being written
    st = T.TranscriptState()
    for _ in range(20):
        st.consume(str(f), max_bytes=500)
    assert st.skipping
    f.write_text(json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")  # rewritten, shorter than the scan
    st.consume_all(str(f))
    assert st.skipping == {} and "m1" in st.messages


def test_usage_fold_merges_into_an_existing_other(tmp_path):
    rows = [_asst(f"bad{i}", "2026-11-21T10:00:00.000Z", model="Not A Model") for i in range(100)]
    for m in range(40):
        rows += [_asst(f"g{m}_{k}", "2026-11-21T10:00:00.000Z", model=f"model-{m}") for k in range(2)]
    _, s = _parse(_write(tmp_path, rows))
    assert len(s["usage"]) <= T.MAX_KEYS_PER_MAP
    assert sum(u["api_calls"] for u in s["usage"].values()) == 180


def test_a_line_of_exactly_the_cap_plus_newline_skips_only_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "MAX_LINE_BYTES", 1000)
    f = tmp_path / "t.jsonl"
    f.write_bytes(b"x" * 1000 + b"\n" + (json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n").encode())
    st = T.TranscriptState()
    for _ in range(10):
        if st.consume(str(f), max_bytes=50):
            break
    assert st.counters["oversize_lines"] == 1 and "m1" in st.messages


def test_deeply_nested_saved_state_restores_fresh():
    assert T.TranscriptState.from_json("[" * 100000).messages == {}
    assert T.TranscriptState.from_json('{"v": 2, "x": ' + "[" * 100000 + "}").messages == {}


def test_a_fifo_in_place_of_a_transcript_never_blocks(tmp_path):
    fifo = tmp_path / "t.jsonl"
    os.mkfifo(fifo)
    st = T.TranscriptState()
    assert st.consume(str(fifo)) is True and T.read_subagent_meta(str(tmp_path / "agent-x.jsonl")) == {}
    os.mkfifo(tmp_path / "agent-y.meta.json")
    assert T.read_subagent_meta(str(tmp_path / "agent-y.jsonl")) == {}


def test_meta_tool_use_id_with_an_account_shaped_run_is_dropped(tmp_path):
    t = tmp_path / "agent-z.jsonl"
    t.write_text("")
    (tmp_path / "agent-z.meta.json").write_text(json.dumps({"agentType": "general-purpose",
                                                             "toolUseId": "toolu_111122223333"}))
    assert T.read_subagent_meta(str(t)) == {"agentType": "general-purpose"}


# ------------------------------------------------------------- non-finite numbers (CCPLUGIN-26)
@pytest.mark.parametrize("literal", ["1e999", "-1e999", "NaN", "Infinity", "-Infinity"])
def test_a_non_finite_number_in_a_transcript_line_is_a_bad_line_not_a_crash(tmp_path, literal):
    f = tmp_path / "t.jsonl"
    good = json.dumps(_asst("m2", "2026-11-21T10:00:01.000Z"))
    bad = good.replace('"m2"', '"m1"').replace('"input_tokens": 1', '"input_tokens": ' + literal)
    assert literal in bad
    f.write_text(bad + "\n" + good + "\n")
    st = T.TranscriptState()
    st.consume_all(str(f))
    assert st.counters["bad_lines"] == 1 and set(st.messages) == {"m2"}
    s = st.summarize()
    assert s["usage"]["claude-opus-5-5"]["api_calls"] == 1
    json.dumps(s, allow_nan=False)
    # the offset moved past the bad line: a second call reads nothing new and does not raise
    st.consume_all(str(f))
    assert st.counters["bad_lines"] == 1


def test_a_non_finite_number_anywhere_in_a_row_makes_it_a_bad_line(tmp_path):
    f = tmp_path / "t.jsonl"
    row = _asst("m1", "2026-11-21T10:00:00.000Z")
    line = json.dumps(row).replace('"stop_reason": "end_turn"', '"stop_reason": "end_turn", "x": 1e999')
    f.write_text(line + "\n")
    st = T.TranscriptState()
    st.consume_all(str(f))
    assert st.counters["bad_lines"] == 1 and st.messages == {}


def test_a_large_finite_float_is_still_parsed_and_clamped(tmp_path):
    f = tmp_path / "t.jsonl"
    line = json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")).replace('"input_tokens": 1', '"input_tokens": 1e300')
    f.write_text(line + "\n")
    st = T.TranscriptState()
    st.consume_all(str(f))
    assert st.counters["bad_lines"] == 0 and "m1" in st.messages
    assert st.summarize()["usage"]["claude-opus-5-5"]["input"] == T.MAX_TOKEN_COUNT


@pytest.mark.parametrize("digits,rows", [(4300, 2), (4299, 20)])
def test_huge_integer_counts_are_clamped_so_the_summary_still_serialises(tmp_path, digits, rows):
    # Each literal parses (Python's int limit is 4300 digits), but their sum would not convert back to text.
    f = tmp_path / "t.jsonl"
    lines = [json.dumps(_asst("m%d" % i, "2026-11-21T10:00:%02d.000Z" % i)).replace(
        '"input_tokens": 1', '"input_tokens": ' + "9" * digits) for i in range(rows)]
    f.write_text("\n".join(lines) + "\n")
    st = T.TranscriptState()
    st.consume_all(str(f))
    assert st.counters["bad_lines"] == 0 and len(st.messages) == rows
    s = st.summarize()
    assert s["usage"]["claude-opus-5-5"]["input"] == rows * T.MAX_TOKEN_COUNT
    json.dumps(s, allow_nan=False)
    assert len(T.TranscriptState.from_json(st.to_json()).messages) == rows


@pytest.mark.parametrize("field", ["offsets", "skipping", "behind", "deferred"])
def test_a_saved_state_with_an_oversized_offset_map_value_restores_fresh(field):
    # behind_bytes is a SUM over this map: two 4,300-digit values would make the summary unserialisable.
    st = T.TranscriptState()
    good = json.loads(st.to_json())
    good[field] = {"/a": 5}
    assert getattr(T.TranscriptState.from_json(json.dumps(good)), field) == {"/a": 5}
    good[field] = {"/a": int("9" * 4300), "/b": int("9" * 4300)}
    assert getattr(T.TranscriptState.from_json(json.dumps(good)), field) == {}
    good[field] = {"/a": T.MAX_TOKEN_COUNT + 1}
    assert getattr(T.TranscriptState.from_json(json.dumps(good)), field) == {}


@pytest.mark.parametrize("field", ["counters", "versions"])
def test_a_saved_state_with_an_oversized_counter_or_version_count_restores_fresh(field):
    st = T.TranscriptState()
    st.versions = {"2.1.329": 1}
    good = json.loads(st.to_json())
    assert T.TranscriptState.from_json(json.dumps(good)).versions == {"2.1.329": 1}
    key = "rows" if field == "counters" else "2.1.329"
    good[field][key] = int("9" * 4299)  # one more row would make it unserialisable
    assert T.TranscriptState.from_json(json.dumps(good)).versions == {}


@pytest.mark.parametrize("bad", ["%d" % (2 ** 53), "9" * 4299, "1.5", "-1"])
def test_a_saved_state_with_an_out_of_range_count_restores_fresh(bad):
    blob = '{"v": %d, "messages": {"m": [1.0, "claude-opus-5-5", [%s, 0, 0, 0, 0, 0, 0, 0], "s", "s", false]}}' % (
        T.PARSER_VERSION, bad)
    assert T.TranscriptState.from_json(blob).messages == {}
    good = blob.replace(bad, "%d" % T.MAX_TOKEN_COUNT, 1)
    assert set(T.TranscriptState.from_json(good).messages) == {"m"}


@pytest.mark.parametrize("v", [float("nan"), float("inf"), float("-inf")])
def test_int_of_a_non_finite_float_is_zero(v):
    assert T._int(v) == 0


def test_the_token_cap_is_exactly_the_javascript_safe_integer():
    assert T.MAX_TOKEN_COUNT == 9007199254740991
    assert T._int(9007199254740991) == 9007199254740991
    assert T._int(9007199254740992) == 9007199254740991
    assert T._int(-5) == 0 and T._int(-1e300) == 0 and T._int(True) == 0


@pytest.mark.parametrize("count,ts", [("true", "1.0"), ("0", "true")])
def test_a_saved_state_with_a_bool_where_a_number_belongs_restores_fresh(count, ts):
    blob = '{"v": %d, "messages": {"m": [%s, "claude-opus-5-5", [%s, 0, 0, 0, 0, 0, 0, 0], "s", "s", false]}}' % (
        T.PARSER_VERSION, ts, count)
    assert T.TranscriptState.from_json(blob).messages == {}


@pytest.mark.parametrize("literal", ["1e999", "-1e999"])  # NaN/Infinity: test_non_finite_numbers_in_saved_state_restore_fresh
def test_a_non_finite_literal_in_saved_state_restores_fresh(literal):
    blob = '{"v": %d, "messages": {"m": [1.0, "claude-opus-5-5", [%s, 0, 0, 0, 0, 0, 0, 0], "s", "s", false]}}' % (
        T.PARSER_VERSION, literal)
    st = T.TranscriptState.from_json(blob)
    assert st.messages == {}
    json.dumps(st.summarize(), allow_nan=False)


def test_a_state_object_holding_a_non_finite_float_fails_validation():
    st = T.TranscriptState()
    st.messages = {"m": [1.0, "claude-opus-5-5", [float("inf"), 0, 0, 0, 0, 0, 0, 0], "s", "s", False]}
    assert not T._valid_state(st)


# ----------------------------------------------------------------------------------- helpers
def _asst(mid, ts, out=1, model="claude-opus-5-5", tool=None):
    content = [{"type": "text", "text": "<synthetic>"}]
    if tool:
        content.append({"type": "tool_use", "id": tool[0], "name": tool[1], "input": {}})
    return {"type": "assistant", "timestamp": ts, "uuid": "00000000-0000-4000-8000-fa" + mid.encode().hex()[:10].ljust(10, "0"),
            "version": "2.1.329", "message": {"id": mid, "model": model, "role": "assistant", "content": content,
            "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": out}}}


def _user(uid, ts, content="<synthetic>", **kw):
    return {"type": "user", "timestamp": ts, "uuid": uid, "message": {"role": "user", "content": content}, **kw}


# ------------------------------------------------------------- gate additions (test-engineer, CCPLUGIN-3)
def _hp(uid, ts, pid, **kw):
    return _user(uid, ts, origin={"kind": "human"}, promptId=pid, **kw)


def test_human_prompt_as_the_first_row_has_no_human_wait(tmp_path):
    # Nothing precedes the prompt, so there is no gap to call human wait (a negative index must not wrap to the last segment).
    rows = [_hp("u1", "2026-11-21T10:00:00.000Z", "p1"), _asst("m1", "2026-11-21T10:00:10.000Z")]
    _, s = _parse(_write(tmp_path, rows))
    assert (s["wall_seconds"], s["human_wait_seconds"], s["idle_seconds"], s["active_seconds"]) == (10, 0, 0, 10)
    assert s["human"]["prompt_count"] == 1


def test_idle_gap_of_exactly_the_threshold_is_active(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m2", "2026-11-21T10:05:00.000Z"),
            _asst("m3", "2026-11-21T10:10:01.000Z")]
    _, s = _parse(_write(tmp_path, rows))
    assert s["idle_seconds"] == 301 and s["active_seconds"] == 300  # 300 s is not > IDLE_GAP_SECONDS


def test_overlapping_files_are_a_union_not_a_sum(tmp_path):
    # active is derived (wall - wait - idle), so double counting only shows when there is idle time to absorb it.
    a = _write(tmp_path, [_asst("a1", "2026-11-21T10:00:00.000Z"), _asst("a2", "2026-11-21T10:01:40.000Z"),
                          _asst("a3", "2026-11-21T10:20:00.000Z")], "a.jsonl")
    b = _write(tmp_path, [_asst("b1", "2026-11-21T10:00:00.000Z"), _asst("b2", "2026-11-21T10:01:40.000Z")], "b.jsonl")
    _, s = _parse(a, b)
    assert s["wall_seconds"] == 1200 and s["idle_seconds"] == 1100 and s["active_seconds"] == 100


def test_window_starting_and_ending_mid_segment_clips_time(tmp_path):
    rows = [_asst(f"m{i}", f"2026-11-21T10:0{i}:00.000Z") for i in range(5)]  # one segment, 0..240 s
    st, _ = _parse(_write(tmp_path, rows))
    s = st.summarize(since=_epoch("2026-11-21T10:01:30.000Z"), until=_epoch("2026-11-21T10:03:00.000Z"))
    assert (s["wall_seconds"], s["active_seconds"], s["idle_seconds"], s["human_wait_seconds"]) == (90, 90, 0, 0)
    assert s["started_at"] == "2026-11-21T10:01:30.000Z" and s["last_activity_at"] == "2026-11-21T10:03:00.000Z"
    assert s["usage"]["claude-opus-5-5"]["api_calls"] == 2  # m2 (10:02) and m3 (10:03, until is inclusive)


def test_window_starting_inside_a_human_wait_counts_only_the_clipped_part(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m2", "2026-11-21T10:01:00.000Z"),
            _hp("u1", "2026-11-21T10:10:00.000Z", "p1"), _asst("m3", "2026-11-21T10:11:00.000Z")]
    st, whole = _parse(_write(tmp_path, rows))
    assert whole["human_wait_seconds"] == 540
    s = st.summarize(since=_epoch("2026-11-21T10:05:00.000Z"))  # 300 s of the wait, then 60 s active
    assert (s["wall_seconds"], s["human_wait_seconds"], s["active_seconds"], s["idle_seconds"]) == (360, 300, 60, 0)
    assert s["human"]["prompt_count"] == 1


def test_human_wait_is_not_charged_while_another_file_is_active(tmp_path):
    a = _write(tmp_path, [_asst("a1", "2026-11-21T10:00:00.000Z"), _hp("u1", "2026-11-21T10:10:00.000Z", "p1")], "a.jsonl")
    b = _write(tmp_path, [_asst(f"b{i}", f"2026-11-21T10:0{i}:00.000Z") for i in range(2, 9)], "b.jsonl")  # 2..8 min
    _, s = _parse(a, b)
    assert s["wall_seconds"] == 600 and s["active_seconds"] == 360 and s["human_wait_seconds"] == 240  # [0,2m] + [8m,10m]


def test_simultaneous_human_waits_in_two_files_are_counted_once(tmp_path):
    a = _write(tmp_path, [_asst("a1", "2026-11-21T10:00:00.000Z"), _hp("u1", "2026-11-21T10:10:00.000Z", "p1")], "a.jsonl")
    b = _write(tmp_path, [_asst("b1", "2026-11-21T10:00:00.000Z"), _hp("u2", "2026-11-21T10:10:00.000Z", "p2")], "b.jsonl")
    _, s = _parse(a, b)
    assert s["wall_seconds"] == 600 and s["human_wait_seconds"] == 600 and s["active_seconds"] == 0


def test_out_of_order_rows_do_not_inflate_time(tmp_path):
    # A slightly earlier row at the very start (within the idle gap) moves the start back; later skew is ignored.
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m0", "2026-11-21T09:59:00.000Z"),
            _asst("m2", "2026-11-21T10:00:30.000Z"), _asst("mx", "2026-11-21T10:00:10.000Z")]
    _, s = _parse(_write(tmp_path, rows))
    assert s["started_at"] == "2026-11-21T09:59:00.000Z" and s["wall_seconds"] == 90 and s["active_seconds"] == 90
    assert s["last_activity_at"] == "2026-11-21T10:00:30.000Z"


def test_interrupt_is_not_a_prompt_and_starts_no_human_wait(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"),
            _hp("u1", "2026-11-21T10:10:00.000Z", "p1", **{}) | {"message": {"role": "user", "content": "[Request interrupted by user]"}}]
    _, s = _parse(_write(tmp_path, rows))
    assert s["human"]["interrupts"] == 1 and s["human"]["prompt_count"] == 0
    assert s["human_wait_seconds"] == 0 and s["idle_seconds"] == 600


def test_compact_summary_is_not_a_prompt(tmp_path):
    rows = [_hp("u1", "2026-11-21T10:00:00.000Z", "p1", isCompactSummary=True), _hp("u2", "2026-11-21T10:00:01.000Z", P6)]
    _, s = _parse(_write(tmp_path, rows))
    assert s["human"]["prompt_count"] == 1 and s["human"]["prompt_ids"] == [P6]


def test_a_repeated_prompt_id_keeps_its_first_seen_time(tmp_path):
    rows = [_hp("u1", "2026-11-21T10:00:00.000Z", "p1"), _hp("u2", "2026-11-21T10:00:30.000Z", "p1")]
    st, _ = _parse(_write(tmp_path, rows))
    assert st.summarize(since=_epoch("2026-11-21T10:00:10.000Z"))["human"]["prompt_count"] == 0
    assert st.summarize(since=_epoch("2026-11-21T09:59:00.000Z"))["human"]["prompt_count"] == 1


def test_prompt_ids_are_capped_but_the_count_is_not(tmp_path):
    rows = [_hp(f"u{i}", "2026-11-21T10:00:00.000Z", f"00000000-0000-4000-8000-{i:012x}") for i in range(205)]
    _, s = _parse(_write(tmp_path, rows))
    assert s["human"]["prompt_count"] == 205 and len(s["human"]["prompt_ids"]) == 200


def test_refusal_on_an_earlier_row_survives_a_later_row_of_the_same_message(tmp_path):
    r1, r2 = _asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m1", "2026-11-21T10:00:01.000Z", out=9)
    r1["message"]["stop_reason"] = "refusal"
    _, s = _parse(_write(tmp_path, [r1, r2]))
    assert s["errors"]["refusals"] == 1 and s["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_synthetic_assistant_row_never_counts_as_usage(tmp_path):
    _, s = _parse(_write(tmp_path, [_asst("m1", "2026-11-21T10:00:00.000Z", model="<synthetic>")]))
    assert s["usage"] == {} and s["errors"]["api_errors"] == 0


def test_a_timestampless_last_row_keeps_the_window_of_the_message(tmp_path):
    first = _asst("m1", "2026-11-21T10:00:00.000Z", out=50)
    no_ts = json.loads(json.dumps(first)); no_ts.pop("timestamp"); no_ts["message"]["usage"]["output_tokens"] = 60
    st, _ = _parse(_write(tmp_path, [first, no_ts]))
    s = st.summarize(since=_epoch("2026-11-21T09:00:00.000Z"))
    assert s["usage"]["claude-opus-5-5"]["output"] == 60


def test_rows_without_a_timestamp_are_excluded_from_a_window_only(tmp_path):
    row = _asst("m1", "2026-11-21T10:00:00.000Z"); row.pop("timestamp")
    st, whole = _parse(_write(tmp_path, [row]))
    assert whole["usage"]["claude-opus-5-5"]["api_calls"] == 1
    assert st.summarize(since=0.0)["usage"] == {}


def test_cc_version_is_the_numerically_highest(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m2", "2026-11-21T10:00:01.000Z")]
    rows[0]["version"], rows[1]["version"] = "2.1.9", "2.1.10"
    _, s = _parse(_write(tmp_path, rows))
    assert s["cc_version"] == "2.1.10"


def test_subagent_transcripts_are_listed_newest_first(tmp_path):
    import os
    d = tmp_path / "sess" / "subagents"; d.mkdir(parents=True)
    for n, mt in (("agent-old.jsonl", 1000), ("agent-new.jsonl", 2000)):
        (d / n).write_text("{}\n"); os.utime(d / n, (mt, mt))
    assert [p.rsplit("/", 1)[-1] for p in T.subagent_transcripts(str(tmp_path / "sess.jsonl"))] == ["agent-new.jsonl", "agent-old.jsonl"]


# ------------------------------------------- incremental: resumed-from-saved-state == one-shot, exactly
def _full(st):
    return json.loads(st.to_json())


def test_resume_from_mid_file_saved_state_equals_one_shot_including_counters_and_offsets():
    one = T.TranscriptState(); one.consume_all(str(MAIN))
    size = MAIN.stat().st_size
    st = T.TranscriptState()
    assert st.consume(str(MAIN), max_bytes=1500) is False
    assert 0 < st.offsets[str(MAIN)] < size                       # really mid-file
    assert st.counters["rows"] < one.counters["rows"]
    restored = T.TranscriptState.from_json(st.to_json())
    assert restored.offsets == st.offsets                          # the offset itself persisted
    restored.consume_all(str(MAIN), max_bytes=1500)
    assert _full(restored) == _full(one)                           # every fact AND counter, so no row was read twice
    assert restored.summarize() == one.summarize()


def test_resume_every_few_hundred_bytes_through_json_equals_one_shot():
    one = T.TranscriptState(); one.consume_all(str(MAIN))
    st = T.TranscriptState()
    for _ in range(500):
        st = T.TranscriptState.from_json(st.to_json())
        if st.consume(str(MAIN), max_bytes=400):
            break
    assert _full(st) == _full(one)


def test_resume_over_a_growing_file_with_a_torn_tail_equals_one_shot(tmp_path):
    lines = MAIN.read_bytes().splitlines(keepends=True)
    f = tmp_path / "grow.jsonl"
    cut = len(lines) // 2
    f.write_bytes(b"".join(lines[:cut]) + lines[cut][: len(lines[cut]) // 2])   # half a row at the end
    st = T.TranscriptState(); st.consume_all(str(f))
    st = T.TranscriptState.from_json(st.to_json())
    assert st.offsets[str(f)] == len(b"".join(lines[:cut]))
    f.write_bytes(b"".join(lines))                                              # the writer finishes and continues
    st.consume_all(str(f))
    one = T.TranscriptState(); one.consume_all(str(MAIN))
    assert _full(st) == dict(_full(one), offsets={str(f): MAIN.stat().st_size}, behind={str(f): 0},
                             activity={str(f): _full(one)["activity"][str(MAIN)]})


def test_pending_tool_error_survives_a_save_and_resolves_in_a_later_file(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text(json.dumps(_user("u1", "2026-11-21T10:00:01.000Z", content=[
        {"type": "tool_result", "tool_use_id": "toolu_fixture_0099", "is_error": True, "content": "x"}])) + "\n")
    b.write_text(json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_fixture_0099", "Edit"))) + "\n")
    st = T.TranscriptState(); st.consume_all(str(a))
    st = T.TranscriptState.from_json(st.to_json())
    st.consume_all(str(b))
    assert st.summarize()["errors"]["tool_errors"] == {"Edit": 1}


# ------------------------------------------------- re-verification additions (test-engineer, CCPLUGIN-3, 7f9b2f9)
def _res(uid, ts, tid, **kw):
    return _user(uid, ts, content=[{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "x"}], **kw)


def test_prompt_at_since_is_not_counted_even_when_its_id_is_not_uuid_shaped(tmp_path):
    # prompt_ids only lists uuid-shaped ids, so the BOUNDARY must be pinned on prompt_count.
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"),
            _user("u1", "2026-11-21T10:00:05.000Z", origin={"kind": "human"}, promptId="p1"),
            _user("u2", "2026-11-21T10:00:06.000Z", origin={"kind": "human"}, promptId="p2")]
    st, _ = _parse(_write(tmp_path, rows))
    assert st.summarize(since=_epoch("2026-11-21T10:00:05.000Z"))["human"]["prompt_count"] == 1


def test_denials_obey_the_window(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_d1", "Bash")),
            _res("d1", "2026-11-21T10:00:10.000Z", "toolu_d1", toolDenialKind="user-rejected"),
            _asst("m2", "2026-11-21T10:05:00.000Z", tool=("toolu_d2", "Bash")),
            _res("d2", "2026-11-21T10:05:10.000Z", "toolu_d2", toolDenialKind="user-rejected")]
    st, whole = _parse(_write(tmp_path, rows))
    assert whole["human"]["tool_denials"] == 2 and whole["errors"]["tool_errors"] == {}
    late = st.summarize(since=_epoch("2026-11-21T10:03:00.000Z"))
    assert late["human"]["tool_denials"] == 1 and late["human"]["tool_denials_by_kind"] == {"user-rejected": 1}


def test_a_window_wider_than_the_data_reports_the_data_extent(tmp_path):
    rows = [_asst(f"m{i}", f"2026-11-21T10:0{i}:00.000Z") for i in range(5)]  # 0..240 s
    st, _ = _parse(_write(tmp_path, rows))
    for kw in ({"since": _epoch("2026-11-21T09:00:00.000Z")}, {"until": _epoch("2026-11-21T12:00:00.000Z")},
               {"since": _epoch("2026-11-21T09:00:00.000Z"), "until": _epoch("2026-11-21T12:00:00.000Z")}):
        s = st.summarize(**kw)
        assert (s["wall_seconds"], s["active_seconds"], s["idle_seconds"]) == (240, 240, 0), kw
        assert s["started_at"] == "2026-11-21T10:00:00.000Z" and s["last_activity_at"] == "2026-11-21T10:04:00.000Z"
    only_until = st.summarize(until=_epoch("2026-11-21T10:02:00.000Z"))  # clips the END only
    assert (only_until["wall_seconds"], only_until["active_seconds"]) == (120, 120)


def test_clipping_segments_to_the_window_keeps_idle_exact(tmp_path):
    # Two segments 1000 s apart; the window starts and ends inside them: only the clipped parts are active.
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m2", "2026-11-21T10:01:40.000Z"),
            _asst("m3", "2026-11-21T10:16:40.000Z"), _asst("m4", "2026-11-21T10:18:20.000Z")]
    st, _ = _parse(_write(tmp_path, rows))
    s = st.summarize(since=_epoch("2026-11-21T10:00:50.000Z"), until=_epoch("2026-11-21T10:17:30.000Z"))
    assert (s["wall_seconds"], s["active_seconds"], s["idle_seconds"]) == (1000, 100, 900)


def test_system_and_attachment_rows_are_activity(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"),
            {"type": "system", "timestamp": "2026-11-21T10:02:00.000Z", "uuid": "00000000-0000-4000-8000-000000000a10"},
            {"type": "attachment", "timestamp": "2026-11-21T10:04:00.000Z"}]
    _, s = _parse(_write(tmp_path, rows))
    assert (s["wall_seconds"], s["active_seconds"]) == (240, 240)


def test_rewrite_during_an_oversize_scan_forgets_the_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "MAX_LINE_BYTES", 5000)
    f = tmp_path / "t.jsonl"
    ok = json.dumps(_asst("m0", "2026-11-21T10:00:00.000Z")) + "\n"
    f.write_text(ok + json.dumps({"type": "user", "pad": "z" * 20000})[:12000])  # one good line, then an unterminated big one
    st = T.TranscriptState()
    for _ in range(30):
        st.consume(str(f), max_bytes=1000)
    assert st.offsets[str(f)] == len(ok) and str(f) in st.skipping
    f.write_text("{}\n")  # now shorter than the saved offset
    assert st.consume(str(f)) is True
    assert st.counters["resets"] == 1 and str(f) not in st.skipping


def test_rewrite_shorter_than_the_scan_position_but_past_the_offset_is_reread(tmp_path, monkeypatch):
    """P3: a file rewritten while an oversize-line scan is in flight, to a size between the saved offset (0) and the
    scan position, is never re-read: the scan seeks past EOF and stalls until the file regrows."""
    monkeypatch.setattr(T, "MAX_LINE_BYTES", 5000)
    f = tmp_path / "t.jsonl"
    f.write_text(json.dumps({"type": "user", "pad": "z" * 20000})[:12000])
    st = T.TranscriptState()
    for _ in range(30):
        st.consume(str(f), max_bytes=1000)
    assert st.skipping[str(f)] == 12000
    f.write_text(json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")
    for _ in range(5):
        st.consume(str(f), max_bytes=1000)
    assert st.summarize()["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_oversize_skip_leaves_the_offset_on_the_next_line_start(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "MAX_LINE_BYTES", 5000)
    f = tmp_path / "t.jsonl"
    f.write_text(json.dumps({"type": "user", "pad": "z" * 20000}) + "\n" + json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n")
    st = T.TranscriptState()
    for _ in range(100):
        if st.consume(str(f), max_bytes=1000):
            break
    assert st.offsets[str(f)] == f.stat().st_size and st.counters["rows"] == 1


def test_a_complete_looking_but_unterminated_line_over_the_budget_is_left_alone(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")))  # valid JSON, NO newline: still being written
    st = T.TranscriptState()
    assert st.consume(str(f), max_bytes=40) is True
    assert st.offsets.get(str(f), 0) == 0 and st.counters["rows"] == 0 and st.messages == {}


def test_a_shared_budget_that_runs_short_mid_line_resumes_that_line(tmp_path):
    """A budget already partly spent by an earlier file defers a line that does not fit its remainder (no read past
    the budget); the deferred file is consumed first, with a fresh budget, on the next call."""
    first, f = tmp_path / "a.jsonl", tmp_path / "t.jsonl"
    line = json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n"
    first.write_text(json.dumps(_asst("m0", "2026-11-21T10:00:00.000Z")) + "\n")
    f.write_text(line)
    st = T.TranscriptState()
    budget = T.Budget(max_bytes=os.path.getsize(first) + len(line) // 2, seconds=60)
    assert st.consume_many([str(first), str(f)], budget) is False  # the line did not fit the remainder
    assert st.offsets.get(str(f), 0) == 0 and budget.left <= 0 and st.summarize()["complete"] is False
    assert st.deferred == {str(f): 1}
    assert st.consume_many([str(first), str(f)], T.Budget(max_bytes=10**6, seconds=60)) is True
    assert st.summarize()["usage"]["claude-opus-5-5"]["api_calls"] == 2 and st.deferred == {}


def test_an_unspent_budget_smaller_than_one_line_reads_that_line_whole(tmp_path):
    """The first file of a call is never starved: a line longer than the whole per-call budget (but under
    MAX_LINE_BYTES) is read in one go rather than never."""
    f = tmp_path / "t.jsonl"
    line = json.dumps(_asst("m1", "2026-11-21T10:00:00.000Z")) + "\n"
    f.write_text(line)
    st = T.TranscriptState()
    assert st.consume(str(f), budget=T.Budget(max_bytes=len(line) // 2, seconds=60)) is True
    assert "m1" in st.messages


@pytest.mark.parametrize("bad", [
    {"offsets": {"/f": -1}}, {"skipping": {"/f": -1}}, {"behind": {"/f": "x"}},
    {"messages": {"m": [1.0, "m", [0] * 7, "s", "s", False]}}, {"messages": {"m": [1.0, "m", [0] * 9, "s", "s", False]}},
    {"messages": {"m": [1.0, "m", ["x"] * 8, "s", "s", False]}}, {"messages": {"m": [1.0, "m", [0] * 8, "s", "s", "no"]}},
    {"messages": {"m": [1.0, "m", [0] * 8, "s", "s"]}},
    {"activity": {"f": [[1, True, 2, 3]]}}, {"activity": {"f": [[1, "x", 2]]}}, {"activity": {"f": [["a", True, 2]]}},
    {"versions": {"2.1": "x"}}, {"unknown_usage_keys": [1]}, {"tool_names": {"t": 1}},
    {"interrupts": {"u": "x"}}, {"pending_errors": {"t": "x"}}, {"api_errors": {"m": [1.0]}}, {"denials": {"u": [1.0, 2]}},
])
def test_each_malformed_saved_entry_is_rejected_by_the_validator(bad):
    st = T.TranscriptState.from_json(json.dumps({"v": T.PARSER_VERSION, **bad}))
    assert all(not getattr(st, k) for k in bad), bad


def test_tracking_maps_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "MAX_TRACKED_TOOL_CALLS", 5)
    rows = [_asst(f"m{i}", "2026-11-21T10:00:00.000Z", tool=(f"toolu_n{i}", "Bash")) for i in range(30)]
    rows += [_res(f"r{i}", "2026-11-21T10:01:00.000Z", f"toolu_p{i}") for i in range(30)]  # results with no tool_use
    st, _ = _parse(_write(tmp_path, rows))
    assert len(st.tool_names) <= 5 and len(st.pending_errors) <= 5


def test_versions_and_unknown_usage_keys_are_capped(tmp_path):
    rows = []
    for i in range(40):
        r = _asst(f"m{i}", "2026-11-21T10:00:00.000Z")
        r["version"] = f"2.1.{i}"
        r["message"]["usage"][f"future_key_{i}"] = 1
        rows.append(r)
    st, s = _parse(_write(tmp_path, rows))
    assert len(st.versions) <= T.MAX_VERSIONS and len(s["unknown_usage_keys"]) <= 50


def test_an_unresolved_tool_error_outside_the_window_is_not_counted(tmp_path):
    rows = [_res("r1", "2026-11-21T10:00:00.000Z", "toolu_zz"), _asst("m1", "2026-11-21T10:10:00.000Z")]
    st, whole = _parse(_write(tmp_path, rows))
    assert whole["errors"]["tool_errors"] == {"unknown": 1}
    assert st.summarize(since=_epoch("2026-11-21T10:05:00.000Z"))["errors"]["tool_errors"] == {}


def test_a_replayed_tool_use_after_its_error_is_not_tracked_again(tmp_path):
    a = _asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_r1", "Bash"))
    rows = [a, _res("r1", "2026-11-21T10:00:05.000Z", "toolu_r1"), a]
    st, s = _parse(_write(tmp_path, rows))
    assert st.tool_names == {} and s["errors"]["tool_errors"] == {"Bash": 1}


def test_only_the_first_text_block_decides_whether_a_row_is_an_interrupt(tmp_path):
    rows = [_user("u1", "2026-11-21T10:00:00.000Z", content=[
        {"type": "text", "text": "hello"}, {"type": "text", "text": "[Request interrupted by user]"}])]
    _, s = _parse(_write(tmp_path, rows))
    assert s["human"]["interrupts"] == 0


def test_an_interrupt_row_without_a_uuid_is_ignored(tmp_path):
    row = {"type": "user", "timestamp": "2026-11-21T10:00:00.000Z",
           "message": {"role": "user", "content": "[Request interrupted by user]"}}
    _, s = _parse(_write(tmp_path, [row]))
    assert s["human"]["interrupts"] == 0


def test_a_later_usageless_row_updates_refusal_and_timestamp_of_the_message(tmp_path):
    first = _asst("m1", "2026-11-21T10:00:00.000Z")
    later = _asst("m1", "2026-11-21T10:05:00.000Z")
    del later["message"]["usage"]
    later["message"]["stop_reason"] = "refusal"
    st, s = _parse(_write(tmp_path, [first, later]))
    assert s["errors"]["refusals"] == 1
    assert st.summarize(since=_epoch("2026-11-21T10:04:00.000Z"))["usage"]["claude-opus-5-5"]["api_calls"] == 1


def test_api_error_codes_are_shape_checked(tmp_path):
    row = _asst("m1", "2026-11-21T10:00:00.000Z", model="<synthetic>")
    row["isApiErrorMessage"] = True
    row["error"] = "Rate limit exceeded for secret-project"
    _, s = _parse(_write(tmp_path, [row]))
    assert s["errors"]["api_errors_by_code"] == {"other": 1}


def test_a_window_ending_inside_the_second_segment_clips_only_the_end(tmp_path):
    rows = [_asst("m1", "2026-11-21T10:00:00.000Z"), _asst("m2", "2026-11-21T10:01:40.000Z"),
            _asst("m3", "2026-11-21T10:16:40.000Z"), _asst("m4", "2026-11-21T10:18:20.000Z")]
    st, _ = _parse(_write(tmp_path, rows))
    s = st.summarize(until=_epoch("2026-11-21T10:17:30.000Z"))
    assert (s["wall_seconds"], s["active_seconds"], s["idle_seconds"]) == (1050, 150, 900)


def test_capped_maps_keep_the_largest_counts(tmp_path):
    rows = []
    for i in range(40):
        for j in range(40 - i):  # tool i errors (40 - i) times, so Tool0 is the biggest
            rows.append(_asst(f"m{i}_{j}", "2026-11-21T10:00:00.000Z", tool=(f"toolu_{i}_{j}", f"Tool{i}")))
            rows.append(_res(f"u{i}_{j}", "2026-11-21T10:00:01.000Z", f"toolu_{i}_{j}"))
    _, s = _parse(_write(tmp_path, rows))
    te = s["errors"]["tool_errors"]
    assert len(te) == T.MAX_KEYS_PER_MAP and "Tool0" in te and "Tool39" not in te
    assert te["other"] == sum(40 - i for i in range(T.MAX_KEYS_PER_MAP - 1, 40))


def test_unknown_usage_keys_are_capped_at_fifty(tmp_path):
    r = _asst("m1", "2026-11-21T10:00:00.000Z")
    r["message"]["usage"].update({f"future_key_{i}": 1 for i in range(80)})
    _, s = _parse(_write(tmp_path, [r]))
    assert len(s["unknown_usage_keys"]) == 50


# ------------------------------------------------------------- stat-only fast path (CCPLUGIN-27)
def _upd(state, main, **kw):
    """update_state as a hook uses it: act on the result, then mark it reported (arms the fast path)."""
    st = T.update_state(state, main, **kw)
    if st is not None:
        T.mark_reported(state, st)
    return st


def _session(tmp_path, n_sub=3):
    main = tmp_path / "sess.jsonl"
    main.write_text(json.dumps(_asst("m0", "2026-11-21T10:00:00.000Z")) + "\n")
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    for i in range(n_sub):
        (sub / ("agent-a%d.jsonl" % i)).write_text(json.dumps(_asst("s%d" % i, "2026-11-21T10:00:0%d.000Z" % i)) + "\n")
    return str(main), str(sub), str(tmp_path / "data" / "state.json")


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(d))
    return d


def _spy_restore(monkeypatch):
    calls = []
    real = T.TranscriptState.from_json.__func__
    monkeypatch.setattr(T.TranscriptState, "from_json", classmethod(lambda cls, d: calls.append(1) or real(cls, d)))
    return calls


def test_update_state_fast_path_skips_restore_parse_and_write(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    st = _upd(state, main)
    assert st is not None and set(st.merged().messages) == {"m0", "s0", "s1", "s2"}
    assert os.path.exists(state + T.STAT_SUFFIX) and T.unchanged(state, main)
    before = (os.stat(state).st_mtime_ns, os.stat(state + T.STAT_SUFFIX).st_mtime_ns)
    calls = _spy_restore(monkeypatch)
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda *a, **k: pytest.fail("parsed on the fast path"))
    monkeypatch.setattr(T.TranscriptState, "summarize", lambda *a, **k: pytest.fail("summarised on the fast path"))
    for _ in range(3):
        assert _upd(state, main) is None
    assert calls == [] and (os.stat(state).st_mtime_ns, os.stat(state + T.STAT_SUFFIX).st_mtime_ns) == before


@pytest.mark.parametrize("change", ["grow_main", "grow_sub", "new_sub", "removed_sub", "touch", "replace_state",
                                    "corrupt_sidecar", "no_sidecar", "no_state"])
def test_any_change_takes_the_full_path(tmp_path, data_dir, change):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    assert _upd(state, main) is None
    if change == "grow_main":
        with open(main, "a") as fh:
            fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    elif change == "grow_sub":
        with open(os.path.join(sub, "agent-a1.jsonl"), "a") as fh:
            fh.write(json.dumps(_asst("s9", "2026-11-21T10:01:00.000Z")) + "\n")
    elif change == "new_sub":
        with open(os.path.join(sub, "agent-new.jsonl"), "w") as fh:
            fh.write(json.dumps(_asst("s9", "2026-11-21T10:01:00.000Z")) + "\n")
    elif change == "removed_sub":
        os.unlink(os.path.join(sub, "agent-a2.jsonl"))
    elif change == "touch":
        st = os.stat(main)
        os.utime(main, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    elif change == "replace_state":
        load_speckeeper("fsutil").atomic_write(state, T.TranscriptState().to_json().encode())
    elif change == "corrupt_sidecar":
        with open(state + T.STAT_SUFFIX, "w") as fh:
            fh.write('{"v": 1, "files": NaN')
    elif change == "no_sidecar":
        os.unlink(state + T.STAT_SUFFIX)
    elif change == "no_state":
        os.unlink(state)
    assert not T.unchanged(state, main)
    st = _upd(state, main)
    assert st is not None
    if change in ("grow_main", "grow_sub", "new_sub"):
        assert "m9" in st.merged().messages or "s9" in st.merged().messages
    assert T.unchanged(state, main) and _upd(state, main) is None


def test_no_sidecar_while_the_parse_is_behind(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    st = _upd(state, main, budget=T.Budget(max_bytes=10, seconds=60))
    assert st is not None and not os.path.exists(state + T.STAT_SUFFIX)  # not caught up: never a fast path
    while not os.path.exists(state + T.STAT_SUFFIX):
        st = _upd(state, main, budget=T.Budget(max_bytes=200, seconds=60))
    assert set(st.merged().messages) == {"m0", "s0", "s1", "s2"} and _upd(state, main) is None


def test_an_unterminated_trailing_line_does_not_defeat_the_fast_path(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    with open(main, "a") as fh:
        fh.write('{"type": "assistant", "partial')  # still being written
    _upd(state, main)  # consume() reports "not done" on the call that first stops at the partial line,
    _upd(state, main)  # and done on the next, which writes the sidecar
    assert _upd(state, main) is None
    with open(main, "a") as fh:
        fh.write('": 1}\n')
    assert _upd(state, main) is not None


def test_force_skips_the_fast_path(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    st = _upd(state, main, force=True)
    assert st is not None and set(st.merged().messages) == {"m0", "s0", "s1", "s2"}


def test_the_sidecar_is_removed_before_the_state_is_replaced(tmp_path, data_dir, monkeypatch):
    # A crash (or the watchdog) between the two writes must leave NO sidecar, never a stale one over a new state.
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    fs = load_speckeeper("fsutil")
    real, seen = fs.atomic_write, []

    def boom(path, data, mode=0o600, **kw):
        seen.append((path, os.path.exists(state + T.STAT_SUFFIX)))
        if path == state:
            raise KeyboardInterrupt  # stands in for the hook watchdog
        return real(path, data, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", boom)
    with pytest.raises(KeyboardInterrupt):
        _upd(state, main)
    # Sharded (CCPLUGIN-28): the grown file's shard is written first and the index LAST; the sidecar was gone before
    # either write.
    assert [p for p, _ in seen] == [os.path.join(state + T.SHARDS_SUFFIX, T._shard_name(main)), state]
    assert not any(had_sidecar for _, had_sidecar in seen) and not T.unchanged(state, main)
    monkeypatch.setattr(fs, "atomic_write", real)
    assert "m9" in _upd(state, main).merged().messages


def test_the_deadline_starts_before_the_restore(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0], raising=False)
    real = T.TranscriptState.from_json.__func__

    def slow_restore(cls, d):
        now[0] += 1.0  # the restore eats 1.0 s of the 1.5 s deadline
        return real(cls, d)

    monkeypatch.setattr(T.TranscriptState, "from_json", classmethod(slow_restore))
    budgets = []
    real_many = T.TranscriptState.consume_many
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda self, p, b=None: budgets.append(b) or real_many(self, p, b))
    _upd(state, main)
    assert len(budgets) == 1 and budgets[0].deadline - 1001.0 == pytest.approx(T.UPDATE_DEADLINE_SECONDS - 1.0, abs=0.05)


def test_a_restore_slower_than_the_deadline_still_leaves_the_parse_its_floor(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0], raising=False)
    real = T.TranscriptState.from_json.__func__
    monkeypatch.setattr(T.TranscriptState, "from_json",
                        classmethod(lambda cls, d: (now.__setitem__(0, now[0] + 5.0), real(cls, d))[1]))
    budgets = []
    real_many = T.TranscriptState.consume_many
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda self, p, b=None: budgets.append(b) or real_many(self, p, b))
    st = _upd(state, main)
    assert budgets[0].deadline - 1005.0 == pytest.approx(T.MIN_PARSE_SECONDS, abs=1e-6)
    assert "m9" in st.merged().messages  # progress despite the slow restore


def test_transcript_files_lists_main_first_and_skips_symlinks(tmp_path):
    main, sub, _ = _session(tmp_path, n_sub=2)
    os.symlink(os.path.join(sub, "agent-a0.jsonl"), os.path.join(sub, "agent-link.jsonl"))
    os.mkfifo(os.path.join(sub, "agent-fifo.jsonl"))
    paths, stats = T.transcript_files(main)
    assert paths[0] == main and set(paths[1:]) == {os.path.join(sub, "agent-a0.jsonl"), os.path.join(sub, "agent-a1.jsonl")}
    assert set(stats) == set(paths) and all(len(v) == 4 for v in stats.values())
    assert T.transcript_files(str(tmp_path / "missing.jsonl")) == ([str(tmp_path / "missing.jsonl")], {})


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(v=True), lambda d: d.update(v=1.0), lambda d: d.update(parser=float(d["parser"])),
    lambda d: d["state"].__setitem__(0, float(d["state"][0])),
    lambda d: [v.__setitem__(0, float(v[0])) for v in d["files"].values()],
    lambda d: d.update(files=list(d["files"].items())), lambda d: d.update(state=None),
])
def test_a_sidecar_with_equal_but_mistyped_values_never_matches(tmp_path, data_dir, mutate):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    assert T.unchanged(state, main)
    side = json.loads(open(state + T.STAT_SUFFIX).read())
    mutate(side)
    with open(state + T.STAT_SUFFIX, "w") as fh:
        fh.write(json.dumps(side))
    assert not T.unchanged(state, main)


def test_a_symlinked_subagents_directory_is_not_followed(tmp_path):
    main, sub, _ = _session(tmp_path, n_sub=1)
    elsewhere = tmp_path / "elsewhere"
    os.rename(sub, elsewhere)
    os.symlink(elsewhere, sub)
    paths, stats = T.transcript_files(main)
    assert paths == [main] and set(stats) == {main}

# ---------------------------------------------------- reliability gate (CCPLUGIN-27): no false fast path
def test_a_transient_read_error_never_arms_the_fast_path(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    target = os.path.join(sub, "agent-a1.jsonl")
    real_open, failed = os.open, []

    def flaky(path, *a, **k):
        if path == target and not failed:
            failed.append(1)
            raise OSError(5, "EIO")
        return real_open(path, *a, **k)

    monkeypatch.setattr(T.os, "open", flaky)
    st = _upd(state, main)
    assert failed and "s1" not in st.merged().messages and st.io_errors == 1
    assert not os.path.exists(state + T.STAT_SUFFIX) and not T.unchanged(state, main)
    st = _upd(state, main)  # the file is readable again: recovered, then the fast path is armed
    assert "s1" in st.merged().messages and st.io_errors == 0 and T.update_state(state, main) is None


def test_a_metadata_only_change_takes_the_full_path(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    os.chmod(os.path.join(sub, "agent-a0.jsonl"), 0o640)  # changes ctime only
    assert not T.unchanged(state, main)


def test_the_fast_path_is_armed_only_once_the_result_was_reported(tmp_path, data_dir):
    # A hook killed between update_state and its spool must get the state again on the next call.
    main, sub, state = _session(tmp_path)
    st = T.update_state(state, main)
    assert st is not None and not os.path.exists(state + T.STAT_SUFFIX)
    again = T.update_state(state, main)  # nothing new, but nothing was reported either
    assert again is not None and set(again.merged().messages) == set(st.merged().messages)
    assert T.mark_reported(state, again) and T.update_state(state, main) is None
    assert not T.mark_reported(state, again)  # already committed: a second call writes nothing


def test_mark_reported_refuses_after_another_call_replaced_the_state(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    first = T.update_state(state, main)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    second = T.update_state(state, main)
    assert not T.mark_reported(state, first)  # stale: its sidecar would claim m9 was reported
    assert not os.path.exists(state + T.STAT_SUFFIX)
    assert T.mark_reported(state, second) and T.update_state(state, main) is None


def test_mark_reported_after_an_incomplete_parse_writes_nothing(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    st = T.update_state(state, main, budget=T.Budget(max_bytes=10, seconds=60))
    assert not T.mark_reported(state, st) and not os.path.exists(state + T.STAT_SUFFIX)


@pytest.mark.parametrize("how", ["eio", "fifo", "oversize"])
def test_an_unreadable_saved_state_raises_and_is_never_overwritten(tmp_path, data_dir, monkeypatch, how):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    if how == "fifo":
        os.unlink(state)
        os.mkfifo(state)
    before = os.stat(state)
    saved = open(state, "rb").read() if how != "fifo" else None
    if how == "eio":
        real_read = os.read
        monkeypatch.setattr(T.os, "read", lambda fd, n: (_ for _ in ()).throw(OSError(5, "EIO")))
    elif how == "oversize":
        monkeypatch.setattr(T, "MAX_STATE_BYTES", 10)
    with pytest.raises(OSError):
        T.update_state(state, main)
    if how == "eio":
        monkeypatch.setattr(T.os, "read", real_read)
    after = os.stat(state)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    if saved is not None:
        assert open(state, "rb").read() == saved


def test_no_saved_state_yet_starts_fresh(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    assert set(T.update_state(state, main).merged().messages) == {"m0", "s0", "s1", "s2"}


# ------------------------------------------------------------- performance gate (CCPLUGIN-27)
def test_a_hook_deadline_leaves_the_tail_reserve(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    budgets = []
    real_many = T.TranscriptState.consume_many
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda self, p, b=None: budgets.append(b) or real_many(self, p, b))
    T.update_state(state, main, deadline_at=1002.0)
    assert budgets[0].deadline == pytest.approx(1000.0 + min(T.DEFAULT_DEADLINE_SECONDS, 2.0 - T.TAIL_RESERVE_SECONDS))


def test_too_little_hook_time_raises_and_writes_nothing(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    before, side = open(state, "rb").read(), open(state + T.STAT_SUFFIX, "rb").read()
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    with pytest.raises(TimeoutError):
        T.update_state(state, main, deadline_at=1000.0 + T.TAIL_RESERVE_SECONDS + T.MIN_PARSE_SECONDS / 2)
    assert open(state, "rb").read() == before and open(state + T.STAT_SUFFIX, "rb").read() == side


def _reference_usage(messages, since=None, until=None):
    usage = {}
    for t, model, f, tier, speed, _ in messages.values():
        if (since is not None or until is not None) and (t is None or (since is not None and t < since)
                                                         or (until is not None and t > until)):
            continue
        m = usage.setdefault(model, dict.fromkeys(T.USAGE_FIELDS, 0) | {"api_calls": 0, "tiers": {}, "speeds": {}})
        for k, n in zip(T.USAGE_FIELDS, f):
            m[k] += n
        m["api_calls"] += 1
        m["tiers"][tier] = m["tiers"].get(tier, 0) + 1
        m["speeds"][speed] = m["speeds"].get(speed, 0) + 1
    return usage


@pytest.mark.parametrize("models,window", [(3, None), (3, (100.0, 400.0)), (40, None), (40, (50.0, None))])
def test_summarize_usage_matches_the_reference_form(models, window):
    import random
    rnd = random.Random(models)
    st = T.TranscriptState()
    for i in range(2000):
        st.messages["m%d" % i] = [rnd.choice([None, float(rnd.randint(0, 500))]), "model-%d" % rnd.randrange(models),
                                  [rnd.randint(0, 9) for _ in T.USAGE_FIELDS], rnd.choice(["standard", "priority"]),
                                  rnd.choice(["s", "f"]), rnd.random() < 0.01]
    since, until = window or (None, None)
    got = st.summarize(since=since, until=until)["usage"]
    ref = _reference_usage(st.messages, since, until)
    if models <= T.MAX_KEYS_PER_MAP:
        assert got == ref and list(got) == list(ref) and all(list(got[m]) == list(ref[m]) for m in got)
    else:
        assert sum(u["api_calls"] for u in got.values()) == sum(u["api_calls"] for u in ref.values())
        assert len(got) == T.MAX_KEYS_PER_MAP


@pytest.mark.parametrize("ts,ok", [(None, True), (1, True), (1.5, True), (0, True), (T.MAX_TOKEN_COUNT, False),
                                   (True, False), (-1, False), ("1", False), (253402300799.0, True),
                                   (253402300800.0, False)])
def test_message_timestamps_accepted_by_validation(ts, ok):
    st = T.TranscriptState()
    st.messages = {"m": [ts, "claude-opus-5-5", [0] * len(T.USAGE_FIELDS), "s", "s", False]}
    assert T._valid_state(st) is ok


# ---- CCPLUGIN-27 gate additions (test-engineer, adapted to mark_reported): pin each comparison / ordering / cap of the fast path -------------------------
def _caught_up(tmp_path):
    main, sub, state = _session(tmp_path)
    _upd(state, main)  # update, then mark reported: the fast path is armed
    assert T.unchanged(state, main)
    return main, sub, state


def _edit_sidecar(state, fn):
    p = state + T.STAT_SUFFIX
    with open(p) as fh:
        side = json.load(fh)
    fn(side)
    with open(p, "w") as fh:
        json.dump(side, fh)


@pytest.mark.parametrize("name,fn", [
    ("version", lambda s: s.update(v=s["v"] + 1)),
    ("parser", lambda s: s.update(parser=s["parser"] - 1)),
    ("state_null", lambda s: s.update(state=None)),
    ("state_missing", lambda s: s.pop("state")),
    ("state_size", lambda s: s["state"].__setitem__(0, s["state"][0] + 1)),
    ("state_mtime", lambda s: s["state"].__setitem__(1, s["state"][1] + 1)),
    ("state_inode", lambda s: s["state"].__setitem__(2, s["state"][2] + 1)),
    ("state_ctime", lambda s: s["state"].__setitem__(3, s["state"][3] + 1)),
    ("files_missing", lambda s: s.pop("files")),
    ("files_extra", lambda s: s["files"].update({"/nope": [1, 2, 3, 4]})),
])
def test_each_sidecar_field_is_compared(tmp_path, data_dir, name, fn):
    main, sub, state = _caught_up(tmp_path)
    _edit_sidecar(state, fn)
    assert not T.unchanged(state, main)
    assert _upd(state, main) is not None  # full path, and marking it reported heals the sidecar
    assert T.unchanged(state, main)


@pytest.mark.parametrize("payload", [b"[]", b"[1, 2]", b"null", b"\xff\xfe\x00", b"[" * 100000, b"{}"])
def test_a_garbage_sidecar_is_just_not_unchanged(tmp_path, data_dir, payload):
    main, sub, state = _caught_up(tmp_path)
    with open(state + T.STAT_SUFFIX, "wb") as fh:
        fh.write(payload)
    assert T.unchanged(state, main) is False


def _same_size_other_inode(path):
    st = os.stat(path)
    with open(path, "rb") as fh:
        data = fh.read()
    tmp = path + ".new"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, path)
    assert os.stat(path).st_ino != st.st_ino and os.stat(path).st_mtime_ns == st.st_mtime_ns


@pytest.mark.parametrize("which", ["main", "sub"])
@pytest.mark.parametrize("what", ["inode", "size", "mtime"])
def test_each_stat_field_of_a_transcript_is_compared(tmp_path, data_dir, which, what):
    main, sub, state = _caught_up(tmp_path)
    p = main if which == "main" else os.path.join(sub, "agent-a1.jsonl")
    st = os.stat(p)
    if what == "inode":
        _same_size_other_inode(p)
    elif what == "size":
        with open(p, "ab") as fh:
            fh.write(b" ")
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # size is the only field that differs
    else:
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1))  # one nanosecond, not a whole second
    assert not T.unchanged(state, main)


@pytest.mark.parametrize("what", ["inode", "size", "mtime"])
def test_each_stat_field_of_the_state_file_is_compared(tmp_path, data_dir, what):
    main, sub, state = _caught_up(tmp_path)
    st = os.stat(state)
    if what == "inode":
        _same_size_other_inode(state)
    elif what == "size":
        with open(state, "ab") as fh:
            fh.write(b" ")
        os.utime(state, ns=(st.st_atime_ns, st.st_mtime_ns))
    else:
        os.utime(state, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
    assert not T.unchanged(state, main)


def test_file_id_is_none_for_a_symlink_and_a_directory(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    os.symlink(str(f), str(tmp_path / "l"))
    assert T._file_id(str(f)) is not None and T._file_id(str(tmp_path / "l")) is None
    assert T._file_id(str(tmp_path)) is None and T._file_id(str(tmp_path / "gone")) is None


def test_transcript_files_ignores_non_regular_main_and_odd_names(tmp_path):
    real = tmp_path / "real.jsonl"
    real.write_text("{}\n")
    os.symlink(str(real), str(tmp_path / "sess.jsonl"))
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    for name in ("notes.jsonl", "agent-x.txt", "agent-ok.jsonl"):
        (sub / name).write_text("{}\n")
    paths, stats = T.transcript_files(str(tmp_path / "sess.jsonl"))
    assert str(tmp_path / "sess.jsonl") not in stats  # a symlinked main is not a regular file
    assert set(stats) == {str(sub / "agent-ok.jsonl")} and paths[1:] == [str(sub / "agent-ok.jsonl")]
    os.unlink(str(tmp_path / "sess.jsonl"))
    os.mkfifo(str(tmp_path / "sess.jsonl"))
    assert str(tmp_path / "sess.jsonl") not in T.transcript_files(str(tmp_path / "sess.jsonl"))[1]


def test_transcript_files_orders_subagents_newest_first(tmp_path):
    main, sub, _ = _session(tmp_path, n_sub=3)
    for i, t in enumerate((300, 100, 200)):
        os.utime(os.path.join(sub, "agent-a%d.jsonl" % i), (t, t))
    paths, _ = T.transcript_files(main)
    assert [os.path.basename(p) for p in paths[1:]] == ["agent-a0.jsonl", "agent-a2.jsonl", "agent-a1.jsonl"]


def test_the_fast_path_takes_no_lock_and_the_slow_path_takes_one(tmp_path, data_dir, monkeypatch):
    main, sub, state = _caught_up(tmp_path)
    fs = load_speckeeper("fsutil")
    real, taken = fs.locked, []

    def spy(path):
        taken.append(path)
        return real(path)

    monkeypatch.setattr(fs, "locked", spy)
    assert T.update_state(state, main) is None and taken == []
    assert T.update_state(state, main, force=True) is not None and taken == [state]


def test_the_check_under_the_lock_catches_a_hook_that_caught_up_meanwhile(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)  # nothing persisted: the outer check says "changed"
    answers = iter([False, True])  # outer: changed; inner (after the lock wait): another hook caught up
    monkeypatch.setattr(T, "unchanged", lambda *a, **k: next(answers))
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda *a, **k: pytest.fail("parsed after catching up"))
    assert T.update_state(state, main) is None
    assert not os.path.exists(state)


def test_force_skips_both_checks(tmp_path, data_dir, monkeypatch):
    main, sub, state = _caught_up(tmp_path)
    monkeypatch.setattr(T, "unchanged", lambda *a, **k: pytest.fail("force consulted the fast path"))
    assert T.update_state(state, main, force=True) is not None


def test_a_file_growing_during_the_parse_defeats_the_next_fast_path(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    real_many = T.TranscriptState.consume_many

    def grow_then_parse(self, paths, budget=None):
        with open(main, "a") as fh:  # appended AFTER the stats were taken, before/while the parse runs
            fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
        return real_many(self, paths, budget)

    monkeypatch.setattr(T.TranscriptState, "consume_many", grow_then_parse)
    _upd(state, main)  # reported: the sidecar IS written, from the stats taken BEFORE the parse
    monkeypatch.undo()
    assert os.path.exists(state + T.STAT_SUFFIX) and not T.unchanged(state, main)
    assert "m9" in T.update_state(state, main).merged().messages


def test_a_lock_wait_counts_against_the_deadline(tmp_path, data_dir, monkeypatch):
    main, sub, state = _caught_up(tmp_path)
    with open(main, "a") as fh:
        fh.write(json.dumps(_asst("m9", "2026-11-21T10:01:00.000Z")) + "\n")
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0], raising=False)
    fs = load_speckeeper("fsutil")
    real = fs.locked

    import contextlib

    @contextlib.contextmanager
    def slow_lock(path):
        now[0] += 1.0  # another hook held the lock for 1.0 s
        with real(path):
            yield

    monkeypatch.setattr(fs, "locked", slow_lock)
    budgets = []
    real_many = T.TranscriptState.consume_many
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda self, p, b=None: budgets.append(b) or real_many(self, p, b))
    T.update_state(state, main)
    assert budgets[0].deadline - 1001.0 == pytest.approx(T.UPDATE_DEADLINE_SECONDS - 1.0, abs=0.05)


def test_a_long_deadline_is_capped_at_the_parse_default(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0], raising=False)
    budgets = []
    real_many = T.TranscriptState.consume_many
    monkeypatch.setattr(T.TranscriptState, "consume_many", lambda self, p, b=None: budgets.append(b) or real_many(self, p, b))
    T.update_state(state, main, seconds=60.0)
    assert budgets[0].deadline - 1000.0 == pytest.approx(T.DEFAULT_DEADLINE_SECONDS, abs=1e-6)


def test_read_capped_limits_and_file_kinds(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_bytes(b"x" * 10)
    assert T._read_capped(str(f), 10) == b"x" * 10  # exactly the cap is fine
    assert T._read_capped(str(f), 9) is None
    assert T._read_capped(str(tmp_path / "gone"), 10) is None
    os.symlink(str(f), str(tmp_path / "l"))
    assert T._read_capped(str(tmp_path / "l"), 100) is None  # O_NOFOLLOW
    assert T._read_capped(str(tmp_path), 100) is None  # a directory
    big = tmp_path / "big"
    big.write_bytes(b"y" * (3 << 20))  # several 1 MiB reads, all of them kept
    assert T._read_capped(str(big), 4 << 20) == b"y" * (3 << 20)
    real_fstat = os.fstat  # a file that grew after fstat: the running total, not st_size, must enforce the cap

    class _S:
        def __init__(self, st):
            self.st_mode, self.st_size = st.st_mode, 0

    monkeypatch.setattr(T.os, "fstat", lambda fd: _S(real_fstat(fd)))
    assert T._read_capped(str(big), (3 << 20) - 1) is None
    assert T._read_capped(str(big), 3 << 20) == b"y" * (3 << 20)


def test_read_capped_does_not_block_on_a_fifo(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(str(fifo))
    assert T._read_capped(str(fifo), 100) is None  # O_NONBLOCK: no writer must not hang the hook


def test_the_state_and_sidecar_caps_are_applied(tmp_path, data_dir, monkeypatch):
    main, sub, state = _caught_up(tmp_path)
    monkeypatch.setattr(T, "MAX_STAT_BYTES", 5)
    assert not T.unchanged(state, main)  # an oversized sidecar is not trusted
    monkeypatch.setattr(T, "MAX_STAT_BYTES", 1 << 20)
    monkeypatch.setattr(T, "MAX_STATE_BYTES", 5)
    before = open(state, "rb").read()
    with pytest.raises(OSError):  # an oversized state is refused, never silently replaced (reliability gate)
        T.update_state(state, main, force=True)
    assert open(state, "rb").read() == before


def test_a_null_state_id_never_matches_a_missing_state_file(tmp_path, data_dir):
    main, sub, state = _caught_up(tmp_path)
    _edit_sidecar(state, lambda s: s.update(state=None))
    os.unlink(state)  # _file_id(missing) is None too, but None is "no id was recorded", never a match
    assert T.unchanged(state, main) is False


# ---- CCPLUGIN-27 re-verification additions (test-engineer, final gate) ---------------------------------------
def test_stat_records_carry_every_field_not_only_ctime(tmp_path):
    """ctime changes on every write, so it masks a dropped size/mtime/inode in the behavioural tests: pin the shape."""
    main, sub, _ = _session(tmp_path, n_sub=1)
    subf = os.path.join(sub, "agent-a0.jsonl")
    _, stats = T.transcript_files(main)
    for p in (main, subf):
        st = os.lstat(p)
        assert stats[p] == [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns] == T._file_id(p)


def test_a_symlinked_subagent_transcript_is_not_listed(tmp_path):
    real = tmp_path / "real.jsonl"
    real.write_text("{}\n")
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    os.symlink(str(real), str(sub / "agent-link.jsonl"))
    (sub / "agent-ok.jsonl").write_text("{}\n")
    paths, stats = T.transcript_files(str(tmp_path / "sess.jsonl"))
    assert set(stats) == {str(sub / "agent-ok.jsonl")} and paths[1:] == [str(sub / "agent-ok.jsonl")]


def test_a_subagent_file_without_the_agent_prefix_is_not_listed(tmp_path):
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    for n in ("notes.jsonl", "xagent-1.jsonl", "agent-ok.jsonl"):
        (sub / n).write_text("{}\n")
    paths, stats = T.transcript_files(str(tmp_path / "sess.jsonl"))
    assert set(stats) == {str(sub / "agent-ok.jsonl")}


# -- mark_reported
def test_mark_reported_takes_the_state_lock(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    st = T.update_state(state, main)
    fs = load_speckeeper("fsutil")
    real, taken = fs.locked, []
    import contextlib

    @contextlib.contextmanager
    def spy(path):
        taken.append(path)
        with real(path):
            yield

    monkeypatch.setattr(fs, "locked", spy)
    assert T.mark_reported(state, st) and taken == [state]


def test_mark_reported_on_a_result_with_nothing_pending_is_false(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    assert T.mark_reported(state, T.TranscriptState()) is False
    assert not os.path.exists(state + T.STAT_SUFFIX)


def test_mark_reported_with_the_state_file_gone_writes_nothing(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    st = T.update_state(state, main)
    os.unlink(state)
    assert T.mark_reported(state, st) is False and not os.path.exists(state + T.STAT_SUFFIX)


# -- io_errors from the OUTER read path (not only a failing open)
def test_a_read_error_after_a_successful_open_never_arms_the_fast_path(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path)
    target = os.path.join(sub, "agent-a1.jsonl")
    real_fdopen, failed = os.fdopen, []

    class _Boom:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._fh.close()

        def __getattr__(self, name):
            raise OSError(5, "EIO")

    def flaky(fd, *a, **k):
        fh = real_fdopen(fd, *a, **k)
        if os.path.realpath("/proc/self/fd/%d" % fd) == target and not failed:
            failed.append(1)
            return _Boom(fh)
        return fh

    monkeypatch.setattr(T.os, "fdopen", flaky)
    st = _upd(state, main)
    assert failed and st.io_errors >= 1 and "s1" not in st.merged().messages
    assert not os.path.exists(state + T.STAT_SUFFIX)


# -- _read_state
def test_a_state_that_is_a_symlink_raises_and_is_untouched(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    _upd(state, main)
    real = state + ".real"
    os.rename(state, real)
    os.symlink(real, state)  # O_NOFOLLOW: not a state we may read OR replace
    before = open(real, "rb").read()
    with pytest.raises(OSError):
        T.update_state(state, main, force=True)
    assert os.path.islink(state) and open(real, "rb").read() == before


def test_a_state_path_that_is_a_directory_raises(tmp_path, data_dir):
    main, sub, state = _session(tmp_path)
    os.makedirs(state)
    with pytest.raises(OSError):
        T.update_state(state, main)
    assert os.path.isdir(state)


def test_read_state_missing_is_empty_and_other_failures_raise(tmp_path, monkeypatch):
    assert T._read_state(str(tmp_path / "gone")) == b""
    real_open = os.open

    def eacces(path, *a, **k):
        raise PermissionError(13, "EACCES")

    monkeypatch.setattr(T.os, "open", eacces)
    with pytest.raises(OSError):
        T._read_state(str(tmp_path / "gone"))


def test_read_state_cap_boundary_and_kinds(tmp_path, monkeypatch):
    f = tmp_path / "s"
    f.write_bytes(b"x" * 10)
    monkeypatch.setattr(T, "MAX_STATE_BYTES", 10)
    assert T._read_state(str(f)) == b"x" * 10  # exactly the cap is fine
    monkeypatch.setattr(T, "MAX_STATE_BYTES", 9)
    with pytest.raises(OSError):
        T._read_state(str(f))
    monkeypatch.setattr(T, "MAX_STATE_BYTES", 1 << 20)
    big = tmp_path / "big"
    big.write_bytes(b"y" * (3 << 20))
    monkeypatch.setattr(T, "MAX_STATE_BYTES", 4 << 20)
    assert T._read_state(str(big)) == b"y" * (3 << 20)  # several 1 MiB reads, all kept
    real_fstat = os.fstat

    class _S:
        def __init__(self, st):
            self.st_mode, self.st_size = st.st_mode, 0

    monkeypatch.setattr(T.os, "fstat", lambda fd: _S(real_fstat(fd)))  # grew after fstat: the running total enforces
    monkeypatch.setattr(T, "MAX_STATE_BYTES", (3 << 20) - 1)
    with pytest.raises(OSError):
        T._read_state(str(big))
    monkeypatch.setattr(T, "MAX_STATE_BYTES", 3 << 20)
    assert T._read_state(str(big)) == b"y" * (3 << 20)


def test_read_state_does_not_block_on_a_fifo(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(str(fifo))
    with pytest.raises(OSError):
        T._read_state(str(fifo))


def test_a_sidecar_over_the_cap_is_not_trusted_at_the_default_cap(tmp_path, data_dir):
    main, sub, state = _caught_up(tmp_path)
    side = open(state + T.STAT_SUFFIX, "rb").read()
    with open(state + T.STAT_SUFFIX, "wb") as fh:  # still valid JSON, padded past the real cap
        fh.write(side + b" " * ((16 << 20) + 1 - len(side)))  # the documented 16 MiB cap, not the constant under test
    assert T.unchanged(state, main) is False


# -- deadline_at thresholds (a fake clock, exact binary fractions)
def _dl_setup(tmp_path, monkeypatch, clock):
    main, sub, state = _session(tmp_path)
    monkeypatch.setattr(T, "TAIL_RESERVE_SECONDS", 1.0)
    monkeypatch.setattr(T, "MIN_PARSE_SECONDS", 0.25)
    monkeypatch.setattr(T, "_monotonic", clock)
    return main, state


def test_deadline_at_exactly_the_minimum_parse_time_still_parses(tmp_path, data_dir, monkeypatch):
    main, state = _dl_setup(tmp_path, monkeypatch, lambda: 100.0)
    assert T.update_state(state, main, deadline_at=100.0 + 1.0 + 0.25) is not None  # left == MIN: not "too little"
    main2, state2 = str(tmp_path / "sess.jsonl"), str(tmp_path / "data" / "s2.json")
    with pytest.raises(TimeoutError):
        T.update_state(state2, main2, deadline_at=100.0 + 1.0 + 0.125)  # left < MIN


def test_deadline_at_just_above_the_minimum_parse_time_parses(tmp_path, data_dir, monkeypatch):
    main, state = _dl_setup(tmp_path, monkeypatch, lambda: 100.0)
    st = T.update_state(state, main, deadline_at=100.0 + 1.0 + 0.3125)  # between MIN and 2*MIN
    assert st is not None and "m0" in st.merged().messages


def test_deadline_at_is_measured_from_after_the_restore_not_from_entry(tmp_path, data_dir, monkeypatch):
    ticks = iter([0.0])
    last = [0.0]

    def clock():  # entry reads 0.0; every later read says 10.0 (the restore/lock wait took 10 s)
        try:
            last[0] = next(ticks)
        except StopIteration:
            last[0] = 10.0
        return last[0]

    main, state = _dl_setup(tmp_path, monkeypatch, clock)
    with pytest.raises(TimeoutError):
        T.update_state(state, main, deadline_at=5.0)  # 5.0 - 0.0 - 1.0 would be plenty; 5.0 - 10.0 - 1.0 is not
    assert not os.path.exists(state)


def test_the_tail_reserve_fits_inside_the_hook_watchdog():
    hooks = load_speckeeper("hooks")
    assert T.TAIL_RESERVE_SECONDS + T.MIN_PARSE_SECONDS < hooks.DEADLINE_SECONDS
    assert T.TAIL_RESERVE_SECONDS >= 1.0  # persist (to_json + fsync'd write) + summarize were measured at ~1 s


# -- _valid_state: exact types and shapes that would otherwise reach summarize
def _one_message(**over):
    st = T.TranscriptState()
    m = {"t": 1.0, "model": "claude-opus-5-5", "f": [0] * len(T.USAGE_FIELDS), "tier": "s", "speed": "s",
         "refusal": False}
    m.update(over)
    st.messages = {"m": [m["t"], m["model"], m["f"], m["tier"], m["speed"], m["refusal"]]}
    return st


@pytest.mark.parametrize("over", [{"model": 5}, {"model": None}, {"tier": 1}, {"speed": None}, {"refusal": 1},
                                  {"refusal": None}, {"f": [0] * (len(T.USAGE_FIELDS) - 1)},
                                  {"f": [0] * (len(T.USAGE_FIELDS) + 1)}, {"f": [0.0] * len(T.USAGE_FIELDS)},
                                  {"f": [True] + [0] * (len(T.USAGE_FIELDS) - 1)},
                                  {"f": [-1] + [0] * (len(T.USAGE_FIELDS) - 1)},
                                  {"f": [T.MAX_TOKEN_COUNT + 1] + [0] * (len(T.USAGE_FIELDS) - 1)}])
def test_a_malformed_message_row_is_rejected(over):
    assert T._valid_state(_one_message()) is True
    assert T._valid_state(_one_message(**over)) is False


def test_message_row_length_and_type_are_checked():
    ok = _one_message().messages["m"]
    for bad in (ok[:5], ok + [None], tuple(ok), {"a": 1}, "abcdef", None):
        st = T.TranscriptState()
        st.messages = {"m": bad}
        assert T._valid_state(st) is False
    st = _one_message()
    st.messages["m"][2][0] = T.MAX_TOKEN_COUNT  # exactly the cap is fine
    assert T._valid_state(st) is True


def test_summarize_window_bounds_are_inclusive_and_rows_without_ts_need_no_window():
    st = T.TranscriptState()
    z = [0] * len(T.USAGE_FIELDS)
    st.messages = {"a": [10.0, "m", z, "s", "s", False], "b": [20.0, "m", z, "s", "s", False],
                   "c": [30.0, "m", z, "s", "s", True], "n": [None, "m", z, "s", "s", False]}
    assert st.summarize()["usage"]["m"]["api_calls"] == 4
    assert st.summarize(since=10.0, until=20.0)["usage"]["m"]["api_calls"] == 2  # both bounds inclusive, None out
    assert st.summarize(since=11.0)["usage"]["m"]["api_calls"] == 2
    assert st.summarize(until=19.0)["usage"]["m"]["api_calls"] == 1


# ------------------------------------------------------------- sharded session state (CCPLUGIN-28)
def _shard_path(state, path):
    return os.path.join(state + T.SHARDS_SUFFIX, T._shard_name(path))


def _grow(path, mid, ts="2026-11-21T10:05:00.000Z"):
    with open(path, "a") as fh:
        fh.write(json.dumps(_asst(mid, ts)) + "\n")


def test_fork_replay_counts_once_across_shards_and_across_sessions(tmp_path, data_dir):
    # Inside one session state: a file replaying another's message ids (as a fork does) counts each message once.
    main = tmp_path / "sess.jsonl"
    shutil.copy(MAIN, main)
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    shutil.copy(FORK_PATH, sub / "agent-fork.jsonl")
    state = str(data_dir / "state.json")
    st = _upd(state, str(main))
    _, one_state = _parse(MAIN, FORK_PATH)
    _, main_only = _parse(MAIN)
    got = st.summarize()["usage"]["claude-opus-5-5"]["api_calls"]
    assert got == one_state["usage"]["claude-opus-5-5"]["api_calls"] == main_only["usage"]["claude-opus-5-5"]["api_calls"] + 1
    # Across sessions (a real fork is a new session, so a new state): merging the two states counts once too, and the
    # fork's own run, windowed from its bound time, still sees only its one new message.
    parent = T.update_state(str(data_dir / "parent.json"), str(MAIN))
    fork = T.update_state(str(data_dir / "fork.json"), str(FORK_PATH))
    both = T.merge_states([parent.merged(), fork.merged()]).summarize()
    assert both["usage"]["claude-opus-5-5"]["api_calls"] == got
    s = fork.summarize(since=_epoch("2026-11-21T11:00:00.000Z"))
    assert s["usage"]["claude-opus-5-5"]["api_calls"] == 1 and s["human"]["prompt_count"] == 0


def test_a_call_restores_and_rewrites_only_the_shards_of_files_that_grew(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=40)
    for _ in range(5):  # catch up (at most MAX_SHARDS_PER_CALL shards per call)
        if _upd(state, main) is None:
            break
    assert T.unchanged(state, main)
    target = os.path.join(sub, "agent-a7.jsonl")
    _grow(target, "s7b")
    calls = _spy_restore(monkeypatch)
    fs = load_speckeeper("fsutil")
    real, written = fs.atomic_write, []
    monkeypatch.setattr(fs, "atomic_write", lambda p, d, mode=0o600, **kw: written.append(p) or real(p, d, mode, **kw))
    st = _upd(state, main)
    assert calls == [1] and list(st.shards) == [target]  # one shard restored, not forty-one
    assert written == [_shard_path(state, target), state, state + T.STAT_SUFFIX]
    assert set(st.merged([target]).messages) == {"s7", "s7b"} and len(st.shards) == 1
    assert set(st.merged().messages) >= {"m0", "s0", "s39", "s7b"} and len(st.shards) == 41  # on demand only


def test_a_subagent_run_sees_only_its_own_file(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=2)
    st = _upd(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    assert set(st.merged([a0]).messages) == {"s0"}
    assert st.summarize(paths=[a0])["usage"]["claude-opus-5-5"]["api_calls"] == 1
    assert st.summarize(paths=[main])["usage"]["claude-opus-5-5"]["api_calls"] == 1
    assert st.summarize()["usage"]["claude-opus-5-5"]["api_calls"] == 3


def test_shards_per_call_are_capped_and_every_waiting_file_gets_its_turn(tmp_path, data_dir, monkeypatch):
    monkeypatch.setattr(T, "MAX_SHARDS_PER_CALL", 2)
    main, sub, state = _session(tmp_path, n_sub=5)  # six files need a shard
    st = T.update_state(state, main)
    assert len(st.shards) == 2 and not T.mark_reported(state, st)  # not done: no fast path yet
    assert st.summarize()["complete"] is False
    # The main file keeps growing on every call; the waiting subagents are still served oldest-wait first.
    for i in range(10):
        _grow(main, "m%d" % (i + 1))
        st = T.update_state(state, main)
        if T.mark_reported(state, st):
            break
    else:
        _grow(main, "never")
    assert set(st.merged().messages) >= {"m0", "s0", "s1", "s2", "s3", "s4"}
    assert i < 6


def test_a_shard_ahead_of_its_index_is_never_counted_twice(tmp_path, data_dir, monkeypatch):
    # A crash after the shard write and before the index write leaves the index behind; the shard's own offset wins.
    main, sub, state = _session(tmp_path, n_sub=1)
    _upd(state, main)
    _grow(main, "m1")
    fs = load_speckeeper("fsutil")
    real = fs.atomic_write

    def boom(path, data, mode=0o600, **kw):
        if path == state:
            raise KeyboardInterrupt  # the watchdog, between the shard and the index
        return real(path, data, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", boom)
    with pytest.raises(KeyboardInterrupt):
        T.update_state(state, main)
    monkeypatch.setattr(fs, "atomic_write", real)
    st = _upd(state, main)
    one = T.TranscriptState()
    one.consume_all(main)
    assert st.merged([main]).counters["rows"] == one.counters["rows"] == 2
    assert st.merged([main]).offsets[main] == os.path.getsize(main)


@pytest.mark.parametrize("how", ["corrupt", "foreign", "missing"])
def test_a_lost_or_foreign_shard_rereads_its_file_from_zero(tmp_path, data_dir, how):
    main, sub, state = _session(tmp_path, n_sub=1)
    _upd(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    sp = _shard_path(state, a0)
    if how == "corrupt":
        with open(sp, "w") as fh:
            fh.write("{not json")
    elif how == "foreign":
        shutil.copy(_shard_path(state, main), sp)  # holds another file's offsets: never trusted for this one
    else:
        os.unlink(sp)
    _grow(a0, "s0b")
    st = _upd(state, main)
    assert set(st.merged([a0]).messages) == {"s0", "s0b"} and st.merged([a0]).counters["rows"] == 2


@pytest.mark.parametrize("how", ["eio", "oversize", "fifo"])
def test_an_unreadable_shard_raises_and_nothing_is_written(tmp_path, data_dir, monkeypatch, how):
    main, sub, state = _session(tmp_path, n_sub=1)
    _upd(state, main)
    _grow(main, "m1")
    sp = _shard_path(state, main)
    if how == "fifo":
        os.unlink(sp)
        os.mkfifo(sp)
    before = {p: os.stat(p).st_mtime_ns for p in (state, state + T.STAT_SUFFIX)}
    if how == "eio":
        real_read_state = T._read_state
        monkeypatch.setattr(T, "_read_state", lambda p: real_read_state(p) if p == state else
                            (_ for _ in ()).throw(OSError(5, "EIO")))
    elif how == "oversize":
        size = os.path.getsize(state)
        monkeypatch.setattr(T, "MAX_STATE_BYTES", size)  # the index fits, the main shard does not
        assert os.path.getsize(sp) > size
    with pytest.raises(OSError):
        T.update_state(state, main)
    assert {p: os.stat(p).st_mtime_ns for p in before} == before


def test_a_symlinked_shard_directory_is_refused(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=1)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(str(elsewhere), state + T.SHARDS_SUFFIX)
    with pytest.raises(OSError):
        T.update_state(state, main)
    assert os.listdir(elsewhere) == [] and not os.path.exists(state)


def test_a_pre_sharding_single_file_state_is_replaced_by_a_fresh_index(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=2)
    old = T.TranscriptState()
    old.consume_many(T.transcript_files(main)[0])
    load_speckeeper("fsutil").atomic_write(state, old.to_json().encode())
    st = _upd(state, main)
    assert set(st.merged().messages) == {"m0", "s0", "s1"} and st.merged().counters["rows"] == 3
    assert json.loads(open(state).read())["layout"] == T._INDEX_LAYOUT and _upd(state, main) is None


@pytest.mark.parametrize("bad", [{"layout": 1}, {"layout": 3}, {"seen": {"a": -1}}, {"prompts": {"a": {"p": -1}}},
                                 {"prompts": {"a": []}}, {"prompts": None}, {"seq": -1}, {"seq": True}, {"offsets": []}, {"offsets": {"a": -1}},
                                 {"waiting": {"a": 1.5}}, {"deferred": None}, {"v": 1}])
def test_a_malformed_index_is_a_fresh_index_and_costs_no_count(tmp_path, data_dir, bad):
    main, sub, state = _session(tmp_path, n_sub=1)
    _upd(state, main)
    d = json.loads(open(state).read())
    d.update(bad)
    load_speckeeper("fsutil").atomic_write(state, json.dumps(d).encode())
    st = _upd(state, main)  # every file is checked against its shard; the shards' offsets win
    assert set(st.merged().messages) == {"m0", "s0"} and st.merged().counters["rows"] == 2


def test_a_vanished_subagent_keeps_its_facts(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=2)
    _upd(state, main)
    gone = os.path.join(sub, "agent-a1.jsonl")
    os.unlink(gone)
    st = _upd(state, main)
    assert gone in st.known_paths() and "s1" in st.merged().messages and gone not in st.paths


def test_merge_states_resolves_a_tool_error_whose_tool_use_is_in_another_state(tmp_path):
    a, b = T.TranscriptState(), T.TranscriptState()
    a.consume_all(str(_write(tmp_path, [_asst("m1", "2026-11-21T10:00:00.000Z", tool=("toolu_1", "Bash"))], "a.jsonl")))
    b.consume_all(str(_write(tmp_path, [_user("u1", "2026-11-21T10:00:01.000Z", content=[
        {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True}])], "b.jsonl")))
    assert b.pending_errors and b.summarize()["errors"]["tool_errors"] == {"unknown": 1}
    m = T.merge_states([a, b])
    assert m.summarize()["errors"]["tool_errors"] == {"Bash": 1} and not m.pending_errors
    assert a.tool_names == {"toolu_1": "Bash"} and b.pending_errors  # the inputs are not modified


# ------------------------------------------------------------- sharded state: gate additions (test-engineer, CCPLUGIN-28)
def _spy_writes(monkeypatch):
    fs = load_speckeeper("fsutil")
    real, written = fs.atomic_write, []
    monkeypatch.setattr(fs, "atomic_write", lambda p, d, mode=0o600, **kw: written.append(p) or real(p, d, mode, **kw))
    return written


def _catch_up(state, main, n=10):
    for _ in range(n):
        if _upd(state, main) is None:
            return
    raise AssertionError("never caught up")


def _edit_index(state, **over):
    d = json.loads(open(state).read())
    d.update(over)
    load_speckeeper("fsutil").atomic_write(state, json.dumps(d).encode())


def test_a_selected_shard_that_made_no_progress_is_not_rewritten(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=2)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    _grow(main, "m1")
    _grow(a0, "s0b")
    before = {p: os.stat(_shard_path(state, p)).st_mtime_ns for p in (main, a0)}
    written = _spy_writes(monkeypatch)
    st = T.update_state(state, main, budget=T.Budget(max_bytes=0))  # spent before the first byte: no progress at all
    assert set(st.shards) == {main, a0}  # restored ...
    assert written == [state]  # ... but not rewritten; only the index is
    assert {p: os.stat(_shard_path(state, p)).st_mtime_ns for p in (main, a0)} == before
    assert not os.path.exists(state + T.STAT_SUFFIX) and not T.mark_reported(state, st)  # not done
    assert st.summarize()["complete"] is False
    assert set(st.waiting) == {main, a0}  # unfinished: they wait for the next call
    st = _upd(state, main)  # the next call reads them and writes their shards
    assert {"m1", "s0b"} <= set(st.merged().messages)


def test_a_shard_whose_file_shrank_is_reread_and_rewritten(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    with open(a0, "w") as fh:  # rewritten, shorter than the saved offset (a one-byte-shorter message id)
        fh.write(json.dumps(_asst("x", "2026-11-21T10:00:00.000Z")) + "\n")
    assert os.path.getsize(a0) < T.TranscriptState.from_json(open(_shard_path(state, a0)).read()).offsets[a0]
    written = _spy_writes(monkeypatch)
    st = _upd(state, main)
    assert written[:2] == [_shard_path(state, a0), state] and _shard_path(state, main) not in written
    sh = T.TranscriptState.from_json(open(_shard_path(state, a0)).read())
    assert sh.counters["resets"] == 1 and set(sh.messages) == {"s0", "x"} and sh.offsets[a0] == os.path.getsize(a0)
    assert json.loads(open(state).read())["offsets"][a0] == os.path.getsize(a0)


def test_deferred_files_go_first_then_waiting_oldest_first_and_waiting_clears(tmp_path, data_dir, monkeypatch):
    monkeypatch.setattr(T, "MAX_SHARDS_PER_CALL", 1)
    main, sub, state = _session(tmp_path, n_sub=2)
    a0, a1 = (os.path.join(sub, "agent-a%d.jsonl" % i) for i in (0, 1))
    _catch_up(state, main)
    assert json.loads(open(state).read())["waiting"] == {}
    for p, mid in ((main, "m1"), (a0, "s0b"), (a1, "s1b")):
        _grow(p, mid)
    _edit_index(state, deferred={a1: 1})  # a1 is deferred: first, whatever its place in the listing
    st = T.update_state(state, main)
    assert list(st.shards) == [a1] and st.deferred == {} and set(st.waiting) == {main, a0}
    behind = st.summarize(paths=[main])  # not read this call: behind comes from the index offset
    assert behind["complete"] is False and st.behind[main] == os.path.getsize(main) - len(
        json.dumps(_asst("m0", "2026-11-21T10:00:00.000Z")) + "\n")
    assert st.summarize()["complete"] is False and not T.mark_reported(state, st)
    # a file that grows now has no wait entry: it queues behind the two that already wait
    _grow(a1, "s1c")
    order = []
    for _ in range(4):
        st = T.update_state(state, main)
        order.append(list(st.shards))
        if T.mark_reported(state, st):
            break
    assert order == [[main], [a0], [a1]]
    assert json.loads(open(state).read())["waiting"] == {} and st.summarize()["complete"] is True
    assert {"m1", "s0b", "s1b", "s1c"} <= set(st.merged().messages)


def test_files_beyond_the_cap_are_behind_and_merged_paths_are_scoped(tmp_path, data_dir, monkeypatch):
    monkeypatch.setattr(T, "MAX_SHARDS_PER_CALL", 2)
    main, sub, state = _session(tmp_path, n_sub=5)
    st = T.update_state(state, main)
    served, waiting = set(st.shards), [p for p in st.paths if p not in st.shards]
    assert len(served) == 2 and len(waiting) == 4 and main in served
    assert st.summarize(paths=sorted(served))["complete"] is True
    for p in waiting:
        assert st.merged([p]).behind == {p: os.path.getsize(p)}  # never read: the whole file is behind
        assert st.summarize(paths=[p])["complete"] is False
    assert set(st.merged(sorted(served)).behind) <= served  # exactly the asked-for paths, nothing from the others
    assert not any(st.merged(sorted(served)).behind.values())
    assert st.summarize()["complete"] is False


def test_a_slow_shard_restore_that_leaves_no_time_writes_nothing(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    _grow(main, "m9")
    snap = lambda: {p: open(p, "rb").read() for p in (state, state + T.STAT_SUFFIX, *(
        os.path.join(state + T.SHARDS_SUFFIX, n) for n in os.listdir(state + T.SHARDS_SUFFIX)))}
    before = snap()
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    real = T._read_state
    monkeypatch.setattr(T, "_read_state", lambda p: (now.__setitem__(0, now[0] + 9.5), real(p))[1] if p != state else real(p))
    written = _spy_writes(monkeypatch)
    with pytest.raises(TimeoutError):  # 10 s to the watchdog; the shard restore takes 9.5 of them
        T.update_state(state, main, deadline_at=1010.0)
    assert written == [] and snap() == before


def test_a_shard_directory_that_is_not_ours_or_not_a_directory_is_refused(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    _grow(main, "m9")
    before = {p: open(p, "rb").read() for p in (state, state + T.STAT_SUFFIX, _shard_path(state, main))}

    class _Os:  # only transcript.py's view of os: another uid owns everything it lstat()s
        def __getattr__(self, name):
            return getattr(os, name)

        def getuid(self):
            return os.getuid() + 1

    with monkeypatch.context() as m:
        m.setattr(T, "os", _Os())
        with pytest.raises(OSError, match="shard directory"):
            T.update_state(state, main)
    assert {p: open(p, "rb").read() for p in before} == before
    # not a directory at all
    shutil.rmtree(state + T.SHARDS_SUFFIX)
    open(state + T.SHARDS_SUFFIX, "w").close()
    with pytest.raises(OSError, match="shard directory"):
        T.update_state(state, main)
    assert os.path.isfile(state + T.SHARDS_SUFFIX) and open(state, "rb").read() == before[state]


def _state_with(**kw):
    s = T.TranscriptState()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_merge_states_caps_and_keeps_the_first_human_time_and_does_not_touch_its_inputs():
    import copy
    big = T.MAX_TOKEN_COUNT
    a = _state_with(versions={"1.0.%d" % i: big for i in range(10)}, unknown_usage_keys=["a%d" % i for i in range(40)],
                    human={"p1": 10.0}, messages={"m": [1.0, "old", {}, None, None, False]})
    a.counters.update(rows=big, bad_lines=5)
    b = _state_with(versions={"2.0.%d" % i: 3 for i in range(10)} | {"1.0.0": 7}, unknown_usage_keys=["a1", "b0", "b1"] + ["c%d" % i for i in range(40)],
                    human={"p1": 20.0, "p2": 30.0}, messages={"m": [2.0, "new", {}, None, None, False]})
    b.counters.update(rows=big, bad_lines=6)
    snap = [copy.deepcopy(vars(x)) for x in (a, b)]
    m = T.merge_states([a, b])
    assert len(m.versions) == T.MAX_VERSIONS and m.versions["1.0.0"] == big  # clamped; an existing key still adds
    assert all(k in m.versions for k in a.versions)  # the first state's keys were taken first
    assert len(m.unknown_usage_keys) == 50 and len(set(m.unknown_usage_keys)) == 50 and m.unknown_usage_keys[:41] == a.unknown_usage_keys + ["b0"]
    assert m.counters["rows"] == big and m.counters["bad_lines"] == 11
    assert m.human == {"p1": 10.0, "p2": 30.0}  # the first state's time for p1
    assert m.messages["m"][1] == "new"  # the later state wins
    assert [vars(x) for x in (a, b)] == snap


def test_merge_states_of_nothing_is_an_empty_state():
    assert T.merge_states([]).summarize()["complete"] is True


def test_a_wrong_index_offset_heals_from_the_shard_without_a_rewrite(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    _edit_index(state, offsets={main: 10 ** 6})  # a hint that is simply wrong (and larger than the file)
    written = _spy_writes(monkeypatch)
    st = _upd(state, main)
    assert st is not None and written[0] == state and _shard_path(state, main) not in written  # shard's offset won
    assert st.merged().counters["rows"] == 2
    assert json.loads(open(state).read())["offsets"][main] == os.path.getsize(main)


def test_a_vanished_or_non_regular_file_needs_no_work_and_is_not_restored(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=2)
    _catch_up(state, main)
    a1 = os.path.join(sub, "agent-a1.jsonl")
    os.unlink(a1)
    os.mkdir(a1)  # listed paths are regular files only; a directory in its place is not one
    _grow(main, "m1")
    st = T.update_state(state, main)
    assert list(st.shards) == [main] and a1 not in st.paths
    assert st.summarize(paths=[a1])["usage"]["claude-opus-5-5"]["api_calls"] == 1  # its facts are kept
    assert st.summarize(paths=[a1])["complete"] is True
    assert not st._needs_work(a1, None) and st._needs_work(main, (1, 0, 0, 0)) is True


def test_force_with_nothing_new_restores_no_shard_and_writes_only_the_index(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    calls, written = _spy_restore(monkeypatch), _spy_writes(monkeypatch)
    st = T.update_state(state, main, force=True)
    assert calls == [] and st.shards == {} and written == [state]
    assert set(st.merged().messages) == {"m0", "s0"} and st.summarize()["complete"] is True


def test_a_missing_shard_for_an_unchanged_file_is_not_silently_complete(tmp_path, data_dir):
    # The index says the file is fully read, the shard is gone, the file did not change: the facts are lost, and the
    # summary must not claim it is complete (a finding if this fails: it would under-count with complete=True).
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    os.unlink(_shard_path(state, a0))
    _grow(main, "m1")
    st = T.update_state(state, main)
    s = st.summarize(paths=[a0])
    assert "s0" in st.merged([a0]).messages and s["complete"] is True  # re-read from 0: recovered, not lost
    assert st.merged([a0]).counters["rows"] == 1


def test_a_corrupt_shard_of_an_unchanged_file_is_reported_incomplete(tmp_path, data_dir):
    # A shard that exists but restores fresh is only seen when restored; its summary must then say incomplete.
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    with open(_shard_path(state, a0), "w") as fh:
        fh.write("{not json")
    _grow(main, "m1")
    st = T.update_state(state, main)
    s = st.summarize(paths=[a0])
    assert s["complete"] is False and s["behind_bytes"] == os.path.getsize(a0)


# ---- CCPLUGIN-28 gate round 1 rework (reviewer, architecture, reliability, performance) ------------------------
def _msg(ts, f, refusal=False):
    return [ts, "claude-opus-5-5", f, "standard", "normal", refusal]


@pytest.mark.parametrize("case", ["usageless_later", "refusal_earlier", "timestampless_later"])
def test_merge_states_merges_a_repeated_message_field_by_field(case):
    a, b = T.TranscriptState(), T.TranscriptState()
    full, zero = [100, 50, 0, 0, 0, 0, 0, 0], [0] * len(T.USAGE_FIELDS)
    if case == "usageless_later":
        a.messages["x"], b.messages["x"] = _msg(1.0, full), _msg(2.0, zero)
    elif case == "refusal_earlier":
        a.messages["x"], b.messages["x"] = _msg(1.0, full, refusal=True), _msg(2.0, full)
    else:
        a.messages["x"], b.messages["x"] = _msg(1.0, full), _msg(None, full)
    m = T.merge_states([a, b])
    u = m.summarize()["usage"]["claude-opus-5-5"]
    assert u["input"] == 100 and u["output"] == 50 and u["api_calls"] == 1  # never zeroed by a usage-less row
    assert m.summarize()["errors"]["refusals"] == (1 if case == "refusal_earlier" else 0)
    assert m.messages["x"][0] == (1.0 if case == "timestampless_later" else 2.0)
    assert a.messages["x"][2] == full and b.messages["x"][0] in (2.0, None)  # inputs untouched


def test_merge_states_equals_one_state_on_a_usageless_replay(tmp_path):
    r = _asst("x", "2026-11-21T10:00:00.000Z", out=50)
    bare = json.loads(json.dumps(r))
    del bare["message"]["usage"]
    fa, fb = _write(tmp_path, [r], "a.jsonl"), _write(tmp_path, [bare], "b.jsonl")
    one, _ = _parse(fa, fb)
    a, b = T.TranscriptState(), T.TranscriptState()
    a.consume_all(str(fa))
    b.consume_all(str(fb))
    assert T.merge_states([a, b]).summarize()["usage"] == one.summarize()["usage"]


def test_the_main_transcript_is_never_frozen_behind_a_cold_catch_up(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=80)  # 81 files, cap 16: a backlog for six calls
    for i in range(4):
        _grow(main, "mx%d" % i)
        st = T.update_state(state, main)
        assert {"mx%d" % j for j in range(i + 1)} <= set(st.merged([main]).messages)  # main read on EVERY call
        assert st.summarize(paths=[main])["complete"] is True
        assert not T.mark_reported(state, st)  # the backlog is still draining


def test_priority_files_take_the_first_slots(tmp_path, data_dir, monkeypatch):
    monkeypatch.setattr(T, "MAX_SHARDS_PER_CALL", 2)
    main, sub, state = _session(tmp_path, n_sub=6)
    mine = os.path.join(sub, "agent-a5.jsonl")
    st = T.update_state(state, main, priority=[mine, main])
    assert set(st.shards) == {mine, main} and st.summarize(paths=[mine])["complete"] is True


def test_an_unknown_or_alias_path_is_never_a_complete_zero(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=1)
    st = _upd(state, main)
    alias = os.path.join(sub, "..", "subagents", "agent-a0.jsonl")
    s = st.summarize(paths=[alias])
    assert s["usage"] == {} and s["complete"] is False
    assert st.human([alias])["complete"] is False
    assert st.summarize(paths=[os.path.join(sub, "agent-a0.jsonl")])["complete"] is True


def test_a_child_run_takes_prompts_from_main_without_its_usage_or_restoring_main(tmp_path, data_dir, monkeypatch):
    main = tmp_path / "sess.jsonl"
    main.write_text("".join(json.dumps(r) + "\n" for r in [
        _asst("m0", "2026-11-21T10:00:00.000Z"), _hp("00000000-0000-4000-8000-000000000101", "2026-11-21T10:00:05.000Z",
                                                    "00000000-0000-4000-8000-0000000000p1".replace("p", "a")),
        _asst("m1", "2026-11-21T10:00:06.000Z")]))
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    a0 = sub / "agent-a0.jsonl"
    a0.write_text(json.dumps(_asst("s0", "2026-11-21T10:00:07.000Z")) + "\n")
    state = str(data_dir / "state.json")
    _catch_up(state, str(main))
    _grow(str(a0), "s1", "2026-11-21T10:00:08.000Z")
    calls = _spy_restore(monkeypatch)
    st = T.update_state(state, str(main))
    run = st.summarize(paths=[str(a0)])
    h = st.human([str(main)], since=_epoch("2026-11-21T10:00:00.000Z"))
    assert run["usage"]["claude-opus-5-5"]["api_calls"] == 2  # s0, s1: none of main's m0/m1
    assert h["prompt_count"] == 1 and h["complete"] is True and calls == [1]  # only a0's shard was restored
    one = T.TranscriptState()
    one.consume_all(str(main))
    assert h["prompt_ids"] == one.summarize(since=_epoch("2026-11-21T10:00:00.000Z"))["human"]["prompt_ids"]
    assert st.human([str(main)], since=_epoch("2026-11-21T10:00:05.000Z"))["prompt_count"] == 0  # AT since: not one


def test_consumed_is_the_shards_own_offset(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=1)
    st = _upd(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    assert st.consumed(a0) == os.path.getsize(a0) and st.consumed(main) == os.path.getsize(main)


def test_a_shard_behind_its_index_is_healed_and_never_arms_the_fast_path(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    with open(_shard_path(state, a0), "w") as fh:
        fh.write("{not json")  # corrupt, and the file never grows again (a finished subagent)
    _grow(main, "m1")
    st = T.update_state(state, main)
    assert st.summarize(paths=[a0])["complete"] is False
    assert not T.mark_reported(state, st)  # this result must not arm the fast path
    st = T.update_state(state, main)  # the healed index sends the file back to be re-read from 0
    assert "s0" in st.merged([a0]).messages and st.summarize(paths=[a0])["complete"] is True
    assert T.mark_reported(state, st) and T.update_state(state, main) is None


def test_heal_skips_an_index_another_call_replaced(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    os.unlink(_shard_path(state, a0))
    _grow(main, "m1")
    st = T.update_state(state, main)  # (re-reads a0: its shard was missing)
    st.shards[a0] = T.TranscriptState()  # simulate a shard that lags its index
    _grow(main, "m2")
    other = T.update_state(state, main)  # another hook replaces the index meanwhile
    before = open(state, "rb").read()
    assert st.summarize(paths=[a0])["complete"] is False and open(state, "rb").read() == before
    assert other is not None


def test_restores_stop_while_time_is_short_and_the_rest_wait(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=5)
    _catch_up(state, main)
    for i in range(5):
        _grow(os.path.join(sub, "agent-a%d.jsonl" % i), "sx%d" % i)
    _grow(main, "mx")
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    real = T.TranscriptState.from_json.__func__
    monkeypatch.setattr(T.TranscriptState, "from_json",
                        classmethod(lambda cls, d: (now.__setitem__(0, now[0] + 0.5), real(cls, d))[1]))
    # 3.0 s: after 2 restores (1.0 s) only 2.0 - 1.2 - 0.2 = 0.6 s is left, less than... still > 0.5: a third fits;
    # after 3 restores 0.1 s < 0.5 s: stop. Raising would freeze the state on every call; trimming does not.
    st = T.update_state(state, main, deadline_at=1000.0 + T.TAIL_RESERVE_SECONDS + T.MIN_PARSE_SECONDS + 1.6)
    assert 1 <= len(st.shards) < 6 and main in st.shards and st.summarize(paths=[main])["complete"] is True
    assert not T.mark_reported(state, st) and set(st.waiting) == set(st.paths) - set(st.shards)


def test_shard_writes_stop_at_the_persist_deadline_and_lose_nothing(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=4)
    _catch_up(state, main)
    for i in range(4):
        _grow(os.path.join(sub, "agent-a%d.jsonl" % i), "sx%d" % i)
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    fs = load_speckeeper("fsutil")
    real = fs.atomic_write

    def slow(path, data, mode=0o600, **kw):
        now[0] += 1.0  # every shard write takes 1 s
        return real(path, data, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", slow)
    st = T.update_state(state, main, deadline_at=1000.0 + 3.0)
    monkeypatch.setattr(fs, "atomic_write", real)
    monkeypatch.setattr(T, "_monotonic", __import__("time").monotonic)
    assert not T.mark_reported(state, st)  # not everything persisted: no fast path
    _catch_up(state, main)
    st = T.update_state(state, main, force=True)
    for i in range(4):
        p = os.path.join(sub, "agent-a%d.jsonl" % i)
        assert set(st.merged([p]).messages) == {"s%d" % i, "sx%d" % i} and st.merged([p]).counters["rows"] == 2


def test_the_shard_directory_is_fsynced_before_the_index(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=1)
    fs = load_speckeeper("fsutil")
    order, real_w, real_d = [], fs.atomic_write, T._fsync_dir
    monkeypatch.setattr(fs, "atomic_write", lambda p, d, mode=0o600, **kw: order.append(("write", p)) or real_w(p, d, mode, **kw))
    monkeypatch.setattr(T, "_fsync_dir", lambda p: order.append(("fsync", p)) or real_d(p))
    T.update_state(state, main)
    shards = state + T.SHARDS_SUFFIX
    assert order.index(("fsync", shards)) < order.index(("write", state))
    assert ("fsync", os.path.dirname(shards)) in order  # the new directory's own entry is durable too


def test_every_shard_write_skips_its_own_dir_fsync_and_one_batch_fsync_follows(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=2)
    fs = load_speckeeper("fsutil")
    shards = state + T.SHARDS_SUFFIX
    order, real_w, real_d = [], fs.atomic_write, T._fsync_dir

    def spy_w(p, d, mode=0o600, **kw):
        order.append(("write", p, kw))
        return real_w(p, d, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", spy_w)
    monkeypatch.setattr(T, "_fsync_dir", lambda p: order.append(("fsync", p, None)) or real_d(p))
    T.update_state(state, main)
    shard_writes = [i for i, e in enumerate(order) if e[0] == "write" and os.path.dirname(e[1]) == shards]
    assert len(shard_writes) >= 2
    assert all(order[i][2].get("sync_dir") is False for i in shard_writes)
    batch = [i for i, e in enumerate(order) if e[:2] == ("fsync", shards)]
    assert batch and max(shard_writes) < batch[-1]


def test_stale_temp_files_in_the_shard_directory_are_swept(tmp_path, data_dir):
    main, sub, state = _session(tmp_path, n_sub=1)
    _upd(state, main)
    d = state + T.SHARDS_SUFFIX
    old, young = os.path.join(d, ".tmp-old"), os.path.join(d, ".tmp-young")
    for p in (old, young):
        open(p, "w").close()
    os.utime(old, (1, 1))
    ss = T.SessionState(state)
    names = ss._shard_names()
    assert not os.path.exists(old) and os.path.exists(young) and not any(n.startswith(".tmp-") for n in names)


def test_many_files_with_an_unterminated_last_line_still_arm_the_fast_path(tmp_path, data_dir):
    n = T.MAX_SHARDS_PER_CALL + 1
    main, sub, state = _session(tmp_path, n_sub=n)
    for i in range(n):
        with open(os.path.join(sub, "agent-a%d.jsonl" % i), "a") as fh:
            fh.write('{"type": "assistant", "partial')  # a subagent killed mid-write
    for calls in range(1, -(-n // T.MAX_SHARDS_PER_CALL) + 3):
        if _upd(state, main) is None:
            break
    # armed by call calls-1 (the call that returned None was already the fast path); the base layout armed it in 2
    assert T.unchanged(state, main) and calls - 1 <= -(-(n + 1) // T.MAX_SHARDS_PER_CALL) + 1


def test_an_unwritten_shards_index_entry_is_rolled_back_whole(tmp_path, data_dir, monkeypatch):
    main, sub, state = _session(tmp_path, n_sub=4)
    _catch_up(state, main)
    files = [os.path.join(sub, "agent-a%d.jsonl" % i) for i in range(4)]
    for i, p in enumerate(files):
        with open(p, "a") as fh:
            fh.write(json.dumps(_hp("00000000-0000-4000-8000-00000000010%d" % i, "2026-11-21T10:05:0%d.000Z" % i,
                                    "00000000-0000-4000-8000-00000000020%d" % i)) + "\n")
            fh.write(json.dumps(_asst("sx%d" % i, "2026-11-21T10:06:00.000Z")) + "\n")
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    fs = load_speckeeper("fsutil")
    real = fs.atomic_write

    def slow(path, data, mode=0o600, **kw):
        now[0] += 1.0
        return real(path, data, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", slow)
    st = T.update_state(state, main, deadline_at=1000.0 + 3.0)
    monkeypatch.setattr(fs, "atomic_write", real)
    on_disk = T.SessionState._from_index(state, open(state, "rb").read())  # what a later call sees: the persisted index
    unwritten = 0
    for p in files:
        raw = open(_shard_path(state, p), "rb").read()
        disk = T.TranscriptState.from_json(raw.decode())
        wrote = disk.offsets.get(p, 0) == os.path.getsize(p)
        unwritten += not wrote
        for ss in (st, on_disk):  # the live result and the persisted index agree with the shard on disk
            assert ss.offsets.get(p, 0) == disk.offsets.get(p, 0)
            assert set(ss.prompts.get(p, {})) == set(disk.human)
            assert (ss.seen.get(p) == os.path.getsize(p)) == wrote  # an unwritten shard is never 'seen' at its new size
    assert 0 < unwritten < 4  # some shards were written, some not: the deadline bit mid-way


@pytest.mark.parametrize("cut", ["subagent", "main"])
def test_an_unwritten_shard_is_reported_incomplete_in_summary_and_human(tmp_path, data_dir, monkeypatch, cut):
    # architecture P1 / reliability N1 (gate round 2): a shard whose write the persist deadline cut off must never
    # summarise as complete from its older on-disk facts.
    main, sub, state = _session(tmp_path, n_sub=3)
    _catch_up(state, main)
    files = [os.path.join(sub, "agent-a%d.jsonl" % i) for i in range(3)]
    for i, p in enumerate(files):
        _grow(p, "sx%d" % i)
    _grow(main, "mx")
    _grow(main, "mx2")
    with open(main, "a") as fh:
        fh.write(json.dumps(_hp("00000000-0000-4000-8000-000000000301", "2026-11-21T10:06:00.000Z",
                                "00000000-0000-4000-8000-000000000401")) + "\n")
    now = [1000.0]
    monkeypatch.setattr(T, "_monotonic", lambda: now[0])
    fs = load_speckeeper("fsutil")
    real, order = fs.atomic_write, []

    def slow(path, data, mode=0o600, **kw):
        order.append(path)
        now[0] += 1.0
        return real(path, data, mode, **kw)

    monkeypatch.setattr(fs, "atomic_write", slow)
    prio = files if cut == "main" else [main]  # shards are written in selection order: main last, or first
    st = T.update_state(state, main, deadline_at=1000.0 + 3.0, priority=prio)
    monkeypatch.setattr(fs, "atomic_write", real)
    cut_off = [p for p in [main] + files if _shard_path(state, p) not in order]
    target = main if cut == "main" else next(p for p in files if p in cut_off)
    assert target in cut_off  # it really was cut off
    assert st.summarize(paths=[target])["complete"] is False
    assert st.human([target])["complete"] is False
    if cut == "main":
        assert st.human([main])["prompt_count"] == 0  # the old facts, and said to be incomplete
    assert not T.mark_reported(state, st)


def test_after_a_heal_every_later_summary_on_the_same_state_stays_incomplete(tmp_path, data_dir):
    # reliability N2 (gate round 2): the heal lowers the index entry; the same SessionState must not then forget the lag.
    main, sub, state = _session(tmp_path, n_sub=1)
    _catch_up(state, main)
    a0 = os.path.join(sub, "agent-a0.jsonl")
    with open(_shard_path(state, a0), "w") as fh:
        fh.write("{not json")
    st = T.update_state(state, main, force=True)
    assert st.summarize(paths=[a0])["complete"] is False  # finds the lag and heals
    assert st.summarize(paths=[a0])["complete"] is False  # ...and still says so
    assert st.merged([a0]).summarize()["complete"] is False and st.human([a0])["complete"] is False
    assert not T.mark_reported(state, st)
    st = T.update_state(state, main)
    assert "s0" in st.merged([a0]).messages and st.summarize(paths=[a0])["complete"] is True


def test_merge_states_keeps_the_earlier_model_when_it_keeps_the_earlier_usage():
    a, b = T.TranscriptState(), T.TranscriptState()
    a.messages["x"] = [1.0, "model-a", [5, 1, 0, 0, 0, 0, 0, 0], "standard", "normal", False]
    b.messages["x"] = [2.0, "model-b", [0] * len(T.USAGE_FIELDS), "unknown", "unknown", False]
    assert list(T.merge_states([a, b]).summarize()["usage"]) == ["model-a"]
