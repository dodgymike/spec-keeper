"""CCPLUGIN-2: the synthetic Claude Code fixtures match the observed shapes and leak nothing.

Shapes were observed on Claude Code 2.1.329 (DECISIONS.md, 2026-11-21 — CCPLUGIN-2). These tests pin the
fixtures to those observations so later tasks (the transcript parser, the binder, the hooks) are built on what
Claude Code actually sends. The privacy tests are DEFAULT-DENY: every string value and key in every fixture must
match an explicit allowlist (synthetic ids, ``/fixture/`` paths, ``<synthetic …>`` placeholders, timestamps, or a
listed enum), so a real payload or transcript cannot be committed here without a deliberate allowlist edit.
No database, no network.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures"
HOOKS = FIX / "hooks"
TRANS = FIX / "transcripts"
SID = "00000000-0000-4000-8000-00000000a001"
FORK = "00000000-0000-4000-8000-00000000a002"
AID = "a0f0f0f0f0f0f0f01"

BASE = {"session_id", "transcript_path", "cwd", "hook_event_name"}
TOOL = BASE | {"permission_mode", "prompt_id", "effort", "tool_name", "tool_input", "tool_use_id"}
STOP = BASE | {"permission_mode", "prompt_id", "effort", "stop_hook_active", "last_assistant_message",
               "background_tasks", "session_crons"}
RESUMED = {"seconds_since_last_response", "context_tokens", "prompt_cache_likely_expired",
           "estimated_cache_write_usd"}
SUB = {"agent_id", "agent_type"}

# Exact key sets observed on 2.1.329 for each case.
EXPECTED_KEYS = {
    "stdin-SessionStart-startup.json": BASE | {"source"},
    "stdin-SessionStart-resume.json": BASE | {"source"} | RESUMED,
    "stdin-SessionStart-fork.json": BASE | {"source"} | RESUMED,
    "stdin-SessionStart-compact.json": BASE | {"source", "model", "prompt_id"},
    "stdin-UserPromptSubmit.json": BASE | {"permission_mode", "prompt", "prompt_id"},
    "stdin-UserPromptSubmit-task-notification.json": BASE | {"permission_mode", "prompt", "prompt_id"},
    "stdin-PreToolUse-Bash.json": TOOL,
    "stdin-PreToolUse-Agent.json": TOOL,
    "stdin-PreToolUse-Bash-subagent.json": TOOL | SUB,
    "stdin-PostToolUse-Bash.json": TOOL | {"tool_response", "duration_ms"},
    "stdin-PostToolUse-Bash-stdout-redirected.json": TOOL | {"tool_response", "duration_ms"},
    "stdin-PostToolUse-Bash-background.json": TOOL | {"tool_response", "duration_ms"},
    "stdin-PostToolUse-Agent.json": TOOL | {"tool_response", "duration_ms"},
    "stdin-PostToolUseFailure-Bash.json": TOOL | {"duration_ms", "error", "is_interrupt"},
    "stdin-UserPromptSubmit-task-notification-shell.json": BASE | {"permission_mode", "prompt", "prompt_id"},
    "stdin-Stop-final.json": STOP,
    "stdin-Stop-shell.json": STOP,
    "stdin-SessionEnd-noprompt.json": BASE | {"reason"},
    "stdin-PostToolUse-Bash-subagent.json": TOOL | SUB | {"tool_response", "duration_ms"},
    "stdin-SubagentStart.json": BASE | SUB | {"prompt_id"},
    "stdin-Stop.json": STOP,
    "stdin-SubagentStop.json": STOP | SUB | {"agent_transcript_path"},
    "stdin-SubagentStop-compaction.json": STOP | SUB | {"agent_transcript_path"},
    "stdin-PreCompact-manual.json": BASE | {"trigger", "custom_instructions", "prompt_id"},
    "stdin-SessionEnd.json": BASE | {"reason", "prompt_id"},
}


def _hook(name: str) -> dict:
    return json.loads((HOOKS / name).read_text(encoding="utf-8"))


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _all_fixture_files() -> list[Path]:
    return sorted(p for p in FIX.rglob("*") if p.is_file())


def test_every_hook_fixture_is_listed():
    assert {p.name for p in HOOKS.glob("*.json")} == set(EXPECTED_KEYS)


@pytest.mark.parametrize("name", sorted(EXPECTED_KEYS))
def test_hook_fixture_has_exactly_the_observed_keys(name):
    d = _hook(name)
    assert set(d) == EXPECTED_KEYS[name]
    event = name.removeprefix("stdin-").split("-")[0].removesuffix(".json")
    assert d["hook_event_name"] == event


def test_agent_id_present_only_inside_a_subagent():
    for name in EXPECTED_KEYS:
        d = _hook(name)
        if d["hook_event_name"] in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            assert ("agent_id" in d) == name.endswith("-subagent.json"), name


def test_subagent_stop_transcript_path_layout():
    d = _hook("stdin-SubagentStop.json")
    main = Path(d["transcript_path"])
    assert Path(d["agent_transcript_path"]) == main.parent / main.stem / "subagents" / f"agent-{d['agent_id']}.jsonl"
    # The compaction SubagentStop has an empty agent_type: consumers must skip it.
    assert _hook("stdin-SubagentStop-compaction.json")["agent_type"] == ""


def test_stdout_redirect_and_background_shapes():
    # stderr is MERGED into stdout; the stderr key is present but empty (DECISIONS row 5).
    plain = _hook("stdin-PostToolUse-Bash.json")["tool_response"]
    assert plain["stdout"] == "SPKOUT\nSPKERR" and plain["stderr"] == ""
    redirected = _hook("stdin-PostToolUse-Bash-stdout-redirected.json")["tool_response"]
    assert redirected["stdout"] == "SPKERR" and redirected["stderr"] == ""
    bg = _hook("stdin-PostToolUse-Bash-background.json")
    assert bg["tool_input"]["run_in_background"] is True
    assert bg["tool_response"]["stdout"] == "" and "backgroundTaskId" in bg["tool_response"]


def test_failing_bash_is_post_tool_use_failure_without_a_response():
    d = _hook("stdin-PostToolUseFailure-Bash.json")
    assert "tool_response" not in d and d["error"].startswith("Exit code ") and "SPKERR" in d["error"]
    assert d["is_interrupt"] is False


def test_task_notifications_link_back_and_shell_reuses_the_turn_prompt_id():
    sub = _hook("stdin-UserPromptSubmit-task-notification.json")
    shell = _hook("stdin-UserPromptSubmit-task-notification-shell.json")
    turn = _hook("stdin-UserPromptSubmit.json")["prompt_id"]
    assert sub["prompt_id"] != turn and shell["prompt_id"] == turn
    for d in (sub, shell):
        assert d["prompt"].startswith("<task-notification>") and "<tool-use-id>toolu_fixture_" in d["prompt"]
    assert "<usage>" in sub["prompt"] and "<usage>" not in shell["prompt"]


def test_stop_is_not_terminal_and_session_end_prompt_id_is_optional():
    assert _hook("stdin-Stop.json")["background_tasks"], "the first Stop fires with a subagent still running"
    assert _hook("stdin-Stop-final.json")["background_tasks"] == []
    assert "prompt_id" not in _hook("stdin-SessionEnd-noprompt.json")


def test_sequences_reference_existing_hook_fixtures():
    seqs = sorted((FIX / "sequences").glob("*.json"))
    assert {p.stem for p in seqs} == {"main-with-async-subagent", "sigkill", "killed-mid-tool", "compaction", "fork",
                                      "failing-bash"}
    for p in seqs:
        events = json.loads(p.read_text(encoding="utf-8"))["events"]
        assert events and all((HOOKS / e).is_file() for e in events), p.name
    names = lambda n: json.loads((FIX / "sequences" / f"{n}.json").read_text(encoding="utf-8"))["events"]  # noqa: E731
    assert "stdin-SessionEnd.json" not in names("sigkill") and names("sigkill")[-1] == "stdin-Stop-shell.json"
    assert _hook("stdin-Stop-shell.json")["background_tasks"][0]["type"] == "shell"
    assert "stdin-SubagentStart.json" not in names("compaction")
    main = names("main-with-async-subagent")
    assert main.index("stdin-Stop.json") < main.index("stdin-SubagentStop.json")


def test_torn_transcript_last_line_has_no_newline():
    raw = (TRANS / "00000000-0000-4000-8000-00000000a003.jsonl").read_bytes()
    assert not raw.endswith(b"\n")
    lines = raw.split(b"\n")
    for line in lines[:-1]:
        json.loads(line)
    with pytest.raises(ValueError):
        json.loads(lines[-1])


def test_session_start_sources_and_fork_gets_a_new_session():
    assert {_hook(f"stdin-SessionStart-{s}.json")["source"] for s in ("startup", "resume", "fork", "compact")} == {
        "startup", "resume", "fork", "compact"}
    assert _hook("stdin-SessionStart-fork.json")["session_id"] == FORK
    assert _hook("stdin-SessionEnd.json")["reason"] == "other"


def _assistant_by_id(rows):
    by = defaultdict(list)
    for r in rows:
        if r.get("type") == "assistant":
            by[r["message"]["id"]].append(r["message"]["usage"])
    return by


def test_split_messages_repeat_identical_usage():
    for path in TRANS.rglob("*.jsonl"):
        if path.stem.endswith("a003"):
            continue  # the torn transcript: its last line is deliberately not JSON
        for mid, usages in _assistant_by_id(_rows(path)).items():
            assert all(u == usages[0] for u in usages), (path.name, mid)
    main = _assistant_by_id(_rows(TRANS / f"{SID}.jsonl"))
    assert sum(len(v) for v in main.values()) == 10 and len(main) == 6
    sub = _assistant_by_id(_rows(TRANS / SID / "subagents" / f"agent-{AID}.jsonl"))
    assert sum(len(v) for v in sub.values()) == 4 and len(sub) == 2


def test_fork_replays_parent_message_ids_as_a_prefix():
    def ids(path):
        out = []
        for r in _rows(path):
            if r.get("type") == "assistant" and r["message"]["id"] not in out:
                out.append(r["message"]["id"])
        return out
    parent, fork = ids(TRANS / f"{SID}.jsonl"), ids(TRANS / f"{FORK}.jsonl")
    replayed = [i for i, m in enumerate(fork) if m in parent]
    assert replayed and replayed == list(range(len(replayed))) and len(fork) > len(replayed)


def test_origin_kinds_and_markers_present():
    rows = _rows(TRANS / f"{SID}.jsonl")
    users = [r for r in rows if r["type"] == "user"]
    kinds = Counter((r.get("origin") or {}).get("kind") for r in users)
    assert kinds["human"] == 1 and kinds["task-notification"] == 1 and kinds["peer"] == 1
    assert users[0].get("origin") is None and users[0]["promptSource"] == "sdk"
    assert any(r.get("toolDenialKind") for r in users)
    assert any(r.get("isCompactSummary") for r in users)
    assert any(r.get("isApiErrorMessage") and r["message"]["model"] == "<synthetic>" for r in rows)
    assert any(r["type"] == "cost-state" for r in rows)
    meta = json.loads((TRANS / SID / "subagents" / f"agent-{AID}.meta.json").read_text(encoding="utf-8"))
    assert meta["agentType"] == "general-purpose" and meta["toolUseId"].startswith("toolu_fixture_")


# --- privacy: nothing real may ever land in this directory --------------------------------------
# Raw-text DENY scans: belt and braces over the allowlist below.
LEAK_PATTERNS = {
    "home or mount path": re.compile(r"/(home|Users|mnt|root|srv|opt|var|private|workspace|tmp/claude)/"),
    "encoded project dir": re.compile(r"-(home|Users|mnt|root)-"),
    "non-fixture absolute path": re.compile(r"(?<![\w/<.])/(?!fixture/|compact\b)[A-Za-z]"),
    "tilde path": re.compile(r"~/"),
    "windows path": re.compile(r"[A-Za-z]:[\\/]"),
    "e-mail": re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    "12+ digit number": re.compile(r"\d{12,}"),
    "aws access key": re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),
    "jwt": re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\."),
    "cognito pool id": re.compile(r"\b[a-z]{2}-[a-z]+-\d_[A-Za-z0-9]{6,}\b"),
    "hostname": re.compile(r"\b[\w-]+\.(com|net|org|io|dev|ai|internal|local|cloud)\b", re.I),
    "ipv4": re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    "real api id": re.compile(r"\b(toolu|msg|req|srvtoolu)_(?!fixture_)\w+"),
}
SYNTH_SESSIONS = {"00000000-0000-4000-8000-00000000a00%d" % i for i in range(1, 5)}
# DEFAULT-DENY: every string value must fullmatch one of these, or be in ALLOWED_VALUES.
# Each pattern admits exactly the id or path SHAPES the fixtures use: no free-form segment anywhere.
_SYNTH_UUID = r"00000000-0000-4000-8000-[0-9a-f]{12}"
ALLOWED_VALUE_PATTERNS = [
    re.compile(_SYNTH_UUID),
    re.compile(r"(msg|req)_fixture_[sf0-9]\d{3}"),
    re.compile(r"toolu_fixture_\d{4}"),
    re.compile(r"/fixture/(project|tmp/output)"),
    re.compile(r"/fixture/\.claude/projects/-fixture-project/" + _SYNTH_UUID
               + r"(\.jsonl|/subagents/agent-a[0-9a-f]{16}\.jsonl)"),
    re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z"),
]
# Sequence entries must name a hook fixture that exists.
HOOK_FILE_NAMES = frozenset(p.name for p in HOOKS.glob("stdin-*.json"))
# Exact placeholders only: a pattern like "<synthetic …>" would admit real text wrapped in the marker.
PLACEHOLDERS = {"<synthetic>", "<synthetic/>", "<synthetic prompt text>", "<synthetic initiating prompt>",
                "<synthetic correction>", "<synthetic meta>", "<synthetic peer>", "<synthetic summary>",
                "<synthetic subagent prompt>", "<synthetic command>"}
ALLOWED_VALUES = PLACEHOLDERS | {
    "", "2.1.329", "SPKOUT", "SPKERR", "SPKOUT\nSPKERR", "Exit code 3\nSPKERR", "Conversation compacted",
    "[Request interrupted by user for tool use]", "a0f0f0f0f0f0f0f01", "a1c1c1c1c1c1c1c1c", "bfixture01", "fixture",
    # enums observed on 2.1.329
    "Agent", "Bash", "PostToolUse", "PostToolUseFailure", "PreCompact", "PreToolUse", "SessionEnd", "SessionStart",
    "Stop", "SubagentStart", "SubagentStop", "UserPromptSubmit", "assistant", "async_launched", "claude-haiku-5-5",
    "claude-opus-5-5", "cli", "compact", "compact_boundary", "cost-state", "default", "end_turn", "enqueue",
    "external", "fast", "fork", "general-purpose", "global", "human", "info", "manual", "medium", "message",
    "model_refusal_fallback", "other", "peer", "queue-operation", "rate_limit", "refusal", "resume", "running",
    "sdk", "sdk-cli", "session-task", "some-future-row-type", "standard", "startup", "stop_sequence", "subagent",
    "system", "task-notification", "text", "thinking", "tool_result", "tool_use", "turn_duration", "typed", "user",
    "user-rejected", "warning", "completed", "shell",
}
_NOTIFICATION = re.compile(r"<task-notification>(.*)</task-notification>", re.S)
_TAG = re.compile(r"<(/?)([a-z_-]+)>")
NOTIFICATION_TAGS = frozenset({"task-notification", "task-id", "tool-use-id", "output-file", "status", "summary",
                               "note", "result", "usage", "subagent_tokens", "tool_uses", "duration_ms"})
# Every key that appears in a fixture, listed explicitly (Claude Code schema names, plus the two model ids that key
# `modelUsage`). A new fixture key must be added here deliberately.
ALLOWED_KEYS = frozenset(
    """    agentId agentType agent_id agent_transcript_path agent_type backgroundTaskId background_tasks cacheCreationEphemeral1hInputTokens
    cacheCreationEphemeral5mInputTokens cacheCreationInputTokens cacheReadInputTokens cache_creation cache_creation_input_tokens cache_read_input_tokens canContinueAgent canReadOutputFile
    claude-haiku-5-5 claude-opus-5-5 command compactMetadata content context_tokens costUSD custom_instructions
    cwd description durationMs duration_ms effort entrypoint ephemeral_1h_input_tokens ephemeral_5m_input_tokens
    error estimated_cache_write_usd events fallback_credit finished hasUnknownModelCost hook_event_name id
    inference_geo input inputTokens input_tokens interrupted isApiErrorMessage isAsync isBuiltIn
    isCompactSummary isImage isMeta isSidechain isVisibleInTranscriptOnly is_error is_interrupt kind
    last_assistant_message launchedWithDefaults level message model modelUsage name nested
    noOutputExpected operation origin outputFile outputTokens output_tokens output_tokens_details permissionMode
    permission_mode pickedEffortModel postTokens preTokens producer prompt promptId promptSource
    prompt_cache_likely_expired prompt_id reason requestId requestNonInteractive requestShape resolvedModel role
    runId run_in_background seconds_since_last_response server_tool_use service_tier sessionId session_crons session_id
    signature source sourceToolAssistantUUID spawnDepth speed startTime status stderr
    stdout stop_hook_active stop_reason stop_sequence subagent_type subtype text thinking
    thinkingTokens thinking_tokens timestamp toolDenialKind toolUseId tool_input tool_name tool_response
    tool_use_id totalAPIDuration totalAPIDurationWithoutRetries totalCostUSD totalDuration totalLinesAdded totalLinesRemoved totalToolDuration
    transcript_path trigger turnOrigin type unknownField usage userType uuid
    version webSearchRequests web_fetch_requests web_search_requests
    """.split())


def _value_allowed(val: str) -> bool:
    if val in ALLOWED_VALUES or val in HOOK_FILE_NAMES or any(rx.fullmatch(val) for rx in ALLOWED_VALUE_PATTERNS):
        return True
    m = _NOTIFICATION.fullmatch(val)
    if m:  # allowed only if every tag is an observed one and every token between tags is itself allowed
        body = m.group(1).replace("<synthetic>", " ").replace("<synthetic/>", " ")
        if any(tag not in NOTIFICATION_TAGS for _, tag in _TAG.findall(body)):
            return False
        inner = _TAG.sub(" ", body)
        if "<" in inner or ">" in inner:
            return False
        return all(tok in ALLOWED_VALUES or re.fullmatch(r"\d{1,6}", tok)
                   or any(rx.fullmatch(tok) for rx in ALLOWED_VALUE_PATTERNS) for tok in inner.split())
    return False


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def _docs(path: Path) -> list:
    if path.suffix == ".jsonl":
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append(line)  # the torn line is checked as a raw string below
        return out
    return [json.loads(path.read_text(encoding="utf-8"))]


ALLOWED_PATH_PREFIX = "/fixture/"


@pytest.mark.parametrize("path", _all_fixture_files(), ids=lambda p: str(p.relative_to(FIX)))
def test_fixture_leaks_nothing(path):
    text = path.read_text(encoding="utf-8")
    for rule, rx in LEAK_PATTERNS.items():
        if path.suffix == ".md" and rule == "non-fixture absolute path":
            continue  # prose may name `/compact` and similar commands
        assert not rx.search(text), f"{rule} in {path.relative_to(FIX)}"


@pytest.mark.parametrize("path", [p for p in _all_fixture_files() if p.suffix in (".json", ".jsonl")],
                         ids=lambda p: str(p.relative_to(FIX)))
def test_every_value_and_key_is_on_the_allowlist(path):
    """Default-deny: an unlisted string anywhere (any key, any depth) fails. To add a fixture value that is
    not yet listed, add it to ALLOWED_VALUES deliberately, after checking it is invented."""
    for doc in _docs(path):
        if isinstance(doc, str):
            assert _torn_line_allowed(doc), (path.name, "torn line holds an unlisted token")
            continue
        for key in _walk_keys(doc):
            assert key in ALLOWED_KEYS, (path.name, "key not on the allowlist")
        for key, val in _walk(doc):
            if isinstance(val, str):
                assert _value_allowed(val), (path.name, key, "value not on the allowlist")


def _torn_line_allowed(line: str) -> bool:
    """A torn line: every complete quoted token must be allowed, and so must the unterminated tail after the last
    quote, which has to be empty, punctuation, or a PREFIX of an allowed key or value."""
    toks = re.findall(r'"([^"]*)"', line)
    if not all(t in ALLOWED_KEYS or _value_allowed(t) for t in toks):
        return False
    odd = line.count('"') % 2 == 1
    head = line[: line.rfind('"')] if odd else line
    # Outside the quoted tokens only JSON structure may appear: punctuation, numbers, true/false/null.
    residue = re.sub(r'"[^"]*"', "", head)
    if not re.fullmatch(r"(?:[\s{}\[\]:,0-9eE.+-]|true|false|null)*", residue):
        return False
    if not odd:
        return True
    tail = line[line.rfind('"') + 1:]
    return tail == "" or any(k.startswith(tail) for k in ALLOWED_KEYS) or any(
        v.startswith(tail) for v in ALLOWED_VALUES)


def test_allowlist_alone_rejects_realistic_leaks():
    """Default-deny must hold WITHOUT help from the deny scans: each of these is admitted by no allowlist entry."""
    for leak in ["/fixture/acme-corp/billing-service", "/fixture/../etc", "/fixture/customer-acme.example",
                 "msg_fixture_acme_billing_refactor_password", "req_fixture_fix_the_login_bug", "toolu_fixture_12345",
                 "stdin-acme-billing-secrets.json", "fix the login bug", "<synthetic> but then the real prompt",
                 "<synthetic refactor billing for acme corp>", "main", "3f2b8c1e-9d4a-4e7b-a1c2-5d6e7f809a1b",
                 "<task-notification> <acme-billing>fixture</acme-billing> </task-notification>",
                 "<task-notification> <task-id>5551234567</task-id> </task-notification>",
                 "<task-notification> <result>/fixture/acme-billing</result> </task-notification>",
                 "<task-notification> <result>the real subagent answer</result> </task-notification>"]:
        assert not _value_allowed(leak), leak


def test_allowlist_rejects_realistic_leaks():
    """Mutation guard: each realistic leak is stopped by the allowlist or by a deny scan."""
    for leak in ["fix the login bug", "<synthetic> but then the real prompt", "/home/alice/x",
                 "/fixture/.claude/projects/-home-alice-src/x.jsonl", "toolu_01ABCdef", "msg_01XYZ",
                 "3f2b8c1e-9d4a-4e7b-a1c2-5d6e7f809a1b", "main", "github.com",
                 "<task-notification> <result>the real subagent answer</result> </task-notification>",
                 "<synthetic refactor billing for acme corp>"]:
        assert not _value_allowed(leak) or any(rx.search(leak) for rx in LEAK_PATTERNS.values()), leak
    assert not _torn_line_allowed('{"type":"user","message":{"content":"fix the login bug for customer acme')
    assert _torn_line_allowed('{"cwd": "/fixture/project", "isSidec')
    assert not _torn_line_allowed('{"type":"user", fix the login bug for acme "message"')
    assert not _torn_line_allowed('{"type":"user"} acme corp billing')
    assert _torn_line_allowed('{"isSidechain": false, "timestamp": "2026-11-21T10:00:00.000Z", "isMe')
    assert "acme_billing_refactor" not in ALLOWED_KEYS
    for leak in ["/fixture/.claude/projects/-home-alice-src/x.jsonl", "toolu_01ABCdef", "github.com", "10.0.0.1",
                 "~/notes", "/srv/app", "see /opt/x", "C:/Users/x"]:
        assert any(rx.search(leak) for rx in LEAK_PATTERNS.values()), leak


def _walk(obj, key=None):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)
    else:
        yield key, obj


# --- identifier hygiene: a real UUID / long hex / id must not slip through a regex gap ------------
UUID_RX = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
SYNTH_UUID_PREFIX = "00000000-0000-4000-8000-"
LONG_HEX_RX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{16,}(?![0-9A-Za-z])")
ALLOWED_LONG_HEX = {"a0f0f0f0f0f0f0f01", "a1c1c1c1c1c1c1c1c"}  # synthetic agent ids
ID_KEYS = {"id": ("msg_fixture_", "toolu_fixture_", "bfixture"), "tool_use_id": ("toolu_fixture_",),
           "toolUseId": ("toolu_fixture_",), "requestId": ("req_fixture_",)}


@pytest.mark.parametrize("path", _all_fixture_files(), ids=lambda p: str(p.relative_to(FIX)))
def test_every_uuid_and_long_hex_is_synthetic(path):
    text = path.read_text(encoding="utf-8")
    for m in UUID_RX.findall(text):
        assert m.startswith(SYNTH_UUID_PREFIX), f"real-looking uuid in {path.relative_to(FIX)}"
    for m in LONG_HEX_RX.findall(text):
        assert m in ALLOWED_LONG_HEX or UUID_RX.fullmatch(m), f"long hex in {path.relative_to(FIX)}"


@pytest.mark.parametrize("path", [p for p in _all_fixture_files() if p.suffix in (".json", ".jsonl")],
                         ids=lambda p: str(p.relative_to(FIX)))
def test_id_fields_use_fixture_prefixes(path):
    for doc in _docs(path):
        if isinstance(doc, str):
            continue  # the torn line; covered by test_every_value_and_key_is_on_the_allowlist
        for key, val in _walk(doc):
            if isinstance(val, str) and key in ID_KEYS and val != AID:
                assert val.startswith(ID_KEYS[key]), (key, val, path.name)
            if isinstance(val, str) and key in ("session_id", "sessionId"):
                assert val in SYNTH_SESSIONS, (key, path.name)
            if isinstance(val, str) and key in ("cwd",):
                assert val.startswith(ALLOWED_PATH_PREFIX), (key, path.name)


def test_leak_patterns_catch_realistic_leaks():
    """Mutation guard: the scanners themselves must fire on realistic leaks."""
    leaks = ["/home/alice/code", "/Users/bob/x", "/mnt/disk/x", "alice@example.com", "acct 123456789012",
             "eyJhbGciOiJI.eyJzdWIiOiIx.sig", "AKIAABCDEFGHIJKLMNOP", "eu-west-1_AbCdEf123",
             "api.spec.elasticninja.com", "C:\\\\Users\\\\x"]
    for leak in leaks:
        assert any(rx.search(leak) for rx in LEAK_PATTERNS.values()), leak
    assert UUID_RX.search("3f2b8c1e-9d4a-4e7b-a1c2-5d6e7f809a1b")
    assert not "3f2b8c1e-9d4a-4e7b-a1c2-5d6e7f809a1b".startswith(SYNTH_UUID_PREFIX)
    assert LONG_HEX_RX.search("deadbeefdeadbeefdeadbeef")
