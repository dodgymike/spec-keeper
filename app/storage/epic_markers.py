"""a0611675 / 0c2f2109: the DynamoDB epic task markers behind
``StorageBackend.epic_open_state`` (``SPRINTS_DEEPDIVE.md`` §7.3).

Why
    The sprint policy asks "does epic E have open work?" (an epic is open when
    at least one of its tasks is not terminal, or it has no tasks at all).
    DynamoDB has no epic index, and SPRINT-12 answered it with one paginated
    read of the project's whole ``TASK#`` subtree (notes, commits and relations
    are billed too). SPRINT-14 must decide it BEFORE a write, so it has to be
    constant cost and strongly consistent.

The marker
    One base-table item per task that has an epic,
    ``SK = EPTASK#<epic>#<o|c>#<task_pubid>`` (``keys.epic_task_sk``): ``o``
    when the task is not terminal, ``c`` when it is. The task item records the
    marker it owns in :data:`ATTR`. Every write of a task item that can move it
    across the terminal boundary or to another epic (create, PATCH, ``/status``,
    release, complete, supersede, delete, both imports) moves the marker IN THE
    SAME ``TransactWriteItems`` (:func:`plan`): Delete the marker the item names,
    Put the one its new state needs. The item's write is version-guarded and
    :data:`ATTR` is pinned as read (``_UNVERSIONED_TASK_ATTRS``), so the marker
    set always matches the task items it was written with.

The read
    ONE ``Limit 1`` ``ConsistentRead`` query of ``begins_with EPTASK#<E>#`` in
    descending order: ``o`` sorts after ``c``, so the highest marker is an open
    one whenever the epic has open work, else a closed one, else none. That is
    the Postgres EXISTS pair (open / closed / empty).

Readiness
    Tasks written before this change have no marker. A project's META carries
    :data:`READY_ATTR` once every task of it is known to carry its marker: set
    at project create (no tasks yet) and by ``scripts/reconcile_epic_markers.py``
    after a clean ``--apply``. Without it the adapter falls back to the old
    subtree read, capped in pages and time (0c2f2109); over the cap it raises
    :class:`EpicStateUnknown` (a 503 to a strict caller, "no advisory" to the
    advisory). The flag only ever goes from absent to set, so an eventually
    consistent META read can only cause the (correct, slower) fallback.
"""
from __future__ import annotations

from . import keys as K
from .errors import BackendUnavailable

#: On a ``TASK#`` item: the SK of the marker this task owns (absent = none).
ATTR = "eptask_sk"
#: On a project's META: every task of the project carries its marker.
READY_ATTR = "eptask_ready"
#: The marker item's ``type``.
TYPE = "epic_task"


class EpicStateUnknown(BackendUnavailable):
    """The capped fallback read (a project whose markers are not backfilled
    yet) ran out of pages or time before it could decide. Retry-safe; the
    advisory turns it into "no advisory", a strict check into a 503."""


def _terminal() -> frozenset:
    from ..models import TERMINAL_STATUSES
    return frozenset(s.value for s in TERMINAL_STATUSES)


def state_of(status) -> str:
    status = getattr(status, "value", status)
    return K.EPIC_TASK_CLOSED if status in _terminal() else K.EPIC_TASK_OPEN


def expected_sk(item: dict) -> str | None:
    """The marker SK a task item in its CURRENT state needs (None: no epic)."""
    epic = item.get("epic_key")
    if not epic:
        return None
    return K.epic_task_sk(epic, state_of(item.get("status")), item["public_id"])


def marker_item(pk: str, sk: str, task: dict) -> dict:
    """The marker item for ``task`` (keys only, plus what a reconcile needs)."""
    return {"PK": pk, "SK": sk, "type": TYPE, "epic_key": task.get("epic_key"),
            "task_pubid": task["public_id"]}


def plan(item: dict) -> tuple[str | None, str | None]:
    """``(delete_sk, put_sk)`` for writing ``item`` as it is now, from the marker
    it names (:data:`ATTR`, as read) to the one its state needs; sets
    :data:`ATTR` on ``item`` accordingly. ``(None, None)`` when nothing moves.
    Call it once, on the item about to be Put, after every field is final."""
    old = item.get(ATTR) or None
    new = expected_sk(item)
    if new is None:
        item.pop(ATTR, None)
    else:
        item[ATTR] = new
    if old == new:
        return None, None
    return old, new
