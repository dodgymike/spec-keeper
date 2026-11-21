"""Report aggregation tuples (BILLING-4): the rules both adapters share.

Each adapter's ``report_tuples`` does ONLY the bounded range reads and hands
plain source records to ``build``; clipping, the running-timer cap, the
open-interval rule, the torn-read rule, attribution (epic and client
overrides), the sort order and the read bound all live here, so Postgres and
DynamoDB return identical lists by construction. Money is not here: rates and
rounding are BILLING-2/3/5, run once over these tuples in shared service code
(``BOARDS_DEEPDIVE.md`` §8.2).

The reads (contract: the "report tuples" block in ``app/storage/base.py``), in
this ORDER:

1. **Epics** and the project, for the client overrides and the set of epic
   keys that exist (a task's stored ``epic_key`` naming no epic is treated as
   no epic on both backends: DynamoDB's import can store one, Postgres cannot).
2. **Open-slice task items** (task 061273c8): every task in a NON-terminal
   status, which is what the open interval and the torn-read rule need
   (Postgres one select of a few columns, ``status IN`` the reported,
   non-terminal statuses; DynamoDB one GSI1 status-partition Query per non-terminal
   status, which reads task items only, never notes or commits). Skipped when
   ``include`` has no ``status``. Finished tasks are NOT read here: time in a
   terminal status (``done``, ``superseded``, ``cancelled``) is not reported
   at all (``TERMINAL_STATUSES``), so a finished task matters only for
   attributing time the entries and intervals name, and step 5 reads exactly
   those by key. A project's task read is now bounded by its OPEN work, not
   its history. On DynamoDB a task that has just moved into a terminal status
   can still be returned from its old partition by the lagging GSI1; the
   interval its move closed then trips the torn-read rule, so step 5 re-reads
   it by key (``by_key_reads``) and the current row wins.
3. **Time entries** that STARTED in ``[start - entry_lookback(), end)``
   (Postgres ``ix_time_entries_project_started``; DynamoDB GSI4 ``#FEED#TE``,
   or GSI2 ``#TUSER#`` for one person). An entry that started earlier than the
   lookback and ran into the range is NOT seen, so no entry may be longer
   than the lookback: a running timer is capped at ``TIMER_MAX_HOURS``, and a
   finished span is capped at ``timers.MAX_ENTRY_SPAN`` (= the
   ``MIN_ENTRY_LOOKBACK`` floor) by ``check_manual_times`` and ``plan_update``
   on both backends (task 0a1b557d), and ``timers.timer_max`` is clamped to
   that cap, so the lookback is always exactly 7 days. Remaining limit: a row
   stored longer before that cap (by hand, or stopped under a
   ``TIMER_MAX_HOURS`` above 168) or written outside the storage API is still
   undercounted.
4. **Closed status intervals** with ``left_at >= start AND entered_at < end``
   (Postgres ``ix_status_intervals_project_left``; DynamoDB one ``SK
   BETWEEN`` on ``STINT#`` to the end of the collection with ``ConsistentRead``
   and a ``FilterExpression`` on ``entered_at``). There is no maximum interval
   length, so ``left_at`` has no upper bound; the filter keeps an old, narrow
   report from parsing and counting every interval closed since.
5. **By key** (DynamoDB ``BatchGetItem`` with ``ConsistentRead``; Postgres
   one ``public_id IN`` select), the key set ``by_key_reads`` computes for
   both backends: every task an entry or a reported interval names that step
   2 did not return (finished tasks, a task mid-move on GSI1, one created
   after the task read, every task of a tracked-only report), so a live task
   is never mistaken for a deleted one; and every step-2 task that has moved
   since step 2 (a reported interval the torn-read rule would drop), so its
   closed interval is kept and its open slice starts where it really does.
   Known narrow gaps: these reads come AFTER the intervals, so a transition
   landing between steps 4 and 5 can leave one closed slice in neither place
   for that run; and a finished task reopened after step 2 (on DynamoDB, or
   whose reopen GSI1 has not indexed yet) with nothing in range naming it
   shows no open slice for that run. A re-run recovers both.
6. Tasks still missing are deleted: their **deleted-task records** are read
   by key (task faffc225; Postgres ``deleted_tasks``, one ``IN`` select;
   DynamoDB ``TGONE#<pubid>`` by ``BatchGetItem`` with ``ConsistentRead``).
   ``delete_task`` writes one in its transaction, carrying the task's epic and
   raw client override at the delete, so a deleted task's time keeps the
   cascade ``task ?? epic ?? project`` (the epic's CURRENT override, as for a
   live task) instead of falling back to the project's client. A task deleted
   before that record existed has none and still falls back. On DynamoDB steps
   5 and 6 are two reads, not one snapshot: a delete committing between them
   can leave its task in neither for that run, which then falls back the same
   way (a re-run recovers it). Postgres has no such window.

Never a Scan. Every row a bounded read returns counts toward the ``Budget``
(default ``MAX_SOURCE_ITEMS``): epics, tasks, entries and overlapping
intervals, plus tasks found by the step-5 re-read and records found by step 6.
Past it the read stops and ``ReportTooLarge`` (422) is raised, never a partial
result. Both backends count the same rows, except that DynamoDB also counts a
stranded or wrong-type item it then discards (after an interrupted
``delete_project``), and GSI1 lag can make its step 2 return a moving task
from two status partitions, or from one Postgres no longer reads (or not
yet from its new one): it can 422 one row earlier or later, never return a
different total.

Consistency. The reads have no shared snapshot (Postgres READ COMMITTED
statements; DynamoDB GSI reads are eventually consistent). The task read is
the snapshot: a closed interval whose ``task_version`` is ``>=`` the task's
read ``version`` AND which entered at or after the task's ``open_since`` was
written by a transition AFTER that read, and its time is already inside the
task's open slice, so ``build`` drops it rather than count it twice. Both
conditions are needed: a task deleted and re-created under its old public id
(an import) restarts at version 1, and its surviving history (entered before
the new clock) must still count. Open slices (``open=True``) are provisional
by definition: invoicing must price closed slices only, over a range that ends
at or before ``now`` (a finished entry may end up to 60 s in the future and is
cut at ``now``), and re-run, never trust one read of a moving board.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Iterable, NamedTuple

from ..models import TERMINAL_STATUSES as _TERMINAL
from ..models import TaskStatus as _TaskStatus
from . import timers as T
from .dto import ReportTupleDTO
from .errors import InvalidInput, ReportTooLarge

KIND_TRACKED = "tracked"
KIND_STATUS = "status"
KINDS = frozenset({KIND_TRACKED, KIND_STATUS})

#: Statuses whose time a report does NOT carry (task 061273c8): the terminal
#: ones. Time a task spends ``done``/``superseded``/``cancelled`` is
#: not work, and leaving it out of BOTH the open slice and the closed
#: intervals keeps a past range stable: otherwise reopening a task months
#: later would add its whole ``done`` interval to every re-run of that range.
TERMINAL_STATUSES = frozenset(s.value for s in _TERMINAL)
#: The statuses a status tuple can carry: every ``TaskStatus`` but the
#: terminal ones. An interval stored with any other value (only a DynamoDB
#: import could write one; Postgres has an enum) is not reported either.
REPORTED_STATUSES = frozenset(s.value for s in _TaskStatus) - TERMINAL_STATUSES

#: Longest report range (BOARDS_DEEPDIVE.md §8.2: span <= 366 days).
MAX_SPAN = timedelta(days=366)

#: Years a report range may fall in: keeps ``start - lookback`` from
#: overflowing and every ``keys.interval_ts`` at its fixed four-digit width.
MIN_YEAR, MAX_YEAR = 2000, 2999

#: Most source rows (epics + tasks + entries + intervals) one report may read.
#: Sized for the 512 MB / 15 s API Lambda (~0.29 vCPU), which is CPU-bound on
#: botocore's parse: ~214 us per projected item measured at that CPU share
#: (performance-reviewer, BILLING-4), so 20k items is ~4.4 s of parse plus
#: ~0.8 s of build, a worst-case Duration near 6 s. The BOARDS_DEEPDIVE.md §8.2
#: sketch's 200k is not reachable at 512 MB (~45 s). Raised as
#: ``ReportTooLarge``, never truncated. A cross-project report passes ONE
#: ``Budget`` to every project's call, so the bound is per request.
MAX_SOURCE_ITEMS = 20_000

#: Floor of the entry lookback; see ``entry_lookback``. It IS the longest
#: finished span a write may store (``timers.MAX_ENTRY_SPAN``), so the two
#: cannot drift apart.
MIN_ENTRY_LOOKBACK = T.MAX_ENTRY_SPAN

_SECOND = timedelta(seconds=1)

_log = logging.getLogger(__name__)


class EntrySrc(NamedTuple):
    """A time entry as read (NOT capped). ``entry_id`` dedupes an entry a GSI
    page walk returned twice (its ``started_at`` edited mid-read)."""
    entry_id: str
    task_pubid: str
    principal_sub: str
    started_at: datetime
    ended_at: datetime | None


class IntervalSrc(NamedTuple):
    """A closed status interval as read. ``task_version`` is the task's
    version BEFORE the transition that closed it."""
    task_pubid: str
    epic_key: str | None
    status: str
    entered_at: datetime
    left_at: datetime
    task_version: int


class TaskSrc(NamedTuple):
    """A task as read. ``open_since`` is ``status_clock.read_clock``'s
    ``status_entered_at`` (``None`` when there is no clock for the current
    status, so no open interval). ``version`` is the task's version as read."""
    task_pubid: str
    epic_key: str | None
    client_id: str | None
    status: str
    open_since: datetime | None
    version: int


class GoneSrc(NamedTuple):
    """A deleted task's record as read (step 6): its ``epic_key`` and RAW
    client override at the delete. Used only when no live task has the id."""
    task_pubid: str
    epic_key: str | None
    client_id: str | None


def by_key_reads(tasks: Iterable[TaskSrc], entries: Iterable[EntrySrc],
                 intervals: Iterable[IntervalSrc]) -> list[str]:
    """Step 5's key set, sorted: every task an entry or a REPORTED interval
    names that step 2 did not return, plus every step-2 task the torn-read rule
    would fire on (a reported interval with ``task_version >=`` the task's
    read version that entered at or after its ``open_since``): that task has
    moved since step 2, and on DynamoDB step 2 may even have read a stale GSI1
    copy of it. Re-reading it consistently lets ``build``'s higher-version
    rule pick the current row, so its closed interval is kept and its open
    slice starts where it really does. Shared, so both backends read (and
    count toward the budget) exactly the same keys."""
    by_task: dict[str, TaskSrc] = {}
    for t in tasks:  # a GSI read mid-move can name a task twice: newest wins
        cur = by_task.get(t.task_pubid)
        if cur is None or t.version > cur.version:
            by_task[t.task_pubid] = t
    reported = [iv for iv in intervals if iv.status in REPORTED_STATUSES]
    keys = {x.task_pubid for x in (*entries, *reported)
            if x.task_pubid not in by_task}
    for iv in reported:
        t = by_task.get(iv.task_pubid)
        if (t is not None and t.open_since is not None
                and iv.task_version >= t.version
                and iv.entered_at >= t.open_since):
            keys.add(iv.task_pubid)
    return sorted(keys)


def entry_lookback() -> timedelta:
    """How far before ``start`` entries are read: the running-timer cap
    (``TIMER_MAX_HOURS``), but never less than ``MIN_ENTRY_LOOKBACK``. Since
    ``timer_max`` is clamped to ``MAX_ENTRY_SPAN`` this is that floor."""
    return max(T.timer_max(), MIN_ENTRY_LOOKBACK)


def _aware(v, field: str) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None:
        raise InvalidInput(f"{field} must be a time with a time zone.")
    v = v.astimezone(timezone.utc)
    if not MIN_YEAR <= v.year <= MAX_YEAR:
        raise InvalidInput(f"{field} must fall in the years {MIN_YEAR} to {MAX_YEAR}.")
    return v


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
    """The source-row bound. ``take(n)`` after each read; an adapter asks
    ``remaining`` for its per-read limit (reading at most one more row than
    that is how it detects the overflow). Thread-safe, so one instance can be
    shared by a cross-project report's per-project calls (which must then not
    share one boto3 resource across threads: it is not thread-safe). Once
    exceeded it stays exceeded."""

    def __init__(self, cap: int | None = None):
        self.cap = MAX_SOURCE_ITEMS if cap is None else cap
        self.used = 0
        self._lock = threading.Lock()

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(self.cap - self.used, 0)

    def take(self, n: int, *, project: str | None = None) -> None:
        with self._lock:
            self.used += n
            used, over = self.used, self.used > self.cap
        if over:
            # One JSON line (the ``status_clock_event`` convention): alert on
            # the ``report_event`` field before users meet the 422 often.
            _log.warning("%s", json.dumps({"report_event": "too_large",
                                           "project": project, "used": used,
                                           "cap": self.cap}))
            raise ReportTooLarge(
                f"This report would read more than {self.cap} epics, tasks, "
                "time entries and status intervals. Narrow the date range or "
                "report on fewer projects; a time-in-status report reads "
                "every open (not finished) task of a project, so a project "
                "with that many open tasks can only be reported on for "
                "tracked time.")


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
          epic_clients: dict, epic_keys: set, tasks: Iterable[TaskSrc],
          entries: Iterable[EntrySrc], intervals: Iterable[IntervalSrc],
          start: datetime, end: datetime, now: datetime,
          include: frozenset,
          gone: Iterable[GoneSrc] = ()) -> list[ReportTupleDTO]:
    """The tuples for one project, sorted by ``(kind, start, end, task_pubid,
    principal_sub, status)``. ``start``/``end``/``now`` are aware UTC. Nothing
    ends after ``now``. ``tasks`` may name a task twice (a GSI read mid-move):
    the higher version wins. ``gone`` (step 6) attributes a task that has no
    live row: its epic and client override at the delete; a live task with
    the same id always wins."""
    by_task: dict[str, TaskSrc] = {}
    for t in tasks:
        cur = by_task.get(t.task_pubid)
        if cur is None or t.version > cur.version:
            by_task[t.task_pubid] = t
    by_gone = {g.task_pubid: g for g in gone}
    end = min(end, now)
    out: list[ReportTupleDTO] = []

    def known(epic_key):
        return epic_key if epic_key in epic_keys else None

    def emit(kind, task_pubid, snapshot_epic, principal, status, a, b, is_open):
        c = _clip(a, b, start, end)
        if c is None:
            return
        t = by_task.get(task_pubid)
        g = by_gone.get(task_pubid) if t is None else None
        # Attribution: the live task; else what it was at the delete; else
        # (deleted before records existed) the interval's own epic snapshot.
        src = t if t is not None else g
        epic_key = known(src.epic_key if src is not None else snapshot_epic)
        out.append(ReportTupleDTO(
            project=slug, kind=kind, task_pubid=task_pubid, epic_key=epic_key,
            principal_sub=principal, status=status,
            start=c[0], end=c[1], seconds=c[2], open=is_open,
            task_exists=t is not None,
            task_client_id=src.client_id if src is not None else None,
            epic_client_id=epic_clients.get(epic_key) if epic_key else None,
            project_client_id=project_client_id))

    if KIND_TRACKED in include:
        seen: set[str] = set()
        for e in entries:
            if e.entry_id in seen:
                continue
            seen.add(e.entry_id)
            if e.ended_at is not None:
                emit(KIND_TRACKED, e.task_pubid, None, e.principal_sub, None,
                     e.started_at, e.ended_at, False)
            else:
                stop, is_cap = T.close_at(e.started_at, now)
                emit(KIND_TRACKED, e.task_pubid, None, e.principal_sub, None,
                     e.started_at, stop, not is_cap)
    if KIND_STATUS in include:
        for iv in intervals:
            if iv.status not in REPORTED_STATUSES:
                continue  # time spent finished (or unknown) is not reported
            t = by_task.get(iv.task_pubid)
            if (t is not None and t.open_since is not None
                    and iv.task_version >= t.version
                    and iv.entered_at >= t.open_since):
                continue  # closed after the task was read: inside its open slice
            emit(KIND_STATUS, iv.task_pubid, iv.epic_key, None, iv.status,
                 iv.entered_at, iv.left_at, False)
        for t in by_task.values():
            if t.open_since is not None and t.status in REPORTED_STATUSES:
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
    both backends' tuples go through. Grouping by ``principal`` is per-person
    time: never for a client (portal) caller, and for staff only their own."""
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
