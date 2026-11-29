"""Incremental, offline parser for Claude Code session transcripts (CCPLUGIN-3).

Standard library only. It never prints, never logs and never touches the network. It returns
**counts, ids, model names and timestamps** only: no prompt text, tool input/output, paths or
error messages, so nothing it returns can carry private content (CC_PLUGIN_DEEPDIVE.md §4.5 H-6).

The transcript format is undocumented and versioned by Claude Code. Everything here was observed
on 2.1.220–2.1.329 (DECISIONS.md, "2026-11-21 — CCPLUGIN-2"). Unknown row types and keys are
tolerated, and the Claude Code version seen is reported.

Usage::

    state = TranscriptState()
    state.consume(path)                 # reads from the saved offset; call again later for more
    summary = state.summarize(since=bound_at, until=None)
    saved = state.to_json()             # persist offsets + compact facts between hook calls
    state = TranscriptState.from_json(saved)

The invariants it implements:

* **One API message is split across several rows, each repeating the same ``usage``.** Usage is
  keyed by ``message.id`` and the LAST row seen wins, so a split message is counted once. A naive
  sum over-counts by about 63-74 %. The key is global to the state, so feeding several files (a
  fork replays its parent's history with the same ids) still counts each message once. The persisted hook state
  (``update_state``) is sharded per transcript file (CCPLUGIN-28), and ``merge_states`` / ``SessionState.merged``
  re-apply the same global key across every shard summarised together.
* **Refusals** are assistant messages with ``stop_reason == "refusal"``, counted once per message. The ``system``
  rows ``model_refusal_fallback``/``model_refusal_no_fallback`` accompany such a message and are NOT counted again
  (observed paired; whether a ``no_fallback`` row can appear without an assistant refusal is unverified).
* ``isApiErrorMessage`` rows (``model: "<synthetic>"``) are API errors, counted by ``error`` code.
  Their ``usage`` is never counted.
* **Human prompts** are ``user`` rows with ``origin.kind == "human"`` and ``isMeta`` not true,
  deduped by ``promptId``. A headless ``-p`` prompt has no ``origin`` and is not a human prompt.
  ``task-notification``, ``peer`` and ``coordinator`` rows are not human prompts either.
* **Tool denials** (rows with ``toolDenialKind``) and **interrupts** (``[Request interrupted by
  user`` rows) are counted apart from **tool errors**. A denied call's ``tool_result`` also carries
  ``is_error: true``, and it is not counted as a tool error.
* **A parse is never final.** Claude Code writes rows asynchronously and keeps going after ``Stop`` (a queued
  notification can start another turn), so callers re-parse from the saved offset on every hook. A
  trailing line without a newline is never consumed until it is complete.
* A fork replays its parent's rows with their ORIGINAL timestamps (DECISIONS.md, CCPLUGIN-2 row 13), so a
  run summarised with ``since=<its bound_at>`` excludes the replay.
* **Active seconds** = wall seconds - human-wait seconds - idle seconds. Human wait is the gap
  from the last row before a human prompt to that prompt. Idle is any other gap between
  consecutive rows longer than ``IDLE_GAP_SECONDS``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import stat
import time
from datetime import datetime, timezone

PARSER_VERSION = 2  # 2: usage stored positionally in USAGE_FIELDS order; behind_bytes; shared Budget
IDLE_GAP_SECONDS = 300.0
#: Per-call read budget. A first parse of a large transcript resumes on the next call rather than
#: blowing a 5 s hook timeout (the largest transcript observed was 547 MB and took 21 s to json-decode).
DEFAULT_MAX_BYTES = 16 * 1024 * 1024
#: Wall-clock cap on one hook call's parse (performance-reviewer: 16 MiB is ~0.4 s of decoding, ~55 MB peak).
DEFAULT_DEADLINE_SECONDS = 1.5
#: Bulky rows that carry nothing this parser reads. They are skipped by a prefix check without
#: being decoded (``api-request`` alone was 77 % of the bytes of the largest transcript). If a
#: future version moves ``type`` away from the first key, the row is simply decoded and ignored.
_SKIP_PREFIXES = tuple(
    b'{"type":"%s"' % t
    for t in (b"api-request", b"api-request-blob", b"api-request-shape", b"queue-operation",
              b"file-history-snapshot", b"file-history-delta")
)
# The quote after the type name makes each prefix exact, so "api-request" never matches
# "api-request-blob" by accident (both are skipped anyway).

USAGE_FIELDS = ("input", "output", "thinking", "cache_write_5m", "cache_write_1h", "cache_read",
                "web_search_requests", "web_fetch_requests")
_KNOWN_USAGE_KEYS = frozenset({
    "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    "cache_creation", "output_tokens_details", "server_tool_use", "service_tier", "speed",
    "inference_geo", "iterations", "fallback_credit",
})
_INTERRUPT_PREFIX = "[Request interrupted by user"
_MAX_PROMPT_IDS = 200  # contract cap on human.prompt_ids per run (CC_PLUGIN_DEEPDIVE.md §5.1)


#: Upper bound of one usage count (CCPLUGIN-26). A hostile line can carry a finite 4,000-digit integer; summed, a
#: few of them exceed Python's int-to-str digit limit and the summary can no longer be serialised. At 2**53 - 1 each
#: per-message count is exact in JavaScript, and session sums stay far inside a DynamoDB Number's 38 digits.
MAX_TOKEN_COUNT = 2 ** 53 - 1


def _int(v) -> int:
    """Int in ``0..MAX_TOKEN_COUNT`` from a JSON value; anything else (None, str, bool, negative) is 0, and a
    larger value is clamped to the cap."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    if isinstance(v, float) and not math.isfinite(v):
        return 0  # int(nan) / int(inf) raise; unreachable from _line, kept for other callers
    return min(MAX_TOKEN_COUNT, max(0, int(v)))


def _reject_constant(const):
    """``json.loads`` hook for ``NaN``/``Infinity``/``-Infinity``: never a number we keep."""
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    """``json.loads`` float hook: an overflow literal such as ``1e999`` decodes to inf, so it is refused too."""
    f = float(text)
    if not math.isfinite(f):
        raise ValueError("non-finite number")
    return f


def parse_timestamp(v) -> float | None:
    """ISO-8601 timestamp (as Claude Code writes it, ``...Z``) -> epoch seconds, or None if absent/unparseable.
    Use it to turn a binding's ``bound_at`` into the ``since`` of ``summarize``."""
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v[:-1] + "+00:00" if v.endswith("Z") else v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    t = dt.timestamp()
    return t if 0.0 <= t <= _MAX_TS else None


def normalize_usage(u: dict) -> tuple[dict, list[str]]:
    """Map a ``message.usage`` object onto the contract's field names.

    Returns ``(fields, unknown_keys)``. ``thinking`` is a SUBSET of ``output``, not an addition.
    Cache writes are split 5m/1h from ``cache_creation``. When that breakdown is absent, the
    undivided ``cache_creation_input_tokens`` is attributed to 5m, the API default TTL.
    """
    if not isinstance(u, dict):
        return dict.fromkeys(USAGE_FIELDS, 0), []
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else None
    if cc is not None:
        w5, w1 = _int(cc.get("ephemeral_5m_input_tokens")), _int(cc.get("ephemeral_1h_input_tokens"))
    else:
        w5, w1 = _int(u.get("cache_creation_input_tokens")), 0
    otd = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
    stu = u.get("server_tool_use") if isinstance(u.get("server_tool_use"), dict) else {}
    fields = {
        "input": _int(u.get("input_tokens")),
        "output": _int(u.get("output_tokens")),
        "thinking": _int(otd.get("thinking_tokens")),
        "cache_write_5m": w5,
        "cache_write_1h": w1,
        "cache_read": _int(u.get("cache_read_input_tokens")),
        "web_search_requests": _int(stu.get("web_search_requests")),
        "web_fetch_requests": _int(stu.get("web_fetch_requests")),
    }
    unknown = sorted(k for k in u if k not in _KNOWN_USAGE_KEYS)
    return fields, unknown


# Per-field shapes, ASCII only. Anything else becomes "other" (labels) or is dropped (ids), so no path, e-mail,
# hostname or free text from a transcript (or a model-invented tool name) can reach a summary.
_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}|<synthetic>", re.ASCII)
_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
_ENUM = re.compile(r"[a-z0-9_-]{1,32}", re.ASCII)
_USAGE_KEY = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)
_VERSION = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,6}){0,3}", re.ASCII)
_AGENT_TYPE = re.compile(r"[A-Za-z0-9:_-]{1,64}", re.ASCII)
#: Most distinct keys any one summary map may carry; the rest fold into "other" (bounds the POST body).
MAX_KEYS_PER_MAP = 32
#: A single transcript line larger than this is skipped (counted in ``oversize_lines``), never loaded whole.
MAX_LINE_BYTES = 32 * 1024 * 1024
MAX_VERSIONS = 16
MAX_TRACKED_TOOL_CALLS = 10000


_LONG_DIGITS = re.compile(r"[0-9]{12}", re.ASCII)


def _label(v, default: str, rx: re.Pattern = None) -> str:
    """A label of one field's shape (``rx``: ``_ENUM`` by default), else ``"other"``. Any label holding a 12-digit
    run is ``"other"``: an AWS account id must never leave the machine in a label."""
    if not isinstance(v, str) or not v:
        return default
    if _LONG_DIGITS.search(v):
        return "other"
    return v if (rx or _ENUM).fullmatch(v) else "other"


def _model(v) -> str:
    """A model id. An ARN-shaped id (a Bedrock inference profile) is cut to its last ``/`` segment first.

    Accepted risk (security gate, CCPLUGIN-3): a hostname- or IP-shaped id (``a.b.example``, ``10.0.0.12``) passes
    the shape check, because real ids look alike (``eu.anthropic.claude-…``). The id comes from the API response,
    or a gateway's when ``ANTHROPIC_BASE_URL`` is set; CCPLUGIN-9 may restrict it to known vendor prefixes."""
    if isinstance(v, str) and v.startswith("arn:"):
        v = v.rsplit("/", 1)[-1] if "/" in v else ""
        if not v:
            return "other"
    return _label(v, "unknown", _MODEL)


def _tool(v) -> str:
    """A tool name. MCP tools (``mcp__<server>__<tool>``) report as ``"mcp"``: server names can be private, and
    tool names are chosen by the model."""
    if isinstance(v, str) and v.startswith("mcp__"):
        return "mcp"
    return _label(v, "unknown", _TOOL)


def _id(v) -> str | None:
    """A prompt id, row uuid, message id or tool-use id: an id-shaped string, else None (the row is ignored)."""
    return v if isinstance(v, str) and _ID.fullmatch(v) else None


class Budget:
    """One hook call's shared read budget across EVERY file it consumes: ``max_bytes`` in total and a monotonic
    ``seconds`` deadline, checked between lines and between files. Pass the same Budget to each ``consume``."""

    def __init__(self, max_bytes: int = DEFAULT_MAX_BYTES, seconds: float = DEFAULT_DEADLINE_SECONDS, clock=None):
        import time as _t
        self._clock = clock or _t.monotonic
        self.left = self.initial = max(0, int(max_bytes))
        self.deadline = self._clock() + max(0.0, seconds)

    def exhausted(self) -> bool:
        return self.left <= 0 or self._clock() >= self.deadline

    def spend(self, n: int) -> None:
        self.left -= n


class TranscriptState:
    """Accumulated, JSON-serialisable facts from one or more transcript files.

    Holds byte offsets per file plus compact per-event records (ids, timestamps, model names,
    integer counts), enough to summarise ANY time window later without re-reading the files.
    """

    def __init__(self) -> None:
        self.offsets: dict[str, int] = {}
        # message.id -> [ts, model, fields{...}, tier, speed, refusal(bool)]; the LAST row wins
        self.messages: dict[str, list] = {}
        self.api_errors: dict[str, list] = {}      # message.id -> [ts, code]
        self.human: dict[str, float] = {}          # promptId -> ts (first seen)
        self.interrupts: dict[str, float] = {}     # row uuid -> ts
        self.denials: dict[str, list] = {}         # row uuid -> [ts, kind]
        self.tool_errors: dict[str, list] = {}     # tool_use_id -> [ts, tool_name]
        self.tool_names: dict[str, str] = {}       # tool_use_id -> tool name (from assistant rows)
        self.pending_errors: dict[str, float] = {}  # tool_use_id -> ts, error seen before its tool_use
        self.activity: dict[str, list] = {}        # path -> sorted [[ts, is_human_prompt], ...] compacted
        self.versions: dict[str, int] = {}
        self.unknown_usage_keys: list[str] = []
        self.counters: dict[str, int] = {"bad_lines": 0, "rows": 0, "skipped_rows": 0, "resets": 0,
                                         "oversize_lines": 0}
        self.skipping: dict[str, int] = {}  # path -> scan position inside an oversize line
        self.behind: dict[str, int] = {}    # path -> bytes not yet consumed at the last consume() of that file
        self.deferred: dict[str, int] = {}  # path -> 1: its next line did not fit a SHARED budget's remainder
        self.io_errors = 0  # NOT persisted: files this object failed to read (consume still says "done" for them)
        self._stat_pending = None  # NOT persisted: the sidecar update_state may commit via mark_reported

    # ------------------------------------------------------------------ reading
    def consume(self, path: str, max_bytes: int = DEFAULT_MAX_BYTES, budget: "Budget | None" = None) -> bool:
        """Read new complete lines of ``path`` from its saved offset.

        Returns True when the file has been read to its current end (or cannot be read now), and False when the
        read budget ran out first (call again). Memory per call is bounded by ``max_bytes``.

        * A trailing line with no newline is left for the next call: Claude Code may still be writing it.
        * A line longer than the budget is read whole if it fits ``MAX_LINE_BYTES``; a longer one, or a bulky
          skip-type row longer than the budget, is SKIPPED by scanning for its newline in budget-sized steps
          (resumable across calls, counted in ``oversize_lines``), never loaded.
        * A file that shrank below the saved offset was rewritten, so it is re-read from 0; ``message.id`` dedupe
          makes that safe. Transcripts are append-only; a file rewritten to a LARGER size than the saved offset is
          not detected (only its tail past the offset is read).
        * A missing, unreadable or non-regular file is a no-op that returns True.
        """
        limited = False
        try:
            if budget is not None:
                if budget.exhausted():
                    return False  # (the finally still records how far behind this file is)
                # "Limited" = this shared budget is already partly spent by earlier files in the same call.
                limited = budget.left < min(int(max_bytes), budget.initial)
                max_bytes = min(int(max_bytes), budget.left)
            return self._consume(path, max(1, int(max_bytes)), budget, limited)
        finally:
            try:
                self.behind[path] = max(0, os.path.getsize(path) - self.offsets.get(path, 0))
            except OSError:
                self.behind.pop(path, None)

    def _consume(self, path: str, max_bytes: int, budget, limited: bool = False) -> bool:
        try:
            st = os.stat(path)
            if not stat.S_ISREG(st.st_mode):
                return True
            size = st.st_size
            off = self.offsets.get(path, 0)
            if size < max(off, self.skipping.get(path, 0)):  # a rewrite mid-scan is a rewrite too
                off = 0
                self.counters["resets"] += 1
                self.skipping.pop(path, None)
            scan = self.skipping.get(path)
            if scan is not None and scan > size:
                self.skipping.pop(path, None)  # rewritten below the scan position: re-read from the offset
                scan = None
            if size == off:
                return True
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            except OSError:
                self.io_errors += 1  # transient or not, this file was NOT read: never a fast path over it
                return True
            if not stat.S_ISREG(os.fstat(fd).st_mode):  # swapped for a FIFO/device after the stat: never block
                os.close(fd)
                return True
            with os.fdopen(fd, "rb") as fh:
                if scan is not None:
                    return self._skip_scan(path, fh, off, scan, size, max_bytes, budget)
                fh.seek(off)
                chunk = fh.read(max_bytes)
                end = chunk.rfind(b"\n")
                if end >= 0:
                    pos = 0
                    while pos <= end:
                        nl = chunk.find(b"\n", pos, end + 1)
                        if nl > pos:
                            self._line(path, chunk[pos:nl])
                        pos = nl + 1
                        if budget is not None and pos <= end and budget._clock() >= budget.deadline:
                            break  # deadline: stop between lines, keep what is parsed
                    self.offsets[path] = off + pos
                    if pos:
                        self.deferred.pop(path, None)  # progress made: it no longer needs to jump the queue
                    if budget is not None:
                        budget.spend(pos)
                    return self.offsets[path] >= size
                if len(chunk) < max_bytes:
                    return True  # partial last line still being written
                if chunk.startswith(_SKIP_PREFIXES):
                    # A bulky row is skipped in budget-sized steps whatever budget is left: no full budget needed.
                    return self._skip_scan(path, fh, off, off + len(chunk), size, max_bytes, budget)
                if limited:
                    # The SHARED budget's remainder is shorter than this line. consume_many visits a deferred file
                    # FIRST next call, so it gets the whole budget and cannot be starved by a growing main file.
                    self.deferred[path] = 1
                    budget.spend(budget.left)
                    return False
                # One line is longer than the whole per-call budget.
                self.deferred.pop(path, None)
                fh.seek(off)
                line = fh.readline(MAX_LINE_BYTES + 1)
                if len(line) > MAX_LINE_BYTES:
                    if line.endswith(b"\n"):  # exactly cap+1 bytes WITH its newline: skip just this line
                        self.offsets[path] = off + len(line)
                        self.counters["oversize_lines"] = self.counters.get("oversize_lines", 0) + 1
                        if budget is not None:
                            budget.spend(len(line))
                        return self.offsets[path] >= size
                    return self._skip_scan(path, fh, off, off + len(line), size, max_bytes, budget)
                if not line.endswith(b"\n"):
                    return True
                self._line(path, line)
                self.offsets[path] = off + len(line)
                if budget is not None:
                    budget.spend(len(line))
                return self.offsets[path] >= size
        except OSError:
            self.io_errors += 1
            return True

    def _skip_scan(self, path, fh, off, scan, size, max_bytes, budget=None) -> bool:
        """Advance past an oversize line without keeping it: look for its newline from ``scan`` on."""
        fh.seek(scan)
        block = fh.read(max_bytes)
        if budget is not None:
            budget.spend(len(block))
        nl = block.find(b"\n")
        if nl < 0:
            if scan + len(block) >= size:
                self.skipping[path] = scan + len(block)
                return True  # still being written: resume the scan next call
            self.skipping[path] = scan + len(block)
            return False
        self.skipping.pop(path, None)
        self.offsets[path] = scan + nl + 1
        self.counters["oversize_lines"] = self.counters.get("oversize_lines", 0) + 1
        return self.offsets[path] >= size

    def consume_many(self, paths, budget: "Budget | None" = None) -> bool:
        """Consume several files (main transcript first, then subagents) under ONE shared ``budget``. True when
        every file was read to its end."""
        budget = budget or Budget()
        done = True
        paths = list(paths)
        paths.sort(key=lambda p: 0 if p in self.deferred else 1)  # stable: deferred files first
        for p in paths:
            # Every file is visited (a cheap stat once the budget is spent) so behind_bytes covers all of them.
            done = self.consume(p, budget=budget) and done
        return done

    def consume_all(self, path: str, max_bytes: int = DEFAULT_MAX_BYTES, max_calls: int = 1_000_000) -> None:
        """Convenience for offline use (tests, back-fills): read ``path`` to its end."""
        for _ in range(max_calls):
            if self.consume(path, max_bytes):
                return

    def _line(self, path: str, line: bytes) -> None:
        if line.startswith(_SKIP_PREFIXES):
            self.counters["skipped_rows"] += 1
            return
        try:
            row = json.loads(line, parse_constant=_reject_constant, parse_float=_finite_float)
        except (ValueError, RecursionError):
            self.counters["bad_lines"] += 1
            return
        if not isinstance(row, dict):
            self.counters["bad_lines"] += 1
            return
        self.counters["rows"] += 1
        self._row(path, row)

    def _row(self, path: str, row: dict) -> None:
        typ = row.get("type")
        ts = parse_timestamp(row.get("timestamp"))
        v = row.get("version")
        if isinstance(v, str) and _VERSION.fullmatch(v) and (v in self.versions or len(self.versions) < MAX_VERSIONS):
            self.versions[v] = self.versions.get(v, 0) + 1
        is_human = False
        if typ == "assistant":
            self._assistant(row, ts)
        elif typ == "user":
            is_human = self._user(row, ts)
        if ts is not None and typ in ("assistant", "user", "system", "attachment"):
            self._activity(path, ts, is_human)

    def _assistant(self, row: dict, ts) -> None:
        msg = row.get("message")
        if not isinstance(msg, dict):
            return
        mid = _id(msg.get("id"))
        if mid is None:
            return
        content = msg.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use" and _id(b.get("id")):
                    name = _tool(b.get("name"))
                    pts = self.pending_errors.pop(b["id"], None)
                    if pts is not None:
                        self.tool_errors[b["id"]] = [pts, name]  # its result came first: nothing left to track
                    elif b["id"] not in self.tool_errors:
                        self.tool_names[b["id"]] = name
                        if len(self.tool_names) > MAX_TRACKED_TOOL_CALLS:  # calls whose result never came
                            self.tool_names.pop(next(iter(self.tool_names)))
        if row.get("isApiErrorMessage") is True:
            self.api_errors[mid] = [ts, _label(row.get("error"), "unknown")]
            return
        model = _model(msg.get("model"))
        if model == "<synthetic>":
            return
        prev = self.messages.get(mid)
        u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
        if u is None and prev is not None:
            # A later row of the same message without usage never zeroes what an earlier row recorded.
            if ts is not None:
                prev[0] = ts
            prev[5] = prev[5] or msg.get("stop_reason") == "refusal"
            return
        u = u or {}
        fields, unknown = normalize_usage(u)
        for k in unknown:
            if _USAGE_KEY.fullmatch(k) and k not in self.unknown_usage_keys and len(self.unknown_usage_keys) < 50:
                self.unknown_usage_keys.append(k)
        refusal = msg.get("stop_reason") == "refusal" or bool(prev and prev[5])
        if ts is None and prev is not None:
            ts = prev[0]  # a timestamp-less last row keeps the message in its window
        self.messages[mid] = [ts, model, [fields[k] for k in USAGE_FIELDS], _label(u.get("service_tier"), "unknown"),
                              _label(u.get("speed"), "unknown"), refusal]

    def _user(self, row: dict, ts) -> bool:
        uid = _id(row.get("uuid"))
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        content = msg.get("content")
        denial = row.get("toolDenialKind")
        if isinstance(denial, str) and denial and uid:
            self.denials[uid] = [ts, _label(denial, "unknown")]
        text = content if isinstance(content, str) else None
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and isinstance(b.get("text"), str) and text is None:
                    text = b["text"]
                elif b.get("type") == "tool_result":
                    tid = _id(b.get("tool_use_id"))
                    if not tid:
                        continue
                    # Each call has exactly one result, so its name is no longer needed: keeps the state small.
                    name = self.tool_names.pop(tid, None)
                    if b.get("is_error") is True and not denial and tid not in self.tool_errors:
                        if name is None:
                            self.pending_errors[tid] = ts  # its tool_use row is in a later chunk/file
                            if len(self.pending_errors) > MAX_TRACKED_TOOL_CALLS:
                                self.pending_errors.pop(next(iter(self.pending_errors)))
                        else:
                            self.tool_errors[tid] = [ts, name]
        if text is not None and text.startswith(_INTERRUPT_PREFIX) and uid:
            self.interrupts[uid] = ts
            return False
        origin = row.get("origin")
        if (isinstance(origin, dict) and origin.get("kind") == "human" and row.get("isMeta") is not True
                and not row.get("isCompactSummary")):
            pid = _id(row.get("promptId")) or uid
            if pid and pid not in self.human:
                self.human[pid] = ts
                return True
        return False

    def _activity(self, path: str, ts: float, is_human: bool) -> None:
        """Keep a compact timeline per file.

        Stores only the points summarize() needs: the start of every activity segment (after an
        idle gap or a human prompt), and the latest point of the current segment. Memory is
        O(segments), not O(rows).
        """
        tl = self.activity.setdefault(path, [])
        if not tl:
            tl.append([ts, is_human, ts])
            return
        last = tl[-1]
        if ts < last[2]:
            # Out-of-order row (clock skew, or a fork's replayed prefix): extend nothing.
            if len(tl) == 1 and ts < last[0] and last[0] - ts <= IDLE_GAP_SECONDS:
                last[0] = ts
            return
        if is_human or ts - last[2] > IDLE_GAP_SECONDS:
            tl.append([ts, is_human, ts])  # new segment; the gap before it is human wait or idle
        else:
            last[2] = ts

    # ---------------------------------------------------------------- summarise
    def summarize(self, since: float | None = None, until: float | None = None) -> dict:
        """Aggregate everything with ``since <= ts <= until``. Rows without a timestamp count only
        when no window is given. The result holds counts, ids and model labels, never text."""
        def inwin(t):
            if since is None and until is None:
                return True
            if t is None:
                return False
            return (since is None or t >= since) and (until is None or t <= until)

        # Accumulate positionally and build each model's dict once (performance gate, CCPLUGIN-27: building two
        # dicts per message cost about 0.27 s on a 112k-message state). Key order matches the old per-message form.
        acc: dict[str, list] = {}
        refusals = 0
        nf = len(USAGE_FIELDS)
        windowed = since is not None or until is not None
        for t, model, f, tier, speed, refusal in self.messages.values():
            if windowed and not inwin(t):
                continue
            a = acc.get(model)
            if a is None:
                a = acc[model] = [[0] * nf, 0, {}, {}]
            sums = a[0]
            for i in range(nf):
                sums[i] += f[i]
            a[1] += 1
            tiers, speeds = a[2], a[3]
            tiers[tier] = tiers.get(tier, 0) + 1
            speeds[speed] = speeds.get(speed, 0) + 1
            if refusal:
                refusals += 1
        usage: dict[str, dict] = {model: dict(zip(USAGE_FIELDS, a[0])) | {"api_calls": a[1], "tiers": a[2],
                                                                         "speeds": a[3]}
                                  for model, a in acc.items()}
        api_errors: dict[str, int] = {}
        for t, code in self.api_errors.values():
            if inwin(t):
                api_errors[code] = api_errors.get(code, 0) + 1
        tool_errors: dict[str, int] = {}
        for t, name in self.tool_errors.values():
            if inwin(t):
                tool_errors[name] = tool_errors.get(name, 0) + 1
        unresolved = sum(1 for t in self.pending_errors.values() if inwin(t))
        if unresolved:
            tool_errors["unknown"] = tool_errors.get("unknown", 0) + unresolved
        denials: dict[str, int] = {}
        for t, kind in self.denials.values():
            if inwin(t):
                denials[kind] = denials.get(kind, 0) + 1
        # A correction is a prompt STRICTLY after the run's bound time (CC_PLUGIN_DEEPDIVE §6.2); usage uses
        # bound_at <= ts (§5.1). So the prompt filter excludes a prompt stamped exactly at ``since``.
        prompts = sorted((t if t is not None else 0.0, pid) for pid, t in self.human.items()
                         if inwin(t) and (since is None or t > since))
        wall_f, human_f, idle_f, first, last = self._time(since, until)
        wall, human_wait, idle = int(wall_f), int(human_f), int(idle_f)
        active = max(0, wall - human_wait - idle)  # the identity holds exactly on the reported integers
        if len(usage) > MAX_KEYS_PER_MAP:
            named = [m for m in usage if m != "other"]
            keep = sorted(named, key=lambda m: -usage[m]["api_calls"])[: MAX_KEYS_PER_MAP - 1]
            # Merge into an existing "other" (labels that failed their shape), never replace it.
            other = usage.pop("other", None) or (dict.fromkeys(USAGE_FIELDS, 0) | {"api_calls": 0, "tiers": {},
                                                                                     "speeds": {}})
            for m in [m for m in named if m not in keep]:
                u = usage.pop(m)
                for k in USAGE_FIELDS + ("api_calls",):
                    other[k] += u[k]
                for sub in ("tiers", "speeds"):
                    for k, n in u[sub].items():
                        other[sub][k] = other[sub].get(k, 0) + n
            usage["other"] = other
        for u in usage.values():
            u["tiers"], u["speeds"] = _cap(u["tiers"]), _cap(u["speeds"])
        tool_errors, api_errors, denials = _cap(tool_errors), _cap(api_errors), _cap(denials)
        return {
            "parser_version": PARSER_VERSION,
            "cc_version": max(self.versions, key=_version_key) if self.versions else None,
            "usage": usage,
            "human": {
                "prompt_count": len(prompts),
                # Only uuid-shaped promptIds leave the machine; an odd one is still COUNTED above.
                "prompt_ids": [pid for _, pid in prompts if _UUID.fullmatch(pid)][:_MAX_PROMPT_IDS],
                "interrupts": sum(1 for t in self.interrupts.values() if inwin(t)),
                "tool_denials": sum(denials.values()),
                "tool_denials_by_kind": denials,
            },
            "errors": {"tool_errors": tool_errors, "api_errors": sum(api_errors.values()),
                       "api_errors_by_code": api_errors, "refusals": refusals},
            "started_at": _iso(first),
            "last_activity_at": _iso(last),
            "wall_seconds": wall,
            "active_seconds": active,
            "human_wait_seconds": human_wait,
            "idle_seconds": idle,
            "behind_bytes": sum(self.behind.values()),
            "complete": not any(self.behind.values()) and not self.skipping,
            "unknown_usage_keys": list(self.unknown_usage_keys),
            "counters": dict(self.counters),
        }

    def _time(self, since, until) -> tuple[float, float, float]:
        """(wall, human_wait, idle) seconds inside the window.

        Across files (main plus subagents, run in parallel) time covered by ANY file's activity
        segment is active. Human wait is gap time before a human prompt that no segment covers.
        Idle is the rest of the wall time."""
        segs, human_gaps = [], []
        for tl in self.activity.values():
            prev_end = None
            for start, is_h, end in tl:
                segs.append((start, end))
                if is_h and prev_end is not None:
                    human_gaps.append((prev_end, start))
                prev_end = end
        if not segs:
            return 0.0, 0.0, 0.0, None, None
        lo = min(a for a, _ in segs)
        hi = max(b for _, b in segs)
        first = lo if since is None else max(since, lo)
        last = hi if until is None else min(until, hi)
        if last <= first:
            return 0.0, 0.0, 0.0, (first if last == first else None), (last if last == first else None)
        if first > lo or last < hi:  # clip to the window only when there is one
            segs = [(a if a > first else first, b if b < last else last) for a, b in segs]
            human_gaps = [(a if a > first else first, b if b < last else last) for a, b in human_gaps]
        active_iv = _union(segs)
        active = 0.0
        for a, b in active_iv:
            active += b - a
        human = _uncovered(_union(human_gaps), active_iv)
        wall = last - first
        return wall, human, max(0.0, wall - active - human), first, last

    # ----------------------------------------------------------- persistence
    def to_json(self) -> str:
        return json.dumps({"v": PARSER_VERSION, **{k: getattr(self, k) for k in _STATE_KEYS}},
                          separators=(",", ":"), check_circular=False)

    @classmethod
    def from_json(cls, data: str) -> "TranscriptState":
        """Restore a saved state. A state from another parser version, or a corrupt one, gives a
        fresh state: the next consume re-reads from 0, and message.id dedupe makes that safe."""
        st = cls()
        try:
            # No parse_float hook here: it doubles the decode of a large state (CCPLUGIN-27 measurement), and an
            # overflow literal decodes to inf, which _valid_state rejects (_ts_num / _count) anyway.
            d = json.loads(data, parse_constant=_reject_constant)
        except (TypeError, ValueError, RecursionError):
            return st
        if not isinstance(d, dict) or d.get("v") != PARSER_VERSION:
            return st
        for k in _STATE_KEYS:
            if k in d:
                if not isinstance(d[k], type(getattr(st, k))):
                    return cls()
                setattr(st, k, d[k])
        if not _valid_state(st):
            return cls()  # any malformed entry anywhere: the documented recovery is a fresh state
        return st


_STATE_KEYS = ("offsets", "skipping", "behind", "deferred", "messages", "api_errors", "human", "interrupts", "denials", "tool_errors",
               "tool_names", "pending_errors", "activity", "versions", "unknown_usage_keys", "counters")


def _cap(d: dict) -> dict:
    """At most ``MAX_KEYS_PER_MAP`` keys, the largest counts kept; the rest are summed under ``"other"``."""
    if len(d) <= MAX_KEYS_PER_MAP:
        return d
    keep = sorted(d, key=lambda k: -d[k])[: MAX_KEYS_PER_MAP - 1]
    out = {k: d[k] for k in keep}
    out["other"] = out.get("other", 0) + sum(v for k, v in d.items() if k not in keep)
    return out


def merge_states(states) -> "TranscriptState":
    """One ``TranscriptState`` with the facts of several (the per-file shards of a session, or the states of a
    parent session and its fork), deduped as ONE state dedupes while parsing (CCPLUGIN-28):

    * a message seen in two states is merged field by field as ``_assistant`` merges a repeated row (reviewer gate,
      CCPLUGIN-28): a refusal once seen stays, a timestamp-less later entry keeps the earlier time, and a later entry
      with all-zero usage (a usage-less row) never zeroes earlier usage; otherwise the LATER state wins;
    * API errors by ``message.id``, tool errors by ``tool_use_id``, interrupts and denials by row uuid, the LATER
      state winning. This assumes a replayed row is byte-identical to its original, as CCPLUGIN-2 row 13 observed
      (same uuid and timestamp); a prompt keeps its first-seen time, a message its last;
    * a human prompt keeps the time of the first state that has it;
    * a tool error whose ``tool_use`` row is in another state gets that tool's name, as a cross-file parse would;
    * counters and version counts are summed, under the same caps a parse applies.

    The result shares its entries with the inputs: summarise it, never ``consume`` into it."""
    out = TranscriptState()
    for s in states:
        if not out.messages:
            out.messages.update(s.messages)
        else:
            om = out.messages
            for mid, e in s.messages.items():
                o = om.get(mid)
                if o is None:
                    om[mid] = e
                    continue
                keep_usage = not any(e[2]) and any(o[2])
                om[mid] = [e[0] if e[0] is not None else o[0], o[1] if keep_usage else e[1],
                           o[2] if keep_usage else e[2], o[3] if keep_usage else e[3], o[4] if keep_usage else e[4],
                           bool(o[5] or e[5])]
        out.api_errors.update(s.api_errors)
        for pid, t in s.human.items():
            out.human.setdefault(pid, t)
        out.interrupts.update(s.interrupts)
        out.denials.update(s.denials)
        out.tool_errors.update(s.tool_errors)
        out.tool_names.update(s.tool_names)
        out.pending_errors.update(s.pending_errors)
        out.activity.update(s.activity)
        for v, n in s.versions.items():
            if v in out.versions or len(out.versions) < MAX_VERSIONS:
                out.versions[v] = min(MAX_TOKEN_COUNT, out.versions.get(v, 0) + n)
        for k in s.unknown_usage_keys:
            if k not in out.unknown_usage_keys and len(out.unknown_usage_keys) < 50:
                out.unknown_usage_keys.append(k)
        for k, n in s.counters.items():
            out.counters[k] = min(MAX_TOKEN_COUNT, out.counters.get(k, 0) + n)
        for coll in ("offsets", "skipping", "behind", "deferred"):
            getattr(out, coll).update(getattr(s, coll))
        out.io_errors += s.io_errors
    for tid in [t for t in out.pending_errors if t in out.tool_errors or t in out.tool_names]:
        ts = out.pending_errors.pop(tid)
        if tid not in out.tool_errors:
            out.tool_errors[tid] = [ts, out.tool_names.pop(tid)]
    return out


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and (not isinstance(x, float) or math.isfinite(x))


def _count(x) -> bool:
    """A usage count as ``_int`` writes it: an int in ``0..MAX_TOKEN_COUNT``."""
    return isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= MAX_TOKEN_COUNT


_MAX_TS = 253402300799.0  # 9999-12-31T23:59:59Z: anything past it cannot be rendered by _iso


def _ts_num(x) -> bool:
    return _num(x) and math.isfinite(x) and 0.0 <= x <= _MAX_TS


def _ts_ok(x) -> bool:
    return x is None or _ts_num(x)


def _valid_state(st: "TranscriptState") -> bool:
    """Every entry has exactly the shape the parser writes, so a restored state can never raise later."""
    try:
        if not all(isinstance(k, str) and _count(v)
                   for coll in (st.offsets, st.skipping, st.behind, st.deferred) for k, v in coll.items()):
            return False
        if set(st.counters) != {"bad_lines", "rows", "skipped_rows", "resets", "oversize_lines"} or not all(
                _count(v) for v in st.counters.values()):
            return False
        # The hot loop (112k entries on a big session): exact-type checks, no generator (performance gate,
        # CCPLUGIN-27: 0.49 s -> about 0.15 s). JSON gives exact types, so ``type(x) is`` accepts the same values as
        # the isinstance form; a chained comparison is False for NaN and for inf beyond the bound.
        nf, cap, ts_max = len(USAGE_FIELDS), MAX_TOKEN_COUNT, _MAX_TS
        for v in st.messages.values():
            if type(v) is not list or len(v) != 6:
                return False
            t, model, f, tier, speed, refusal = v
            if t is not None and not ((type(t) is float or type(t) is int) and 0.0 <= t <= ts_max):
                return False
            if type(model) is not str or type(tier) is not str or type(speed) is not str or type(refusal) is not bool:
                return False
            if type(f) is not list or len(f) != nf:
                return False
            for x in f:
                if type(x) is not int or not 0 <= x <= cap:
                    return False
        for coll in (st.api_errors, st.denials, st.tool_errors):
            for v in coll.values():
                if not (isinstance(v, list) and len(v) == 2 and _ts_ok(v[0]) and isinstance(v[1], str)):
                    return False
        for coll in (st.human, st.interrupts, st.pending_errors):
            if not all(_ts_ok(v) for v in coll.values()):
                return False
        if not all(isinstance(v, str) for v in st.tool_names.values()):
            return False
        for tl in st.activity.values():
            if not (isinstance(tl, list) and all(isinstance(e, list) and len(e) == 3 and _ts_num(e[0])
                                                 and isinstance(e[1], bool) and _ts_num(e[2]) for e in tl)):
                return False
        if not (all(isinstance(k, str) and _count(v) for k, v in st.versions.items())
                and all(isinstance(k, str) for k in st.unknown_usage_keys)):
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


def _iso(t):
    if t is None:
        return None
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _version_key(v: str):
    out = []
    for p in v.split("."):
        out.append(int(p) if p.isdigit() else -1)
    return out


def _union(ivs):
    """Sorted, disjoint union of ``(start, end)`` intervals; empty or inverted ones are dropped."""
    out = []
    cur_a = cur_b = None
    for a, b in sorted(ivs):
        if b <= a:
            continue
        if cur_b is not None and a <= cur_b:
            if b > cur_b:
                cur_b = b
        else:
            if cur_b is not None:
                out.append((cur_a, cur_b))
            cur_a, cur_b = a, b
    if cur_b is not None:
        out.append((cur_a, cur_b))
    return out


def _uncovered(ivs, cover) -> float:
    """Total length of the sorted, disjoint intervals ``ivs`` NOT covered by the sorted, disjoint ``cover``.
    One two-pointer sweep: O(len(ivs) + len(cover))."""
    total, j, n = 0.0, 0, len(cover)
    for a, b in ivs:
        length = b - a
        while j < n and cover[j][1] <= a:
            j += 1
        k = j
        while k < n and cover[k][0] < b:
            lo, hi = max(a, cover[k][0]), min(b, cover[k][1])
            if hi > lo:
                length -= hi - lo
            if cover[k][1] > b:
                break
            k += 1
        total += max(0.0, length)
    return total


def subagent_transcripts(main_transcript_path: str) -> list[str]:
    """The subagent transcripts of a session: ``<session>/subagents/agent-*.jsonl`` regular files (symlinks are
    not followed), newest first. Never raises."""
    base = main_transcript_path[:-6] if main_transcript_path.endswith(".jsonl") else main_transcript_path
    d = os.path.join(base, "subagents")
    found = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if not (e.name.startswith("agent-") and e.name.endswith(".jsonl")):
                    continue
                try:
                    if e.is_file(follow_symlinks=False):
                        found.append((e.stat(follow_symlinks=False).st_mtime, e.path))
                except OSError:
                    continue
    except OSError:
        return []
    found.sort(key=lambda t: t[0], reverse=True)
    return [p for _, p in found]


MAX_META_BYTES = 64 * 1024


def read_subagent_meta(transcript_path: str) -> dict:
    """``agentType``, ``toolUseId``, ``spawnDepth`` and ``finished`` from ``agent-<id>.meta.json`` next to
    ``transcript_path`` (which must end in ``.jsonl``).

    Each value is shape-checked: ``agentType`` (chosen by the model) must look like an agent-type name or it is
    ``"other"``; ``toolUseId`` must be id-shaped or it is dropped; ``spawnDepth`` is clamped to 0..64. A missing,
    oversize, non-regular or corrupt file gives ``{}``."""
    if not transcript_path.endswith(".jsonl"):
        return {}
    meta = transcript_path[:-6] + ".meta.json"
    try:
        fd = os.open(meta, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_META_BYTES:
                return {}
            raw = fh.read(MAX_META_BYTES + 1)
        if len(raw) > MAX_META_BYTES:
            return {}
        d = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError, UnicodeDecodeError):
        return {}
    if not isinstance(d, dict):
        return {}
    out = {}
    if isinstance(d.get("agentType"), str):
        out["agentType"] = _label(d["agentType"], "other", _AGENT_TYPE)
    tid = _id(d.get("toolUseId"))
    if tid and not _LONG_DIGITS.search(tid):
        out["toolUseId"] = tid
    if isinstance(d.get("spawnDepth"), int) and not isinstance(d.get("spawnDepth"), bool):
        out["spawnDepth"] = min(64, max(0, d["spawnDepth"]))
    if isinstance(d.get("finished"), bool):
        out["finished"] = d["finished"]
    return out


# ------------------------------------------------------------------ persisted state + stat-only fast path
#: Deadline of ``update_state`` (CCPLUGIN-27) for restore + parse when no ``deadline_at`` is given, started before
#: the restore. The parse gets what is left, at most ``DEFAULT_DEADLINE_SECONDS`` and at least ``MIN_PARSE_SECONDS``
#: (else a restore slower than the deadline would starve every call). With ``deadline_at`` there is no such floor
#: guarantee: too little time left after the restore raises TimeoutError instead (see ``update_state``). Persist and summarize come after it, all
#: inside the hook watchdog (``hooks.DEADLINE_SECONDS``, 3 s).
UPDATE_DEADLINE_SECONDS = 1.5
MIN_PARSE_SECONDS = 0.2
#: With an absolute ``deadline_at`` (the hook's own watchdog time), what ``update_state`` leaves after the parse for
#: persisting the state and for the caller's ``summarize`` and spool. Measured on a 14.8 MB single-file state after
#: the CCPLUGIN-27 speed-ups: to_json about 0.35 s, the fsync'd write 0.05-0.6 s, summarize about 0.2 s. Sharded
#: (CCPLUGIN-28) the persist of the same session is at most 0.15 s at load 12; the reserve is kept for the caller.
TAIL_RESERVE_SECONDS = 1.2
_monotonic = time.monotonic  # the clock of update_state's deadline (a test seam)
STAT_SUFFIX = ".stat"
#: A state this big already takes several seconds to restore (14.8 MB took 0.6-1.6 s), so a larger one could never
#: finish inside the hook watchdog: ``update_state`` raises OSError and the state is never overwritten (security and
#: reliability gates, CCPLUGIN-27). Recovery is by hand: delete the state file, and the next call re-reads from 0.
#: Since CCPLUGIN-28 the cap applies to the index and to each shard on its own, so only one transcript whose own
#: shard passes it hits the cap; delete that shard (``<state_path>.shards/``) to re-read just that file.
MAX_STATE_BYTES = 64 * 1024 * 1024
MAX_STAT_BYTES = 16 * 1024 * 1024
_STAT_VERSION = 3  # 2: [size, mtime_ns, inode, ctime_ns]; 3: the state file is a shard index (CCPLUGIN-28)


def transcript_files(main_transcript_path: str) -> tuple[list[str], dict]:
    """``(paths, stats)`` for a session: the main transcript first, then its subagent transcripts newest first,
    and ``{path: [size, mtime_ns, inode, ctime_ns]}`` for each regular, non-symlinked one (ctime catches a chmod). One ``lstat`` per file, no read.
    Never raises."""
    stats = {}
    try:
        st = os.lstat(main_transcript_path)
        if stat.S_ISREG(st.st_mode):
            stats[main_transcript_path] = [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns]
    except OSError:
        pass
    base = main_transcript_path[:-6] if main_transcript_path.endswith(".jsonl") else main_transcript_path
    found = []
    try:
        d = os.path.join(base, "subagents")
        if not stat.S_ISDIR(os.lstat(d).st_mode):
            raise NotADirectoryError(d)  # a symlinked subagents directory is never followed
        with os.scandir(d) as it:
            for e in it:
                if not (e.name.startswith("agent-") and e.name.endswith(".jsonl")):
                    continue
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(s.st_mode):
                    found.append((s.st_mtime_ns, e.path))
                    stats[e.path] = [s.st_size, s.st_mtime_ns, s.st_ino, s.st_ctime_ns]
    except OSError:
        pass
    found.sort(key=lambda t: t[0], reverse=True)
    return [main_transcript_path] + [p for _, p in found], stats


def _file_id(path: str):
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns] if stat.S_ISREG(st.st_mode) else None


def _read_capped(path: str, cap: int) -> bytes | None:
    """A regular, non-symlinked file's bytes, or None if missing, odd or over ``cap``."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            return None
        chunks, total = [], 0
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            total += len(b)
            if total > cap:
                return None
            chunks.append(b)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_state(path: str) -> bytes:
    """The saved state's bytes, or ``b""`` when there is none yet. ANY other failure (an I/O error, a non-regular
    file, a state over ``MAX_STATE_BYTES``) raises ``OSError``: the caller must then not write, because a fresh
    state would overwrite the real one (reliability gate, CCPLUGIN-27)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return b""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("the saved transcript state is not a regular file")
        if st.st_size > MAX_STATE_BYTES:
            raise OSError("the saved transcript state is over MAX_STATE_BYTES")
        chunks, total = [], 0
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                return b"".join(chunks)
            total += len(b)
            if total > MAX_STATE_BYTES:
                raise OSError("the saved transcript state is over MAX_STATE_BYTES")
            chunks.append(b)
    finally:
        os.close(fd)


def unchanged(state_path: str, main_transcript_path: str, stats: dict | None = None) -> bool:
    """True when no transcript of the session changed since ``update_state`` last left the state caught up:
    the ``<state_path>.stat`` sidecar matches every file's size, mtime, inode and ctime, the set of files is the same,
    and the state file itself is the one that sidecar was written for. Stat-only; reads no transcript.
    Any doubt (missing, corrupt or old sidecar) is False, which only costs a full call. ``stats`` is a
    ``transcript_files(...)[1]`` the caller already took."""
    raw = _read_capped(state_path + STAT_SUFFIX, MAX_STAT_BYTES)
    if raw is None:
        return False
    try:
        side = json.loads(raw, parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError, UnicodeDecodeError):
        return False
    if not (isinstance(side, dict) and type(side.get("v")) is int and side["v"] == _STAT_VERSION
            and type(side.get("parser")) is int and side["parser"] == PARSER_VERSION and _ids(side.get("state"))
            and isinstance(side.get("files"), dict) and all(isinstance(k, str) and _ids(v)
                                                            for k, v in side["files"].items())):
        return False  # exact types only: 1.0 == 1 and True == 1 must not make a corrupt sidecar match
    if side["state"] != _file_id(state_path):
        return False
    if stats is None:
        _, stats = transcript_files(main_transcript_path)
    return side["files"] == stats


def _ids(v) -> bool:
    return isinstance(v, list) and len(v) == 4 and all(type(x) is int for x in v)


# ------------------------------------------------------------------ sharded session state (CCPLUGIN-28)
#: Where a session's per-transcript shards live: ``<state_path>.shards/<sha256(path)[:40]>.json``, one
#: ``TranscriptState`` per transcript file. ``state_path`` itself holds only the small index below.
SHARDS_SUFFIX = ".shards"
#: Most shards one ``update_state`` call restores (and so writes back, each one fsync'd). A file that grew past this
#: many others waits for a later call, oldest first (``waiting``), and the call reports "not done" meanwhile. It
#: bounds the persist cost of a cold catch-up over thousands of subagent files. The ``priority`` files (by default
#: the main transcript) always take the first slots after a deferred file, so a backlog never freezes them. (A
#: deferred file still goes first, so in theory 16 deferred files could fill every slot for one call; each then gets
#: the whole budget and stops being deferred.)
MAX_SHARDS_PER_CALL = 16
#: With ``deadline_at``, shard writes stop this long before it (performance gate): a shard not written keeps its old
#: index entry and is re-parsed next call (its own offset is authoritative), leaving time for the index write and the
#: caller's summarize and spool.
PERSIST_STOP_SECONDS = 0.6
#: A ``.tmp-*`` file in the shard directory older than this is a write killed mid-way, and is removed.
TMP_SWEEP_SECONDS = 600.0
_INDEX_LAYOUT = 2  # 2: seen sizes and an index copy of each file's human prompts


def _shard_name(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:40] + ".json"


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class SessionState:
    """The persisted parser state of one session, sharded per transcript file (CCPLUGIN-28).

    ``update_state`` returns one. It restores only the shards of the files that grew; every other shard stays on
    disk until ``merged``, ``summarize`` or ``consumed`` asks for it. A shard's own offset is authoritative: the index
    only says which files may need work, so a shard newer than the index is never re-counted, and a lost or corrupt
    shard re-reads its file from 0 (``message.id`` dedupe makes that safe).

    A run's summary reads its OWN file: ``summarize(paths=[run_file])``. Human prompts, which count toward every run
    open at the time (CC_PLUGIN_DEEPDIVE §6.2), come from ``human([main])``, which reads the index's copy and restores
    no shard. Never add the main file to a subagent run's ``paths``: that would count main's usage and time in the
    child run too (architecture gate). ``merged``/``summarize``/``consumed`` may restore shards outside the lock and
    so may raise ``OSError``; a hook handles that exactly like an ``update_state`` error. ``merged`` may take
    ``fsutil.locked(state_path)`` to heal a lagging shard, so never call it while holding that lock (``flock`` is per
    open file, so the same process would deadlock)."""

    def __init__(self, state_path: str) -> None:
        self.state_path = state_path
        self.offsets: dict[str, int] = {}   # path -> offset of its shard as last persisted (a hint, never trusted)
        self.skipping: dict[str, int] = {}
        self.deferred: dict[str, int] = {}
        self.waiting: dict[str, int] = {}   # path -> call seq when it first had to wait for a slot (FIFO)
        self.seen: dict[str, int] = {}      # path -> file size at which its shard last reached a consumable end
        self.prompts: dict[str, dict] = {}  # path -> {promptId: ts}: its shard's human prompts, for human()
        self.seq = 0
        self.behind: dict[str, int] = {}    # NOT persisted: recomputed from the stats on every call
        self.paths: list[str] = []          # the session's transcript files at this call, main first
        self.shards: dict[str, TranscriptState] = {}
        self._dir_ok = False
        self._index_id = None
        self._stat_pending = None

    @property
    def io_errors(self) -> int:
        """Files this call failed to read (not persisted)."""
        return sum(s.io_errors for s in self.shards.values())

    def known_paths(self) -> list[str]:
        """Every transcript this state has facts for or can see now: the current files first (main, then
        subagents newest first), then any that has gone since."""
        seen = dict.fromkeys(self.paths)
        for p in self.offsets:
            seen.setdefault(p, None)
        return list(seen)

    # ---------------------------------------------------------------- shards
    def _shards_dir(self) -> str:
        d = self.state_path + SHARDS_SUFFIX
        if not self._dir_ok:
            try:
                st = os.lstat(d)
            except FileNotFoundError:
                return d  # nothing persisted yet; created on the first write
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                raise OSError("the transcript state shard directory is not a directory this user owns")
            self._dir_ok = True
        return d

    def shard(self, path: str) -> TranscriptState:
        """The shard of ``path``, restored on first use. A missing shard is a fresh one; a corrupt or foreign one
        (holding another file's offsets) is fresh too. Raises ``OSError`` if it exists but cannot be read."""
        sh = self.shards.get(path)
        if sh is None:
            raw = _read_state(os.path.join(self._shards_dir(), _shard_name(path)))
            sh = TranscriptState.from_json(raw.decode("utf-8", "replace")) if raw else TranscriptState()
            if not all(set(c) <= {path} for c in (sh.offsets, sh.skipping, sh.deferred, sh.activity)):
                sh = TranscriptState()
            self.shards[path] = sh
        return sh

    def consumed(self, path: str) -> int:
        """Bytes of ``path`` its shard has consumed: the authoritative offset (``seq`` of a run is derived from it; take
        the summary from the same ``SessionState`` so the two agree). Restores the shard if needed."""
        return self.shard(path).offsets.get(path, 0)

    def _unknown(self, p: str) -> bool:
        return p not in self.offsets and p not in self.behind and p not in self.paths

    def merged(self, paths=None) -> TranscriptState:
        """One ``TranscriptState`` over the shards of ``paths`` (default: ``known_paths()``), deduped across them by
        ``message.id`` as one state would be (``merge_states``). Restores any shard not yet restored, so asking for
        every file of a large session costs a read of every shard: a hook asks for its run's own file only. Its
        ``behind`` is this call's, so ``summarize`` reports ``complete`` for exactly these files.

        A path this state does not know (an alias such as a different spelling of the same file) and a shard behind
        its index (corrupt or lost since) are reported incomplete, never as a complete zero. A lagging shard is also
        healed: its index entry is lowered so the next ``update_state`` re-reads the file, and this result can no
        longer arm the fast path."""
        paths = self.known_paths() if paths is None else list(paths)
        out = merge_states([self.shard(p) for p in paths])
        out.behind = {p: self.behind[p] for p in paths if p in self.behind}
        out.skipping = {p: self.skipping[p] for p in paths if p in self.skipping}
        lagging = []
        for p in paths:
            lag = self.offsets.get(p, 0) - self.shards[p].offsets.get(p, 0)
            if lag > 0:
                out.behind[p] = max(out.behind.get(p, 0), lag)
                # kept on THIS object too: the heal lowers the index entry, so a later merged()/human() here would
                # otherwise see no lag and report the file complete (reliability gate N2)
                self.behind[p] = max(self.behind.get(p, 0), lag)
                lagging.append(p)
            elif self._unknown(p):
                out.behind[p] = max(out.behind.get(p, 0), 1)
        if lagging:
            self._heal(lagging)
        return out

    def summarize(self, since: float | None = None, until: float | None = None, paths=None) -> dict:
        """``TranscriptState.summarize`` over ``merged(paths)``."""
        return self.merged(paths).summarize(since=since, until=until)

    def human(self, paths, since: float | None = None, until: float | None = None) -> dict:
        """``prompt_count``, ``prompt_ids`` (uuid-shaped, at most 200) and ``complete`` of the human prompts in
        ``paths``, windowed exactly as ``summarize`` windows them (a prompt AT ``since`` is not counted). Read from
        the index's copy, so a subagent run's prompt count never restores the main shard (performance gate)."""
        merged: dict[str, float | None] = {}
        complete = True
        for p in paths:
            src = self.shards[p].human if p in self.shards else self.prompts.get(p, {})
            for pid, t in src.items():
                merged.setdefault(pid, t)
            if self.behind.get(p, 0) or p in self.skipping or self._unknown(p):
                complete = False
        windowed = since is not None or until is not None
        prompts = sorted((t if t is not None else 0.0, pid) for pid, t in merged.items()
                         if (not windowed or (t is not None and (since is None or t > since)
                                              and (until is None or t <= until))))
        return {"prompt_count": len(prompts),
                "prompt_ids": [pid for _, pid in prompts if _UUID.fullmatch(pid)][:_MAX_PROMPT_IDS],
                "complete": complete}

    def _heal(self, paths) -> None:
        """Lower the index entry of shards found behind it, under the lock and only if the index is still the one
        this state read or wrote (reliability gate F2). Best effort: a failure leaves it reported incomplete."""
        from speckeeper.fsutil import atomic_write, locked

        self._stat_pending = None
        try:
            with locked(self.state_path):
                if self._index_id is None or _file_id(self.state_path) != self._index_id:
                    return  # another call replaced the index and planned from the shards itself
                for p in paths:
                    off = self.shards[p].offsets.get(p, 0)
                    if off:
                        self.offsets[p] = off
                    else:
                        self.offsets.pop(p, None)
                    self.seen.pop(p, None)
                    self.prompts.pop(p, None)
                atomic_write(self.state_path, self._index_json())
                self._index_id = _file_id(self.state_path)
        except OSError:
            pass

    # ---------------------------------------------------------------- index
    _MAPS = ("offsets", "skipping", "deferred", "waiting", "seen")

    def _index_json(self) -> bytes:
        return json.dumps({"v": PARSER_VERSION, "layout": _INDEX_LAYOUT, "seq": self.seq,
                           **{k: getattr(self, k) for k in self._MAPS}, "prompts": self.prompts},
                          separators=(",", ":")).encode("utf-8")

    @classmethod
    def _from_index(cls, state_path: str, raw: bytes) -> "SessionState":
        """Restore the index. Anything unexpected (another layout, the pre-CCPLUGIN-28 single-file state, a
        malformed entry) gives a fresh index: every file is then checked against its shard, which costs time once
        and never a count."""
        ss = cls(state_path)
        if not raw:
            return ss
        try:
            d = json.loads(raw.decode("utf-8", "replace"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return ss
        if not (isinstance(d, dict) and type(d.get("v")) is int and d["v"] == PARSER_VERSION
                and type(d.get("layout")) is int and d["layout"] == _INDEX_LAYOUT and _count(d.get("seq"))):
            return ss
        maps = {}
        for k in cls._MAPS:
            m = d.get(k)
            if not (isinstance(m, dict) and all(isinstance(p, str) and _count(v) for p, v in m.items())):
                return ss
            maps[k] = m
        pr = d.get("prompts")
        if not (isinstance(pr, dict) and all(
                isinstance(p, str) and isinstance(m, dict) and all(isinstance(k, str) and _ts_ok(t) for k, t in m.items())
                for p, m in pr.items())):
            return ss
        ss.seq = d["seq"]
        for k in cls._MAPS:
            setattr(ss, k, maps[k])
        ss.prompts = pr
        return ss

    def _shard_names(self, now: float | None = None) -> set:
        """The shard files that exist now: ONE directory listing, so a lost shard of an UNCHANGED file is noticed
        (test-engineer gate) without a stat per file. A ``.tmp-*`` left by a killed write is removed once old."""
        d = self._shards_dir()
        try:
            names = os.listdir(d)
        except FileNotFoundError:
            return set()
        now = time.time() if now is None else now
        for n in names:
            if n.startswith(".tmp-"):
                p = os.path.join(d, n)
                with contextlib.suppress(OSError):
                    if now - os.lstat(p).st_mtime > TMP_SWEEP_SECONDS:
                        os.unlink(p)
        return {n for n in names if not n.startswith(".tmp-")}

    def _needs_work(self, path: str, st, shards: set | None = None) -> bool:
        if st is None:
            return False  # missing or not a regular file: consume would be a no-op
        if shards is not None and self.offsets.get(path, 0) > 0 and _shard_name(path) not in shards:
            return True  # its facts are gone: re-read the file from 0
        if path in self.skipping or path in self.deferred:
            return True
        # A file whose last line is still being written stays short of its size on purpose: once its shard reached a
        # consumable end at this size, it needs no work until the size moves (performance gate).
        return st[0] != self.seen.get(path, self.offsets.get(path, 0))

    def _write(self, dirty, stop_at: float | None = None) -> list:
        """Write the dirty shards, then the index LAST (an index never runs ahead of its shards). With ``stop_at``
        (monotonic) the shard writes stop there; the shards not written are returned and the caller reverts their
        index entries before the index is written."""
        from speckeeper.fsutil import atomic_write

        unwritten = []
        if dirty:
            d = self._shards_dir()
            if not self._dir_ok:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(d, 0o700)
                self._shards_dir()  # re-checked after the mkdir: never write through a planted symlink
                if not self._dir_ok:
                    raise OSError("the transcript state shard directory could not be created")
                _fsync_dir(os.path.dirname(d) or ".")
            wrote = False
            for i, p in enumerate(dirty):
                if stop_at is not None and wrote and _monotonic() >= stop_at:
                    unwritten = list(dirty[i:])
                    break
                atomic_write(os.path.join(d, _shard_name(p)), self.shards[p].to_json().encode("utf-8"), sync_dir=False)
                wrote = True
            if wrote:
                _fsync_dir(d)  # the shard renames are durable before the index that points past them
        return unwritten

    def _write_index(self) -> None:
        from speckeeper.fsutil import atomic_write
        atomic_write(self.state_path, self._index_json())
        self._index_id = _file_id(self.state_path)


def update_state(state_path: str, main_transcript_path: str, budget: "Budget | None" = None,
                 seconds: float = UPDATE_DEADLINE_SECONDS, force: bool = False,
                 deadline_at: float | None = None, priority=None) -> "SessionState | None":
    """Bring the persisted parser state of one session up to date with its transcripts, for a hook.

    Returns ``None`` when nothing changed since a result was last marked reported (the stat-only fast path: no
    restore, no parse, no write; the caller skips ``summarize`` and the spool too). Otherwise returns the updated
    ``SessionState``, already persisted; once the caller has summarised and spooled it, it calls ``mark_reported`` to
    arm the fast path. Raises ``OSError`` if the saved index or a needed shard exists but cannot be read; nothing is
    written then.

    * The state is sharded per transcript (CCPLUGIN-28): ``state_path`` is a small index, and each file's facts are
      a ``TranscriptState`` under ``<state_path>.shards/``. A call restores and rewrites only the shards of files
      that grew (at most ``MAX_SHARDS_PER_CALL``), so its cost follows the new data, not the session. ``priority``
      (paths; default: the main transcript) take the first slots after a deferred file: pass the hook's own run file.
    * Without ``deadline_at``, the deadline starts at entry, BEFORE the restore, so restore + parse fit ``seconds``;
      the parse gets what is left, at most ``DEFAULT_DEADLINE_SECONDS`` and at least ``MIN_PARSE_SECONDS``.
      ``summarize`` and the caller's own work are outside it.
    * The index and shards are written under ``fsutil.locked(state_path)`` (concurrent Stop/SubagentStop hooks of
      one session), each by ``fsutil.atomic_write``, shards first, then an fsync of the shard directory, and the
      index last. The sidecar is removed BEFORE any of them is replaced, and rewritten only by ``mark_reported``, and
      only when the parse reached the end of every file with no read error, so a crash or the watchdog at any point
      leaves either no sidecar (next call does the full work) or a matching set.
    * The stats are taken before the parse, so a file that grows during it no longer matches next time.
    * ``force=True`` skips the fast path (e.g. a terminal event that must summarise anyway).
    * ``deadline_at`` (a ``time.monotonic()`` value: when the hook's watchdog fires) makes the budget relative to
      the hook rather than to this call: shards are restored while at least ``TAIL_RESERVE_SECONDS +
      MIN_PARSE_SECONDS`` plus the slowest restore so far is left (the rest wait), the parse ends
      ``TAIL_RESERVE_SECONDS`` before it, and shard writes stop ``PERSIST_STOP_SECONDS`` before it. If even the first
      restore leaves less than ``TAIL_RESERVE_SECONDS + MIN_PARSE_SECONDS``, it raises ``TimeoutError`` and writes
      nothing, rather than be killed mid-persist."""
    from speckeeper.fsutil import locked

    start = _monotonic()
    paths, stats = transcript_files(main_transcript_path)  # once, before the parse: growth during it never matches
    if not force and unchanged(state_path, main_transcript_path, stats):
        return None
    with locked(state_path):
        if not force and unchanged(state_path, main_transcript_path, stats):
            return None  # another hook caught up (and reported) while this one waited for the lock
        ss = SessionState._from_index(state_path, _read_state(state_path))  # raises on anything but "no state yet"
        ss._index_id = _file_id(state_path)
        ss.paths = paths
        pos = {p: i for i, p in enumerate(paths)}
        prio = set(priority) if priority is not None else {main_transcript_path}
        shards = ss._shard_names()
        need = [p for p in paths if ss._needs_work(p, stats.get(p), shards)]
        need.sort(key=lambda p: (0 if p in ss.deferred else 1, 0 if p in prio else 1,
                                 ss.waiting.get(p, MAX_TOKEN_COUNT), pos[p]))
        selected, rest = need[:MAX_SHARDS_PER_CALL], need[MAX_SHARDS_PER_CALL:]
        restored, slowest = [], 0.0
        for p in selected:
            if deadline_at is not None and restored and (
                    deadline_at - _monotonic() - TAIL_RESERVE_SECONDS - MIN_PARSE_SECONDS < slowest):
                break  # the next restore might eat the parse time: it waits (reliability gate F3)
            t0 = _monotonic()
            ss.shard(p)  # the restore: raises (and nothing is written) on an unreadable shard
            slowest = max(slowest, _monotonic() - t0)
            restored.append(p)
        rest = selected[len(restored):] + rest
        selected = restored
        if budget is None:
            if deadline_at is not None:
                left = deadline_at - _monotonic() - TAIL_RESERVE_SECONDS
                if left < MIN_PARSE_SECONDS:
                    raise TimeoutError("not enough hook time left to parse and persist the transcript state")
            else:
                left = seconds - (_monotonic() - start)
            budget = Budget(seconds=min(DEFAULT_DEADLINE_SECONDS, max(MIN_PARSE_SECONDS, left)), clock=_monotonic)
        done, dirty, before = not rest, [], {}
        for p in selected:
            sh = ss.shards[p]
            before[p] = {k: getattr(ss, k).get(p) for k in SessionState._MAPS + ("prompts",)}
            mark = (sh.offsets.get(p), sh.skipping.get(p), sh.deferred.get(p), tuple(sh.counters.values()))
            finished = sh.consume_many([p], budget)
            done = finished and done
            if mark != (sh.offsets.get(p), sh.skipping.get(p), sh.deferred.get(p), tuple(sh.counters.values())):
                dirty.append(p)
            for coll, val in (("offsets", sh.offsets.get(p)), ("skipping", sh.skipping.get(p)),
                              ("deferred", sh.deferred.get(p)), ("prompts", dict(sh.human) if sh.human else None)):
                if val is None:
                    getattr(ss, coll).pop(p, None)
                else:
                    getattr(ss, coll)[p] = val
            if finished and not sh.io_errors and p not in sh.skipping and p not in sh.deferred and p in stats:
                ss.seen[p] = stats[p][0]
                ss.waiting.pop(p, None)
            else:
                ss.seen.pop(p, None)
                ss.waiting.setdefault(p, ss.seq)
            if p in sh.behind:
                ss.behind[p] = sh.behind[p]
        for p in rest:
            ss.waiting.setdefault(p, ss.seq)
        for p in paths:
            if p not in ss.shards:
                st = stats.get(p)
                if st is not None:
                    ss.behind[p] = max(0, st[0] - ss.offsets.get(p, 0))  # a partial last line is behind too, as before
        ss.seq = min(MAX_TOKEN_COUNT, ss.seq + 1)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(state_path + STAT_SUFFIX)
        unwritten = ss._write(dirty, None if deadline_at is None else deadline_at - PERSIST_STOP_SECONDS)
        for p in unwritten:  # its progress is not on disk: the index keeps the old entry, and it is re-parsed
            for k, v in before[p].items():
                if v is None:
                    getattr(ss, k).pop(p, None)
                else:
                    getattr(ss, k)[p] = v
            ss.waiting.setdefault(p, ss.seq)
            ss.shards.pop(p, None)  # a later merged() restores the persisted shard, so the summary matches the disk
            # ...and reports it incomplete: its new bytes are not on disk (architecture P1, reliability N1)
            ss.behind[p] = max(1, stats[p][0] - ss.offsets.get(p, 0)) if p in stats else 1
            done = False
        ss._write_index()
        if done and not ss.io_errors:
            ss._stat_pending = {"v": _STAT_VERSION, "parser": PARSER_VERSION, "state": ss._index_id, "files": stats}
    return ss


def mark_reported(state_path: str, st: "SessionState") -> bool:
    """Call after the caller has ACTED on an ``update_state`` result (summarised and spooled it): writes the sidecar,
    so the next call with nothing new is a fast path. Until then a call does the full work again and returns the
    state, so a hook killed between ``update_state`` and its spool loses nothing (reliability gate, CCPLUGIN-27).

    Writes nothing, and returns False, when ``update_state`` did not reach every file's end, a file could not be
    read, ``merged`` found a shard behind its index, or another call has replaced the state file since."""
    from speckeeper.fsutil import atomic_write, locked

    side = getattr(st, "_stat_pending", None)
    if side is None:
        return False
    with locked(state_path):
        if _file_id(state_path) != side["state"]:
            return False
        atomic_write(state_path + STAT_SUFFIX, json.dumps(side, separators=(",", ":")).encode("utf-8"))
    st._stat_pending = None
    return True
