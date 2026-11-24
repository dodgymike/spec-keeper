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
because the subagent bound a task of its own in between (that only cuts a gap). An OPEN segment (no SubagentStop
after its start or last resume: killed, interrupted, or still running) is bounded by its activity (CCPLUGIN-39): only
the parent bindings active up to ``OPEN_SEGMENT_GRACE_SECONDS`` (30 minutes) after its last observed activity (its
transcript's mtime, never below the largest one kept in the run record's ``act``) get a child run, never every later
binding of the session. A run that reaches that bound stays open, so later activity extends it; a child whose parent
binding closed, and an unattributed stretch whose bindings closed, still end at those closes.

**Selection.** A run is due when its own facts moved (its file's offset in the index, or the human prompts inside its
own windows), or it must post (first sighting, an event, its end). Named contexts and events go first, then other
musts, then never-posted runs, then the longest unposted; at most ``MAX_RUNS_PER_CALL`` per hook (``MAX_RUNS_FINAL``
at SessionEnd and in the sweep), each only while the time guard allows; the guard reserves the closing run-record
write in proportion to the record's size (``META_WRITE_BYTES_PER_SECOND``). A terminal run whose file never reads to the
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
import heapq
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
MAX_META_RUNS = 60000               # open and closed; closed runs are an id each in "done"
MAX_META_BYTES = 8 * 1024 * 1024
MAX_EVENTS = 64
STOP_SLACK_SECONDS = 2.0            # rows of a subagent are written by the time its SubagentStop fires; a margin
#: A terminal run whose file never reads to the end (an unknown spelling, a persistent skip, a rewrite that lowered
#: its seq) is posted terminal anyway after this many tries, best effort (reliability gate P2-4).
MAX_TERMINAL_ATTEMPTS = 30
MAX_RUNS_FINAL = 64                 # SessionEnd and the sweep post more per call, still under the time guard
META_WRITE_SECONDS = 0.15           # reserved after the loop for the sidecar and a small run record...
#: ...plus the run record's own write, scaled by its size (CCPLUGIN-39): reading, merging, serialising and fsyncing
#: a 5 MB record (60k closed plus 12k open runs) took about 0.6 s in the CCPLUGIN-9 performance gate (0.25-0.33 s on
#: a fast disk), so half the slowest measured rate is reserved: 5.3 MB reserves 1.5 s.
META_WRITE_BYTES_PER_SECOND = 4e6
#: An OPEN subagent segment (no SubagentStop after its start or its last resume: killed, interrupted, or still
#: running) fans out only to the parent bindings active up to this long after its LAST OBSERVED ACTIVITY (its
#: transcript's mtime, or a binding, sighting or resume of its own), never to every later binding of the session
#: (CCPLUGIN-39, the human's "activity window" decision). The run stays open, not terminal, so later activity still
#: counts and moves the window on. 100 open tails x 2,000 bindings planned about 200,000 child runs (4-7 s, past the
#: hook watchdog) before this bound.
OPEN_SEGMENT_GRACE_SECONDS = 30 * 60.0
ACT_FUTURE_SECONDS = 60.0  # a persisted activity time is never kept later than this past the hook's own clock
SHARD_RESTORE_BYTES_PER_SECOND = 10e6  # a conservative restore rate (performance gate measured ~25 MB/s idle)
SWEEP_SCAN = 20                     # meta files loaded per sweep, newest first
SEGMENT_LOOKBACK = 6 * 3600.0       # fallback only: a resumed segment whose first row after the stop cannot be read
UNKNOWN_START_LOOKBACK = 3600.0     # a missed SubagentStart whose first row cannot be read
FIRST_ROW_BYTES = 64 * 1024
_TS_FIELD = re.compile(rb'"timestamp"\s*:\s*"([0-9T:.+Z-]{10,40})"')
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
                 "ended_at", "events", "source", "event_total", "limit", "soft", "closes_at")

    def __init__(self, run_id, kind, context, task=None, parent_run_id=None, binding=None, agent=None):
        self.run_id, self.kind, self.context, self.task = run_id, kind, context, task
        self.parent_run_id, self.binding, self.agent = parent_run_id, binding, agent
        self.windows: list[list[float]] = []
        self.status, self.ended_at, self.events, self.source = "running", None, [], "cli"
        self.event_total = 0
        self.limit = INF  # end of the subagent segment a derived run belongs to (INF: main, or not stopped)
        self.soft = None  # an OPEN segment's activity bound (CCPLUGIN-39): a window ending here has not ended
        self.closes_at = None  # an unattributed stretch at that bound: when its bindings ended it, if they did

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


def _open_sets(bs, pts) -> list[list]:
    """``_open_at(bs, a)`` for every point of the sorted ``pts``, by one sweep: O((bindings + points) x open), not
    O(bindings x points) (reliability gate: 2,000 bindings took 1.5 s)."""
    order = sorted(bs, key=lambda b: b["bound_at"])
    out, cur, j = [], [], 0
    for a in pts:
        while j < len(order) and order[j]["bound_at"] <= a:
            cur.append(order[j])
            j += 1
        cur = [b for b in cur if b["unbound_at"] is None or b["unbound_at"] > a]
        out.append(list(cur))
    return out


class _Overlap:
    """The bindings of one context that overlap ``[lo, hi)``, found by bisection instead of a scan per subagent."""

    def __init__(self, bs):
        self.bs = sorted(bs, key=lambda b: b["bound_at"])
        self.starts = [b["bound_at"] for b in self.bs]
        self.maxend, m = [], -INF
        for b in self.bs:
            m = max(m, INF if b["unbound_at"] is None else b["unbound_at"])
            self.maxend.append(m)

    def query(self, lo, hi) -> list:
        i = bisect.bisect_right(self.maxend, lo)  # before i every binding ended at or before lo
        z = bisect.bisect_left(self.starts, hi)
        return [b for b in self.bs[i:z] if b["unbound_at"] is None or b["unbound_at"] > lo]

    def first_below_two(self, t) -> float | None:
        """The first open or close time at or after ``t`` after which fewer than two of these bindings are open
        (open at x: ``bound_at <= x < unbound_at``), or None. One sweep per context, shared by every tail that asks
        (performance gate round 3: a replay per tail cost 0.8 s at 2,000 bindings x 100 tails)."""
        if not hasattr(self, "_below"):
            delta: dict = {}
            for b in self.bs:
                z = b["unbound_at"]
                if z is not None and z <= b["bound_at"]:
                    delta.setdefault(b["bound_at"], 0)  # never open, but still a time the replay looks at
                    continue
                delta[b["bound_at"]] = delta.get(b["bound_at"], 0) + 1
                if z is not None:
                    delta[z] = delta.get(z, 0) - 1
            below, n = [], 0
            for x in sorted(delta):
                n += delta[x]
                if n < 2:
                    below.append(x)
            self._below = below
        i = bisect.bisect_left(self._below, t)
        return float(self._below[i]) if i < len(self._below) else None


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


def _segments(seen, ctx) -> list[tuple[int, float, float]]:
    """A subagent context's lifetime as numbered segments ``(k, start, end)``, cut at each ``SubagentStop``: a resumed
    subagent's later work falls in the next segment, a new child run (reviewer gate). ``k`` counts folded stops too
    (``Bindings.mark_stopped``), so it never shifts.

    Every start is BOUNDED, never ``-inf`` (reliability gate: an unbounded start overlapped every parent binding):

    * the first segment starts at the SubagentStart sighting; for a late first sighting (``start`` false), at the
      subagent's first row (``first``), else ``UNKNOWN_START_LOOKBACK`` before the sighting or first stop;
    * a segment after a stop starts at the first row written after that stop's byte offset (``seg_starts``, measured
      once by the hook that saw the resume, or at the next stop when none did), so the idle gap is never planned and
      no work is cut off (reliability and performance gates, round 4); only when that row cannot be read does it fall
      back to ``SEGMENT_LOOKBACK`` before the resume hook, or before its own stop;
    * the open segment after the last stop exists only once a hook saw the resume.

    A run of a stopped segment no longer changes when human prompts land in main later (performance gate)."""
    s = seen.get(ctx) if isinstance(seen.get(ctx), dict) else {}
    stops = sorted(float(t) for t in (s.get("stops") if isinstance(s.get("stops"), list) else []) if _finite(t))
    if _finite(s.get("stopped")):  # the round-1 single-stop form
        stops = sorted(set(stops) | {float(s["stopped"])})
    resumes = sorted(float(t) for t in (s.get("resumes") if isinstance(s.get("resumes"), list) else []) if _finite(t))
    if _finite(s.get("resumed")):
        resumes = sorted(set(resumes) | {float(s["resumed"])})
    if s.get("start") is False:
        if _finite(s.get("first")):
            a = float(s["first"])
        else:
            ref = s.get("at") if _finite(s.get("at")) else (stops[0] if stops else None)
            a = float(ref) - UNKNOWN_START_LOOKBACK if ref is not None else -INF
    else:
        a = float(s["at"]) if _finite(s.get("at")) else -INF
    folded = s.get("folded") if isinstance(s.get("folded"), int) and not isinstance(s.get("folded"), bool) else 0
    prev = float(s["fold_at"]) if folded and _finite(s.get("fold_at")) else None

    starts = s.get("seg_starts") if isinstance(s.get("seg_starts"), dict) else {}

    def after(prev, nxt):
        """The start of the segment that follows the stop ``prev`` (``nxt``: its own stop, or None if open): the
        MEASURED time of the first row written after that stop (``seg_starts``), else a bounded lookback from the
        hook that saw the resume, or from its own stop."""
        m = starts.get(repr(prev))
        if _finite(m):
            return max(prev + STOP_SLACK_SECONDS, float(m))
        r = next((t for t in resumes if t > prev and (nxt is None or t < nxt)), None)
        ref = r if r is not None else nxt
        return max(prev + STOP_SLACK_SECONDS, ref - SEGMENT_LOOKBACK)

    out = []
    for i, t in enumerate(stops):
        lo = a if prev is None else after(prev, t)
        hi = t + STOP_SLACK_SECONDS
        if hi > lo:
            out.append((folded + i, lo, hi))
        prev = t
    if prev is None:
        out.append((folded, a, INF))
    elif any(r > prev for r in resumes):
        out.append((folded + len(stops), after(prev, None), INF))
    return out


def first_row_ts(path: str, offset: int = 0) -> float | None:
    """The timestamp of the first row of a transcript at or after byte ``offset`` (up to ``FIRST_ROW_BYTES`` read),
    or None. A first line longer than the read (a big prompt) still gives its ``timestamp`` field by a prefix match."""
    from speckeeper.transcript import parse_timestamp
    try:
        data, _ = _read_region(path, max(0, int(offset)), FIRST_ROW_BYTES)
    except (OSError, ValueError, TypeError):
        return None
    lines = data.split(b"\n")
    for line in lines[:-1][:20]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        t = parse_timestamp(row.get("timestamp")) if isinstance(row, dict) else None
        if t is not None:
            return t
    m = _TS_FIELD.search(lines[0]) if lines else None
    return parse_timestamp(m.group(1).decode("ascii")) if m else None


def _open_bound(seen, ctx, lo, own, activity) -> float:
    """The end of an OPEN segment's planning window (CCPLUGIN-39): ``OPEN_SEGMENT_GRACE_SECONDS`` after the context's
    last observed activity, which is the latest of the segment's start, the context's sighting, first row and
    resumes, the start of a binding of its own, and ``activity(ctx)`` (its transcript's mtime: a row is written at or
    after its own timestamp, so no row of the file is later than it). INF only when nothing at all was observed."""
    s = seen.get(ctx) if isinstance(seen.get(ctx), dict) else {}
    cands = [t for t in (lo, s.get("at"), s.get("first")) if _finite(t)]
    cands += [t for t in (s.get("resumes") if isinstance(s.get("resumes"), list) else []) if _finite(t)]
    cands += [b["bound_at"] for b in own]
    if activity is not None:
        try:
            t = activity(ctx)
        except (OSError, ValueError, TypeError):
            t = None
        if _finite(t):
            cands.append(t)
    return max(cands) + OPEN_SEGMENT_GRACE_SECONDS if cands else INF


def plan(doc: dict, session: str, activity=None) -> list[Run]:
    """The runs of one session from its binding store (see the module docstring). Deterministic for one store.

    A subagent context's time is clipped to its lifetime (``Bindings.mark_stopped``), and only the parent bindings
    overlapping that lifetime are considered, so the cost is linear in contexts x overlapping bindings, not in
    contexts x every binding of the session (reliability gate: quadratic at 200 bindings).

    An OPEN segment is bounded by its activity (``_open_bound``; ``activity(ctx)`` gives the context's last write,
    None when unknown): only the parent bindings active up to ``OPEN_SEGMENT_GRACE_SECONDS`` after its last observed
    activity get a child run (CCPLUGIN-39). Its windows end at that bound, so nothing after it is counted yet, and a
    run whose window reaches it stays open: later activity extends the same run."""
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
    overlaps: dict[str, _Overlap] = {}
    for ctx, k, lo, hi in [(c, k, lo, hi) for c in contexts
                           for k, lo, hi in ([(0, -INF, INF)] if c == MAIN else _segments(seen, c))]:
        own = by_ctx.get(ctx, [])
        soft = None
        if ctx == MAIN:
            parent = None
        else:
            p = seen.get(ctx, {}).get("parent", MAIN) if isinstance(seen.get(ctx), dict) else MAIN
            pkey = p if isinstance(p, str) and p in by_ctx else MAIN
            if pkey not in overlaps:
                overlaps[pkey] = _Overlap(by_ctx.get(pkey, []))
            if hi == INF:  # an open segment: bounded by its last observed activity, the run kept open (CCPLUGIN-39)
                hi = soft = _open_bound(seen, ctx, lo, [b for b in own if b["bound_at"] >= lo], activity)
                if hi == INF:
                    soft = None
            parent = overlaps[pkey].query(lo, hi)
            own = [b for b in own if b["bound_at"] < hi and (b["unbound_at"] is None or b["unbound_at"] > lo)]
            if not own and not parent:
                continue
        pts = sorted({b["bound_at"] for b in own + (parent or [])}
                     | {b["unbound_at"] for b in own + (parent or []) if b["unbound_at"] is not None})
        if ctx != MAIN:
            pts = sorted({min(max(t, lo), hi) for t in pts if t < hi} | ({lo} if lo > -INF else set()))
        stretch = None  # start of the current unattributed stretch
        own_open = _open_sets(own, pts)
        par_open = _open_sets(parent, pts) if parent is not None else None
        for i, a in enumerate(pts):
            z = pts[i + 1] if i + 1 < len(pts) else hi
            if a >= hi or a >= z:
                continue
            mine = own_open[i]
            if len(mine) == 1:
                stretch = None
                b = mine[0]
                take(b["run_id"], lambda b=b: Run(b["run_id"], "own", ctx, b["task"], binding=b,
                                                   agent=b.get("agent")), a, z)
                continue
            theirs = par_open[i] if (not mine and parent is not None) else []
            if not mine and len(theirs) == 1:
                stretch = None
                pb = theirs[0]
                key = "%s|%s|child|%s" % (session, ctx, pb["run_id"]) + ("|%d" % k if k else "")
                rid = str(uuid.uuid5(NS_SPECKEEPER, key))  # one child run per parent binding per segment
                take(rid, lambda rid=rid, pb=pb: Run(rid, "child", ctx, pb["task"], parent_run_id=pb["run_id"],
                                                     binding=pb, agent=_seen_agent(seen, ctx)), a, z)
                runs[rid].limit, runs[rid].soft = (INF, soft) if soft is not None else (hi, None)
                continue
            if len(mine) > 1 or len(theirs) > 1:
                if stretch is None:
                    stretch = a
                rid = str(uuid.uuid5(NS_SPECKEEPER, "%s|%s|unattributed|%.6f" % (session, ctx, stretch)))
                take(rid, lambda rid=rid: Run(rid, "unattributed", ctx,
                                              agent=_seen_agent(seen, ctx) if ctx != MAIN else None), a, z)
                runs[rid].limit, runs[rid].soft = (INF, soft) if soft is not None else (hi, None)
                runs[rid].closes_at = (_stretch_close(mine, par_open[i] if parent is not None else [], hi,
                                                      by_ctx.get(ctx, []), overlaps[pkey])
                                       if soft is not None and z == hi else None)
                continue
            stretch = None
    for b in bs:  # every binding is a run, even one with no time of its own (all of it overlapped, or zero length)
        if b["run_id"] not in runs:
            runs[b["run_id"]] = Run(b["run_id"], "own", b["context"], b["task"], binding=b, agent=b.get("agent"))
            order.append(b["run_id"])
    closers: dict[str, tuple[list, list]] = {}

    def _near(key, t):
        """Bindings of the context ``key`` that closed within the slack of ``t``. One sorted index per CONTEXT'S OWN
        list, shared by every child that looks its parent up (performance gate round 4: an index per child re-sorted
        the parent's 2,000 bindings 3,505 times)."""
        if key not in closers:
            cl = sorted((b["unbound_at"], i, b) for i, b in enumerate(by_ctx.get(key, [])) if b["unbound_at"] is not None)
            closers[key] = ([e[0] for e in cl], [e[2] for e in cl])
        ends, bs_ = closers[key]
        return bs_[bisect.bisect_left(ends, t - STOP_SLACK_SECONDS):bisect.bisect_right(ends, t + STOP_SLACK_SECONDS)]

    def closed_near(ctx, t):
        if ctx == MAIN:
            return _near(MAIN, t)
        p = seen.get(ctx, {}).get("parent", MAIN) if isinstance(seen.get(ctx), dict) else MAIN
        return _near(ctx, t) + _near(p if isinstance(p, str) else MAIN, t)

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
            # A child run ends when the parent binding that defines it closes, or when its subagent segment ends (a
            # SubagentStop); a stretch of the subagent's own binding in between only cuts a gap (reviewer gate P1-1).
            # An unattributed stretch ends with it.
            parent_closed = r.kind == "child" and r.binding["unbound_at"] is not None and end != INF
            # a window that reaches an open segment's activity bound has not ended: the run stays open, and later
            # activity extends it (CCPLUGIN-39). A child whose parent binding closed has ended all the same (no row
            # can lie between the bound and that close: it would have moved the bound), at the parent's close.
            at_bound = r.soft is not None and end >= r.soft
            if parent_closed and at_bound:
                end = max(end, float(r.binding["unbound_at"]))
            # ...and so has an unattributed stretch whose bindings closed after the bound (as at SessionEnd)
            ended_stretch = r.kind == "unattributed" and end != INF and (not at_bound or r.closes_at is not None)
            if ended_stretch and at_bound:
                end = r.closes_at
            if ended_stretch or parent_closed or r.limit != INF:
                r.ended_at = end if end != INF else r.limit
                # only a binding that closed AT this end decides how it ended (a later abort is not this run's)
                closing = closed_near(r.context, r.ended_at)
                r.status = "aborted" if any(_closing_status(b) == "aborted" for b in closing) else "completed"
            r.events = []
        out.append(r)
    return out


def _stretch_close(own_open, par_open, bound, own_all, parent: "_Overlap"):
    """When an unattributed stretch that reaches an open segment's ``bound`` ended (CCPLUGIN-39, reviewer and
    reliability gates), or None while it may still be going. It replays the unbounded plan's rule past the bound:
    starting from the bindings open there (``own_open`` of the context, ``par_open`` of its parent), every later
    open and close of either, in time order, until neither two of the context's own nor (with none of its own) two
    of its parent's are open. No row lies past the bound (it would have moved it), so the time is safe to end at.

    With no binding of its own open at the bound or begun after it (the usual tail), only the parent's timeline
    decides, so the parent's shared sweep answers it (``_Overlap.first_below_two``); the replay is the general case."""
    later_own = sorted((b for b in own_all if b["bound_at"] >= bound), key=lambda b: b["bound_at"])
    if not own_open and not later_own:
        return parent.first_below_two(bound)
    return _stretch_replay(own_open, par_open, bound, later_own, parent)


def _stretch_replay(own_open, par_open, bound, later_own, parent: "_Overlap"):
    """``_stretch_close`` by replaying every open and close after the bound (``later_own`` sorted by start)."""
    own = {id(b) for b in own_open}
    par = {id(b) for b in par_open}
    closes = [(b["unbound_at"], 0, id(b)) for b in own_open if b["unbound_at"] is not None]
    closes += [(b["unbound_at"], 1, id(b)) for b in par_open if b["unbound_at"] is not None]
    heapq.heapify(closes)
    j, k = bisect.bisect_left(parent.starts, bound), 0

    def going():
        return len(own) > 1 or (not own and len(par) > 1)

    while True:
        nxt = [t for t in (closes[0][0] if closes else None,
                           later_own[k]["bound_at"] if k < len(later_own) else None,
                           parent.starts[j] if j < len(parent.starts) else None) if t is not None]
        if not nxt:
            return None  # nothing left that could end it: still going
        t = min(nxt)
        while closes and closes[0][0] <= t:
            _, side, bid = heapq.heappop(closes)
            (own if side == 0 else par).discard(bid)
        for side, src in ((0, later_own), (1, parent.bs)):
            while True:
                i = k if side == 0 else j
                if i >= len(src) or src[i]["bound_at"] > t:
                    break
                b = src[i]
                if b["unbound_at"] is None or b["unbound_at"] > t:
                    (own if side == 0 else par).add(id(b))
                    if b["unbound_at"] is not None:
                        heapq.heappush(closes, (b["unbound_at"], side, id(b)))
                if side == 0:
                    k += 1
                else:
                    j += 1
        if not going():
            return float(t)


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


def _mtime(path: str) -> float | None:
    """``path``'s mtime (one ``lstat``, never following a symlink), or None."""
    try:
        return os.lstat(path).st_mtime
    except (OSError, ValueError):
        return None


def _activity_map(v) -> dict:
    """The run record's ``act`` (context -> largest activity time seen), with anything malformed dropped."""
    if not isinstance(v, dict):
        return {}
    return {k: float(t) for k, t in v.items() if isinstance(k, str) and _CTX.fullmatch(k) and _finite(t)}


def _replan_needed(old: float | None, new: float | None) -> bool:
    """Whether a context's mtime moved, between the plan and the end of the parse, past the bound planned from
    ``old`` (``old + OPEN_SEGMENT_GRACE_SECONDS`` at least; no bound from the file at all when ``old`` was None)."""
    return new is not None and (old is None or new > old + OPEN_SEGMENT_GRACE_SECONDS)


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
    ``fsutil.locked``. ``{"v": 1, "transcript", "api", "project", "updated", "open", "clean", "swept_sig", "act",
    "done": [closed run ids, oldest first], "runs": {run_id: {"posted", "bytes", "prompts", "events", "attempts",
    "prompt", "dropped0", "dropped_delta"}}}``. Local only; the prompt entry is a hash. A closed run is only its id in
    ``done`` (about 40 bytes), and ``load`` presents it as ``{"terminal": True}``. ``act`` maps each open subagent context
to the largest activity time a hook saw (CCPLUGIN-39)."""

    def __init__(self, data_dir: str, session: str):
        self.dir = os.path.join(data_dir, "runs")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, session + ".json")
        self.size = 0  # bytes of the record as last loaded (the write reserve scales with it)

    def load(self) -> dict:
        from speckeeper.binding import _read_json
        exists = os.path.lexists(self.path)
        try:
            # what update() can write is capped: a planted sparse file must not reserve the whole hook (security P3)
            self.size = min(os.lstat(self.path).st_size, MAX_META_BYTES) if exists else 0
        except OSError:
            self.size = 0
        d = _read_json(self.path, MAX_META_BYTES) if exists else None
        if not (isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("runs"), dict)
                and all(isinstance(v, dict) for v in d["runs"].values())
                and isinstance(d.get("done", []), list) and all(isinstance(x, str) for x in d.get("done", []))):
            if exists:
                _log("metrics", "meta-reset")  # unreadable, corrupt or over the cap: never silent
            d = {"v": 1, "runs": {}, "done": []}
        d.setdefault("done", [])
        for rid in d["done"]:
            d["runs"][rid] = {"terminal": True}
        return d

    def update(self, changes: dict, fields: dict, keep=()) -> bool:
        """Merge ``changes`` (``run_id -> entry``): ``posted``, ``bytes``, ``prompts``, ``events``, ``attempts`` and
        ``dropped_delta`` keep the larger value (a hook finishing late never moves them back), ``terminal`` once true
        stays true (the run moves to ``done``), ``prompt``/``dropped0`` keep the first value.

        It always writes a record ``load`` accepts. Over the count or byte bound it drops, in order, records of runs
        no longer planned, then never-posted marks, then the OLDEST closed ids even of planned runs (such a run is
        then posted once more, and the spool drains the server's 409 for it). Returns False when it had to drop a
        planned closed run, so the caller does not report the call clean."""
        from speckeeper.fsutil import atomic_write, locked
        with locked(self.path):
            d = self.load()
            runs, done = d["runs"], d["done"]
            for rid, e in changes.items():
                cur = runs.setdefault(rid, {})
                if cur.get("terminal"):
                    continue
                for k in ("posted", "bytes", "prompts", "events", "attempts", "dropped_delta"):
                    if k in e and e[k] is not None:
                        old = cur.get(k)
                        cur[k] = e[k] if not _finite(old) else max(old, e[k])
                for k in ("prompt", "dropped0"):
                    if k in e and k not in cur:
                        cur[k] = e[k]
                if e.get("terminal"):
                    runs[rid] = {"terminal": True}
                    done.append(rid)
            if "act" in fields:  # max-merged with a concurrent hook's, and only for the contexts still open
                cap = time.time() + ACT_FUTURE_SECONDS  # a planted or glitched far-future time never sticks
                old = _activity_map(d.get("act"))
                fields = dict(fields, act={k: min(cap, max(t, old.get(k, t)))
                                           for k, t in _activity_map(fields["act"]).items()})
            d.update(fields)
            keep, ok, limit = set(keep), True, MAX_META_BYTES * 9 // 10  # always under what load() accepts

            def encode() -> bytes:  # the record as written: closed runs are their id in "done" only
                open_ = {k: v for k, v in runs.items() if not v.get("terminal")}
                return json.dumps(dict(d, runs=open_), separators=(",", ":")).encode("utf-8")

            blob = encode()  # serialised ONCE when it fits, as nearly every call does (CCPLUGIN-39)
            if len(runs) > MAX_META_RUNS or len(blob) > limit:
                for k in [k for k in runs if k not in keep]:
                    runs.pop(k, None)
                done[:] = [k for k in done if k in runs]
                blob = encode()
            while len(blob) > limit:
                marks = [k for k, v in runs.items() if not v.get("terminal") and not v.get("posted")]
                if marks:
                    for k in marks[: max(1, len(marks) // 2)]:
                        runs.pop(k, None)
                elif done:
                    for k in done[: max(1, len(done) // 4)]:
                        runs.pop(k, None)
                    done[:] = done[max(1, len(done) // 4):]
                    ok = False
                    _log("metrics", "meta-bytes")
                else:
                    _log("metrics", "meta-bytes")
                    ok = False
                    break
                blob = encode()
            atomic_write(self.path, blob)
            return ok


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
    snap = store.snapshot()
    meta_store = Meta(d, session)
    meta = meta_store.load()
    reported = meta["runs"]
    seen_act = {c: min(t, now + ACT_FUTURE_SECONDS) for c, t in _activity_map(meta.get("act")).items()}
    mtimes: dict = {}
    acts: dict = {}

    def activity(ctx):
        """An open segment's last observed write (CCPLUGIN-39): its file's mtime (one lstat per open context), never
        below the largest one a hook of this session saw before, so a touched-back, restored or deleted file never
        shrinks a window (reliability gate: seq fell and the run was refused every hook)."""
        if ctx not in mtimes:
            mtimes[ctx] = _mtime(context_file(main, ctx))
        vals = [t for t in (mtimes[ctx], seen_act.get(ctx)) if _finite(t)]
        acts[ctx] = max(vals) if vals else None
        return acts[ctx]

    runs = plan(snap, session, activity=activity)
    if not runs:
        out["clean"] = True
        return 0

    def posted(r):
        return bool(reported.get(r.run_id, {}).get("posted"))

    def select(runs):
        """``(pending, must)``. A binding's own run must be posted at its first sighting, on every event (however it
        was applied: the orphan and recovery sweeps pass no event_runs) and at its end. A derived run (child,
        unattributed) exists for every subagent seen while its parent was bound, so it is posted only once its
        window has activity, and its end is a must only if it was ever posted."""
        pending = [r for r in runs if not reported.get(r.run_id, {}).get("terminal")]
        must = {r.run_id for r in pending if r.run_id in event_runs
                or (r.kind == "own" and (r.terminal or not posted(r)
                                         or r.event_total != reported.get(r.run_id, {}).get("events")))
                or (r.kind != "own" and r.terminal and posted(r))}
        return pending, must

    pending, must = select(runs)
    if not pending:
        out["clean"] = True
        return 0  # every run of the session is terminal and queued: nothing to parse for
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
    # An open context written while the parser read it may hold parsed rows past the bound planned above: plan
    # again with the new times, so every row parsed lies inside its segment's window (CCPLUGIN-39). Only when a write
    # passed the old bound: that bound is at least the old mtime plus the grace, so a still-writing tail's rows are
    # inside it already, and re-planning for it would double the hook's cost on most hooks (performance gate).
    if any(_replan_needed(t, _mtime(context_file(main, c))) for c, t in mtimes.items()):
        mtimes.clear()
        runs = plan(snap, session, activity=activity)
        pending, must = select(runs)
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
    due = {r.run_id for _, _, r in todo}
    if len(todo) > cap:
        todo, skipped = todo[:cap], True
    try:
        sp = spool or spool_mod.Spool()
        dropped_now = sp.dropped()
    except (OSError, TimeoutError, ValueError) as e:
        _log(event, "spool:" + type(e).__name__)
        return 0
    changes, queued, failed, slowest = {}, 0, False, 0.0
    # the run record is read, merged and rewritten (fsync) after the loop: its time grows with its size (CCPLUGIN-39)
    write_cost = META_WRITE_SECONDS + meta_store.size / META_WRITE_BYTES_PER_SECOND
    for _, _, r in todo:
        f = context_file(main, r.context)
        left = deadline_at - time.monotonic()
        need = max(MIN_LEFT_SECONDS, slowest) + write_cost + (0.0 if f in ss.shards else _shard_cost(sp_path, f))
        if left < need:
            skipped = True
            if (final or sweeping) and r.terminal and (r.kind == "own" or posted(r)):
                e = reported.get(r.run_id, {})
                a0 = int(e.get("attempts", 0) or 0) if _finite(e.get("attempts")) else 0
                if a0 + 1 >= MAX_TERMINAL_ATTEMPTS:  # it never fits the time it has: give up, logged
                    changes[r.run_id] = {"terminal": True}
                    _log(event, "terminal-abandoned")
                else:
                    changes[r.run_id] = {"attempts": a0 + 1}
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
            if complete or attempts + 1 >= MAX_TERMINAL_ATTEMPTS or (final and not os.path.lexists(f)):
                # read to the end (or it never will be: a partial last line after a crash, after bounded tries), and
                # nothing in its window: looked at again only if it grows. A file merely not reached yet (16 per
                # call) is NOT empty, even at SessionEnd: the sweep reads it later
                changes[r.run_id] = {"bytes": consumed, "prompts": n_prompts}
            else:  # not parsed yet (16 shards per call): due again, and the session stays open for the sweep
                skipped = True
                changes[r.run_id] = {"attempts": attempts + 1}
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
    # ...and runs that were due but not handled this call (cap, time guard, refused), so the sweep resumes a session
    # that ended with a backlog (performance gate round 2 P1-1)
    unhandled = {rid for rid in due if "posted" not in changes.get(rid, {}) and "bytes" not in changes.get(rid, {})
                 and not changes.get(rid, {}).get("terminal")}
    still_open = sum(1 for r in pending if not changes.get(r.run_id, {}).get("terminal")
                     and (posted(r) or "posted" in changes.get(r.run_id, {}) or r.run_id in must
                          or r.run_id in unhandled))
    # the activity the plan used, kept for the next hook; a future time is clamped, so a clock glitch never sticks
    fields = {"open": still_open, "act": {c: min(t, now + ACT_FUTURE_SECONDS) for c, t in acts.items() if _finite(t)}}
    if not sweeping:  # a sweep never makes a dead session look live (it would never age out)
        fields.update(transcript=main, api=cfg.api, project=cfg.project, updated=now)
    try:
        wrote_all = meta_store.update(changes, fields, keep={r.run_id for r in runs})
    except OSError as exc:
        _log(event, "meta:" + type(exc).__name__)
        return queued  # spooled; without the record a later hook re-posts it (a frozen terminal drains, spool.py)
    if not failed and not skipped and wrote_all:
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


def _forget(d: str, sid: str, now: float) -> None:
    """Delete an expired session's parser state, then its run record LAST (so a kill midway leaves the record, and the
    next sweep finds the rest). Never a ``.lock`` file (fsutil.locked). Skipped while the session's binding store or
    transcript was written within ``META_MAX_AGE_SECONDS``: an idle session may still be resumed."""
    import shutil
    import stat as _stat
    m = Meta(d, sid).load()
    t = m.get("transcript")
    if not (isinstance(t, str) and "\x00" not in t and os.path.isabs(t) and os.path.basename(t) == sid + ".jsonl"):
        t = None  # a planted or corrupt path is "no transcript" (security gate round 3)
    for p in (os.path.join(d, "bindings", sid + ".json"), t):
        try:
            if p is not None and now - os.lstat(p).st_mtime <= META_MAX_AGE_SECONDS:
                try:  # still live: touched, so it leaves the oldest-expired window (reliability gate round 3)
                    os.utime(os.path.join(d, "runs", sid + ".json"), follow_symlinks=False)
                except OSError:
                    pass
                return
        except (OSError, ValueError):
            pass
    shards = os.path.join(d, "transcripts", sid + ".state.shards")
    try:
        if _stat.S_ISDIR(os.lstat(shards).st_mode):
            shutil.rmtree(shards, ignore_errors=True)
    except OSError:
        pass
    for p in (os.path.join(d, "transcripts", sid + ".state.stat"), os.path.join(d, "transcripts", sid + ".state"),
              os.path.join(d, "runs", sid + ".json")):
        try:
            os.unlink(p)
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
        _forget(d, sid, now)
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
