"""SPRINT-10: shared rules for sprint and milestone PROGRESS
(``SPRINTS_DEEPDIVE.md`` §4.1, §4.5; decisions H-S1 A and H-S2 A). Both
adapters feed ``(sprint_key, status, count)`` rows into the builders here, so
the arithmetic and the response shape are one code path.

* **Scope (H-S1 A):** a milestone's progress counts every task whose CURRENT
  sprint targets it, whatever that sprint's state (planned, active, closing,
  closed or cancelled). A task completed in a closed sprint keeps that sprint
  (SPRINT-9), so finished work stays in scope; a task moved to a sprint of
  another milestone, or to the backlog, leaves it ("descoped"). Work in no
  sprint is invisible, so progress reads high early on (the known limit of A).
* **Weighting (H-S2 A):** tasks are counted, nothing else.
* **Counts:** ``total`` (in scope), ``done``, ``excluded`` (``cancelled`` +
  ``superseded``, out of the denominator), ``open`` (everything else; its
  ``by_status`` split over ``todo``/``in_progress``/``blocked``/``deferred``,
  every key always present), and ``percent_done`` = ``100 * done / (total -
  excluded)`` rounded to one decimal, or ``None`` when that denominator is 0.
  A stored status outside the enum (only a DynamoDB import can write one) is
  counted in ``total``, ``open`` and the ``other`` bucket, so ``by_status``
  always sums to ``open``.
* Computed on read, never stored; strongly consistent on both backends
  (Postgres one grouped join; DynamoDB the sprints' base-table ``SPITEM#``
  pointers and a ConsistentRead BatchGetItem of the task statuses, never a
  GSI).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import sprints as SP

DONE = "done"
EXCLUDED = ("cancelled", "superseded")
OPEN_STATUSES = ("todo", "in_progress", "blocked", "deferred")
#: ``by_status`` bucket for a stored status outside the enum (only a DynamoDB
#: import can write one), so the buckets always sum to ``open``.
OTHER = "other"
#: Wall-clock a DynamoDB progress read may spend before a retry-safe 503,
#: under the 15 s Lambda timeout (reliability P2-2).
READ_DEADLINE_S = 8.0
#: Pointer re-validation passes of a DynamoDB progress read (data P1).
POINTER_PASSES = 3


@dataclass(frozen=True)
class ProgressCounts:
    total: int
    done: int
    excluded: int
    open: int
    by_status: dict = field(default_factory=dict)
    percent_done: float | None = None


@dataclass(frozen=True)
class SprintProgressRow:
    """One sprint's own counts (a ``by_sprint`` entry)."""
    sprint: object          # SprintDTO
    counts: ProgressCounts


@dataclass(frozen=True)
class MilestoneProgressDTO:
    milestone: object       # MilestoneDTO
    counts: ProgressCounts
    by_sprint: list         # [SprintProgressRow], ``sprints.sort_rows`` order


@dataclass(frozen=True)
class SprintProgressDTO:
    sprint: object          # SprintDTO
    counts: ProgressCounts
    milestone: MilestoneProgressDTO | None   # None for the backlog sprint


def counts(pairs) -> ProgressCounts:
    """``ProgressCounts`` from ``(status, n)`` pairs (a status may repeat)."""
    by = dict.fromkeys((*OPEN_STATUSES, OTHER), 0)
    total = done = excluded = 0
    for status, n in pairs:
        n = int(n)
        total += n
        if status == DONE:
            done += n
        elif status in EXCLUDED:
            excluded += n
        elif status in OPEN_STATUSES:
            by[status] += n
        else:
            by[OTHER] += n
    denom = total - excluded
    pct = round(100.0 * done / denom, 1) if denom > 0 else None
    return ProgressCounts(total=total, done=done, excluded=excluded,
                          open=total - done - excluded, by_status=by, percent_done=pct)


def build_milestone(milestone, sprints, rows) -> MilestoneProgressDTO:
    """``sprints``: every sprint targeting ``milestone``; ``rows``:
    ``(sprint_key, status, n)`` for the tasks currently in those sprints (rows
    of other sprints are ignored)."""
    ordered = SP.sort_rows(sprints)
    keys = {s.key for s in ordered}
    per: dict = {k: [] for k in keys}
    for skey, status, n in rows:
        if skey in keys:
            per[skey].append((status, n))
    return MilestoneProgressDTO(
        milestone=milestone,
        counts=counts(p for k in keys for p in per[k]),
        by_sprint=[SprintProgressRow(s, counts(per[s.key])) for s in ordered])


def build_sprint(sprint, own_pairs, milestone_progress) -> SprintProgressDTO:
    """The sprint's own counts (taken from its ``by_sprint`` row when the
    milestone's progress was read, so the two always agree) plus that progress.
    ``own_pairs`` is a callable returning the sprint's ``(status, n)`` pairs,
    used when the sprint is NOT in ``by_sprint`` (the backlog, or a sprint
    retargeted to another milestone during the read: data P2-a)."""
    if milestone_progress is not None:
        for row in milestone_progress.by_sprint:
            if row.sprint.public_id == sprint.public_id:
                return SprintProgressDTO(sprint, row.counts, milestone_progress)
    return SprintProgressDTO(sprint, counts(own_pairs()), milestone_progress)
