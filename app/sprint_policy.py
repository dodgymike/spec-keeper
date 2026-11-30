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

Enforced (SPRINT-14, §7.2)
    Under ``enforced`` the same rule is decided BEFORE the write
    (``enforce_*`` below, strict reads, fail closed) and refused with 422
    ``sprint_required`` (``field: sprint``); no advisory is emitted then.

Where it is decided (advisory)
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
from types import SimpleNamespace

from flask import current_app

from . import advisories
from .storage.epic_markers import EpicStateUnknown
from .storage.errors import version_token_matches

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


def check_task(slug: str, task, *, project=None) -> None:
    """After a committed task create/PATCH: warn when it ends open and without
    a sprint while the policy is ``advisory``. ``project`` is the read the
    pre-write ``enforce_*`` check already made (SPRINT-14), so it is not read
    again. Under ``enforced`` the pre-write check has decided: nothing to say.
    Never raises."""
    try:
        if project is None:
            project = current_app.storage.get_project(slug)
        policy = effective_policy(project)
        if policy != ADVISORY or not task_lacks_sprint(slug, task):
            return
        _emit(slug, "task", task.public_id, project, policy)
    except Exception:  # noqa: BLE001 - lose an advisory, never a write
        _log.exception("sprint policy check failed (task)")


def check_epic(slug: str, epic, *, new: bool = False, project=None) -> None:
    """After a committed epic create/PATCH (``new`` = just created, so it has
    no tasks and is open). ``project``: as for :func:`check_task`; under
    ``enforced`` this returns at once, so its broad ``except`` (which turns a
    failed read into "no advisory") is never on the enforced path. Never
    raises."""
    try:
        if project is None:
            project = current_app.storage.get_project(slug)
        policy = effective_policy(project)
        if policy != ADVISORY or not epic_lacks_sprint(slug, epic, new=new):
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


# --------------------------------------------------------------------------- #
# SPRINT-14: the enforced phase (§7.2, H-S7 = A). The same rule, decided BEFORE
# the write, from the request and the stored item, with the strict resolvers:
# a failed read propagates (``EpicStateUnknown`` and every other
# ``BackendUnavailable`` are a 503, nothing written), so an enforced check
# fails CLOSED and never falls through to an allow. Deliberately NO
# ``try``/``except`` on this path.
#
# Each ``enforce_*`` reads the project ONCE and returns it; the handler hands
# it to ``check_task``/``check_epic`` (``project=``), which do not read it
# again (and return at once under ``enforced``).
#
# A request that NAMES a sprint the item is not already in is left to the
# write: joining is atomic with the write on both backends (Postgres FOR SHARE,
# DynamoDB ConditionCheck), so the item ends in an open sprint or the write
# fails (404 unknown, 409 ``sprint_not_open``), exactly as without the policy.
# So a 422 happens only to a request that omits or clears the sprint, or keeps
# a task in a closed/cancelled sprint. Keeping it includes RE-SENDING that same
# sprint: the write treats a re-send as a no-op and accepts it whatever the
# sprint's state, so this check refuses it (§5.3's reopened task).
#
# Every read here is STRONG on DynamoDB (``consistent=True``; Postgres is
# always current), so both backends decide from the same facts. This is
# policy, not an invariant: a PATCH decides from the item read before the
# write, and only ``If-Match`` (checked here against that same read, then by
# the write) closes the gap to a concurrent write. Without ``If-Match``, a
# write racing a sprint close can still land unscheduled; the next PATCH of
# that item is refused. Only the four create/PATCH routes call in; lifecycle
# routes (claim, renew, release, complete, ``/status``), imports and
# ``copy_backend`` never do (§7.3).
# --------------------------------------------------------------------------- #
REQUIRED = "sprint_required"
_TASK_REQUIRED = ("This project requires a sprint on every open task. Send \"sprint\": "
                  "\"<key>\" (a planned or active sprint) or \"backlog\". Nothing was "
                  "written.")
_EPIC_CREATE_REQUIRED = ("This project requires every open epic to be in an open sprint. "
                         "Create it with \"sprints\": [\"<key>\"] (a planned or active "
                         "sprint) or [\"backlog\"]. Nothing was written.")
_EPIC_PATCH_REQUIRED = ("This project requires every open epic to be in an open sprint, and "
                        "this one is in none. Add it to one first with POST "
                        ".../epics/{key}/sprints (a sprint key or \"backlog\"), then "
                        "re-send. Nothing was written.")


def sprint_required(message: str):
    """422 ``{"code": "sprint_required", "field": "sprint", ...}``: a STRING
    code, unlike marshmallow's integer 422 (§7.2)."""
    from .storage.sprint_close import SprintUnprocessable
    return SprintUnprocessable(REQUIRED, message, field=FIELD)


def _enforced_project(slug: str):
    """``(project, enforced?)`` from the one project read of the request: a
    STRONG read on DynamoDB, so a write right after a policy switch sees it
    (404 for an unknown project, as the write would)."""
    project = current_app.storage.get_project(slug, consistent=True)
    return project, effective_policy(project) == ENFORCED


def _terminal(status) -> bool:
    return _value(status) in _terminal_values()


def enforce_task_create(slug: str, data: dict):
    """Before ``POST /tasks``. A named sprint is joined atomically by the
    write or the write fails, so only an absent/null one is decided here.
    Returns the project read."""
    project, enforced = _enforced_project(slug)
    if not enforced or _terminal(data.get("status") or "todo"):
        return project
    if data.get("sprint") is None:
        raise sprint_required(_TASK_REQUIRED)
    return project


def _resends_current(slug: str, ref: str, current) -> bool:
    """``ref`` names the sprint the task is already in (by key or public_id):
    the write treats that as a no-op and never refuses it, whatever the
    sprint's state, so the task stays where it is."""
    if not current or ref == _BACKLOG:
        return ref == current
    return ref == current or current_app.storage.get_sprint(slug, ref).key == current


def enforce_task_patch(slug: str, ident: str, patch: dict, expected_version=None):
    """Before ``PATCH /tasks/{id}``: the shared rule (``task_lacks_sprint``,
    strict) applied to the task as it would be after the patch, decided from
    a STRONG read. A stale ``If-Match`` is the write's 412, raised here first
    so the decision is never made on a version the caller did not send (and
    412 keeps its precedence over 422). Returns the project read."""
    project, enforced = _enforced_project(slug)
    if not enforced:
        return project
    task = current_app.storage.get_task(slug, ident, consistent=True)  # 404 as the write
    if expected_version is not None and not version_token_matches(
            task.version, str(expected_version)):
        from .storage.errors import VersionConflict
        raise VersionConflict(f"Version conflict: task is at v{task.version}, you sent "
                              f"If-Match {expected_version!r}. Re-read and retry.")
    current = getattr(task, "sprint_key", None)
    if "sprint" not in patch:
        sprint = current
    elif patch["sprint"] is None:
        sprint = None
    elif _resends_current(slug, patch["sprint"], current):
        sprint = current
    else:
        return project  # a move: the write joins atomically, or fails (404/409)
    after = SimpleNamespace(status=patch["status"] if "status" in patch else task.status,
                            sprint_key=sprint)
    if task_lacks_sprint(slug, after, strict=True):
        raise sprint_required(_TASK_REQUIRED)
    return project


def enforce_epic_create(slug: str, data: dict):
    """Before ``POST /epics``: a new epic has no tasks, so it is open. Every
    sprint named must be joinable or the create fails (409), so any non-empty
    ``sprints`` leaves it in an open sprint. Returns the project read."""
    project, enforced = _enforced_project(slug)
    if enforced and not data.get("sprints"):
        raise sprint_required(_EPIC_CREATE_REQUIRED)
    return project


def enforce_epic_patch(slug: str, key: str):
    """Before ``PATCH /epics/{key}`` (which cannot change ``sprints``): the
    shared rule (``epic_lacks_sprint``, strict) on the stored epic, read
    strongly. ``EpicStateUnknown`` (the capped fallback read could not decide)
    propagates: a 503, never an allow. Returns the project read."""
    project, enforced = _enforced_project(slug)
    if not enforced:
        return project
    epic = current_app.storage.get_epic(slug, key, consistent=True)  # 404 as the write
    if epic_lacks_sprint(slug, epic, strict=True):
        raise sprint_required(_EPIC_PATCH_REQUIRED)
    return project
