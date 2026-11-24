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

**seq** is ``2 x (bytes of the run's file consumed + human prompts counted + events sent + spool drops since the run
began) + 1 when terminal``. Every term only grows, so ``seq`` is monotonic, and every term is a fact of the persisted
state, so a re-fired hook with nothing new rebuilds the identical body and ``seq`` (the spool and the server treat an
equal ``seq`` as a no-op). The bytes term alone (the deep-dive's formula) would leave a ``blocked`` event or a new
human prompt in main without a higher ``seq``, and the spool would keep the older body; the extra terms are what make
every body change carry a new ``seq`` (DECISIONS.md, CCPLUGIN-9).

**Terminal posts.** A run is terminal when its binding closed (``completed``/``released``; ``aborted`` at SessionEnd)
or its derived stretch ended. Its terminal body is posted only when its file was read to the end
(``complete``): until then it is posted non-terminal, without the terminal event, and retried by every later hook of
the session (and by the next SessionStart's sweep). Once a terminal body is queued the run is never posted again (the
server freezes it).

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

import hashlib
import json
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
MAX_META_BYTES = 1024 * 1024
MAX_EVENTS = 64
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
                 "ended_at", "events", "source")

    def __init__(self, run_id, kind, context, task=None, parent_run_id=None, binding=None, agent=None):
        self.run_id, self.kind, self.context, self.task = run_id, kind, context, task
        self.parent_run_id, self.binding, self.agent = parent_run_id, binding, agent
        self.windows: list[list[float]] = []
        self.status, self.ended_at, self.events, self.source = "running", None, [], "cli"

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    @property
    def started_at(self) -> float:
        if self.windows:
            return self.windows[0][0]
        return float(self.binding["bound_at"])  # a binding wholly inside an overlap still reports its events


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
    out = []
    for e in b["events"]:
        ev = RUN_EVENTS.get(e.get("event"))
        at = e.get("at")
        if ev is None or ev in TERMINAL or not isinstance(at, (int, float)) or isinstance(at, bool):
            continue
        out.append((ev, float(at)))
    if run.terminal:
        out.append((run.status, run.ended_at))
    ids = [hashlib.sha256(("%s|%d|%s|%r" % (run.run_id, i, ev, at)).encode()).hexdigest()[:32]
           for i, (ev, at) in enumerate(out)]
    evs = [{"event": ev, "at": at, "event_id": i} for (ev, at), i in zip(out, ids)]
    return evs[-MAX_EVENTS:]


def plan(doc: dict, session: str) -> list[Run]:
    """The runs of one session from its binding store (see the module docstring). Deterministic for one store."""
    from speckeeper.binding import AWAITING, MAIN, NS_SPECKEEPER, SESSION
    bs = [b for b in doc.get("bindings", []) if b.get("run_id") and b["context"] not in (AWAITING, SESSION)
          and _CTX.fullmatch(b["context"])]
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
        return r

    for ctx in contexts:
        own = by_ctx.get(ctx, [])
        parent = None
        if ctx != MAIN:
            p = seen.get(ctx, {}).get("parent", MAIN) if isinstance(seen.get(ctx), dict) else MAIN
            parent = by_ctx.get(p if isinstance(p, str) else MAIN, [])
        pts = sorted({b["bound_at"] for b in own + (parent or [])}
                     | {b["unbound_at"] for b in own + (parent or []) if b["unbound_at"] is not None})
        stretch = None  # start of the current unattributed stretch
        for i, a in enumerate(pts):
            z = pts[i + 1] if i + 1 < len(pts) else INF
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
                                                     agent=_seen_agent(seen, ctx)), a, z)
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
        else:
            end = r.windows[-1][1]
            if end != INF:
                closing = [b for b in by_ctx.get(r.context, []) + _all_parent(by_ctx, seen, r.context)
                           if b["unbound_at"] == end]
                r.status = "aborted" if any(_closing_status(b) == "aborted" for b in closing) else "completed"
                r.ended_at = end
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
    from speckeeper.transcript import USAGE_FIELDS
    nf = len(USAGE_FIELDS)
    i_in, i_cr = USAGE_FIELDS.index("input"), USAGE_FIELDS.index("cache_read")
    i_w5, i_w1 = USAGE_FIELDS.index("cache_write_5m"), USAGE_FIELDS.index("cache_write_1h")
    acc: dict[str, list] = {}
    for t, model, f, tier, speed, _refusal in ts_state.messages.values():
        if t is None or not any(a <= t < b for a, b in windows):
            continue
        ctx = "long" if f[i_in] + f[i_cr] + f[i_w5] + f[i_w1] > LONG_CONTEXT_TOKENS else "base"
        key = "%s|%s|%s|%s" % (model, "fast" if speed == "fast" else "normal", tier, ctx)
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
    tool_errors = {k: _c(n) for k, n in tool_errors.items() if _TOOL.fullmatch(k)}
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
    if isinstance(facts.get("cc_version"), str) and _VERSION.fullmatch(facts["cc_version"]):
        producer["cc_version"] = facts["cc_version"]
    body = {
        "contract": "agent-run/1",
        "run_id": run.run_id,
        "seq": 2 * (consumed + facts["prompt_count"] + len(events) + dropped) + (1 if terminal else 0),
        "task_id": run.task if isinstance(run.task, str) and _UUID.fullmatch(run.task) else None,
        "parent_run_id": run.parent_run_id,
        "agent_label": run.agent if isinstance(run.agent, str) and _SLUG.fullmatch(run.agent) else None,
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
    ``fsutil.locked``. ``{"v": 1, "transcript", "api", "project", "updated", "open", "main_prompts",
    "runs": {run_id: {"posted", "bytes", "terminal", "prompt", "dropped0"}}}``. Local only; the prompt entry is a hash."""

    def __init__(self, data_dir: str, session: str):
        self.dir = os.path.join(data_dir, "runs")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, session + ".json")

    def load(self) -> dict:
        from speckeeper.binding import _read_json
        d = _read_json(self.path, MAX_META_BYTES) if os.path.lexists(self.path) else None
        if not (isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("runs"), dict)
                and all(isinstance(v, dict) for v in d["runs"].values())):
            d = {"v": 1, "runs": {}}
        return d

    def update(self, changes: dict, fields: dict) -> None:
        """Merge ``changes`` (``run_id -> entry``) into the store: ``posted`` keeps the latest, ``terminal`` once
        true stays true, ``prompt``/``dropped0`` keep the first value."""
        from speckeeper.fsutil import atomic_write, locked
        with locked(self.path):
            d = self.load()
            runs = d["runs"]
            for rid, e in changes.items():
                cur = runs.setdefault(rid, {})
                if "posted" in e:
                    cur["posted"] = max(float(cur.get("posted", 0) or 0), e["posted"])
                if "bytes" in e:
                    cur["bytes"] = e["bytes"]
                cur["terminal"] = bool(cur.get("terminal")) or bool(e.get("terminal"))
                for k in ("prompt", "dropped0"):
                    if k in e and k not in cur:
                        cur[k] = e[k]
            d.update(fields)
            if len(runs) > MAX_META_RUNS:
                old = sorted((v.get("posted", 0), k) for k, v in runs.items() if v.get("terminal"))
                for _, k in old[:len(runs) - MAX_META_RUNS]:
                    runs.pop(k, None)
            atomic_write(self.path, json.dumps(d, separators=(",", ":")).encode("utf-8"))


# ------------------------------------------------------------------------------------------------ report
def report(event: str, session: str, main: str, cfg, deadline_at: float, *, data_dir: str | None = None,
           event_runs=(), contexts=(), force: bool = False, final: bool = False, unthrottled: bool = False,
           priority=None, now: float | None = None, spool=None, sweeping: bool = False) -> int:
    """Post what is new for the session's runs (module docstring). Never raises OSError/TimeoutError: those are
    logged by code and the hook ends cleanly. Returns the number of bodies queued."""
    from speckeeper import binding, spool as spool_mod, transcript
    from speckeeper.fsutil import data_dir as _dd
    d = data_dir or _dd()
    now = time.time() if now is None else now
    store = binding.Bindings(d, session)
    if final:
        store.abort_open(now)
    runs = plan(store.snapshot(), session)
    if not runs:
        return 0
    meta_store = Meta(d, session)
    meta = meta_store.load()
    reported = meta["runs"]
    event_runs, contexts = set(event_runs), set(contexts)
    pending = [r for r in runs if not reported.get(r.run_id, {}).get("terminal")]
    if not pending:
        return 0  # every run of the session is terminal and queued: nothing to parse for
    # A binding's own run must be posted at its first sighting and at its end. A derived run (child, unattributed)
    # exists for every subagent seen while its parent was bound, so it is posted only once its window has activity,
    # and its end is a must only if it was ever posted.
    must = {r.run_id for r in pending if r.run_id in event_runs
            or (r.kind == "own" and (r.terminal or not reported.get(r.run_id, {}).get("posted")))
            or (r.kind != "own" and r.terminal and reported.get(r.run_id, {}).get("posted"))}
    sp_path = state_path(d, session)
    try:
        ss = transcript.update_state(sp_path, main, deadline_at=deadline_at, force=force or bool(must),
                                     priority=priority or [main])
    except (OSError, TimeoutError) as e:
        _log(event, "state:" + type(e).__name__)
        return 0
    if ss is None:
        return 0  # nothing new since the last result was reported, and no run must be posted
    main_prompts = len(ss.prompts.get(main, {}))
    prompts_moved = main_prompts != meta.get("main_prompts")
    todo, skipped = [], False
    for r in pending:
        f = context_file(main, r.context)
        if r.run_id in must:
            todo.append((0, r))
        elif ss.offsets.get(f, 0) != reported.get(r.run_id, {}).get("bytes") or prompts_moved:
            # new facts since its last post (the index's offset, so no shard is restored to find out)
            if r.kind != "own" and not reported.get(r.run_id, {}).get("posted") and not _touched_since(f, r):
                continue  # a subagent whose file was last written before this window opened has nothing in it
            fresh = now - float(reported.get(r.run_id, {}).get("posted", 0) or 0) >= THROTTLE_SECONDS
            if unthrottled or r.context in contexts or fresh:
                todo.append((1, r))
            else:
                skipped = True  # throttled: its new facts wait, so the fast path must not be armed
    todo.sort(key=lambda t: t[0])
    if len(todo) > MAX_RUNS_PER_CALL:
        todo, skipped = todo[:MAX_RUNS_PER_CALL], True
    try:
        sp = spool or spool_mod.Spool()
        dropped_now = sp.dropped()
    except (OSError, TimeoutError, ValueError) as e:
        _log(event, "spool:" + type(e).__name__)
        return 0
    changes, queued, failed = {}, 0, False
    for _, r in todo:
        if deadline_at - time.monotonic() < MIN_LEFT_SECONDS:
            skipped = True
            break
        f = context_file(main, r.context)
        entry = reported.get(r.run_id, {})
        try:
            facts, complete = _summarise(ss, r, f, main)
            consumed = ss.consumed(f)
        except OSError as e:
            _log(event, "summary:" + type(e).__name__)
            failed = True
            break
        if r.terminal and not complete and final and not os.path.lexists(f):
            complete = True  # a context that never wrote its file: there is nothing left to read
        terminal = r.terminal and complete
        if r.terminal and not terminal:
            skipped = True  # retried by a later hook
        if r.kind != "own" and not entry.get("posted") and not facts["usage"] and facts["last"] is None:
            changes[r.run_id] = {"bytes": consumed}  # nothing in its window yet: looked at again when the file grows
            continue
        prompt = entry.get("prompt") if "prompt" in entry else prompt_fingerprint(r, f, main, ss)
        dropped0 = entry.get("dropped0", dropped_now)
        if not isinstance(dropped0, int) or dropped0 > dropped_now:
            dropped0 = dropped_now
        body = build_body(r, facts, terminal=terminal, consumed=consumed, session=session,
                          prompt=prompt if isinstance(prompt, dict) else None, dropped=dropped_now - dropped0)
        try:
            ok = spool_mod.put_and_kick(cfg.api, cfg.project, body, spool=sp)
        except (OSError, TimeoutError) as e:
            _log(event, "spool:" + type(e).__name__)
            failed = True
            break
        if not ok:
            skipped = True  # refused (a lower seq after a re-read, or the cap): try again later
            continue
        queued += 1
        changes[r.run_id] = {"posted": now, "terminal": terminal, "bytes": consumed, "prompt": prompt if prompt else {},
                             "dropped0": dropped0}
    still_open = sum(1 for r in pending if not (changes.get(r.run_id, {}).get("terminal")))
    try:
        fields = {"open": still_open,
                  "main_prompts": main_prompts if not (skipped or failed) else meta.get("main_prompts")}
        if not sweeping:  # a sweep never makes a dead session look live (it would never age out)
            fields.update(transcript=main, api=cfg.api, project=cfg.project, updated=now)
        meta_store.update(changes, fields)
    except OSError as e:
        _log(event, "meta:" + type(e).__name__)
        return queued  # the state is spooled; without the record a later hook re-posts it (equal seq: a no-op)
    if not failed and not skipped:
        try:
            transcript.mark_reported(sp_path, ss)
        except OSError as e:
            _log(event, "mark:" + type(e).__name__)
    return queued


def sweep(current: str, deadline_at: float, *, data_dir: str | None = None, now: float | None = None) -> int:
    """At SessionStart: re-parse up to ``SWEEP_SESSIONS`` OTHER sessions that still have runs to report (killed,
    or ended before their terminal posts were complete), with the target each one saved. Never ends a run."""
    from speckeeper.config import Config, _API, _SLUG as _CSLUG
    from speckeeper.fsutil import data_dir as _dd
    d = data_dir or _dd()
    now = time.time() if now is None else now
    root = os.path.join(d, "runs")
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    cands = []
    for name in names:
        sid = name[:-5] if name.endswith(".json") else None
        if not sid or sid == current or not _SID.fullmatch(sid):
            continue
        m = Meta(d, sid).load()
        upd = m.get("updated")
        if not isinstance(upd, (int, float)) or not m.get("open") or not (
                now - META_MAX_AGE_SECONDS < upd < now - SWEEP_RECENT_SECONDS):
            continue
        api, project, main = m.get("api"), m.get("project"), m.get("transcript")
        if not (isinstance(api, str) and _API.fullmatch(api) and isinstance(project, str)
                and _CSLUG.fullmatch(project) and isinstance(main, str) and os.path.isabs(main)
                and os.path.basename(main) == sid + ".jsonl"):
            continue
        cands.append((-upd, sid, Config(project=project, api=api, path=""), main))
    cands.sort()
    n = 0
    for _, sid, cfg, main in cands[:SWEEP_SESSIONS]:
        if deadline_at - time.monotonic() < SWEEP_MIN_LEFT_SECONDS:
            break
        n += report("SessionStart", sid, main, cfg, deadline_at, data_dir=d, unthrottled=True, now=now,
                    sweeping=True)
    return n
