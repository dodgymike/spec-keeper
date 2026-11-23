"""SPRINT-12: the per-project sprint policy and the ``sprint_missing`` advisory
(``SPRINTS_DEEPDIVE.md`` §7.1, §7.3, §7.4; human decisions H-S6 and H-S7 = A).

Policy
    ``projects.sprint_policy`` is ``off``, ``advisory`` or ``enforced``, or null
    (never set). A null policy follows the server default
    ``SPRINT_POLICY_DEFAULT`` (``off`` unless configured; it can never be
    ``enforced``). :func:`effective_policy` resolves it.

What is checked (H-S7 = A)
    ``POST /tasks``, ``POST /epics``, ``PATCH /tasks/{id}`` and
    ``PATCH /epics/{key}`` when the entity, AFTER the write, is open and has no
    sprint. A task is open when it is not terminal. An epic is open when at
    least one of its tasks is not terminal, or it has no tasks at all. A task
    (or epic) whose only sprint is closed or cancelled counts as having no
    sprint. Never checked: claim-next, renew, release, complete, ``/status``,
    terminal tasks, imports and ``copy_backend``. Only the four routes above
    call into this module, which is what keeps the lifecycle endpoints (and so
    the concurrency invariants) out of the policy.

Where it is decided
    In the blueprint, from the DTO the write returned, AFTER the write
    committed (``app/advisories.py``: a POLICY advisory is never decided in the
    adapters). Reads use the storage facade only, so both backends answer the
    same question the same way.

Log line (settles SPRINT-1's open question, ``DECISIONS.md`` 2026-11-21)
    One INFO line per advisory, keyed ``sprint_advisory`` exactly as §7.1 and
    the SPRINT-21 metric filter specify::

        {"sprint_advisory": "sprint_missing", "entity": "task", "project": ...,
         "entity_id": ..., "phase": "advisory", "actor": <caller sub or null>}

    The generic ``{"advisory": ...}`` line is suppressed (``log=False``) so the
    event is counted once. ``actor`` is the opaque verified ``sub``, never a
    username or e-mail.
"""
from __future__ import annotations

import json
import logging

from flask import current_app

from . import advisories

_log = logging.getLogger(__name__)

OFF = "off"
ADVISORY = "advisory"
ENFORCED = "enforced"
POLICIES = (OFF, ADVISORY, ENFORCED)
#: What ``SPRINT_POLICY_DEFAULT`` may be (never ``enforced``: §7.4).
DEFAULT_POLICIES = (OFF, ADVISORY)
#: The PATCH /projects fields that set the policy (admin or manager).
POLICY_FIELDS = frozenset({"sprint_policy", "sprint_enforce_after"})

CODE = "sprint_missing"
FIELD = "sprint"
_TERMINAL = frozenset({"done", "superseded", "cancelled"})
_OPEN_STATUSES = ("todo", "in_progress", "blocked", "deferred")
#: A sprint in one of these states no longer schedules anything (§5.3).
_GONE_STATES = frozenset({"closed", "cancelled"})
_BACKLOG = "backlog"

_TASK_MESSAGE = ("This task has no sprint. Send \"sprint\": \"<key>\" or \"backlog\". This "
                 "project will require it once its sprint policy is enforced.")
_EPIC_MESSAGE = ("This epic is in no sprint. Add it to one with POST .../epics/{key}/sprints "
                 "(a sprint key or \"backlog\"). This project will require it once its "
                 "sprint policy is enforced.")


def server_default(config=None) -> str:
    cfg = config if config is not None else current_app.config
    value = cfg.get("SPRINT_POLICY_DEFAULT") or OFF
    return value if value in DEFAULT_POLICIES else OFF


def effective_policy(project, config=None) -> str:
    """The project's stored policy, else the server default."""
    stored = getattr(project, "sprint_policy", None)
    return stored if stored in POLICIES else server_default(config)


def _value(v):
    return getattr(v, "value", v)


def _sprint_gone(slug: str, key) -> bool:
    """True when ``key`` is a sprint that is closed or cancelled."""
    if not key or key == _BACKLOG:
        return False
    try:
        return _value(current_app.storage.get_sprint(slug, key).state) in _GONE_STATES
    except Exception:  # noqa: BLE001 - a racing delete: the next write re-checks
        return False


def task_lacks_sprint(slug: str, task) -> bool:
    if _value(task.status) in _TERMINAL:
        return False
    key = getattr(task, "sprint_key", None)
    return not key or _sprint_gone(slug, key)


def epic_lacks_sprint(slug: str, epic, *, new: bool = False) -> bool:
    keys = list(getattr(epic, "sprints", None) or [])
    if any(not _sprint_gone(slug, k) for k in keys):
        return False
    return new or epic_is_open(slug, epic.key)


def epic_is_open(slug: str, key: str) -> bool:
    """At least one non-terminal task, or no tasks at all. One status-filtered
    read of at most one row per open status (GSI1 on DynamoDB), then one
    unfiltered read of one row; stops at the first hit."""
    storage = current_app.storage
    base = {"epic": key, "limit": 1, "offset": 0}
    for status in _OPEN_STATUSES:
        if storage.list_tasks(slug, {**base, "status": status}):
            return True
    return not storage.list_tasks(slug, base)


def _emit(slug: str, entity: str, pubid: str, project, policy: str) -> None:
    after = getattr(project, "sprint_enforce_after", None)
    advisories.add(CODE, field=FIELD, phase="advisory",
                   enforce_after=after.isoformat() if after else None,
                   message=_TASK_MESSAGE if entity == "task" else _EPIC_MESSAGE,
                   log=False)
    try:
        from .helpers import current_identity
        actor = (current_identity() or {}).get("sub")
        _log.info("%s", json.dumps({
            "sprint_advisory": CODE, "entity": entity, "project": slug,
            "entity_id": pubid, "phase": "advisory", "policy": policy,
            "actor": actor}, default=str))
    except Exception:  # noqa: BLE001 - telemetry only, the write committed
        _log.exception("sprint advisory log failed")


def check_task(slug: str, task) -> None:
    """After a committed task create/PATCH: warn when it ends open and without
    a sprint while the policy is not ``off``. Never raises."""
    try:
        project = current_app.storage.get_project(slug)
        policy = effective_policy(project)
        if policy == OFF or not task_lacks_sprint(slug, task):
            return
        _emit(slug, "task", task.public_id, project, policy)
    except Exception:  # noqa: BLE001 - lose an advisory, never a write
        _log.exception("sprint policy check failed (task)")


def check_epic(slug: str, epic, *, new: bool = False) -> None:
    """After a committed epic create/PATCH (``new`` = just created, so it has
    no tasks and is open). Never raises."""
    try:
        project = current_app.storage.get_project(slug)
        policy = effective_policy(project)
        if policy == OFF or not epic_lacks_sprint(slug, epic, new=new):
            return
        _emit(slug, "epic", epic.public_id, project, policy)
    except Exception:  # noqa: BLE001
        _log.exception("sprint policy check failed (epic)")
