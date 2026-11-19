"""The status-interval WRITER contract (STATUSLOG-2 / STATUSLOG-8), shared by
both adapters so the rules have exactly one implementation.

Every path that changes a task's ``status`` calls ``transition()`` with the
state it read UNDER ITS GUARD (the Postgres row lock, or the DynamoDB strong
read whose ``version`` the write is conditioned on) and writes what it returns
in the SAME transaction / ``TransactWriteItems`` as the status change:

* ``None`` -- the status did not change. Write no interval and leave the
  clock alone (a PATCH of other fields, a reclaim, a release with
  ``reset_to`` equal to the current status, a re-supersede).
* otherwise a ``ClockUpdate``: the task's new clock fields and, when the clock
  was tracking the status being left, ONE closed interval.

The rules (DECISIONS.md STATUSLOG-1 / STATUSLOG-2):

* **One clock.** ``now`` is taken once, from the server, by the caller, and is
  both the interval's ``left_at`` and the next interval's ``entered_at``.
* **Clamp.** ``left_at = max(now, status_entered_at)``. Another server's clock
  may be ahead of ours; without the clamp the Postgres
  ``CHECK (left_at >= entered_at)`` would fail the whole status change on
  Postgres only. The next clock starts at the clamped value, so intervals stay
  contiguous and never overlap. Each clamp is logged as a metric line.
* **Close only what the clock is timing.** An interval is written only when
  ``status_entered_status == status``. A task that predates STATUSLOG-2 has no
  clock; a task whose status changed without the clock being maintained (an
  import, an older Lambda after a rollback) has a mismatched one. Either way
  no interval is written -- the time cannot be attributed -- and the clock is
  restarted for the new status. A mismatch is logged as a metric line.
* ``task_version`` is the version BEFORE the transition (the interval's
  identity; ``UNIQUE(task_id, task_version)`` on Postgres, the SK's last
  segment on DynamoDB). ``status_seconds`` is an integer map of cumulative
  CLOSED seconds per status, whole seconds, floored, rewritten whole.
* **Actor** is the VERIFIED caller (``current_identity()``, populated only from
  a validated JWT) or ``None``; never a request-body value. ``actor_label`` is a
  display label only: the verified username, else the agent slug the path
  already acts for (claim, complete), else ``None``.
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from ..models import TaskStatus
from .dto import StatusIntervalDTO

_log = logging.getLogger(__name__)

#: Longest actor label stored (a display label, never an identity).
_LABEL_MAX = 256


@dataclass(frozen=True)
class ClockUpdate:
    """What a status change writes: the task's new clock fields, plus the
    closed interval when there is one."""
    status_entered_at: datetime
    status_entered_status: TaskStatus
    status_seconds: dict | None
    interval: StatusIntervalDTO | None


def is_trackable(task_pubid) -> bool:
    """True when the task's public id is a canonical lowercase uuid, which the
    interval keys require (``keys._require_uuid``). Postgres stores a UUID
    column, so this is always true there; on DynamoDB a task imported before
    STATUSLOG-5 may carry a verbatim id. Such a task gets no clock at all
    rather than a 500 on every status change."""
    try:
        return str(uuid.UUID(str(task_pubid))) == task_pubid
    except (ValueError, AttributeError, TypeError):
        return False


def current_actor(label_hint: str | None = None) -> tuple[str | None, str | None]:
    """``(actor_sub, actor_label)`` for the current request.

    ``actor_sub`` comes ONLY from the verified token (``g.cognito_claims``,
    set by the JWT validator); there is no parameter through which a caller
    can supply one. Outside a request (CLI, tests without auth) both come back
    from ``label_hint`` alone: ``(None, label_hint)``."""
    sub = username = None
    try:
        from flask import has_request_context
        if has_request_context():
            from ..helpers import current_identity
            ident = current_identity() or {}
            sub, username = ident.get("sub"), ident.get("username")
    except RuntimeError:  # pragma: no cover - no app context
        pass
    label = username or label_hint
    return (str(sub) if sub else None,
            str(label)[:_LABEL_MAX] if label else None)


def opened(status, now: datetime) -> ClockUpdate:
    """The clock of a task CREATED in ``status`` at ``now``: an open interval
    and no closed time yet. Creation closes nothing, so it writes no interval."""
    return ClockUpdate(status_entered_at=now,
                       status_entered_status=TaskStatus(status),
                       status_seconds={}, interval=None)


def _metric(event: str, **fields) -> None:
    """One JSON line per clock anomaly (the ``lock_event`` convention in
    ``locks.log_lock_event``): alert on the ``status_clock_event`` FIELD."""
    record = {"status_clock_event": event}
    record.update({k: v for k, v in fields.items() if v is not None})
    _log.warning("%s", json.dumps(record, default=str))


def _parse_clock(entered_at, entered_status, seconds):
    """Validate a stored clock: an AWARE datetime (or ISO string), a known
    status, an integer map. Raises ValueError/TypeError on anything else."""
    if isinstance(entered_at, str):
        entered_at = datetime.fromisoformat(entered_at)
    if entered_at is not None:
        if not isinstance(entered_at, datetime) or entered_at.tzinfo is None:
            raise ValueError("status_entered_at must be an aware datetime")
    ent_status = TaskStatus(entered_status) if entered_status else None
    if seconds is not None:
        if not isinstance(seconds, dict):
            raise TypeError("status_seconds must be a map")
        seconds = {TaskStatus(k).value: int(v) for k, v in seconds.items()}
    return entered_at, ent_status, seconds


def transition(*, project: str, task_pubid: str, epic_key: str | None,
               from_status, to_status, task_version: int,
               entered_at: datetime | None, entered_status,
               seconds: dict | None, now: datetime, source: str,
               actor: tuple[str | None, str | None]) -> ClockUpdate | None:
    """Apply the writer contract to one status change. See the module doc.

    ``to_status`` is ``None`` for a DELETE: the open interval is closed and
    there is no next clock (the returned clock fields are then meaningless
    and the caller drops them)."""
    frm = TaskStatus(from_status)
    to = TaskStatus(to_status) if to_status is not None else None
    if to is not None and frm == to:
        return None
    if not is_trackable(task_pubid):
        return None
    try:
        entered_at, ent_status, secs = _parse_clock(entered_at, entered_status,
                                                    seconds)
    except (ValueError, TypeError, AttributeError) as exc:
        # Degrade, never fail: a clock this code cannot read (a hand edit, a
        # restore tool, a future enum rename) must not 500 the status change
        # -- on DynamoDB a poisoned head todo candidate would otherwise 500
        # claim-next for the whole project. Treat it as no clock and restart.
        _metric("corrupt", project=project, task=task_pubid, source=source,
                error=type(exc).__name__)
        entered_at, ent_status, secs = None, None, None
    interval = None
    start = now
    if entered_at is not None and ent_status == frm:
        left = now
        if entered_at > now:
            left = entered_at
            _metric("clamp", project=project, task=task_pubid, source=source,
                    skew_ms=int((entered_at - now).total_seconds() * 1000))
        start = left
        interval = StatusIntervalDTO(
            task_pubid=task_pubid, epic_key=epic_key, status=frm,
            entered_at=entered_at, left_at=left, to_status=to,
            actor_sub=actor[0], actor_label=actor[1], source=source,
            task_version=int(task_version))
        secs = dict(secs or {})
        secs[frm.value] = secs.get(frm.value, 0) + int(
            (left - entered_at).total_seconds())
    elif entered_at is not None:
        # The clock is timing a status the task is no longer in.
        _metric("mismatch", project=project, task=task_pubid, source=source,
                status=frm.value,
                clock_status=ent_status.value if ent_status else None)
    if to is None:
        return ClockUpdate(status_entered_at=start, status_entered_status=frm,
                           status_seconds=secs, interval=interval)
    return ClockUpdate(status_entered_at=start, status_entered_status=to,
                       status_seconds=secs if secs is not None else {},
                       interval=interval)


def read_clock(status, entered_at, entered_status,
               seconds) -> tuple[datetime | None, dict | None]:
    """The READ side (STATUSLOG-3): ``(status_entered_at, status_seconds)`` as a
    task response shows them, from the three stored clock fields. Both adapters
    build their ``TaskDTO`` through this, so the rule has one implementation.

    * ``status_entered_at`` (aware UTC) is shown only when the clock is timing
      the task's CURRENT status (``status_entered_status == status``). A
      mismatched clock (a status written without the clock, e.g. by an older
      Lambda after a rollback; an import restarts the clock) is timing a
      status the task has left, so it reads as ``None``, not a wrong answer.
    * ``status_seconds`` is the stored map of cumulative CLOSED whole seconds per
      status (each interval floored, then summed), or ``None`` when no clock was
      ever written. The open interval is not in it.
    * A clock this code cannot parse degrades to ``(None, None)``, never a 500:
      the same "degrade, never fail" rule ``transition`` applies."""
    # Runs on EVERY task response (list pages included), so nothing a stored
    # value can hold may escape: ArithmeticError covers OverflowError (a
    # year-1/9999 offset in astimezone, int(inf) from a JSONB 1e400) and
    # decimal.InvalidOperation (a huge DynamoDB number). Callers pass RAW
    # stored values; conversion happens in here, inside the guard.
    try:
        at, ent, secs = _parse_clock(entered_at, entered_status, seconds)
        current = TaskStatus(status)
        if at is None or ent != current:
            return None, secs
        return at.astimezone(timezone.utc), secs
    except (ValueError, TypeError, AttributeError, ArithmeticError):
        return None, None


def reset(status, now: datetime) -> ClockUpdate:
    """IMPORT: the status was replaced wholesale (a restore/sync transport, not
    a transition; DECISIONS.md STATUSLOG-7), so restart the clock for the new
    status and write no interval. Cumulative closed time is kept by the
    caller (it is still true history)."""
    return ClockUpdate(status_entered_at=now,
                       status_entered_status=TaskStatus(status),
                       status_seconds=None, interval=None)
