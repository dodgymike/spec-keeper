"""Agent-run summaries for the metric hooks (CCPLUGIN-9; CC_PLUGIN_DEEPDIVE §4.4, §5.1, §6).

Every hook that may have new facts calls ``report``. It reads the session's bindings (``binding``), brings the
sharded parser state up to date (``transcript.update_state``), builds one agent-run v1 body per run that needs a
post, and queues each with ``spool.put_and_kick``: nothing is sent inline, and the detached sender is started in the
same hook, so a terminal state queued at ``Stop``/``SessionEnd`` does not wait for the next session.

**Runs.** ``plan`` turns the binding store into runs, per agent context (main, or a subagent's ``agent_id``):

* where exactly ONE of the context's own bindings is open, the time belongs to that binding's run (``own``);
* where two or more are open, to an UNATTRIBUTED run of that context (``task_id`` null), one per stretch of overlap,
  never to both (CC_PLUGIN_DEEPDIVE §4.3 "Parallel tasks in one context");
* where a subagent has no open binding of its own and its parent context (main) has exactly one, to a CHILD run of
  that binding (``parent_run_id`` set); with the parent bound to several, to the subagent's unattributed run.

Each run reads ITS OWN transcript file only (``SessionState.summarize`` with ``paths=[file]``): main's file is never
added to a subagent's run, so a child's usage is never counted in its parent and vice versa. Usage is counted in
half-open windows ``[start, end)``, so a message at a boundary goes to exactly one run. Human prompts come from the
main file's index copy (``SessionState.human``), and count toward every run open at the time (§6.2).

**seq** is ``2 x (bytes of the run's file consumed + human prompts counted + events its binding ever had + spool
drops since the run began) + 1 when terminal``. Every term only grows, so ``seq`` is monotonic, and every term is a fact of the persisted
state, so a re-fired hook with nothing new rebuilds the identical body and ``seq`` (the spool and the server treat an
equal ``seq`` as a no-op). The bytes term alone (the deep-dive's formula) would leave a ``blocked`` event or a new
human prompt in main without a higher ``seq``, and the spool would keep the older body; the extra terms are what make
every body change carry a new ``seq`` (DECISIONS.md, CCPLUGIN-9).

**Terminal posts.** A run is terminal when its binding closed (``completed``/``released``; ``aborted`` at SessionEnd)
or its derived stretch ended. Its terminal body is posted only when its file was read to the end
(``complete``): until then it is posted non-terminal, without the terminal event, and retried by every later hook of
the session (and by the next SessionStart's sweep). Once a terminal body is queued the run is never posted again (the
server freezes it).

**Subagents end at their stop.** ``SubagentStop`` records the stop (``Bindings.mark_stopped``), and a subagent's
runs are clipped to its lifetime: a child run ends at its subagent's stop or when its parent binding closes, never
because the subagent bound a task of its own in between (that only cuts a gap).

**Selection.** A run is due when its own facts moved (its file's offset in the index, or the human prompts inside its
own windows), or it must post (first sighting, an event, its end). Named contexts and events go first, then other
musts, then never-posted runs, then the longest unposted; at most ``MAX_RUNS_PER_CALL`` per hook (``MAX_RUNS_FINAL``
at SessionEnd and in the sweep), each only while the time guard allows. A terminal run whose file never reads to the
end is posted terminal after ``MAX_TERMINAL_ATTEMPTS`` tries.

**Throttle.** At most one post per run per ``THROTTLE_SECONDS``, except on a task event, a terminal state, a
``SubagentStop`` of the run's context, a ``Stop`` with no background task left, ``SessionEnd`` and the sweep.

**Killed sessions.** ``SessionEnd`` does not fire on SIGKILL (DECISIONS.md, CCPLUGIN-2 row 3). Each SessionStart
re-parses up to ``SWEEP_SESSIONS`` other sessions that still have runs to report, from the transcript path and
offsets saved by their own hooks, and posts what is new. A re-parse never ENDS a run: an open run of a killed session
is left open, and the server's reaper closes it as ``aborted`` (a soft freeze that a resumed session re-opens).

**Privacy (H-6).** A body carries counts, ids, model labels, timestamps and the prompt's SHA-256 and length only
(H-P1 a: hash-only by default; the opt-in text is CCPLUGIN-11's). The prompt text is read from the transcript to be
hashed and is never stored, logged or sent. Nothing here writes to stdout.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import re
import time
import uuid

THROTTLE_SECONDS = 60.0
MAX_RUNS_PER_CALL = 8
#: Time a run's summary and spool write needs; with less left before the hook's watchdog the rest wait.
MIN_LEFT_SECONDS = 0.4
SWEEP_SESSIONS = 2
SWEEP_MIN_LEFT_SECONDS = 2.0
SWEEP_RECENT_SECONDS = 60.0         # a session whose own hooks ran this recently is live: not swept
META_MAX_AGE_SECONDS = 7 * 24 * 3600  # the spool's MAX_AGE_SECONDS: older sessions are forgotten
MAX_META_RUNS = 2000
MAX_META_BYTES = 4 * 1024 * 1024
MAX_EVENTS = 64
STOP_SLACK_SECONDS = 2.0            # rows of a subagent are written by the time its SubagentStop fires; a margin
#: A terminal run whose file never reads to the end (an unknown spelling, a persistent skip, a rewrite that lowered
#: its seq) is posted terminal anyway after this many tries, best effort (reliability gate P2-4).
MAX_TERMINAL_ATTEMPTS = 30
MAX_RUNS_FINAL = 32                 # SessionEnd and the sweep post more per call, still under the time guard
META_WRITE_SECONDS = 0.15           # reserved after the loop for the run record and the sidecar
SHARD_RESTORE_BYTES_PER_SECOND = 10e6  # a conservative restore rate (performance gate measured ~25 MB/s idle)
SWEEP_SCAN = 20                     # meta files loaded per sweep, newest first
MAX_COUNT = 10 ** 12                # the server's per-count cap (_RUN_MAX_COUNT)
MAX_USAGE_CLASSES = 32
MAX_TOOL_ERROR_KEYS = 64
LONG_CONTEXT_TOKENS = 200_000
PROMPT_HEAD_BYTES = 1 << 20
PROMPT_TAIL_BYTES = 8 << 20
PRODUCER = "spec-keeper-cc-plugin"
INF = float("inf")
RUN_EVENTS = {"started": "started", "bound": "started", "blocked": "blocked", "unblocked": "unblocked",
              "completed": "completed", "released": "released", "aborted": "aborted"}
TERMINAL = ("completed", "released", "aborted")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_VERSION = re.compile(r"[A-Za-z0-9.+_-]{1,32}", re.ASCII)
_TOOL = re.compile(r"[A-Za-z0-9_.:-]{1,64}", re.ASCII)
_PROMPT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_SID = re.compile(r"[A-Za-z0-9-]{1,64}", re.ASCII)
_CTX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)


def _log(event: str, what: str) -> None:
    from speckeeper.hooks import log
    log(event, what)


# ------------------------------------------------------------------------------------------------ paths
def main_transcript(payload: dict, session: str) -> str | None:
    """The session's main transcript from the payload: absolute, named ``<session_id>.jsonl``, else None."""
    p = payload.get("transcript_path")
    if not isinstance(p, str) or "\x00" in p or not os.path.isabs(p) or os.path.basename(p) != session + ".jsonl":
        return None
    return os.path.normpath(p)


def context_file(main: str, context: str) -> str:
    """A context's transcript, spelled exactly as ``transcript.transcript_files`` lists it (an unknown spelling
    summarises as incomplete): main's own file, or ``<session>/subagents/agent-<agent_id>.jsonl``."""
    from speckeeper.binding import MAIN
    if context == MAIN:
        return main
    return os.path.join(os.path.join(main[:-6], "subagents"), "agent-%s.jsonl" % context)


def normalise_agent_transcript(main: str, agent_id: str, path) -> str | None:
    """A ``SubagentStop``'s ``agent_transcript_path``, normalised to ``context_file``'s spelling, or None when it is
    not this session's file for ``agent_id``."""
    if not isinstance(path, str) or "\x00" in path or not os.path.isabs(path):
        return None
    want = context_file(main, agent_id)
    return want if os.path.normpath(path) == os.path.normpath(want) else None


def state_path(data_dir: str, session: str) -> str:
    d = os.path.join(data_dir, "transcripts")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, session + ".state")


# ------------------------------------------------------------------------------------------------ plan
class Run:
    __slots__ = ("run_id", "kind", "context", "task", "parent_run_id", "binding", "agent", "windows", "status",
                 "ended_at", "events", "source", "event_total")

    def __init__(self, run_id, kind, context, task=None, parent_run_id=None, binding=None, agent=None):
        self.run_id, self.kind, self.context, self.task = run_id, kind, context, task
        self.parent_run_id, self.binding, self.agent = parent_run_id, binding, agent
        self.windows: list[list[float]] = []
        self.status, self.ended_at, self.events, self.source = "running", None, [], "cli"
        self.event_total = 0

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    @property
    def started_at(self) -> float:
        if self.windows:
            return self.windows[0][0]
        return float(self.binding["bound_at"])  # a binding wholly inside an overlap still reports its events


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _open_at(bs, t):
    return [b for b in bs if b["bound_at"] <= t and (b["unbound_at"] is None or b["unbound_at"] > t)]


def _closing_status(b) -> str:
    for e in reversed(b["events"]):
        ev = e.get("event")
        if ev in ("completed", "released", "aborted"):
            return ev
    return "aborted"  # taken over by an explicit bind elsewhere: this run ended without finishing the task


def _status_of(b) -> str:
    if b["unbound_at"] is not None:
        return _closing_status(b)
    for e in reversed(b["events"]):
        if e.get("event") in ("blocked", "unblocked"):
            return "blocked" if e["event"] == "blocked" else "running"
    return "running"


def _events_of(run: Run, b) -> list[dict]:
    """The binding's task events as contract events. ``event_id`` hashes the event's index in the binding's WHOLE
    history (``events_dropped`` counts what the store trimmed), so an id never moves when old events are trimmed."""
    base = int(b.get("events_dropped", 0) or 0)
    out = []
    for i, e in enumerate(b["events"]):
        ev = RUN_EVENTS.get(e.get("event"))
        if ev is None or ev in TERMINAL or not _finite(e.get("at")):
            continue
        out.append((base + i, ev, float(e["at"])))
    if run.terminal:
        out.append((base + len(b["events"]), run.status, run.ended_at))
    evs = [{"event": ev, "at": at,
            "event_id": hashlib.sha256(("%s|%d|%s" % (run.run_id, i, ev)).encode()).hexdigest()[:32]}
           for i, ev, at in out]
    return evs[-MAX_EVENTS:]


def _lifetime(seen, ctx) -> tuple[float, float]:
    """``[first sighting, stop + slack)`` of a subagent context (``-inf``/``inf`` when unknown). A run of a stopped
    subagent ends at its stop, so later human prompts in main no longer change its body (performance gate)."""
    s = seen.get(ctx) if isinstance(seen.get(ctx), dict) else {}
    a = float(s["at"]) if _finite(s.get("at")) else -INF
    z = float(s["stopped"]) + STOP_SLACK_SECONDS if _finite(s.get("stopped")) else INF
    return a, max(a, z)


def plan(doc: dict, session: str) -> list[Run]:
    """The runs of one session from its binding store (see the module docstring). Deterministic for one store.

    A subagent context's time is clipped to its lifetime (``Bindings.mark_stopped``), and only the parent bindings
    overlapping that lifetime are considered, so the cost is linear in contexts x overlapping bindings, not in
    contexts x every binding of the session (reliability gate: quadratic at 200 bindings)."""
    from speckeeper.binding import AWAITING, MAIN, NS_SPECKEEPER, SESSION
    bs = [b for b in doc.get("bindings", []) if b.get("run_id") and b["context"] not in (AWAITING, SESSION)
          and _CTX.fullmatch(b["context"]) and _finite(b.get("bound_at"))
          and (b.get("unbound_at") is None or _finite(b["unbound_at"]))]
    seen = doc.get("seen", {}) if isinstance(doc.get("seen"), dict) else {}
    by_ctx: dict[str, list] = {}
    for b in bs:
        by_ctx.setdefault(b["context"], []).append(b)
    contexts = list(by_ctx)
    for c in seen:
        if c not in by_ctx and isinstance(c, str) and _CTX.fullmatch(c) and c not in (MAIN, AWAITING, SESSION):
            contexts.append(c)
    runs: dict[str, Run] = {}
    order: list[str] = []

    def take(key_id, make, a, b):
        r = runs.get(key_id)
        if r is None:
            r = runs[key_id] = make()
            order.append(key_id)
        if r.windows and r.windows[-1][1] == a:
            r.windows[-1][1] = b
        else:
            r.windows.append([a, b])

    main_bs = by_ctx.get(MAIN, [])
    for ctx in contexts:
        own = by_ctx.get(ctx, [])
        if ctx == MAIN:
            lo, hi, parent = -INF, INF, None
        else:
            lo, hi = _lifetime(seen, ctx)
            p = seen.get(ctx, {}).get("parent", MAIN) if isinstance(seen.get(ctx), dict) else MAIN
            parent = [b for b in (by_ctx.get(p, []) if isinstance(p, str) else main_bs)
                      if b["bound_at"] < hi and (b["unbound_at"] is None or b["unbound_at"] > lo)]
            if not own and not parent:
                continue
        pts = sorted({b["bound_at"] for b in own + (parent or [])}
                     | {b["unbound_at"] for b in own + (parent or []) if b["unbound_at"] is not None})
        if ctx != MAIN:
            pts = sorted({min(max(t, lo), hi) for t in pts if t < hi} | ({lo} if lo > -INF else set()))
        stretch = None  # start of the current unattributed stretch
        for i, a in enumerate(pts):
            z = pts[i + 1] if i + 1 < len(pts) else hi
            if a >= hi or a >= z:
                continue
            mine = _open_at(own, a)
            if len(mine) == 1:
                stretch = None
                b = mine[0]
                take(b["run_id"], lambda b=b: Run(b["run_id"], "own", ctx, b["task"], binding=b,
                                                   agent=b.get("agent")), a, z)
                continue
            theirs = _open_at(parent, a) if (not mine and parent is not None) else []
            if not mine and len(theirs) == 1:
                stretch = None
                pb = theirs[0]
                rid = str(uuid.uuid5(NS_SPECKEEPER, "%s|%s|child|%s" % (session, ctx, pb["run_id"])))
                take(rid, lambda rid=rid, pb=pb: Run(rid, "child", ctx, pb["task"], parent_run_id=pb["run_id"],
                                                     binding=pb, agent=_seen_agent(seen, ctx)), a, z)
                continue
            if len(mine) > 1 or len(theirs) > 1:
                if stretch is None:
                    stretch = a
                rid = str(uuid.uuid5(NS_SPECKEEPER, "%s|%s|unattributed|%.6f" % (session, ctx, stretch)))
                take(rid, lambda rid=rid: Run(rid, "unattributed", ctx,
                                              agent=_seen_agent(seen, ctx) if ctx != MAIN else None), a, z)
                continue
            stretch = None
    for b in bs:  # every binding is a run, even one with no time of its own (all of it overlapped, or zero length)
        if b["run_id"] not in runs:
            runs[b["run_id"]] = Run(b["run_id"], "own", b["context"], b["task"], binding=b, agent=b.get("agent"))
            order.append(b["run_id"])
    out = []
    for rid in order:
        r = runs[rid]
        if r.kind == "own":
            b = r.binding
            r.status = _status_of(b)
            r.source = "explicit" if b.get("source") == "explicit" else "cli"
            if r.terminal:
                r.ended_at = float(b["unbound_at"])
            r.events = _events_of(r, b)
            # durable: counts every event the binding ever had, so it only grows (reviewer gate P1-2)
            r.event_total = int(b.get("events_dropped", 0) or 0) + len(b["events"])
        else:
            end = r.windows[-1][1]
            # A child run ends when the parent binding that defines it closes, or when its subagent stops; a stretch
            # of its own binding in between only cuts a gap (reviewer gate P1-1). An unattributed stretch ends with it.
            parent_closed = r.kind == "child" and r.binding["unbound_at"] is not None
            stopped = r.context != MAIN and _lifetime(seen, r.context)[1] < INF
            if r.kind == "unattributed" and end != INF or parent_closed or stopped:
                closing = [b for b in by_ctx.get(r.context, []) + _all_parent(by_ctx, seen, r.context)
                           if b["unbound_at"] is not None and b["unbound_at"] >= end - STOP_SLACK_SECONDS]
                r.status = "aborted" if any(_closing_status(b) == "aborted" for b in closing) else "completed"
                r.ended_at = end if end != INF else float(r.binding["unbound_at"])
            r.events = []
        out.append(r)
    return out


def _seen_agent(seen, ctx):
    s = seen.get(ctx)
    a = s.get("agent") if isinstance(s, dict) else None
    return a if isinstance(a, str) else None


def _all_parent(by_ctx, seen, ctx):
    from speckeeper.binding import MAIN
    if ctx == MAIN:
        return []
    p = seen.get(ctx, {}).get("parent", MAIN) if isinstance(seen.get(ctx), dict) else MAIN
    return by_ctx.get(p if isinstance(p, str) else MAIN, [])


# ------------------------------------------------------------------------------------------------ prompt
def _text_of(row) -> str | None:
    msg = row.get("message") if isinstance(row, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                return b["text"]
    return None


def _read_region(path: str, start: int | None, size: int) -> tuple[bytes, int]:
    """``(bytes, offset)``: ``size`` bytes from ``start`` (None: the file's last ``size`` bytes). Never follows a
    symlink."""
    import stat as _stat
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return b"", 0
        off = max(0, st.st_size - size) if start is None else start
        return os.pread(fd, size, off), off
    finally:
        os.close(fd)


def prompt_fingerprint(run: Run, file: str, main: str, ss) -> dict | None:
    """The run's prompt as ``{sha256, length}`` (H-P1 a), or None when it cannot be found. A subagent run's prompt
    is the first user row of its own transcript (the ``Agent`` call's prompt); a main-context run's is the last human
    prompt before it began (§6.4). Unattributed runs have none. The text is hashed here and dropped."""
    from speckeeper.redact import fingerprint
    if run.kind == "unattributed":
        return None
    try:
        if file != main:
            for line in _read_region(file, 0, PROMPT_HEAD_BYTES)[0].split(b"\n")[:-1][:20]:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("type") == "user":
                    text = _text_of(row)
                    return fingerprint(text) if text is not None else None
            return None
        ids = ss.human([main], until=run.started_at)["prompt_ids"]
        if not ids:
            return None
        want = ids[-1].encode("ascii")
        data, off = _read_region(main, None, PROMPT_TAIL_BYTES)
        lines = data.split(b"\n")[:-1]  # the last piece has no newline yet: never a whole row
        if off > 0:
            lines = lines[1:]  # the read began inside a row
        for line in reversed(lines):
            if want not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "user" and row.get("promptId") == ids[-1]:
                text = _text_of(row)
                return fingerprint(text) if text is not None else None
        return None
    except (OSError, ValueError, KeyError, RecursionError):
        return None


# ------------------------------------------------------------------------------------------------ body
def _iso(t: float) -> str:
    from speckeeper.transcript import _iso as iso
    return iso(t)


def _c(n) -> int:
    return max(0, min(MAX_COUNT, int(n)))


def _usage(ts_state, windows) -> dict:
    """Usage by price class ``<model>|<speed>|<tier>|<context>`` over the half-open windows."""
    from speckeeper import transcript as _tr
    from speckeeper.transcript import USAGE_FIELDS
    nf = len(USAGE_FIELDS)
    i_in, i_cr = USAGE_FIELDS.index("input"), USAGE_FIELDS.index("cache_read")
    i_w5, i_w1 = USAGE_FIELDS.index("cache_write_5m"), USAGE_FIELDS.index("cache_write_1h")
    acc: dict[str, list] = {}
    for t, model, f, tier, speed, _refusal in ts_state.messages.values():
        if t is None or not any(a <= t < b for a, b in windows):
            continue
        ctx = "long" if f[i_in] + f[i_cr] + f[i_w5] + f[i_w1] > LONG_CONTEXT_TOKENS else "base"
        # re-checked here, not only at parse time: a restored state is type-checked only (security gate P2-1)
        key = "%s|%s|%s|%s" % (_tr._model(model), "fast" if speed == "fast" else "normal",
                               _tr._label(tier, "unknown"), ctx)
        a = acc.setdefault(key, [[0] * nf, 0])
        for k in range(nf):
            a[0][k] += f[k]
        a[1] += 1
    if len(acc) > MAX_USAGE_CLASSES:
        keep = sorted(acc, key=lambda k: -acc[k][1])[:MAX_USAGE_CLASSES - 1]
        other = [[0] * nf, 0]
        for k in [k for k in acc if k not in keep]:
            v = acc.pop(k)
            for j in range(nf):
                other[0][j] += v[0][j]
            other[1] += v[1]
        acc["other|normal|other|base"] = other
    return {k: dict(zip(USAGE_FIELDS, map(_c, v[0])), api_calls=_c(v[1])) for k, v in acc.items()}


def _touched_since(path: str, run: Run) -> bool:
    """Whether ``path`` was written at or after the run's first window opened (rows are written at their own time,
    so an older file cannot hold a row inside the window). One ``lstat``, no read."""
    try:
        return os.lstat(path).st_mtime >= run.started_at - 1.0
    except OSError:
        return False


def _summarise(ss, run: Run, file: str, main: str) -> tuple[dict, bool]:
    """``(facts, complete)`` of a run over its windows: its own file's summary per window, summed, and main's human
    prompts. Raises OSError (a shard that cannot be restored)."""
    merged = ss.merged([file])
    wall = active = human_wait = interrupts = denials = api_errors = refusals = 0
    tool_errors: dict[str, int] = {}
    first = last = None
    complete = True
    prompt_ids: list[str] = []
    prompt_count = 0
    cc = None
    for a, b in run.windows:
        s = merged.summarize(since=a, until=None if b == INF else b)
        complete = complete and s["complete"]
        cc = cc or s.get("cc_version")
        wall += s["wall_seconds"]
        active += s["active_seconds"]
        human_wait += s["human_wait_seconds"]
        interrupts += s["human"]["interrupts"]
        denials += s["human"]["tool_denials"]
        api_errors += s["errors"]["api_errors"]
        refusals += s["errors"]["refusals"]
        for k, n in s["errors"]["tool_errors"].items():
            tool_errors[k] = tool_errors.get(k, 0) + n
        for k, t in (("first", s["started_at"]), ("last", s["last_activity_at"])):
            if t is not None:
                if k == "first":
                    first = t if first is None else min(first, t)
                else:
                    last = t if last is None else max(last, t)
        h = ss.human([main], since=a, until=None if b == INF else b)
        complete = complete and h["complete"]
        prompt_count += h["prompt_count"]
        prompt_ids += [p for p in h["prompt_ids"] if p not in prompt_ids]
    from speckeeper.transcript import _LONG_DIGITS, _tool
    tool_errors = {k: _c(n) for k, n in tool_errors.items() if _TOOL.fullmatch(k) and _tool(k) == k
                   and not _LONG_DIGITS.search(k)}
    if len(tool_errors) > MAX_TOOL_ERROR_KEYS:
        tool_errors = dict(sorted(tool_errors.items(), key=lambda kv: -kv[1])[:MAX_TOOL_ERROR_KEYS])
    return {"usage": _usage(merged, run.windows), "wall": wall, "active": active, "human_wait": human_wait,
            "interrupts": interrupts, "denials": denials, "api_errors": api_errors, "refusals": refusals,
            "tool_errors": tool_errors, "last": last, "cc_version": cc, "prompt_count": prompt_count,
            "prompt_ids": [p for p in prompt_ids if _PROMPT_ID.fullmatch(p)][:200]}, complete


def build_body(run: Run, facts: dict, *, terminal: bool, consumed: int, session: str, prompt: dict | None,
               dropped: int) -> dict:
    """One agent-run v1 body (§5.1, as TELEM-2 validates it: unknown keys are a 422)."""
    from speckeeper import __version__
    # a closed run whose file is not read to the end yet is posted open, without its terminal event
    status = run.status if terminal or run.status in ("running", "blocked") else "running"
    events = [e for e in run.events if terminal or e["event"] not in TERMINAL]
    producer = {"name": PRODUCER, "version": __version__}
    from speckeeper.spool import canonical_run_id
    from speckeeper.transcript import _LONG_DIGITS
    if isinstance(facts.get("cc_version"), str) and _VERSION.fullmatch(facts["cc_version"]) \
            and not _LONG_DIGITS.search(facts["cc_version"]):
        producer["cc_version"] = facts["cc_version"]
    body = {
        "contract": "agent-run/1",
        "run_id": run.run_id,
        "seq": 2 * (consumed + facts["prompt_count"] + run.event_total + dropped) + (1 if terminal else 0),
        "task_id": run.task if isinstance(run.task, str) and _UUID.fullmatch(run.task) else None,
        "parent_run_id": run.parent_run_id if canonical_run_id(run.parent_run_id) else None,
        "agent_label": run.agent if isinstance(run.agent, str) and _SLUG.fullmatch(run.agent)
        and not _LONG_DIGITS.search(run.agent) else None,
        "binding_source": run.source,
        "producer": producer,
        "session_ref": hashlib.sha256(session.encode("utf-8")).hexdigest(),
        "status": status,
        "events": [dict(e, at=_iso(e["at"])) for e in events],
        "started_at": _iso(run.started_at),
        "ended_at": _iso(max(run.ended_at, run.started_at)) if terminal else None,
        "last_activity_at": facts["last"],
        "wall_seconds": _c(facts["wall"]),
        "active_seconds": _c(facts["active"]),
        "human_wait_seconds": _c(facts["human_wait"]),
        "usage": facts["usage"],
        "human": {"prompt_ids": facts["prompt_ids"], "prompt_count": _c(facts["prompt_count"]),
                  "interrupts": _c(facts["interrupts"]), "tool_denials": _c(facts["denials"])},
        "errors": {"tool_errors": facts["tool_errors"], "api_errors": _c(facts["api_errors"]),
                   "refusals": _c(facts["refusals"]), "spool_dropped": _c(dropped)},
    }
    if prompt:
        body["prompt"] = {"sha256": prompt["sha256"], "length": _c(prompt["length"])}
    return body


# ------------------------------------------------------------------------------------------------ run store
class Meta:
    """``<data dir>/runs/<session>.json``: what this session's hooks reported, read-modified-written under
    ``fsutil.locked``. ``{"v": 1, "transcript", "api", "project", "updated", "open", "clean", "swept_sig",
    "runs": {run_id: {"posted", "bytes", "prompts", "events", "terminal", "attempts", "prompt", "dropped0",
    "dropped_delta"}}}``. Local only; the prompt entry is a hash."""

    def __init__(self, data_dir: str, session: str):
        self.dir = os.path.join(data_dir, "runs")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, session + ".json")

    def load(self) -> dict:
        from speckeeper.binding import _read_json
        exists = os.path.lexists(self.path)
        d = _read_json(self.path, MAX_META_BYTES) if exists else None
        if not (isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("runs"), dict)
                and all(isinstance(v, dict) for v in d["runs"].values())):
            if exists:
                _log("metrics", "meta-reset")  # unreadable, corrupt or over the cap: never silent
            d = {"v": 1, "runs": {}}
        return d

    def update(self, changes: dict, fields: dict) -> None:
        """Merge ``changes`` (``run_id -> entry``): ``posted``, ``bytes``, ``prompts``, ``events``, ``attempts`` and
        ``dropped_delta`` keep the larger value (a hook finishing late never moves them back), ``terminal`` once true
        stays true, ``prompt``/``dropped0`` keep the first value."""
        from speckeeper.fsutil import atomic_write, locked
        with locked(self.path):
            d = self.load()
            runs = d["runs"]
            for rid, e in changes.items():
                cur = runs.setdefault(rid, {})
                for k in ("posted", "bytes", "prompts", "events", "attempts", "dropped_delta"):
                    if k in e and e[k] is not None:
                        old = cur.get(k)
                        cur[k] = e[k] if not _finite(old) else max(old, e[k])
                cur["terminal"] = bool(cur.get("terminal")) or bool(e.get("terminal"))
                for k in ("prompt", "dropped0"):
                    if k in e and k not in cur:
                        cur[k] = e[k]
            d.update(fields)
            if len(runs) > MAX_META_RUNS:
                # terminal runs first, oldest first; then derived runs that were never posted (bytes-only marks)
                old = sorted((v.get("posted", 0) or 0, k) for k, v in runs.items() if v.get("terminal"))
                old += sorted((0, k) for k, v in runs.items() if not v.get("terminal") and not v.get("posted"))
                for _, k in old[:len(runs) - MAX_META_RUNS]:
                    runs.pop(k, None)
                if len(runs) > MAX_META_RUNS:
                    _log("metrics", "meta-cap")
            atomic_write(self.path, json.dumps(d, separators=(",", ":")).encode("utf-8"))


# ------------------------------------------------------------------------------------------------ report
def report(event: str, session: str, main: str, cfg, deadline_at: float, *, data_dir: str | None = None,
           event_runs=(), contexts=(), force: bool = False, final: bool = False, unthrottled: bool = False,
           priority=None, now: float | None = None, spool=None, sweeping: bool = False,
           outcome: dict | None = None) -> int:
    """Post what is new for the session's runs (module docstring). Returns the number of bodies queued and never
    raises for a file or data error: it is logged by code and the hook ends cleanly. ``outcome["clean"]`` says
    whether everything due was handled (nothing throttled, deferred or failed)."""
    out = outcome if outcome is not None else {}
    out["clean"] = False
    try:
        return _report(event, session, main, cfg, deadline_at, data_dir, set(event_runs), set(contexts), force,
                       final, unthrottled, priority, now, spool, sweeping, out)
    except (OSError, TimeoutError, ValueError, OverflowError) as e:
        _log(event, "report:" + type(e).__name__)
        return 0


def _shard_cost(sp_path: str, f: str) -> float:
    from speckeeper import transcript
    try:
        size = os.lstat(os.path.join(sp_path + transcript.SHARDS_SUFFIX, transcript._shard_name(f))).st_size
    except OSError:
        return 0.0
    return size / SHARD_RESTORE_BYTES_PER_SECOND


def _report(event, session, main, cfg, deadline_at, data_dir, event_runs, contexts, force, final, unthrottled,
            priority, now, spool, sweeping, out) -> int:
    from speckeeper import binding, spool as spool_mod, transcript
    from speckeeper.fsutil import data_dir as _dd
    d = data_dir or _dd()
    now = time.time() if now is None else now
    store = binding.Bindings(d, session)
    if final:
        store.abort_open(now)
    runs = plan(store.snapshot(), session)
    if not runs:
        out["clean"] = True
        return 0
    meta_store = Meta(d, session)
    meta = meta_store.load()
    reported = meta["runs"]
    pending = [r for r in runs if not reported.get(r.run_id, {}).get("terminal")]
    if not pending:
        out["clean"] = True
        return 0  # every run of the session is terminal and queued: nothing to parse for

    def posted(r):
        return bool(reported.get(r.run_id, {}).get("posted"))

    # A binding's own run must be posted at its first sighting, on every event (however it was applied: the
    # orphan and recovery sweeps pass no event_runs) and at its end. A derived run (child, unattributed) exists for
    # every subagent seen while its parent was bound, so it is posted only once its window has activity, and its
    # end is a must only if it was ever posted.
    must = {r.run_id for r in pending if r.run_id in event_runs
            or (r.kind == "own" and (r.terminal or not posted(r)
                                     or r.event_total != reported.get(r.run_id, {}).get("events")))
            or (r.kind != "own" and r.terminal and posted(r))}
    sp_path = state_path(d, session)
    try:
        ss = transcript.update_state(sp_path, main, deadline_at=deadline_at, force=force or bool(must),
                                     priority=priority or [main])
    except (OSError, TimeoutError) as e:
        _log(event, "state:" + type(e).__name__)
        return 0
    if ss is None:
        out["clean"] = True
        return 0  # nothing new since the last result was reported, and no run must be posted
    # main's human prompt times from the index copy (no shard restored): a run is due again only when ITS OWN
    # count moved, never because a prompt landed outside its window (performance gate P0-1, P1-1)
    pts = sorted(t for t in ss.prompts.get(main, {}).values() if _finite(t))

    def nprompts(r):
        return sum(bisect.bisect_right(pts, b) - bisect.bisect_right(pts, a) for a, b in r.windows)

    todo, skipped = [], False
    for r in pending:
        f = context_file(main, r.context)
        e = reported.get(r.run_id, {})
        last = float(e.get("posted", 0) or 0) if _finite(e.get("posted")) else 0.0
        if r.run_id in must:
            todo.append(((0 if r.run_id in event_runs or r.context in contexts else 1), last, r))
            continue
        if ss.offsets.get(f, 0) == e.get("bytes") and nprompts(r) == e.get("prompts"):
            continue  # nothing of its own changed since its last post (the index's offset: no shard restored)
        if r.kind != "own" and not posted(r) and not _touched_since(f, r):
            continue  # a subagent whose file was last written before this window opened has nothing in it
        if unthrottled or r.context in contexts or now - last >= THROTTLE_SECONDS:
            todo.append(((0 if r.context in contexts else 2 if not posted(r) else 3), last, r))
        else:
            skipped = True  # throttled: its new facts wait, so the fast path must not be armed
    # named contexts and events first, then other musts, then never posted, then the longest unposted (no starvation)
    todo.sort(key=lambda t: (t[0], t[1]))
    cap = MAX_RUNS_FINAL if final or sweeping else MAX_RUNS_PER_CALL
    if len(todo) > cap:
        todo, skipped = todo[:cap], True
    try:
        sp = spool or spool_mod.Spool()
        dropped_now = sp.dropped()
    except (OSError, TimeoutError, ValueError) as e:
        _log(event, "spool:" + type(e).__name__)
        return 0
    changes, queued, failed, slowest = {}, 0, False, 0.0
    for _, _, r in todo:
        f = context_file(main, r.context)
        left = deadline_at - time.monotonic()
        need = max(MIN_LEFT_SECONDS, slowest) + META_WRITE_SECONDS + (0.0 if f in ss.shards else _shard_cost(sp_path, f))
        if left < need:
            skipped = True
            continue  # a cheaper run later in the list may still fit
        t0 = time.monotonic()
        e = reported.get(r.run_id, {})
        try:
            facts, complete = _summarise(ss, r, f, main)
            consumed = ss.consumed(f)
        except OSError as exc:
            _log(event, "summary:" + type(exc).__name__)
            failed = True
            break
        n_prompts = nprompts(r)
        attempts = int(e.get("attempts", 0) or 0) if _finite(e.get("attempts")) else 0
        if r.terminal and not complete:
            if final and not os.path.lexists(f):
                complete = True  # a context that never wrote its file: there is nothing left to read
            elif attempts + 1 >= MAX_TERMINAL_ATTEMPTS:
                complete = True  # best effort: this file is not going to read to the end (reliability gate P2-4)
                _log(event, "terminal-forced")
        terminal = r.terminal and complete
        if r.terminal and not terminal:
            skipped = True  # retried by a later hook
        if r.kind != "own" and not posted(r) and not facts["usage"] and facts["last"] is None:
            changes[r.run_id] = {"bytes": consumed, "prompts": n_prompts}  # nothing in its window yet
            slowest = max(slowest, time.monotonic() - t0)
            continue
        prompt = e.get("prompt") if "prompt" in e else prompt_fingerprint(r, f, main, ss)
        d0 = e.get("dropped0", dropped_now)
        if not isinstance(d0, int) or isinstance(d0, bool):
            d0 = dropped_now
        prev = int(e.get("dropped_delta", 0) or 0) if _finite(e.get("dropped_delta")) else 0
        # never lower: a reset spool counter (state.json lost) must not lower seq (reliability gate P3-6)
        delta = max(prev, dropped_now - d0)
        body = build_body(r, facts, terminal=terminal, consumed=consumed, session=session,
                          prompt=prompt if isinstance(prompt, dict) else None, dropped=delta)
        try:
            ok = spool_mod.put_and_kick(cfg.api, cfg.project, body, spool=sp)
        except (OSError, TimeoutError) as exc:
            _log(event, "spool:" + type(exc).__name__)
            failed = True
            break
        slowest = max(slowest, time.monotonic() - t0)
        if not ok:
            skipped = True  # refused (a lower seq after a rewrite or a lost shard, or the cap): try again later
            if r.terminal:
                if attempts + 1 >= MAX_TERMINAL_ATTEMPTS:
                    changes[r.run_id] = {"terminal": True}  # give up: the server keeps what it has
                    _log(event, "terminal-abandoned")
                else:
                    changes[r.run_id] = {"attempts": attempts + 1}
            continue
        queued += 1
        changes[r.run_id] = {"posted": now, "terminal": terminal, "bytes": consumed, "prompts": n_prompts,
                             "events": r.event_total, "prompt": prompt if prompt else {}, "dropped0": d0,
                             "dropped_delta": delta,
                             "attempts": attempts + 1 if r.terminal and not terminal else attempts}
    # "open" counts only runs that were posted (or must be) and are not closed yet: a phantom never blocks GC
    still_open = sum(1 for r in pending if not changes.get(r.run_id, {}).get("terminal")
                     and (posted(r) or "posted" in changes.get(r.run_id, {}) or r.run_id in must))
    fields = {"open": still_open}
    if not sweeping:  # a sweep never makes a dead session look live (it would never age out)
        fields.update(transcript=main, api=cfg.api, project=cfg.project, updated=now)
    try:
        meta_store.update(changes, fields)
    except OSError as exc:
        _log(event, "meta:" + type(exc).__name__)
        return queued  # spooled; without the record a later hook re-posts it (a frozen terminal drains, spool.py)
    if not failed and not skipped:
        out["clean"] = True
        try:
            transcript.mark_reported(sp_path, ss)
        except OSError as exc:
            _log(event, "mark:" + type(exc).__name__)
    return queued


# ------------------------------------------------------------------------------------------------ sweep
def _signature(main: str):
    """A cheap fingerprint of a session's transcripts: main's size and mtime, and the subagents directory's mtime
    (a new file). Two equal signatures mean nothing new to sweep."""
    out = []
    for p in (main, os.path.join(main[:-6], "subagents")):
        try:
            st = os.lstat(p)
            out += [st.st_size if p == main else 0, st.st_mtime_ns]
        except OSError:
            out += [None, None]
    return out


def _forget(d: str, sid: str) -> None:
    """Delete an expired session's run record and parser state (never a ``.lock`` file: fsutil.locked)."""
    import shutil
    for p in (os.path.join(d, "runs", sid + ".json"), os.path.join(d, "transcripts", sid + ".state"),
              os.path.join(d, "transcripts", sid + ".state.stat")):
        try:
            os.unlink(p)
        except OSError:
            pass
    shards = os.path.join(d, "transcripts", sid + ".state.shards")
    try:
        import stat as _stat
        if _stat.S_ISDIR(os.lstat(shards).st_mode):
            shutil.rmtree(shards, ignore_errors=True)
    except OSError:
        pass


def sweep(current: str, deadline_at: float, *, data_dir: str | None = None, now: float | None = None) -> int:
    """At SessionStart: re-parse up to ``SWEEP_SESSIONS`` OTHER sessions that still have runs to report (killed,
    or ended before their terminal posts were complete), with the target each one saved. Never ends a run.

    Bounded: records untouched for ``META_MAX_AGE_SECONDS`` are deleted with their parser state (a few per call);
    at most ``SWEEP_SCAN`` of the newest records are read; a session whose transcripts did not change since a clean
    sweep is skipped, so older sessions get their turn."""
    from speckeeper.config import Config, _API, _SLUG as _CSLUG
    from speckeeper.fsutil import data_dir as _dd
    d = data_dir or _dd()
    now = time.time() if now is None else now
    root = os.path.join(d, "runs")
    live, expired = [], []
    try:
        with os.scandir(root) as it:
            for e in it:
                sid = e.name[:-5] if e.name.endswith(".json") else None
                if not sid or sid == current or not _SID.fullmatch(sid):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                (expired if now - st.st_mtime > META_MAX_AGE_SECONDS else live).append((st.st_mtime, sid))
    except OSError:
        return 0
    for _, sid in sorted(expired)[:10]:
        if deadline_at - time.monotonic() < SWEEP_MIN_LEFT_SECONDS:
            return 0
        _forget(d, sid)
    cands = []
    for _, sid in sorted(live, reverse=True)[:SWEEP_SCAN]:
        if deadline_at - time.monotonic() < SWEEP_MIN_LEFT_SECONDS:
            break
        m = Meta(d, sid).load()
        upd = m.get("updated")
        if not _finite(upd) or not m.get("open") or not (
                now - META_MAX_AGE_SECONDS < upd < now - SWEEP_RECENT_SECONDS):
            continue
        api, project, main = m.get("api"), m.get("project"), m.get("transcript")
        if not (isinstance(api, str) and _API.fullmatch(api) and isinstance(project, str)
                and _CSLUG.fullmatch(project) and isinstance(main, str) and "\x00" not in main
                and os.path.isabs(main) and os.path.basename(main) == sid + ".jsonl"):
            continue
        sig = _signature(main)
        if m.get("clean") and m.get("swept_sig") == sig:
            continue  # nothing new since a clean sweep
        cands.append((sid, Config(project=project, api=api, path=""), main, sig))
        if len(cands) >= SWEEP_SESSIONS:
            break
    n = 0
    for sid, cfg, main, sig in cands:
        if deadline_at - time.monotonic() < SWEEP_MIN_LEFT_SECONDS:
            break
        res: dict = {}
        n += report("SessionStart", sid, main, cfg, deadline_at, data_dir=d, unthrottled=True, now=now,
                    sweeping=True, outcome=res)
        try:
            Meta(d, sid).update({}, {"swept_sig": sig, "clean": bool(res.get("clean"))})
        except OSError as e:
            _log("SessionStart", "sweep-meta:" + type(e).__name__)
    return n
