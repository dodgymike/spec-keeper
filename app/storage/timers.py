"""Time entries and running timers (TIME-3): the rules both adapters share, so
each has exactly one implementation. The contract is the "time entries and
running timers" block in ``app/storage/base.py``; read it first.

What lives here, and why it is shared:

* **Guards** (task 7827c32d). ``require_slug`` refuses every time-entry read
  and write on a project whose slug does not match the create-time pattern
  (``schemas.PROJECT_SLUG_RE``). DynamoDB composes ``P#<slug>#TUSER#<sub>``, so
  a legacy slug with ``#`` (``a#OWN#q``) can make one project's GSI partition
  equal another's; slug creation refuses ``#`` now, but ``copy_backend`` and
  import can still bring such a slug back, so the guard sits at the storage
  layer and holds on Postgres too (parity). ``require_principal`` accepts only
  a canonical lowercase uuid (every Cognito ``sub`` is one), on top of
  ``keys.require_principal_sub``: the caller passes the VERIFIED sub; this is
  the backstop that keeps a free-text principal out of a key.
* **Human vs agent** (H10). ``start_timer`` takes an explicit ``actor_kind``
  and refuses anything but ``ACTOR_HUMAN`` with ``NotPermitted``. The storage
  layer never guesses: deciding who is human is the HTTP layer's job, from an
  explicit marker (BOARDS_DEEPDIVE.md §7.4 open point).
* **Clock and cap** (H10). ``close_at`` is the one place that decides when a
  running entry ends: ``max(now, started_at)``, or ``started_at + cap`` with
  ``source="cap"`` once it has run longer than ``TIMER_MAX_HOURS``. Reads use
  ``capped`` so reports show the same end.
* **Automatic start/stop** (TIME-5, H10). ``status_effect`` decides what a
  status change does to timers and ``auto_starter`` who (if anyone) it starts
  one for; both adapters run the result inside the status transaction.
* **Edits** (Q2 and the contract's EDITS rule): ``plan_update`` validates a
  PATCH against the entry as read, and ``check_manual_times`` validates a
  hand-entered span. Both refuse a finished span longer than
  ``MAX_ENTRY_SPAN`` (the report lookback floor, task 0a1b557d).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from . import keys as K
from .errors import Conflict, InvalidInput, NotPermitted

#: Who is acting. Only a human may start a timer (H10).
ACTOR_HUMAN = "human"
ACTOR_AGENT = "agent"
ACTOR_KINDS = (ACTOR_HUMAN, ACTOR_AGENT)

#: Default forgotten-timer cap in hours (H10). ``TIMER_MAX_HOURS`` overrides it.
DEFAULT_TIMER_MAX_HOURS = 12

#: How far into the future a hand-entered time may be (server clock skew).
FUTURE_TOLERANCE = timedelta(seconds=60)

#: Longest FINISHED span a create or an edit may write (task 0a1b557d). It is
#: the floor of the report entry lookback (``report.MIN_ENTRY_LOOKBACK`` is
#: this value): reports read entries by START time from ``start - lookback``,
#: so a longer finished entry that started before the lookback would be
#: silently undercounted. Not configurable on purpose: the lookback can only
#: be widened, never narrowed below it. A running entry is bounded by the
#: timer cap instead, and ``timer_max`` is clamped to this value, so every
#: stored span fits the lookback. Existing longer rows are not touched, and an
#: edit that leaves their times unchanged (a note) still passes.
MAX_ENTRY_SPAN = timedelta(days=7)
_SPAN_TEXT = (f"{MAX_ENTRY_SPAN.days} days" if MAX_ENTRY_SPAN % timedelta(days=1) == timedelta(0)
              else f"{MAX_ENTRY_SPAN / timedelta(hours=1):g} hours")

#: Fields a PATCH may set. ``task_pubid`` and ``principal_sub`` are refused
#: with ``Conflict`` (immutable); anything else is a 422.
PATCHABLE = frozenset({"started_at", "ended_at", "note", "principal_label"})
#: ``invoiced_at`` is NOT patchable: it is an irreversible lock (Q2) that only
#: the invoicing work (not built) will set, through its own path.
IMMUTABLE = frozenset({"task_pubid", "principal_sub", "project", "public_id",
                       "source", "version", "created_at", "updated_at"})

#: Bounded re-read-and-retry of a start (and the other timer writes) that lost
#: a race the caller did not cause, on BOTH backends (parity): each round at
#: least one racer commits, so this settles TIMER_MAX_RUNNERS_PER_TASK + 1
#: people starting on one task, or a burst of one person's switches.
START_ATTEMPTS = 16

#: Idempotency endpoint prefix for ``start_timer``.
START_ENDPOINT = "timer-start"

_log = logging.getLogger(__name__)

_NOTE_MAX = 4000
_LABEL_MAX = 256


def timer_max() -> timedelta:
    """The forgotten-timer cap. Read on every call so a deployment (and a test)
    can change it without a restart; a bad value falls back to the default
    rather than disabling the cap."""
    raw = os.environ.get("TIMER_MAX_HOURS", "")
    try:
        hours = float(raw) if raw else DEFAULT_TIMER_MAX_HOURS
    except ValueError:
        hours = DEFAULT_TIMER_MAX_HOURS
    if not hours > 0:
        hours = DEFAULT_TIMER_MAX_HOURS
    cap = timedelta(hours=hours)
    if cap > MAX_ENTRY_SPAN:
        # Never above the finished-span cap (task 0a1b557d): a stop or the cap
        # would otherwise store an entry longer than the report lookback,
        # undercounted once the setting is lowered again.
        _log.warning("%s", json.dumps({"timer_event": "timer_max_clamped",
                                       "configured_hours": hours,
                                       "max_hours": MAX_ENTRY_SPAN / timedelta(hours=1)}))
        cap = MAX_ENTRY_SPAN
    return cap


def now() -> datetime:
    """The server clock (aware UTC). The only clock time entries use."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# guards
# --------------------------------------------------------------------------- #
def require_slug(slug: str) -> str:
    """Refuse a non-conforming project slug with a 422 (task 7827c32d)."""
    from ..schemas import PROJECT_SLUG_MESSAGE, PROJECT_SLUG_RE
    if not isinstance(slug, str) or not re.match(PROJECT_SLUG_RE, slug):
        raise InvalidInput(PROJECT_SLUG_MESSAGE)
    return slug


def require_principal(sub) -> str:
    """The principal is the verified Cognito ``sub``: a canonical lowercase
    uuid. Anything else is a 422, never a key."""
    try:
        ok = isinstance(sub, str) and str(uuid.UUID(sub)) == sub
    except (ValueError, AttributeError, TypeError):
        ok = False
    if not ok:
        raise InvalidInput("principal_sub must be the verified user id "
                           "(a canonical lowercase uuid).")
    return K.require_principal_sub(sub)


def require_entry_id(entry_id) -> str | None:
    """A canonical entry id, or ``None`` for anything else (the caller answers
    404: an id that cannot exist does not exist)."""
    try:
        if isinstance(entry_id, str) and str(uuid.UUID(entry_id)) == entry_id:
            return entry_id
    except (ValueError, AttributeError, TypeError):
        pass
    return None


def require_human(actor_kind) -> None:
    """H10: agents never start timers. Fail closed on anything not explicitly
    human, including a missing or unknown kind."""
    if actor_kind != ACTOR_HUMAN:
        raise NotPermitted("Only a person can start a timer; agents never do.")


def clean_label(label) -> str | None:
    if label is None:
        return None
    return str(label)[:_LABEL_MAX] or None


def start_idem_endpoint(sub: str, task_pubid: str) -> str:
    """The idempotency endpoint for a start, scoped by principal AND task (the
    lock pattern, ``locks.acquire_idem_endpoint``): one key reused by another
    person, or for another task, misses the stored record and takes the real
    write. Hashed so it is a fixed 76 characters on both backends."""
    digest = hashlib.sha256(f"{sub}\x00{task_pubid}".encode("utf-8")).hexdigest()
    return f"{START_ENDPOINT}:{digest}"


# --------------------------------------------------------------------------- #
# clock and cap
# --------------------------------------------------------------------------- #
def aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise InvalidInput("Times must carry a time zone.")
    return dt.astimezone(timezone.utc)


def close_at(started_at: datetime, at: datetime) -> tuple[datetime, bool]:
    """When a running entry that started at ``started_at`` ends if stopped at
    ``at``, and whether that end is the cap. Never before it started."""
    cap_end = started_at + timer_max()
    if at >= cap_end:
        return cap_end, True
    return max(at, started_at), False


def capped(dto, at: datetime | None = None):
    """A read view of an entry: a running entry past the cap is shown ended at
    the cap, ``source="cap"`` (reports apply the cap on read). Stored rows are
    not changed here; the next start, a stop or ``reap-timers`` closes them."""
    if dto.ended_at is not None:
        return dto
    end, is_cap = close_at(dto.started_at, at or now())
    if not is_cap:
        return dto
    return replace(dto, ended_at=end, source="cap")


def is_past_cap(started_at: datetime, at: datetime) -> bool:
    return at >= started_at + timer_max()


# --------------------------------------------------------------------------- #
# edits
# --------------------------------------------------------------------------- #
def _as_time(v, field: str) -> datetime:
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            raise InvalidInput(f"{field} must be an ISO-8601 time.") from None
    if not isinstance(v, datetime):
        raise InvalidInput(f"{field} must be an ISO-8601 time.")
    return aware(v)


def check_span(started: datetime, ended: datetime) -> None:
    """A finished span may be at most ``MAX_ENTRY_SPAN`` (422 otherwise)."""
    if ended - started > MAX_ENTRY_SPAN:
        raise InvalidInput(f"A time entry may span at most {_SPAN_TEXT}; enter "
                           "a longer span as several entries.")


def check_manual_times(started_at, ended_at, at: datetime) -> tuple[datetime, datetime]:
    """A hand-entered FINISHED span: both times aware, ``ended_at >= started_at``,
    neither beyond ``now + FUTURE_TOLERANCE``, at most ``MAX_ENTRY_SPAN`` long
    (422 otherwise)."""
    if ended_at is None:
        raise InvalidInput("A time entry entered by hand must have ended_at; "
                           "only a timer start creates a running entry.")
    s = _as_time(started_at, "started_at")
    e = _as_time(ended_at, "ended_at")
    if e < s:
        raise InvalidInput("ended_at must not be before started_at.")
    if e > at + FUTURE_TOLERANCE:
        raise InvalidInput("ended_at must not be in the future.")
    check_span(s, e)
    return s, e


def clean_note(note) -> str | None:
    if note is None:
        return None
    if not isinstance(note, str):
        raise InvalidInput("note must be text.")
    if len(note) > _NOTE_MAX:
        raise InvalidInput(f"note must be at most {_NOTE_MAX} characters.")
    return note


def plan_update(entry, patch: dict, at: datetime) -> dict:
    """Validate ``patch`` against ``entry`` (a ``TimeEntryDTO`` as read, NOT
    capped) and return the column changes. Raises ``Conflict`` for a locked
    entry, a reopen or close, or a move of task or principal; ``InvalidInput``
    for bad values."""
    if entry.invoiced_at is not None:
        raise Conflict("This time entry has been invoiced and is locked.")
    bad = set(patch) - PATCHABLE - IMMUTABLE
    if bad:
        raise InvalidInput(f"Unknown time-entry field(s): {', '.join(sorted(bad))}.")
    for f in sorted(set(patch) & IMMUTABLE):
        current = getattr(entry, f, None)
        if f == "project":
            continue  # the project is the URL's; a body value is ignored
        if patch[f] != current:
            raise Conflict(f"{f} of a time entry cannot be changed.")
    out: dict = {}
    running = entry.ended_at is None
    if "ended_at" in patch:
        if (patch["ended_at"] is None) != running:
            raise Conflict("Editing cannot start or stop a timer; use start "
                           "and stop.")
    started = entry.started_at
    if "started_at" in patch:
        started = _as_time(patch["started_at"], "started_at")
        if started > at + FUTURE_TOLERANCE:
            raise InvalidInput("started_at must not be in the future.")
        out["started_at"] = started
    if not running:
        ended = entry.ended_at
        if patch.get("ended_at") is not None:
            ended = _as_time(patch["ended_at"], "ended_at")
            if ended > at + FUTURE_TOLERANCE:
                raise InvalidInput("ended_at must not be in the future.")
            out["ended_at"] = ended
        if ended < started:
            raise InvalidInput("ended_at must not be before started_at.")
        if started != entry.started_at or ended != entry.ended_at:
            check_span(started, ended)  # only when a time actually changes
    if "note" in patch:
        out["note"] = clean_note(patch["note"])
    if "principal_label" in patch:
        out["principal_label"] = clean_label(patch["principal_label"])
    return out


# --------------------------------------------------------------------------- #
# automatic start/stop on a status change (TIME-5, decision H10)
# --------------------------------------------------------------------------- #
#: ``source`` of an entry started by a status change.
AUTO_SOURCE = "auto"

_IN_PROGRESS = "in_progress"
_TERMINAL = ("done", "superseded", "cancelled")


def _status_value(status) -> str | None:
    if status is None:
        return None
    return getattr(status, "value", status)


def status_effect(from_status, to_status) -> tuple[bool, bool]:
    """``(stop, start)`` for a status change, on BOTH backends (H10).

    * STOP every running timer on the task when it leaves ``in_progress``, or
      when it becomes finished (``done``/``superseded``/``cancelled``) from any
      status: a finished task can never be timed (start refuses it), so a timer
      started by hand on a ``todo`` task stops when that task is completed.
    * START the mover's timer when the task moves INTO ``in_progress`` from any
      other status (and only then: a reclaim or a no-op PATCH starts nothing).
      Whether the mover is a person is ``auto_starter``'s question.
    * No status change (``from == to``): nothing. ``to_status=None`` (a delete)
      is not handled here: ``delete_task`` runs the stopper itself."""
    f, t = _status_value(from_status), _status_value(to_status)
    if t is None or f == t:
        return False, False
    stop = t != _IN_PROGRESS and (f == _IN_PROGRESS or t in _TERMINAL)
    start = t == _IN_PROGRESS
    return stop, start


def slug_ok(slug) -> bool:
    """A status change on a project whose slug fails the create-time pattern
    (task 7827c32d) touches no timers on either backend: no timer can be
    started there, and the status change itself must not start failing."""
    try:
        require_slug(slug)
    except InvalidInput:
        return False
    return True


def auto_start_skipped(reason: str, *, project: str, task_pubid: str) -> None:
    """A move into ``in_progress`` that started no timer although the mover is
    a person (the per-task runner cap). The status change still commits: a
    timer is never a reason to refuse a move. One JSON line, alert on the
    ``timer_event`` field (the ``status_clock_event`` convention)."""
    _log.warning("%s", json.dumps({"timer_event": "auto_start_skipped",
                                   "reason": reason, "project": project,
                                   "task": task_pubid}))


def auto_starter() -> tuple[str, str | None] | None:
    """``(principal_sub, principal_label)`` of the person whose timer a move
    into ``in_progress`` starts, or ``None`` (start nothing).

    Only a VERIFIED HUMAN starts a timer (H10; the marker is 53e2f746's
    ``caller_is_human``, which reads only the verified access token's
    ``cognito:groups``, never a body, header or ``owner`` slug). The sub comes
    from the same verified claims (``current_identity``) and must be a
    canonical lowercase uuid. So: an agent, a static ``API_KEYS`` caller, a
    local open-mode caller (no verified sub), a CLI or test call outside a
    request: ``None``. There is no parameter through which a caller can name
    the starter. Storage calls this during the request, after the blueprint's
    ``require_project_perm`` has run ``require_api_key`` (which sets the
    claims), as ``status_clock.current_actor`` does."""
    try:
        from flask import has_request_context
        if not has_request_context():
            return None
        from ..helpers import caller_is_human, current_identity
        if not caller_is_human():
            return None
        ident = current_identity() or {}
        sub = require_principal(ident.get("sub"))
    except (InvalidInput, ValueError, RuntimeError):
        return None
    return sub, clean_label(ident.get("username"))


# --------------------------------------------------------------------------- #
# the DynamoDB per-task running index (``TRUN#``) runner set
# --------------------------------------------------------------------------- #
def runner(sub: str, entry_id: str) -> str:
    return f"{sub}#{entry_id}"


def parse_runners(values) -> dict[str, str]:
    """``{entry_id: sub}`` from a ``TRUN#`` runner set; malformed members are
    ignored (they can never name a live entry)."""
    out: dict[str, str] = {}
    for v in values or ():
        sub, _, eid = str(v).rpartition("#")
        if not require_entry_id(eid):
            continue
        try:
            K.require_principal_sub(sub)  # a corrupt member never reaches a key
        except ValueError:
            continue
        out[eid] = sub
    return out
