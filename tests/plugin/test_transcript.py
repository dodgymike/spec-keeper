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
