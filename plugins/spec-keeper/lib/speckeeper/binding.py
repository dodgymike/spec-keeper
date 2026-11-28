"""Binding a Claude Code session or subagent to a task (CCPLUGIN-8; intents from CCPLUGIN-7).

The CLI is the actor and the hook is the binder (CC_PLUGIN_DEEPDIVE §4.3):

1. After a successful task verb the CLI writes ``<data dir>/pending/<nonce>.json`` (0600, atomic) holding the event,
   the task, the project, the ``agent`` slug the API call named and ``SPECKEEPER_SESSION_ID``, and prints
   ``speckeeper-event: <nonce>`` on stdout AND stderr (stderr survives a stdout redirect). The nonce is
   ``secrets.token_hex(16)``.
2. The ``PostToolUse``/``PostToolUseFailure`` hook (matcher ``Bash``) finds the nonce in the tool response, claims the
   intent EXACTLY ONCE (an atomic rename) and applies it to the session's binding store under ``fsutil.locked``.

**Who gets bound (agent-bus review).** In the orchestrator pattern a spec-keeper subagent runs ``claim-next``
naming the worker (``agent: feature-runner``) before the worker exists, so the context that ran the CLI is NOT the
worker. The binder therefore binds by the agent the API call named:

* if the claiming hook's own context has that ``agent_type`` (for the main context, which carries none, its own slug
  is ``$SPECKEEPER_AGENT``), that context is bound;
* otherwise the binding waits (``context: "awaiting"``, with ``agent``). A context of that agent type adopts it at
  its FIRST sighting (its ``SubagentStart``, or its first hook if that was missed), and only when exactly ONE binding
  for that agent type is waiting: hooks of parallel spawns fire concurrently and unordered, so with two waiting claims
  "spawn order" could cross them. With more than one waiting, each worker binds explicitly.
* ``speckeeper bind <task>`` in a context binds it explicitly and takes over any waiting or adopted binding of that
  task elsewhere, so a worker's first step ``speckeeper bind <task>`` is always right.

**Which run a context's usage goes to** (``run_for``): its own binding; with none, a CHILD run of its parent
context's single binding (``parent_run_id`` set; the parent is recorded at first sighting, ``main`` unless known);
bound, or with a parent bound, to more than one task: an UNATTRIBUTED run (``task: None``), never a guess.

A claiming hook whose context does not match the named agent therefore never binds itself (context check).
``completed`` and ``released`` close EVERY open or waiting binding of the task in the session, and never open one.
``blocked``, ``unblocked`` and ``note`` keep the binding. An intent nobody claimed (output discarded, a background
Bash, a captured script) is swept at ``Stop``/``SessionEnd`` after ``ORPHAN_AFTER_SECONDS`` into a session-level
binding with ``source: "orphaned"``, counted in reports.

``run_id = uuid5(NS_SPECKEEPER, "<session>|<context>|<task>|<nth binding of the task in the context>")`` is
deterministic, so a re-fired hook reproduces it. Nothing here touches the network or prints.

**Bindings are attribution hints, never authorization** (security gate). The model runs as the same user and can
write ``pending/`` and ``bindings/`` itself, so nothing here may ever be sent to the server as an ownership or lease
claim, or used to decide what an agent is allowed to do. The session always comes from the hook payload; an intent's
own fields only label.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import time
import uuid

NS_SPECKEEPER = uuid.UUID("6f3c2a4e-5b1d-4c8e-9a7f-2d0e1b3c4a5f")
#: Anchored to a whole line: a server-controlled field printed on the JSON line (a task title) cannot plant a decoy
#: (json.dumps escapes newlines, so it can never start a line of its own; security gate, CCPLUGIN-7).
NONCE_RX = re.compile(r"^speckeeper-event: ([0-9a-f]{32})$", re.MULTILINE)
_NONCE = re.compile(r"[0-9a-f]{32}", re.ASCII)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", re.ASCII)
_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,199}", re.ASCII)
OPENING = {"started", "bound"}
CLOSING = {"completed", "released"}
KEEPING = {"blocked", "unblocked", "note"}
EVENTS = OPENING | CLOSING | KEEPING
MAIN, AWAITING, SESSION = "main", "awaiting", "session"
ORPHAN_AFTER_SECONDS = 60.0     # at SessionEnd
STOP_ORPHAN_AFTER_SECONDS = 600.0  # at Stop: subagents may still be running a long script whose output is pending
MAX_PENDING_BYTES = 64 * 1024
MAX_STORE_BYTES = 4 * 1024 * 1024
MAX_BINDINGS = 2000
MAX_EVENTS_PER_BINDING = 200
MAX_STOPS = 64  # SubagentStop times kept per context (a subagent resumed more often folds its oldest segments)


def new_nonce() -> str:
    return secrets.token_hex(16)


def run_id(session: str, context: str, task: str, nth: int) -> str:
    return str(uuid.uuid5(NS_SPECKEEPER, f"{session}|{context}|{task}|{nth}"))


def is_id(v) -> bool:
    return isinstance(v, str) and bool(_ID.fullmatch(v))


def is_agent(v) -> bool:
    return isinstance(v, str) and bool(_AGENT.fullmatch(v))


def context_of(payload: dict) -> str:
    """The hook's agent context: its ``agent_id`` (subagent hooks carry it), else ``main``."""
    aid = payload.get("agent_id")
    return aid if isinstance(aid, str) and _ID.fullmatch(aid) else MAIN


def agent_type_of(payload: dict) -> str | None:
    t = payload.get("agent_type")
    return t if isinstance(t, str) and _AGENT.fullmatch(t) else None


def find_nonces(payload: dict) -> list[str]:
    """Nonces in a PostToolUse response's stdout/stderr, or in a PostToolUseFailure's error string."""
    texts = []
    tr = payload.get("tool_response")
    if isinstance(tr, dict):
        texts += [tr.get(k) for k in ("stdout", "stderr") if isinstance(tr.get(k), str)]
    if isinstance(payload.get("error"), str):
        texts.append(payload["error"])
    out: list[str] = []
    for t in texts:
        for n in NONCE_RX.findall(t[-65536:]):
            if n not in out:
                out.append(n)
    return out[:16]


# ----------------------------------------------------------------------------------- pending intents
def write_intent(data_dir: str, event: str, task: str, project: str, extra: dict | None = None) -> str:
    """Called by the CLI after a successful task verb. Returns the nonce to print."""
    from speckeeper.fsutil import atomic_write
    if event not in EVENTS or not _ID.fullmatch(task) or not _ID.fullmatch(project):
        raise ValueError("bad intent")
    nonce = new_nonce()
    d = os.path.join(data_dir, "pending")
    os.makedirs(d, mode=0o700, exist_ok=True)
    rec = {"event": event, "task": task, "project": project, "at": time.time(), **(extra or {})}
    sid = os.environ.get("SPECKEEPER_SESSION_ID")  # exported to Bash by the SessionStart hook
    if sid and _ID.fullmatch(sid):
        rec["session"] = sid
    atomic_write(os.path.join(d, nonce + ".json"), json.dumps(rec).encode())
    return nonce


def _read_json(path: str, cap: int):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        import stat as _stat
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > cap:
            return None
        raw = os.read(fd, cap + 1)
        return json.loads(raw.decode("utf-8")) if len(raw) <= cap else None
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    finally:
        os.close(fd)


def _valid_intent(rec) -> bool:
    return (isinstance(rec, dict) and rec.get("event") in EVENTS and isinstance(rec.get("task"), str)
            and bool(_ID.fullmatch(rec["task"])) and (rec.get("session") is None or (
                isinstance(rec["session"], str) and bool(_ID.fullmatch(rec["session"]))))
            and (rec.get("agent") is None or (isinstance(rec["agent"], str) and bool(_AGENT.fullmatch(rec["agent"]))))
            and isinstance(rec.get("at", 0), (int, float)) and not isinstance(rec.get("at", 0), bool))


def _fallback_ok(data_dir: str, sub: str, create: bool = False) -> bool:
    """For a ``fallback`` directory (CCPLUGIN-72): it and its ``sub`` directory must be trusted (``fsutil.trusted_dir``:
    a real directory, ours, not group/world-writable). ``create`` makes ``sub`` 0700 first."""
    from speckeeper.fsutil import trusted_dir
    if not trusted_dir(data_dir):
        return False
    p = os.path.join(data_dir, sub)
    if create:
        try:
            os.makedirs(p, mode=0o700, exist_ok=True)
        except OSError:
            return False
    return trusted_dir(p)


def claim_intent(data_dir: str, nonce: str, session: str | None = None, fallback: bool = False) -> dict | None:
    """Claim a pending intent exactly once: an atomic rename into ``claimed/``, so of two racing hooks one wins and
    the other gets None. A malformed record is consumed and ignored. With ``session``, an intent written in ANOTHER
    session is left pending, untouched (a session that merely saw its nonce, e.g. by reading a shared log, must never
    consume it; security gate). The pending file is write-once, so peeking first has no meaningful race.

    ``fallback`` (the CCPLUGIN-72 fallback directory, see ``fsutil.fallback_dir``): only an intent naming exactly
    ``session`` is claimed (never a session-less one, which any session could otherwise take), and only from trusted
    ``pending/`` and ``claimed/`` directories. The claim stays inside that directory, so a different filesystem from
    the data dir is never a cross-device rename."""
    if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        return None
    src = os.path.join(data_dir, "pending", nonce + ".json")
    if fallback:
        if not isinstance(session, str) or not _fallback_ok(data_dir, "pending"):
            return None
        peek = _read_json(src, MAX_PENDING_BYTES)
        if not isinstance(peek, dict) or peek.get("session") != session:
            return None
    elif session is not None:
        peek = _read_json(src, MAX_PENDING_BYTES)
        if isinstance(peek, dict) and peek.get("session") not in (None, session):
            return None
    dst_dir = os.path.join(data_dir, "claimed")
    try:
        if fallback:
            if not _fallback_ok(data_dir, "claimed", create=True):
                return None
        else:
            os.makedirs(dst_dir, mode=0o700, exist_ok=True)
        dst = os.path.join(dst_dir, "%s.%d.json" % (nonce, os.getpid()))
        written = os.lstat(src).st_mtime  # the write time, before the claim's utime replaces it
        os.rename(src, dst)
    except OSError:
        return None
    try:
        os.utime(dst)  # rename keeps the WRITE time: from now on the age means "time since claimed" (reliability gate)
    except OSError:
        pass
    rec = _read_json(dst, MAX_PENDING_BYTES)
    if fallback and not (isinstance(rec, dict) and rec.get("session") == session):
        # swapped between the peek and the rename (the fallback is shared): never consume it, put it back with its
        # own write time, so its session still sweeps it in write order
        try:
            os.rename(dst, src)
            os.utime(src, (written, written))
        except OSError:
            pass
        return None
    if not _valid_intent(rec):
        done_intent(dst)
        return None
    rec["_claimed"] = dst  # delete it with done_intent() only AFTER the binding is saved (reliability gate)
    rec["_written"] = written_bound(rec, written)
    return rec


def written_bound(rec: dict, *times) -> float:
    """When an intent was written, at the latest: the minimum of its file time(s), its own ``at`` and now. A forged
    value can only make it earlier, so a late close bounded by it (``Bindings.apply(written_at=...)``) closes less,
    never more (CCPLUGIN-72)."""
    cands = [time.time()] + [t for t in times if _ts_ok(t)]
    if _ts_ok(rec.get("at")):
        cands.append(float(rec["at"]))
    return min(cands)


def done_intent(path) -> None:
    """Remove a claimed intent once it has been applied (or found malformed)."""
    if isinstance(path, str):
        try:
            os.unlink(path)
        except OSError:
            pass


def recover_claimed(data_dir: str, store: "Bindings", older_than: float = 10.0, now: float | None = None,
                    fallback: bool = False) -> int:
    """A hook killed between claiming an intent and saving its binding leaves it in ``claimed/``: re-claim this
    session's leftovers older than ``older_than`` (a rename to our own pid keeps the claim exclusive) and apply them
    to the session context; re-applying is idempotent. Others' leftovers older than a day are deleted, except in a
    ``fallback`` directory (CCPLUGIN-72), which must be trusted and where nothing but this session's is touched."""
    now = time.time() if now is None else now
    d = os.path.join(data_dir, "claimed")
    if fallback and not _fallback_ok(data_dir, "claimed"):
        return 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0

    def _claim_time(name):
        try:
            return os.lstat(os.path.join(d, name)).st_mtime
        except OSError:
            return 0.0

    n = 0
    for name in sorted(names, key=lambda nm: (_claim_time(nm), nm)):  # claim order, never directory order
        parts = name.split(".")
        if len(parts) != 3 or parts[2] != "json" or not _NONCE.fullmatch(parts[0]):
            continue
        path = os.path.join(d, name)
        try:
            claimed_at = os.lstat(path).st_mtime  # the claim time: an upper bound on when it was written
        except OSError:
            continue
        age = now - claimed_at
        if age < older_than:
            continue
        rec = _read_json(path, MAX_PENDING_BYTES)
        if not _valid_intent(rec) or rec.get("session") != store.session:
            if age > 86400 and not fallback:
                done_intent(path)
            continue
        mine = os.path.join(d, "%s.%d.json" % (parts[0], os.getpid()))
        try:
            os.rename(path, mine)
            os.utime(mine)  # fresh mtime: a concurrent recoverer never takes it again while we apply it
        except OSError:
            continue
        store.apply(SESSION, dict(rec, agent=None), at=now, source="recovered",
                    written_at=written_bound(rec, claimed_at, now))
        done_intent(mine)
        n += 1
    return n


# --------------------------------------------------------------------------------- the binding store
def _ts_ok(v) -> bool:
    """A finite, non-boolean number: a planted NaN or Infinity never reaches a run summary (security gate, CCPLUGIN-9)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _since(b: dict) -> float:
    """Since when a binding stands, for a late close (CCPLUGIN-72): the write time of the intent that opened it when
    that intent was applied late (``written_at``), else ``bound_at``."""
    w = b.get("written_at")
    return float(w) if _ts_ok(w) else b["bound_at"]


def _note_segment_start(s: dict, stop: float, first_after) -> None:
    """Record ``seg_starts[repr(stop)]``: the time of the first row after ``stop``'s byte offset, read once."""
    starts = s.get("seg_starts") if isinstance(s.get("seg_starts"), dict) else {}
    offs = s.get("stop_bytes") if isinstance(s.get("stop_bytes"), dict) else {}
    key = repr(stop)
    off = offs.get(key)
    if key in starts or first_after is None or not isinstance(off, int) or isinstance(off, bool):
        return
    try:
        t = first_after(off)
    except Exception:  # noqa: BLE001 - a hint only: the lookback fallback still bounds the segment
        t = None
    if _ts_ok(t) and t > stop - 60:
        starts[key] = float(t)
        s["seg_starts"] = starts


def _resumed_needed(s) -> bool:
    """True when a seen context has stopped and no hook has marked it active since its last stop."""
    stops = s.get("stops") if isinstance(s, dict) and isinstance(s.get("stops"), list) else []
    last = max((t for t in stops if _ts_ok(t)), default=None)
    rs = [t for t in (s.get("resumes") if isinstance(s.get("resumes"), list) else []) if _ts_ok(t)]
    if _ts_ok(s.get("resumed")):
        rs.append(s["resumed"])
    return last is not None and not any(r > last for r in rs)


def _valid_binding(b) -> bool:
    return (isinstance(b, dict) and isinstance(b.get("task"), str) and isinstance(b.get("context"), str)
            and isinstance(b.get("nth"), int) and isinstance(b.get("events"), list)
            and _ts_ok(b.get("bound_at")) and (b.get("unbound_at") is None or _ts_ok(b["unbound_at"]))
            and isinstance(b.get("events_dropped", 0), int)
            and all(_ts_ok(e.get("at")) for e in b["events"] if isinstance(e, dict))
            and (b.get("agent") is None or isinstance(b["agent"], str)) and isinstance(b.get("source"), str)
            and "unbound_at" in b and (b.get("run_id") is None or isinstance(b.get("run_id"), str)) and "run_id" in b
            and all(isinstance(e, dict) for e in b["events"]))

class Bindings:
    """``{"bindings": [{context, agent, task, nth, run_id, bound_at, unbound_at, source, events: [...]}]}`` per
    session, in ``<data dir>/bindings/<session>.json``, read-modified-written under ``fsutil.locked``."""

    def __init__(self, data_dir: str, session: str):
        if not isinstance(session, str) or not _ID.fullmatch(session):
            raise ValueError("bad session id")
        self.dir = os.path.join(data_dir, "bindings")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, session + ".json")
        self.session = session

    def _load(self, may_reset: bool = False) -> dict:
        if not os.path.lexists(self.path):
            return {"bindings": [], "seen": {}, "nth": {}}
        d = _read_json(self.path, MAX_STORE_BYTES)
        if isinstance(d, dict) and isinstance(d.get("bindings"), list) and all(_valid_binding(b) for b in d["bindings"]):
            seen, nth = d.get("seen", {}), d.get("nth", {})
            if isinstance(seen, dict) and all(isinstance(k, str) and isinstance(v, dict) for k, v in seen.items()) \
                    and isinstance(nth, dict) and all(isinstance(v, int) for v in nth.values()):
                d["seen"], d["nth"] = seen, nth
                return d
        # unreadable, oversize or corrupt: keep the evidence aside (never silently overwrite it) and log it, then
        # restart empty rather than make every hook raise (reliability gate). Only a caller holding the lock may do
        # that: a lock-free reader that merely hit EMFILE must never move a valid store aside (security gate).
        if not may_reset:
            return {"bindings": [], "seen": {}, "nth": {}}
        try:
            os.replace(self.path, "%s.corrupt-%d" % (self.path, int(time.time())))
        except OSError:
            pass
        try:
            from speckeeper.hooks import log
            log("binder", "store-reset")
        except Exception:  # noqa: BLE001
            pass
        return {"bindings": [], "seen": {}, "nth": {}}

    def _save(self, d: dict) -> None:
        from speckeeper.fsutil import atomic_write
        open_ = [b for b in d["bindings"] if b["unbound_at"] is None]
        closed = [b for b in d["bindings"] if b["unbound_at"] is not None]
        # trim CLOSED bindings first, and every binding's event list, so the store stays under MAX_STORE_BYTES and
        # an open binding is never dropped to make room (security and reliability gates)
        keep_closed = max(0, MAX_BINDINGS - len(open_))
        keep = set(map(id, open_ + (closed[-keep_closed:] if keep_closed else [])))
        d["bindings"] = [b for b in d["bindings"] if id(b) in keep]
        for b in d["bindings"]:
            over = len(b["events"]) - MAX_EVENTS_PER_BINDING
            if over > 0:  # counted, so a run's event total and event ids never move when old events are trimmed
                b["events_dropped"] = int(b.get("events_dropped", 0) or 0) + over
                b["events"] = b["events"][-MAX_EVENTS_PER_BINDING:]
        raw = json.dumps(d, separators=(",", ":")).encode()
        while len(raw) > MAX_STORE_BYTES * 3 // 4:  # stay well under the read cap: drop the oldest CLOSED bindings
            closed = [b for b in d["bindings"] if b["unbound_at"] is not None]
            if not closed:
                break
            d["bindings"].remove(closed[0])
            raw = json.dumps(d, separators=(",", ":")).encode()
        atomic_write(self.path, raw)

    def _open_binding(self, bs: list, context: str, task: str, at: float, source: str, agent: str | None,
                      d: dict | None = None) -> dict:
        # nth comes from a counter that trimming never touches, so a run id is never reused (reliability gate)
        counts = d.setdefault("nth", {}) if d is not None else {}
        key = f"{context}|{task}"
        nth = max(counts.get(key, 0), sum(1 for b in bs if b["context"] == context and b["task"] == task)) + 1
        counts[key] = nth
        b = {"context": context, "agent": agent, "task": task, "nth": nth,
             "run_id": run_id(self.session, context, task, nth) if context != AWAITING else None,
             "bound_at": at, "unbound_at": None, "source": source, "events": []}
        bs.append(b)
        return b

    def apply(self, context: str, rec: dict, at: float | None = None, source: str = "cli",
              context_agent: str | None = None, written_at: float | None = None) -> list[dict]:
        """Apply one claimed intent, under the session lock. ``context`` is the claiming hook's context and
        ``context_agent`` its ``agent_type``. Returns the bindings it touched.

        ``written_at`` (a swept or recovered intent, applied late; CCPLUGIN-72): a close then ends only bindings
        bound at or before it was written, never a live binding opened since. A stranded ``released`` from days ago
        must not end today's run of that task. Callers pass the minimum of the times they have, clamped to now, so
        a forged value can only make it close less."""
        from speckeeper.fsutil import locked
        at = time.time() if at is None else float(at)
        event, task, agent = rec.get("event"), rec.get("task"), rec.get("agent")
        if event not in EVENTS or not isinstance(task, str) or not _ID.fullmatch(task):
            return []
        with locked(self.path):
            d = self._load(may_reset=True)
            bs = d["bindings"]
            touched: list[dict] = []
            def before(b):  # bound when this (late) intent was written; a binding opened late carries its own
                return written_at is None or _since(b) <= written_at

            if event in CLOSING:
                for b in bs:  # EVERY open or waiting binding of the task in the session, any context
                    if b["task"] == task and b["unbound_at"] is None and before(b):
                        b["events"].append({"event": event, "at": at})
                        b["unbound_at"] = at
                        touched.append(b)
            elif event in OPENING:
                explicit = event == "bound"
                # A context binds itself only if it is the agent the API call named (for main, the hook passes
                # $SPECKEEPER_AGENT as its agent): a claim made on someone else's behalf waits for them.
                mine = explicit or agent is None or agent == context_agent
                target = context if mine else AWAITING
                if explicit:  # an explicit bind takes over a waiting OR adopted binding of this task elsewhere
                    for b in bs:
                        if b["task"] == task and b["unbound_at"] is None and b["context"] != context and (
                                b["context"] == AWAITING or b["source"] == "adopted") and before(b):
                            b["unbound_at"] = at
                            b["events"].append({"event": "taken-over-explicitly", "at": at, "by": context})
                open_ = [b for b in bs if b["context"] == target and b["task"] == task and b["unbound_at"] is None
                         and (target != AWAITING or b.get("agent") == agent)]
                if not open_:
                    open_ = [self._open_binding(bs, target, task, at, "explicit" if explicit else source,
                                                agent if target == AWAITING else (agent or context_agent), d)]
                    # when its opening intent was WRITTEN, which a later late close compares (CCPLUGIN-72): a live
                    # binding's bound_at is the claim time, later than a close written in the same Bash call
                    w = written_at if written_at is not None else rec.get("_written")
                    if _ts_ok(w):
                        open_[0]["written_at"] = float(min(w, at))
                for b in open_:
                    b["events"].append({"event": event, "at": at})
                    touched.append(b)
            else:
                for b in [b for b in bs if b["task"] == task and b["unbound_at"] is None]:
                    b["events"].append({"event": event, "at": at})
                    touched.append(b)
            self._save(d)
            return touched

    def adopt(self, context: str, agent_type: str | None, at: float | None = None,
              parent: str = MAIN, note_active: bool = False, start: bool = True, first=None,
              first_after=None) -> list[dict]:
        """``context`` is seen. At its FIRST sighting only, a context of ``agent_type`` with no binding of its own
        (open or closed) adopts the waiting binding for that agent, if exactly ONE is waiting and it was made
        before this sighting. Later sightings never adopt (a worker that finished its task must not take a claim
        meant for one not yet spawned). Records the context's parent. Returns the binding(s) created."""
        from speckeeper.fsutil import locked
        if context in (MAIN, AWAITING, SESSION):
            return []
        at = time.time() if at is None else float(at)
        seen0 = self._load().get("seen", {}).get(context)  # lock-free: atomic_write means a whole old or new file
        if seen0 is not None:
            if note_active and _resumed_needed(seen0):
                self._note_resumed(context, at, first_after)
            return []
        with locked(self.path):
            d = self._load(may_reset=True)
            bs, seen = d["bindings"], d.setdefault("seen", {})
            if context in seen:
                return []
            # "start": this sighting is the subagent's SubagentStart, so nothing of it came before ``at``; a later first
            # sighting (a PostToolUse) is not, and the metric hooks never clip a lifetime to it (CCPLUGIN-9)
            seen[context] = {"at": at, "parent": parent, "agent": agent_type, "start": bool(start)}
            if not start:  # a late first sighting: the subagent's first row bounds its start instead (CCPLUGIN-9)
                f = first() if callable(first) else first
                if _ts_ok(f):
                    seen[context]["first"] = float(f)
            waiting = [b for b in bs if b["context"] == AWAITING and b["unbound_at"] is None
                       and b.get("agent") == agent_type and b["bound_at"] <= at]
            if agent_type is None or any(b["context"] == context for b in bs) or len(waiting) != 1:
                self._save(d)  # ambiguous (two waiting claims for parallel workers): each binds explicitly
                return []
            w = waiting[0]
            w["unbound_at"] = at
            w["events"].append({"event": "adopted", "at": at, "by": context})
            b = self._open_binding(bs, context, w["task"], w["bound_at"], "adopted", agent_type, d)
            if _ts_ok(w.get("written_at")):  # it stands since the waiting claim's intent was written (CCPLUGIN-72)
                b["written_at"] = float(w["written_at"])
            b["events"].append({"event": "started", "at": w["bound_at"]})
            self._save(d)
            return [b]

    def run_for(self, context: str) -> dict | None:
        """The run this context's usage belongs to: ``{run_id, task, parent_run_id, attribution}`` with attribution
        ``own`` (its single open binding), ``child`` (no binding of its own: its parent's single open binding, with
        ``parent_run_id``), or ``unattributed`` (itself or that parent bound to several tasks: ``task`` None, never a
        guess). None when nothing applies."""
        d = self._load()
        def open_of(ctx):
            return [b for b in d["bindings"] if b["context"] == ctx and b["unbound_at"] is None]
        mine = open_of(context)
        if len(mine) == 1:
            return {"run_id": mine[0]["run_id"], "task": mine[0]["task"], "parent_run_id": None, "attribution": "own"}
        if len(mine) > 1:
            return {"run_id": str(uuid.uuid5(NS_SPECKEEPER, f"{self.session}|{context}|unattributed")), "task": None,
                    "parent_run_id": None, "attribution": "unattributed"}
        if context == MAIN:
            return None
        parent = d.get("seen", {}).get(context, {}).get("parent", MAIN)
        theirs = open_of(parent) if isinstance(parent, str) else []
        if len(theirs) == 1:
            t = theirs[0]
            return {"run_id": str(uuid.uuid5(NS_SPECKEEPER, f"{self.session}|{context}|{t['task']}|child")),
                    "task": t["task"], "parent_run_id": t["run_id"], "attribution": "child"}
        if len(theirs) > 1:
            return {"run_id": str(uuid.uuid5(NS_SPECKEEPER, f"{self.session}|{context}|unattributed")), "task": None,
                    "parent_run_id": None, "attribution": "unattributed"}
        return None

    def close_unadopted(self, at: float | None = None) -> int:
        """At SessionEnd: waiting bindings no worker adopted are closed as ``unadopted`` (counted in reports)."""
        from speckeeper.fsutil import locked
        at = time.time() if at is None else float(at)
        with locked(self.path):
            d = self._load(may_reset=True)
            n = 0
            for b in d["bindings"]:
                if b["context"] == AWAITING and b["unbound_at"] is None:
                    b["unbound_at"] = at
                    b["source"] = "unadopted"
                    b["events"].append({"event": "unadopted", "at": at})
                    n += 1
            if n:
                self._save(d)
            return n

    def abort_open(self, at: float | None = None) -> int:
        """At SessionEnd (CCPLUGIN-9): every open binding of a real context (main or a subagent) is closed with an
        ``aborted`` event marked ``by: session-end``, so its run is posted as ``aborted``. Waiting and session-level
        bindings are left to ``close_unadopted`` and the orphan sweep. A resumed session re-opens main's
        (``reopen_aborted``)."""
        from speckeeper.fsutil import locked
        at = time.time() if at is None else float(at)
        with locked(self.path):
            d = self._load(may_reset=True)
            n = 0
            for b in d["bindings"]:
                if b["unbound_at"] is None and b["context"] not in (AWAITING, SESSION):
                    b["unbound_at"] = at
                    b["events"].append({"event": "aborted", "at": at, "by": "session-end"})
                    n += 1
            if n:
                self._save(d)
            return n

    def reopen_aborted(self, at: float | None = None) -> int:
        """At a ``resume`` SessionStart (CCPLUGIN-9): each main-context task whose LATEST binding was closed by
        ``abort_open`` gets a NEW binding (the next ``nth``, so a new run id: the aborted run is frozen on the
        server). Idempotent: a re-fired resume finds the task open and opens nothing."""
        from speckeeper.fsutil import locked
        at = time.time() if at is None else float(at)
        with locked(self.path):
            d = self._load(may_reset=True)
            bs = d["bindings"]
            latest: dict[str, dict] = {}
            for b in bs:
                if b["context"] == MAIN:
                    latest[b["task"]] = b  # bindings are appended in order: the last one wins
            n = 0
            for task, b in latest.items():
                ev = b["events"][-1] if b["events"] else {}
                if b["unbound_at"] is not None and ev.get("event") == "aborted" and ev.get("by") == "session-end":
                    nb = self._open_binding(bs, MAIN, task, at, b["source"], b.get("agent"), d)
                    nb["events"].append({"event": "started", "at": at, "by": "resume"})
                    n += 1
            if n:
                self._save(d)
            return n

    def _note_resumed(self, context: str, at: float, first_after=None) -> None:
        """A stopped subagent fired a hook again (CCPLUGIN-9): it was resumed, so its runs get a new open segment. The
        segment's START is measured, not guessed: ``first_after(offset)`` gives the time of the first row written after
        the last stop's byte offset (``seg_starts``). A resume time at or before the last stop is a race with that stop
        and is ignored (reviewer and reliability gates)."""
        from speckeeper.fsutil import locked
        with locked(self.path):
            d = self._load(may_reset=True)
            s = d.get("seen", {}).get(context)
            if not (isinstance(s, dict) and _resumed_needed(s)):
                return
            stops = [t for t in s.get("stops", []) if _ts_ok(t)] if isinstance(s.get("stops"), list) else []
            if stops and at <= stops[-1]:
                return
            rs = [t for t in s.get("resumes", []) if _ts_ok(t)] if isinstance(s.get("resumes"), list) else []
            # one per kept stop plus the open segment's: never fewer than the segments that can need one
            s["resumes"] = (rs + [at])[-(MAX_STOPS + 1):]
            if stops:
                _note_segment_start(s, stops[-1], first_after)
            self._save(d)

    def mark_stopped(self, context: str, at: float | None = None, first=None, size=None, first_after=None) -> None:
        """At SubagentStop (CCPLUGIN-9): append when ``context`` stopped to ``seen[context]["stops"]``, so its runs end
        there instead of staying open while the session lives, and a RESUMED subagent's later work is a new segment
        (a new child run), never lost. A context never seen gets ``at: None``, ``start: False`` and, when known,
        ``first`` (its first row's time), and can never adopt a claim: it has finished. Past ``MAX_STOPS`` the oldest
        stops are folded into ``folded`` (how many) and ``fold_at`` (the newest folded), so segment numbers, and the
        run ids made from them, never shift (reviewer gate)."""
        from speckeeper.fsutil import locked
        if context in (MAIN, AWAITING, SESSION):
            return
        at = time.time() if at is None else float(at)
        with locked(self.path):
            d = self._load(may_reset=True)
            seen = d.setdefault("seen", {})
            if context not in seen:
                seen[context] = {"at": None, "parent": MAIN, "agent": None, "start": False}
                f = first() if callable(first) else first
                if _ts_ok(f):
                    seen[context]["first"] = float(f)
            s = seen[context]
            stops = [t for t in s.get("stops", []) if _ts_ok(t)] if isinstance(s.get("stops"), list) else []
            if stops and first_after is not None:
                _note_segment_start(s, stops[-1], first_after)  # a resume no hook saw: measured at its stop
            if not stops or at > stops[-1]:
                stops.append(at)
                if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                    offs = s.get("stop_bytes") if isinstance(s.get("stop_bytes"), dict) else {}
                    offs[repr(at)] = size  # where this stop left the file: the next segment's rows start after it
                    s["stop_bytes"] = offs
            over = len(stops) - MAX_STOPS
            if over > 0:
                folded = s.get("folded", 0) if isinstance(s.get("folded"), int) and not isinstance(
                    s.get("folded"), bool) else 0
                s["folded"], s["fold_at"] = folded + over, stops[over - 1]
                stops = stops[over:]
                if isinstance(s.get("resumes"), list):
                    s["resumes"] = [t for t in s["resumes"] if _ts_ok(t) and t > s["fold_at"]]
                for key in ("stop_bytes", "seg_starts"):  # keep only the kept stops and the newest folded one
                    if isinstance(s.get(key), dict):
                        keepk = {repr(t) for t in stops} | {repr(s["fold_at"])}
                        s[key] = {k: v for k, v in s[key].items() if k in keepk}
            s["stops"] = stops
            self._save(d)

    def snapshot(self) -> dict:
        """The whole store as last saved (``bindings``, ``seen``, ``nth``), read without the lock."""
        return self._load()

    def counts(self) -> dict:
        """The durable ``"<context>|<task>" -> bindings opened`` counter (never trimmed)."""
        return dict(self._load().get("nth", {}))

    def open_for(self, context: str) -> list[dict]:
        return [b for b in self._load()["bindings"] if b["context"] == context and b["unbound_at"] is None]

    def all(self) -> list[dict]:
        return self._load()["bindings"]


def sweep_orphans(data_dir: str, store: Bindings, older_than: float = ORPHAN_AFTER_SECONDS,
                  now: float | None = None, budget_seconds: float = 0.5, fallback: bool = False,
                  also_fallback: str | None = None) -> int:
    """This session's unclaimed intents older than ``older_than`` become session-level bindings marked
    ``orphaned``. Another live session's intents are never swept. (``metrics.plan`` never posts a session-level
    binding: an orphan is kept as evidence in the store and never becomes an agent run.)

    They are taken in the order they were WRITTEN (file time, then name; ``atomic_write`` sets it once and nothing
    here touches a pending file), never directory order: a ``completed`` applied before its ``started`` would close
    nothing and leave the binding open for good (CCPLUGIN-72, where a whole session's intents are recovered at once).
    A late close ends only bindings bound before the intent was written (``Bindings.apply(written_at=...)``), so a
    stale ``released`` never ends a live run of the same task.

    ``fallback`` (CCPLUGIN-72): ``data_dir`` is the fallback directory a CLI with no data-dir variable wrote to.
    ``also_fallback``: sweep that directory too, in the SAME write-ordered pass as ``data_dir``, so an older
    ``started`` stranded there is never applied after a newer ``completed`` from the data dir. A fallback directory
    must be trusted (``fsutil.trusted_dir``) and only this session's intents are claimed from it. The only other
    file removed there is a session-less intent older than a day, which no session can ever claim (as in the data
    dir); another session's intents are left for that session."""
    now = time.time() if now is None else now
    sources = [(data_dir, fallback)] + ([(also_fallback, True)] if also_fallback else [])
    entries = []
    for src_dir, is_fb in sources:
        if is_fb and not _fallback_ok(src_dir, "pending"):
            continue
        d = os.path.join(src_dir, "pending")
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:  # one lstat each: cheap next to the read and the store write per intent below
            if not (name.endswith(".json") and _NONCE.fullmatch(name[:-5])):
                continue
            try:
                entries.append((os.lstat(os.path.join(d, name)).st_mtime, name, src_dir, is_fb))
            except OSError:
                continue
    entries.sort()
    n = 0
    budget_end = time.monotonic() + budget_seconds  # the whole directory, bounded by time rather than a name cap
    for mtime, name, src_dir, is_fb in entries:
        if time.monotonic() > budget_end:
            break
        path = os.path.join(src_dir, "pending", name)
        age = now - mtime
        if age < older_than:
            continue
        peek = _read_json(path, MAX_PENDING_BYTES)
        # only THIS session's intents: one with no session (a CLI run outside Claude Code) is never swept here, or
        # every session's Stop would race to orphan it (security gate); another session's, or a session-less one,
        # is garbage-collected after a day so the directory cannot grow without bound. In the fallback directory,
        # which other sessions share, only a session-less one is: another session's waits for that session.
        if not isinstance(peek, dict) or peek.get("session") != store.session:
            if age > 86400 and (not is_fb or (isinstance(peek, dict) and peek.get("session") is None)):
                done_intent(path)
            continue
        rec = claim_intent(src_dir, name[:-5], store.session, fallback=is_fb)
        if rec:
            store.apply(SESSION, dict(rec, agent=None), at=now, source="orphaned",
                        written_at=rec.get("_written"))
            done_intent(rec.get("_claimed"))
            n += 1
    return n
