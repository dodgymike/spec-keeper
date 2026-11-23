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
from .storage.epic_markers import EpicStateUnknown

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
#: A sprint in one of these states no longer schedules anything (§5.3).
_GONE_STATES = frozenset({"closed", "cancelled"})
_BACKLOG = "backlog"

_TASK_MESSAGE = ("This task has no sprint. Send \"sprint\": \"<key>\" or \"backlog\". This "
                 "project will require it once its sprint policy is enforced.")
_EPIC_MESSAGE = ("This epic is in no sprint. Add it to one with POST .../epics/{key}/sprints "
                 "(a sprint key or \"backlog\"). This project will require it once its "
                 "sprint policy is enforced.")


def _terminal_values() -> frozenset:
    """Derived from the model, never restated (architecture-reviewer P2-1)."""
    from .models import TERMINAL_STATUSES
    return frozenset(s.value for s in TERMINAL_STATUSES)


def server_default(config=None) -> str:
    """``SPRINT_POLICY_DEFAULT`` (``off`` outside an app context, so a caller
    with no app -- a script building a change snapshot -- never crashes)."""
    if config is None:
        from flask import has_app_context
        if not has_app_context():
            return OFF
        config = current_app.config
    value = config.get("SPRINT_POLICY_DEFAULT") or OFF
    return value if value in DEFAULT_POLICIES else OFF


def effective_policy(project, config=None) -> str:
    """The project's stored policy, else the server default."""
    stored = getattr(project, "sprint_policy", None)
    return stored if stored in POLICIES else server_default(config)


def _value(v):
    return getattr(v, "value", v)


# --------------------------------------------------------------------------- #
# The rule, pure (no I/O). SPRINT-14 builds the same facts BEFORE the write
# and raises instead of warning, so advisory and enforced are one rule.
# --------------------------------------------------------------------------- #
def missing_sprint(*, terminal: bool, has_open_sprint: bool,
                   epic_state: str | None = None) -> bool:
    """True when the item, as it is (or would be) after the write, is open and
    in no open sprint (§7.3, H-S7 = A).

    * ``terminal``: a task in ``done``/``superseded``/``cancelled`` (always
      False for an epic).
    * ``has_open_sprint``: it is in a sprint that is not closed or cancelled
      (the backlog counts as open).
    * ``epic_state`` (epics only): ``StorageBackend.epic_open_state``,
      ``"open"``/``"closed"``/``"empty"``; an epic is open unless ``closed``.
    """
    if terminal or has_open_sprint:
        return False
    return epic_state != "closed"


# --------------------------------------------------------------------------- #
# Fact resolvers. ``strict=False`` (the advisory) turns a failed read into "no
# advisory"; ``strict=True`` (SPRINT-14's 422) re-raises, so an enforced check
# fails CLOSED (a 503), never open.
# --------------------------------------------------------------------------- #
def sprint_is_open(slug: str, key, *, strict: bool = False) -> bool:
    """``key`` names a sprint that still schedules work (not closed/cancelled)."""
    if not key:
        return False
    if key == _BACKLOG:
        return True
    try:
        return _value(current_app.storage.get_sprint(slug, key).state) not in _GONE_STATES
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return True  # unknown: say nothing


def has_open_sprint(slug: str, keys, *, strict: bool = False) -> bool:
    return any(sprint_is_open(slug, k, strict=strict) for k in keys or ())


def epic_state(slug: str, key: str, *, new: bool = False) -> str:
    """``"empty"`` for an epic just created (no tasks yet), else one storage
    read (``epic_open_state``)."""
    if new:
        return "empty"
    return current_app.storage.epic_open_state(slug, key)


def task_lacks_sprint(slug: str, task, *, strict: bool = False) -> bool:
    terminal = _value(task.status) in _terminal_values()
    if terminal:
        return False
    return missing_sprint(terminal=False, has_open_sprint=sprint_is_open(
        slug, getattr(task, "sprint_key", None), strict=strict))


def epic_lacks_sprint(slug: str, epic, *, new: bool = False, strict: bool = False) -> bool:
    if has_open_sprint(slug, getattr(epic, "sprints", None), strict=strict):
        return False
    return missing_sprint(terminal=False, has_open_sprint=False,
                          epic_state=epic_state(slug, epic.key, new=new))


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
    except EpicStateUnknown:
        # 0c2f2109: the capped fallback read could not decide (a DynamoDB
        # project whose epic markers are not backfilled): no advisory, a
        # warning, and the committed write is returned as usual.
        _log.warning("sprint policy check skipped (epic open state unknown): "
                     "project=%r epic=%r", slug, getattr(epic, "key", None))
    except Exception:  # noqa: BLE001
        _log.exception("sprint policy check failed (epic)")
