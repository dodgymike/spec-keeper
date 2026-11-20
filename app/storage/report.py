"""Report aggregation tuples (BILLING-4): the rules both adapters share.

Each adapter's ``report_tuples`` does ONLY the bounded range reads and hands
plain source records to ``build``; clipping, the running-timer cap, the
open-interval rule, attribution (epic and client overrides), the sort order and
the read bound all live here, so Postgres and DynamoDB return identical lists
by construction. Money is not here: rates and rounding are BILLING-2/3/5, run
once over these tuples in shared service code (``BOARDS_DEEPDIVE.md`` §8.2).

The reads (contract: the "report tuples" block in ``app/storage/base.py``):

* **Time entries** that STARTED in ``[start - entry_lookback(), end)``
  (Postgres ``ix_time_entries_project_started``; DynamoDB GSI4 ``#FEED#TE``, or
  GSI2 ``#TUSER#`` for one person). An entry that started earlier than the
  lookback and ran into the range is NOT seen: a running timer is capped at
  ``TIMER_MAX_HOURS`` so it always falls inside the lookback, but a hand-entered
  span longer than the lookback is undercounted (a known limit; see
  ``entry_lookback``).
* **Closed status intervals** with ``left_at >= start`` (Postgres
  ``ix_status_intervals_project_left``; DynamoDB one ``SK BETWEEN`` on
  ``STINT#``). There is no maximum interval length, so the upper bound is the
  end of the collection, as in ``list_status_intervals``.
* **Task items** for the open interval and for attribution (Postgres one
  select of a few columns; DynamoDB one GSI1 status-partition Query per
  status, which reads task items only, never notes or commits).
* **Epics** and the project, for the client overrides.

Never a Scan. Every source row read counts toward ``MAX_SOURCE_ITEMS``; past it
the read stops and ``ReportTooLarge`` (422) is raised, never a partial result.
Both backends count the same read set (the ranges above, before the overlap
filter), so the threshold is the same on both.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable, NamedTuple

from . import timers as T
from .dto import ReportTupleDTO
from .errors import InvalidInput, ReportTooLarge

KIND_TRACKED = "tracked"
KIND_STATUS = "status"
KINDS = frozenset({KIND_TRACKED, KIND_STATUS})

#: Longest report range (BOARDS_DEEPDIVE.md §8.2: span <= 366 days).
MAX_SPAN = timedelta(days=366)

#: Most source rows (entries + intervals + tasks) one report read may touch.
#: Sized for the 512 MB / 15 s API Lambda, not for the HTTP response (BILLING-5
#: bounds its own rows): ~50k projected items is a few MB of DynamoDB reads and
#: well under a second of parsing. Raised as ``ReportTooLarge``, never truncated.
MAX_SOURCE_ITEMS = 50_000

#: Floor of the entry lookback; see ``entry_lookback``.
MIN_ENTRY_LOOKBACK = timedelta(days=7)

_SECOND = timedelta(seconds=1)


class EntrySrc(NamedTuple):
    """A time entry as read (NOT capped)."""
    task_pubid: str
    principal_sub: str
    started_at: datetime
    ended_at: datetime | None


class IntervalSrc(NamedTuple):
    """A closed status interval as read."""
    task_pubid: str
    epic_key: str | None
    status: str
    entered_at: datetime
    left_at: datetime


class TaskSrc(NamedTuple):
    """A task as read. ``open_since`` is ``status_clock.read_clock``'s
    ``status_entered_at`` (``None`` when there is no clock for the current
    status, so no open interval)."""
    task_pubid: str
    epic_key: str | None
    client_id: str | None
    status: str
    open_since: datetime | None


def entry_lookback() -> timedelta:
    """How far before ``start`` entries are read: the running-timer cap
    (``TIMER_MAX_HOURS``), but never less than ``MIN_ENTRY_LOOKBACK``."""
    return max(T.timer_max(), MIN_ENTRY_LOOKBACK)


def _aware(v, field: str) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None:
        raise InvalidInput(f"{field} must be a time with a time zone.")
    return v.astimezone(timezone.utc)


def check_range(start, end) -> tuple[datetime, datetime]:
    """The report range ``[start, end)``: both required and aware, ``end`` after
    ``start``, at most ``MAX_SPAN``. 422 otherwise."""
    if start is None or end is None:
        raise InvalidInput("A report needs both start and end.")
    s, e = _aware(start, "start"), _aware(end, "end")
    if e <= s:
        raise InvalidInput("end must be after start.")
    if e - s > MAX_SPAN:
        raise InvalidInput("A report range may span at most 366 days.")
    return s, e


def check_include(include) -> frozenset:
    inc = frozenset(include if include is not None else KINDS)
    if not inc or not inc <= KINDS:
        raise InvalidInput("include must be a non-empty subset of "
                           "tracked, status.")
    return inc


class Budget:
    """The shared source-row bound. ``take(n)`` after each read; an adapter
    asks ``remaining`` for its per-read limit (reading at most one more row
    than that is how it detects the overflow)."""

    def __init__(self, cap: int | None = None):
        self.cap = MAX_SOURCE_ITEMS if cap is None else cap
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(self.cap - self.used, 0)

    def take(self, n: int) -> None:
        self.used += n
        if self.used > self.cap:
            raise ReportTooLarge(
                "This report would read more than "
                f"{self.cap} time entries, status intervals and tasks; "
                "narrow the date range.")


def _clip(a: datetime, b: datetime, start: datetime,
          end: datetime) -> tuple[datetime, datetime, int] | None:
    lo, hi = max(a, start), min(b, end)
    if hi <= lo:
        return None
    secs = (hi - lo) // _SECOND
    if secs <= 0:
        return None
    return lo, hi, secs


def build(slug: str, *, project_client_id: str | None,
          epic_clients: dict, tasks: Iterable[TaskSrc],
          entries: Iterable[EntrySrc], intervals: Iterable[IntervalSrc],
          start: datetime, end: datetime, now: datetime,
          include: frozenset) -> list[ReportTupleDTO]:
    """The tuples for one project, sorted by ``(kind, start, end, task_pubid,
    principal_sub, status)``. ``start``/``end``/``now`` are aware UTC."""
    by_task = {t.task_pubid: t for t in tasks}
    out: list[ReportTupleDTO] = []

    def emit(kind, task_pubid, snapshot_epic, principal, status, a, b, is_open):
        c = _clip(a, b, start, end)
        if c is None:
            return
        t = by_task.get(task_pubid)
        epic_key = t.epic_key if t is not None else snapshot_epic
        out.append(ReportTupleDTO(
            project=slug, kind=kind, task_pubid=task_pubid, epic_key=epic_key,
            principal_sub=principal, status=status,
            start=c[0], end=c[1], seconds=c[2], open=is_open,
            task_client_id=t.client_id if t is not None else None,
            epic_client_id=epic_clients.get(epic_key) if epic_key else None,
            project_client_id=project_client_id))

    if KIND_TRACKED in include:
        for e in entries:
            if e.ended_at is not None:
                emit(KIND_TRACKED, e.task_pubid, None, e.principal_sub, None,
                     e.started_at, e.ended_at, False)
            else:
                stop, is_cap = T.close_at(e.started_at, now)
                emit(KIND_TRACKED, e.task_pubid, None, e.principal_sub, None,
                     e.started_at, stop, not is_cap)
    if KIND_STATUS in include:
        for iv in intervals:
            emit(KIND_STATUS, iv.task_pubid, iv.epic_key, None, iv.status,
                 iv.entered_at, iv.left_at, False)
        for t in by_task.values():
            if t.open_since is not None:
                emit(KIND_STATUS, t.task_pubid, t.epic_key, None, t.status,
                     t.open_since, now, True)
    out.sort(key=lambda r: (r.kind, r.start, r.end, r.task_pubid,
                            r.principal_sub or "", r.status or ""))
    return out


#: Fields ``totals`` may group by.
GROUP_FIELDS = frozenset({"project", "client", "epic", "task", "principal",
                          "kind", "status"})


def totals(tuples: Iterable[ReportTupleDTO], by) -> dict[tuple, int]:
    """Sum ``seconds`` grouped by ``by`` (a sequence of ``GROUP_FIELDS``;
    ``client`` is the effective client). Exact integer sums; the one grouping
    both backends' tuples go through."""
    by = tuple(by)
    bad = set(by) - GROUP_FIELDS
    if bad:
        raise InvalidInput(f"Unknown report grouping: {', '.join(sorted(bad))}.")
    get = {
        "project": lambda r: r.project, "client": lambda r: r.effective_client_id,
        "epic": lambda r: r.epic_key, "task": lambda r: r.task_pubid,
        "principal": lambda r: r.principal_sub, "kind": lambda r: r.kind,
        "status": lambda r: r.status,
    }
    out: dict[tuple, int] = {}
    for r in tuples:
        k = tuple(get[f](r) for f in by)
        out[k] = out.get(k, 0) + r.seconds
    return out
