"""SPRINT-13: the sprint backfill and the precondition for ``enforced``
(``SPRINTS_DEEPDIVE.md`` §7.4, human decision H-S6 = A). Both adapters and the
HTTP layer use this module, so the two backends decide every item the same way
(backend parity, hard rule).

"Unscheduled open" (the rule of ``app/sprint_policy.py``, §7.3)
    * a TASK that is not terminal and whose ``sprint_key`` is null, or names a
      sprint that is ``closed`` or ``cancelled``;
    * an EPIC that is open (at least one non-terminal task, or no tasks at all;
      ``StorageBackend.epic_open_state``) and whose memberships are all of
      ``closed``/``cancelled`` sprints (or it has none).
    A sprint key the reader cannot place (never on Postgres: a foreign key) is
    treated as scheduled, so a read that raced a sprint create never moves an
    item out of a sprint that exists.

The backfill (``POST /projects/{slug}/sprint-backfill``, project admin or
manager)
    Moves every unscheduled open item into the project's ``backlog`` sprint
    (created on first use): a task through the ordinary sprint move
    (``update_task``, guarded by the version it was read at, its version bumped,
    one change entry), leaving a closed sprint with the history reason
    ``backfill``; an epic gains a ``backlog`` membership (``add_epic_sprint``,
    idempotent; an epic leaves nothing, so it writes no history row). A task
    whose version moved under the backfill is re-read and decided again; one
    that is no longer unscheduled is left alone. Idempotent: a second run finds
    nothing and moves nothing. Time-budgeted like a sprint close
    (``sprint_close.TIME_BUDGET_S``): ``has_more`` true = re-send it.

The precondition for ``enforced`` (``check_enforce_switch``)
    Any write that would turn a project's STORED policy into ``enforced`` from
    anything else (``PATCH /projects/{slug}``, an import or ``copy_backend``
    carrying the setting) is refused with 409 and nothing is written:
    * ``epic_markers_not_ready`` (DynamoDB only): the project's META does not
      carry ``eptask_ready`` (``epic_markers.READY_ATTR``) yet, so an epic
      check could still fall back to the capped subtree read; run
      ``scripts/reconcile_epic_markers.py --apply`` after the deploy. A
      Postgres project is always ready. The backfill is refused the same way.
    * ``sprint_backfill_required`` with ``unscheduled_open_count``: at least one
      unscheduled open item exists. Run the backfill until ``has_more`` is
      false, then switch.
    The count is LIVE, never a "backfill ran" flag: an import can bring
    unscheduled items back after a backfill (epics are never placed by an
    import), and a re-count sees them. The check is a read before the write,
    not an invariant: an unscheduled item created between the count and the
    switch stays unscheduled (re-run the backfill; it works under any policy).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import sprint_close as SC_
from . import sprint_membership as SM
from . import sprints as SP
from .errors import NotFound, VersionConflict

ENFORCED = "enforced"
#: Sprint states that no longer schedule anything (§5.3).
GONE = (SP.CLOSED, SP.CANCELLED)
#: Re-reads of one task whose version keeps moving under the backfill before
#: it is left for the next request (``has_more``).
TASK_ATTEMPTS = 3


def _terminal() -> frozenset:
    from ..models import TERMINAL_STATUSES
    return frozenset(s.value for s in TERMINAL_STATUSES)


def _value(v):
    return getattr(v, "value", v)


@dataclass(frozen=True)
class Unscheduled:
    """The unscheduled open items of a project: ``tasks`` as ``(public_id,
    version)`` pairs (the version the read saw), ``epics`` as keys."""
    tasks: list = field(default_factory=list)
    epics: list = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.tasks) + len(self.epics)


@dataclass(frozen=True)
class BackfillResult:
    """``tasks_moved``/``epics_moved``: what THIS request moved into
    ``backlog``. ``has_more`` true: the time budget ran out (or a task kept
    changing); re-send the same request."""
    tasks_moved: int
    epics_moved: int
    has_more: bool


def task_unscheduled(status, sprint_key, gone) -> bool:
    """The task rule above; ``gone`` = keys of closed/cancelled sprints."""
    if _value(status) in _terminal():
        return False
    return not sprint_key or sprint_key in gone


def epic_unscheduled(sprint_keys, gone, open_state) -> bool:
    """The epic rule above. ``open_state`` is a zero-argument callable
    returning ``epic_open_state`` (called only when the epic is in no open
    sprint, so a scheduled epic costs no read)."""
    if any(k not in gone for k in sprint_keys or ()):
        return False
    return open_state() != "closed"


def markers_not_ready() -> SP.SprintConflict:
    return SP.SprintConflict(
        "epic_markers_not_ready",
        "This project's epic task markers are not backfilled yet, so whether an "
        "epic has open work cannot be decided at constant cost. An operator must "
        "run scripts/reconcile_epic_markers.py with --apply for this project "
        "first (DynamoDB only).")


def backfill_required(n: int) -> SP.SprintConflict:
    return SP.SprintConflict(
        "sprint_backfill_required",
        f"{n} open task(s) or epic(s) have no sprint. Run POST "
        ".../sprint-backfill until has_more is false, then switch to enforced.",
        unscheduled_open_count=n)


def require_ready(be, slug: str) -> None:
    if not be.epic_markers_ready(slug):
        raise markers_not_ready()


def check_enforce_switch(be, slug: str, patch: dict) -> None:
    """Called by both adapters' ``update_project`` BEFORE any write: refuse a
    patch that turns the stored policy into ``enforced`` while the project is
    not ready or has unscheduled open items. Re-sending ``enforced`` to a
    project that already has it is not a switch and is never refused."""
    if (patch or {}).get("sprint_policy") != ENFORCED:
        return
    if getattr(be.get_project(slug), "sprint_policy", None) == ENFORCED:
        return
    require_ready(be, slug)
    n = be.unscheduled_open(slug).count
    if n:
        raise backfill_required(n)


def _move_task(be, slug: str, pubid: str, version: int, backlog_ref: str,
               gone) -> bool | None:
    """True: moved. False: no longer unscheduled (or gone). None: its version
    kept moving; leave it for the next request."""
    for _ in range(TASK_ATTEMPTS):
        try:
            be.update_task(slug, pubid, {"sprint": backlog_ref}, str(version),
                           sprint_reason=SM.BACKFILL)
            return True
        except VersionConflict:
            pass
        except NotFound:
            return False   # deleted meanwhile
        try:
            cur = be.get_task(slug, pubid)
        except NotFound:
            return False
        if not task_unscheduled(cur.status, cur.sprint_key, gone):
            return False
        version = cur.version
    return None


def run(be, slug: str, *, actor_sub: str | None = None, actor_label: str | None = None,
        budget: SC_.Budget | None = None) -> BackfillResult:
    """The backfill (module docstring). ``budget`` (tests) bounds the items one
    request moves; by default it is ``sprint_close.TIME_BUDGET_S`` of
    wall-clock, started after the candidate read."""
    require_ready(be, slug)
    found = be.unscheduled_open(slug)
    if not found.count:
        return BackfillResult(0, 0, False)
    backlog = be.ensure_backlog_sprint(slug, actor_sub=actor_sub, actor_label=actor_label)
    gone = {s.key for s in be.list_sprints(slug) if s.state in GONE}
    budget = budget if budget is not None else SC_.Budget()
    tasks = epics = 0
    left = False
    for pubid, version in found.tasks:
        if not budget.take():
            return BackfillResult(tasks, epics, True)
        moved = _move_task(be, slug, pubid, version, backlog.public_id, gone)
        if moved:
            tasks += 1
        elif moved is None:
            left = True
    for key in found.epics:
        if not budget.take():
            return BackfillResult(tasks, epics, True)
        try:
            be.add_epic_sprint(slug, key, backlog.public_id)
        except NotFound:
            continue   # deleted meanwhile
        epics += 1
    return BackfillResult(tasks, epics, left)
