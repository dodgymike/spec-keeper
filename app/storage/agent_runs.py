"""Agent-run telemetry (TELEM-2): the rules both adapters share, so each has
exactly one implementation. The contract is "agent-run v1", recorded in
``DECISIONS.md`` (TELEM-1, 2026-11-21); the storage contract is the "agent runs
(TELEM-2)" block in ``app/storage/base.py``.

What lives here (no database code):

* the status sets, the record fields, and which of them are FIXED at the first
  write (``IMMUTABLE``) versus replaced by every applied post (``MUTABLE``);
* ``normalise`` -- the server clamps, applied once, before either adapter
  writes, so both store the same values for the same post;
* ``classify`` -- the one decision a post that did not apply gets, from the
  re-read row: 404 (another principal's run), 200 ``applied: false`` (stale or
  duplicate seq), or 409 ``run_frozen`` (newer seq after a terminal post).
  Ownership is checked FIRST, so another agent learns nothing about the run's
  seq or status;
* ``WriteResult`` -- what a post returns. It carries no tokens and no money.

A post is a cumulative SET: every applied post REPLACES the mutable fields, it
never adds to them, so a retried or reordered post can never double-count.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .errors import BackendUnavailable, NotFound, RunFrozen


class DeadlineExceeded(BackendUnavailable):
    """The batch deadline passed before a storage call: retryable (503
    ``deadline``), nothing more is written for this run."""

CONTRACT = "agent-run/1"

STATUS_RUNNING = "running"
STATUS_BLOCKED = "blocked"
OPEN_STATUSES = (STATUS_RUNNING, STATUS_BLOCKED)
TERMINAL_STATUSES = ("completed", "released", "aborted")
STATUSES = OPEN_STATUSES + TERMINAL_STATUSES

#: Who closed the run: its producer, or the TELEM-3 reaper.
SOURCE_PRODUCER = "producer"
SOURCE_REAPED = "reaped"

#: The owner of every run written in auth-open local mode (no principal).
LOCAL_OWNER = "local"

#: §9 item 5 clamps.
CLOCK_SKEW = timedelta(seconds=120)
RUN_MAX_HOURS = 72
RUN_MAX_SECONDS = RUN_MAX_HOURS * 3600

#: Body limits (bytes of the raw request body).
MAX_RUN_BYTES = 64 * 1024
MAX_BATCH_BYTES = 256 * 1024
MAX_BATCH_RUNS = 25

#: Fixed at the first write. A later post's value is ignored, never an error,
#: and a field absent at the first write stays null for the life of the run.
IMMUTABLE = ("agent_sub", "task_id", "task_missing", "parent_run_id",
             "parent_missing", "chain_run_id", "chain_step", "session_ref",
             "started_at", "prompt", "first_received_at")
#: Replaced by every applied post (cumulative SET, never ADD).
MUTABLE = ("seq", "status", "agent_label", "binding_source", "producer",
           "events", "ended_at", "last_activity_at", "wall_seconds",
           "active_seconds", "human_wait_seconds", "usage", "human", "errors",
           "producer_cost", "shared_prompts", "last_received_at", "source")
#: Stored as JSON documents (Postgres JSONB, DynamoDB a JSON string), so the
#: integers in them round-trip exactly on both backends.
JSON_FIELDS = ("producer", "events", "usage", "human", "errors", "prompt",
               "producer_cost")


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def _utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:  # the schema only accepts aware values; belt and braces
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clamp_ts(dt, ceiling):
    dt = _utc(dt)
    return None if dt is None else min(dt, ceiling)


def normalise(data: dict, *, now: datetime) -> dict:
    """Return the record a post stores, with the §9 item 5 clamps applied.

    ``data`` is the schema-validated body. The result has every field of
    ``IMMUTABLE`` (bar the server-derived ``agent_sub``/``task_missing``/
    ``parent_missing``) and ``MUTABLE``, absent ones as None.

    * every timestamp <= receive time + 120 s, and ``started_at`` >= receive
      time - RUN_MAX_SECONDS;
    * an ``ended_at`` earlier than ``started_at`` is raised to it (a terminal
      post without ``ended_at`` never gets here: the schema 422s it);
    * a duration bound: min(RUN_MAX_SECONDS, (ended_at or receive time) -
      started_at), floored at 0. ``wall_seconds``, ``active_seconds`` and
      ``human_wait_seconds`` are each clamped to it, and the last two to
      ``wall_seconds`` when that is sent.
    """
    now = _utc(now)
    ceiling = now + CLOCK_SKEW
    started = max(_clamp_ts(data["started_at"], ceiling),
                  now - timedelta(seconds=RUN_MAX_SECONDS))
    ended = _clamp_ts(data.get("ended_at"), ceiling)
    status = data["status"]
    if ended is not None and ended < started:
        ended = started
    last = _clamp_ts(data.get("last_activity_at"), ceiling)
    bound = int(((ended or now) - started).total_seconds())
    bound = max(0, min(RUN_MAX_SECONDS, bound))

    def _cap(v, limit):
        return None if v is None else min(int(v), limit)

    wall = _cap(data.get("wall_seconds"), bound)
    inner = bound if wall is None else wall
    events = [
        {"event": e["event"], "at": _clamp_ts(e["at"], ceiling).isoformat(),
         "event_id": e["event_id"]}
        for e in (data.get("events") or [])
    ]
    rec = {
        "task_id": data.get("task_id"),
        "parent_run_id": data.get("parent_run_id"),
        "chain_run_id": data.get("chain_run_id"),
        "chain_step": data.get("chain_step"),
        "session_ref": data.get("session_ref"),
        "started_at": started,
        "seq": int(data["seq"]),
        "status": status,
        "agent_label": data.get("agent_label"),
        "binding_source": data.get("binding_source"),
        "producer": data.get("producer"),
        "events": events,
        "ended_at": ended,
        "last_activity_at": last,
        "wall_seconds": wall,
        "active_seconds": _cap(data.get("active_seconds"), inner),
        "human_wait_seconds": _cap(data.get("human_wait_seconds"), inner),
        "usage": data.get("usage") or {},
        "human": data.get("human"),
        "errors": data.get("errors"),
        "prompt": _prompt_summary(data.get("prompt")),
        "producer_cost": data.get("producer_cost"),
        "shared_prompts": data.get("shared_prompts"),
        "source": SOURCE_PRODUCER,
        "first_received_at": now,
        "last_received_at": now,
    }
    return rec


def _prompt_summary(prompt):
    """The prompt fields TELEM-2 keeps: hash, length and redaction count. The
    opt-in text (``body_gz_b64``) is accepted by the schema and DISCARDED
    undecoded; storing it is CCPLUGIN-11's (DECISIONS.md, TELEM-1)."""
    if not prompt:
        return None
    return {k: prompt[k] for k in ("sha256", "length", "redactions") if k in prompt}


@dataclass(frozen=True)
class WriteResult:
    """What a post returns. Never tokens, never money (ACCESS-11)."""
    run_id: str
    seq: int
    status: str
    applied: bool
    created: bool
    prompt_stored: bool = False

    def body(self) -> dict:
        return {"run_id": self.run_id, "seq": self.seq, "status": self.status,
                "applied": self.applied, "prompt_stored": self.prompt_stored}

    @property
    def status_code(self) -> int:
        return 201 if self.created else 200


def classify(run_id: str, stored: dict, *, agent_sub: str, seq: int) -> WriteResult:
    """The outcome of a post whose conditional write did not apply, from the
    re-read ``stored`` row (``agent_sub``, ``seq``, ``status``). Order matters:
    ownership first (another principal's run is 404 whatever its seq or
    status), then an equal or lower seq (200, ``applied: false``, the STORED
    seq and status), then a run its PRODUCER closed (409 ``run_frozen``). A
    run the reaper closed is a soft freeze: None. None also when the row moved
    between the write and the re-read; the caller retries the write (and, for
    a reaped run, takes the reopen path)."""
    if stored.get("agent_sub") != agent_sub:
        raise NotFound(RUN_NOT_FOUND)
    if int(stored["seq"]) >= seq:
        return WriteResult(run_id=run_id, seq=int(stored["seq"]),
                           status=stored["status"], applied=False, created=False)
    if is_terminal(stored["status"]) and stored.get("source") != SOURCE_REAPED:
        raise RunFrozen(run_id)
    return None


#: Fixed 404 text: names nothing, echoes nothing.
RUN_NOT_FOUND = "Agent run not found."
#: Attempts at the write/re-read loop before a 503 (only a racer that keeps
#: advancing the same run between our write and our re-read can use them).
WRITE_ATTEMPTS = 4


#: The keys of ``get_agent_run``'s dict, identical on both backends.
READ_FIELDS = ("run_id",) + IMMUTABLE + MUTABLE


def canonical_json(v):
    """The stored text of a JSON field on DynamoDB (Postgres stores JSONB):
    sorted keys, no whitespace, so both backends hold the same document and
    integers round-trip exactly."""
    import json
    return None if v is None else json.dumps(v, sort_keys=True, separators=(",", ":"))


#: The ONLY fields a summary run read keeps (CCPLUGIN-13; performance gate: on
#: DynamoDB the parse cost scales with the attribute count, 27 -> 11 attributes
#: is ~2.4x cheaper per item). ``telemetry._Acc``/``_keys``/``_run_costs`` read
#: nothing else; a new field they read must be added here.
SUMMARY_READ = ("run_id", "task_id", "started_at", "agent_label", "wall_seconds",
                "active_seconds", "human_wait_seconds", "usage", "human", "errors")
#: ...expressed as what the read leaves out (``iter_agent_runs(omit=...)``).
SUMMARY_OMIT = tuple(f for f in READ_FIELDS if f not in SUMMARY_READ)
#: The fields a LIST run read leaves out (CCPLUGIN-12): a list row never shows
#: them (the detail view reads the whole run by key).
LIST_OMIT = ("events", "producer")
#: Wall-clock budget of one agent-run READ request (list, detail, summary,
#: ack): under the 15 s Lambda timeout, so a throttled read is a retryable 503
#: ``deadline``, never an API Gateway 5xx. Checked before every storage call
#: (``check_deadline``), as the batch write does.
READ_DEADLINE_S = 10.0
#: Most seconds one read may sleep backing off throttled BatchGetItem keys.
READ_SLEEP_BUDGET_S = 3.0


def too_many_runs(cap: int):
    """The 422 ``too_many_runs`` of a read past ``cap`` index entries."""
    from .errors import RunReadTooLarge
    return RunReadTooLarge(
        f"This would read more than {cap} agent runs. Narrow the from/to range "
        "(or add a task filter).")


_TS_FIELDS = ("started_at", "first_received_at", "last_received_at", "ended_at",
              "last_activity_at")


def read_view(row: dict) -> dict:
    """The one shape ``get_agent_run`` returns on both backends: every
    ``READ_FIELDS`` key, timestamps aware UTC, ints as ints, booleans as
    booleans (a missing flag is False)."""
    out = {f: row.get(f) for f in READ_FIELDS}
    for f in _TS_FIELDS:
        out[f] = _utc(out[f])
    for f in ("seq", "wall_seconds", "active_seconds", "human_wait_seconds"):
        if out[f] is not None:
            out[f] = int(out[f])
    for f in ("task_missing", "parent_missing"):
        out[f] = bool(out[f])
    return out


# --------------------------------------------------------------------------- #
# The batch deadline, checked before EVERY storage call (DECISIONS.md, TELEM-1
# "Deploy prerequisite"): the batch route sets it on ``flask.g``; outside a
# request, or on the single-run route, there is none.
# --------------------------------------------------------------------------- #
def set_deadline(monotonic_at: float | None) -> None:
    from flask import g
    g.agent_run_deadline = monotonic_at


def current_deadline() -> float | None:
    """The request's run deadline (``time.monotonic`` seconds), or None."""
    from flask import g, has_app_context
    if not has_app_context():
        return None
    return getattr(g, "agent_run_deadline", None)


def check_deadline() -> None:
    """Raise ``DeadlineExceeded`` (a ``BackendUnavailable``: retryable, 503) if
    the request's batch deadline has passed. Called by both adapters before
    each storage call of a run write."""
    import time
    from flask import g, has_app_context
    if not has_app_context():
        return
    at = getattr(g, "agent_run_deadline", None)
    if at is not None and time.monotonic() >= at:
        raise DeadlineExceeded("agent-run batch deadline reached")


# --------------------------------------------------------------------------- #
# TELEM-3: the reaper. A run is reaped when its server-owned last_received_at is
# older than the TTL: closed as ``aborted`` with ``source=reaped`` (a SOFT
# freeze: a later higher-seq post from its owner reopens it). A reaped run is
# ALWAYS terminal (Postgres CHECK ``ck_agent_runs_reaped_closed``; DynamoDB by
# the reaper's own write).
# --------------------------------------------------------------------------- #
REAP_TTL_HOURS = 12
REAP_STATUS = "aborted"


def reap_end(started_at, last_activity_at, last_received_at):
    """The ``ended_at`` a reaped run gets: its last activity (or, failing that,
    the last post's receive time), never before ``started_at``. Postgres
    computes the same with GREATEST(started_at, COALESCE(...))."""
    return max(_utc(started_at), _utc(last_activity_at or last_received_at))
