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
    (``sprint_close.TIME_BUDGET_S``, the clock started before the candidate
    read): ``has_more`` true = re-send it. An item a write refuses is listed
    in ``failed`` and the run goes on; an item with a legacy non-uuid id
    (DynamoDB data imported before STATUSLOG-5) can carry no membership, so it
    is never moved and never counted against ``enforced``; it is reported as
    ``untrackable``.

The precondition for ``enforced`` (``check_enforce_switch``)
    Any write that would turn a project's STORED policy into ``enforced`` from
    anything else is refused with 409 and nothing is written. ``PATCH
    /projects/{slug}`` meets it directly. An import (and so ``copy_backend``)
    applies that one setting LAST, after its tasks and epic memberships are
    written (``sprint_port.finish``), so the count sees the imported state; a
    refusal there is reported in ``plan_failed`` and the policy is unchanged:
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
    import), and a later switch re-counts them. The check is a read before the
    write, not an invariant: an unscheduled item created between the count and
    the switch stays unscheduled (re-run the backfill; it works under any
    policy). On DynamoDB the task count reads a GSI, so an item written about a
    second before can be missed the same way.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import sprint_close as SC_
from . import sprint_membership as SM
from . import sprints as SP
from .errors import BackendUnavailable, Conflict, InvalidInput, NotFound, VersionConflict
from .status_clock import is_trackable

ENFORCED = "enforced"
#: Sprint states that no longer schedule anything (§5.3).
GONE = (SP.CLOSED, SP.CANCELLED)
#: Re-reads of one task whose version keeps moving under the backfill before
#: it is left for the next request (``has_more``).
TASK_ATTEMPTS = 3
#: Most per-item failures one response lists (the count is always exact).
FAILED_MAX = 50


def _terminal() -> frozenset:
    from ..models import TERMINAL_STATUSES
    return frozenset(s.value for s in TERMINAL_STATUSES)


def _value(v):
    return getattr(v, "value", v)


@dataclass(frozen=True)
class Unscheduled:
    """The unscheduled open items of a project: ``tasks`` as ``(public_id,
    version)`` pairs (the version the read saw), ``epics`` as ``(key,
    public_id)`` pairs."""
    tasks: list = field(default_factory=list)
    epics: list = field(default_factory=list)

    def split(self):
        """``(trackable, untrackable)``: a task or epic whose public id is not a
        canonical uuid (DynamoDB data imported before STATUSLOG-5; never on
        Postgres) can carry no sprint membership, so it is neither moved nor
        counted against ``enforced``; it is reported instead (data P1-1)."""
        ok = Unscheduled(tasks=[t for t in self.tasks if is_trackable(t[0])],
                         epics=[e for e in self.epics if is_trackable(e[1])])
        return ok, (len(self.tasks) - len(ok.tasks)) + (len(self.epics) - len(ok.epics))

    @property
    def count(self) -> int:
        return len(self.tasks) + len(self.epics)


@dataclass(frozen=True)
class BackfillResult:
    """``tasks_moved``/``epics_moved``: what THIS request moved into
    ``backlog``. ``has_more`` true: the time budget ran out (or a task kept
    changing); re-send the same request. ``untrackable``: items with a legacy
    non-uuid id, never moved and never counted. ``failed``: items a write
    refused (``{"item", "error"}``, at most ``FAILED_MAX``); they stay
    unscheduled, so a switch to ``enforced`` is still refused until fixed."""
    tasks_moved: int
    epics_moved: int
    has_more: bool
    untrackable: int = 0
    failed: list = field(default_factory=list)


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


def check_enforce_switch(be, slug: str, patch: dict) -> None:
    """Called by both adapters' ``update_project`` BEFORE any write: refuse a
    patch that turns the stored policy into ``enforced`` while the project is
    not ready or has unscheduled open items. Re-sending ``enforced`` to a
    project that already has it is not a switch and is never refused. The
    stored policy and readiness come from ONE strong read
    (``sprint_enforce_state``)."""
    if (patch or {}).get("sprint_policy") != ENFORCED:
        return
    stored, ready = be.sprint_enforce_state(slug)
    if stored == ENFORCED:
        return
    if not ready:
        raise markers_not_ready()
    found = be.unscheduled_open(slug).split()[0]
    if not found.count:
        return
    # data r2 P2-B: on DynamoDB the task candidates come from an eventually
    # consistent index, which lags a sprint just set (an import's own writes,
    # a backfill just run). Confirm them with ONE batched strong read before
    # refusing (performance r3: a read per task hit the Lambda timeout at a
    # few thousand); this costs nothing when nothing is unscheduled. Epics are
    # read strongly already.
    gone = {s.key for s in be.list_sprints(slug) if s.state in GONE}
    states = be.task_sprint_states(slug, [p for p, _ in found.tasks])
    tasks = sum(1 for p, _ in found.tasks
                if p in states and task_unscheduled(states[p][0], states[p][1], gone))
    n = tasks + len(found.epics)
    if n:
        raise backfill_required(n)


def _failure(item: str, exc) -> dict:
    return {"item": item, "error": f"{type(exc).__name__}: {exc}"[:300]}


def _move_task(be, slug: str, pubid: str, version: int, gone) -> bool | None:
    """True: moved. False: no longer unscheduled (or deleted). None: its
    version kept moving; leave it for the next request. A domain refusal
    (``InvalidInput``/``Conflict``) propagates to ``run``, which records it."""
    for _ in range(TASK_ATTEMPTS):
        try:
            # The literal key: ``ensure_backlog_sprint`` is one strong GetItem
            # once the backlog exists, flat in the project's sprint count
            # (performance P2-2: a public_id ref listed every sprint per task).
            be.update_task(slug, pubid, {"sprint": SP.BACKLOG_KEY}, str(version),
                           sprint_reason=SM.BACKFILL)
            return True
        except VersionConflict:
            pass
        except NotFound:
            pass   # the task (or the project: the re-read below says which)
        # A strong, minimal re-read (data P2-2); 404 if the project is gone.
        cur = be.task_sprint_state(slug, pubid)
        if cur is None or not task_unscheduled(cur[0], cur[1], gone):
            return False
        version = cur[2]
    return None


def run(be, slug: str, *, actor_sub: str | None = None, actor_label: str | None = None,
        budget: SC_.Budget | None = None) -> BackfillResult:
    """The backfill (module docstring). ``budget`` (tests) bounds the items one
    request moves; by default ``sprint_close.TIME_BUDGET_S`` of wall-clock,
    started BEFORE the candidate read (reliability P2-1), so the read counts
    against it (the read itself always completes)."""
    budget = budget if budget is not None else SC_.Budget()
    _, ready = be.sprint_enforce_state(slug)
    if not ready:
        raise markers_not_ready()
    found, untrackable = be.unscheduled_open(slug).split()
    if not found.count:
        return BackfillResult(0, 0, False, untrackable)
    be.ensure_backlog_sprint(slug, actor_sub=actor_sub, actor_label=actor_label)
    gone = {s.key for s in be.list_sprints(slug) if s.state in GONE}
    tasks = epics = 0
    left = False
    failed: list = []
    nfailed = 0

    def fail(item, exc):
        nonlocal nfailed
        nfailed += 1
        if len(failed) < FAILED_MAX:
            failed.append(_failure(item, exc))

    for pubid, version in found.tasks:
        if not budget.take():
            return BackfillResult(tasks, epics, True, untrackable, failed)
        try:
            moved = _move_task(be, slug, pubid, version, gone)
        except BackendUnavailable:
            raise
        except (InvalidInput, Conflict) as exc:
            # One item a write refuses must not block every re-send
            # (reliability P2-2): record it and go on.
            fail(f"task {pubid}", exc)
            continue
        if moved:
            tasks += 1
        elif moved is None:
            left = True
    for key, pubid in found.epics:
        if not budget.take():
            return BackfillResult(tasks, epics, True, untrackable, failed)
        try:
            be.add_epic_sprint(slug, key, SP.BACKLOG_KEY)
        except NotFound:
            be.sprint_enforce_state(slug)   # 404 when the project itself is gone
            continue                        # the epic was deleted meanwhile
        except BackendUnavailable:
            raise
        except (InvalidInput, Conflict) as exc:
            fail(f"epic {key}", exc)
            continue
        epics += 1
    return BackfillResult(tasks, epics, left, untrackable, failed)
