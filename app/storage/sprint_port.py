"""SPRINT-15: sprints and milestones through export, import and ``copy_backend``
(``SPRINTS_DEEPDIVE.md`` §6, §7.3; L7). Both adapters import this module, so
the two backends decide every row the same way (backend parity, hard rule).

What the full-fidelity JSON document carries (``export_doc``)
    * ``project``: also ``claim_prefers_active_sprint``, ``sprint_policy`` and
      ``sprint_enforce_after`` (the stored values, never the effective one);
    * ``milestones`` and ``sprints`` (every one, any state, the backlog sprint
      included);
    * each task's current ``sprint`` key (or null) and each epic's current
      ``sprints`` keys.
    Membership HISTORY is not carried, matching the status-interval precedent;
    nor are the DynamoDB-only ``sprint_epoch`` milestone counter or the
    ``SPACTIVE`` guard item, which an import derives from the sprint's state.

How an import applies it (``import_doc``), in this order
    1. Project settings present in ``project`` and different from the stored
       ones are applied through ``update_project`` (one ``project`` change
       entry). Absent keys are left alone (an old document changes nothing).
    2. Milestones whose key the project does not have are created in the
       document's state; an existing milestone is never changed.
    3. Sprints whose key the project does not have are created in the
       document's state. A ``planned``/``active``/``closing`` sprint needs its
       milestone to exist and be open; an ``active``/``closing`` one takes the
       project's single active slot (Postgres partial unique index, DynamoDB
       ``SPACTIVE``), and when the slot is held it is NOT imported. An existing
       sprint is never changed (its lifecycle is runtime state). A refused
       milestone or sprint is reported in ``plan_failed``, never fatal.
    4. Epics and tasks as before; then each task's sprint is set from its row
       (absent ``sprint`` = keep the current one), and each epic gains the
       memberships its row lists (an import never removes one). An assignment
       to a sprint the project does not have lands in ``backlog`` and is
       counted (``sprint_unknown_to_backlog``).
    5. Placement (moved here from SPRINT-12, §7.3): while the project's
       EFFECTIVE policy is not ``off``, an open task that would end up without
       an open sprint (none, or a closed/cancelled one) is placed in
       ``backlog`` and counted (``tasks_placed_in_backlog``). Tasks only:
       epics are not placed (whether an epic is open needs its whole subtree,
       a0611675). The SPEC.md import applies step 5 too.
    A task whose sprint changes counts as ``updated`` and its version goes up
    once; leaving a sprint writes the usual closed history interval
    (``moved``/``removed``), in the same write as the task. Steps 1-3 commit
    before step 4 on both backends (each in its own write), so an import that
    fails part-way leaves whole steps behind; re-sending it converges, as every
    step is idempotent.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime

from . import milestones as MS
from . import sprints as SP
from .errors import Conflict, InvalidInput, NotFound, NotPermitted

#: The project settings an export carries and an import may apply.
SETTINGS = ("claim_prefers_active_sprint", "sprint_policy", "sprint_enforce_after")
_POLICIES = ("off", "advisory", "enforced")
ENFORCED = "enforced"
_GONE = (SP.CLOSED, SP.CANCELLED)

_log = logging.getLogger(__name__)
#: Storage errors whose message is app-authored and safe to return verbatim
#: (never ``BackendUnavailable``, whose text may be a driver's).
_SAFE_TEXT = (NotFound, Conflict, InvalidInput, NotPermitted)

#: Why an import put an item in ``backlog``.
UNKNOWN, PLACED = "unknown", "placed"


def _iso_date(d):
    return d.isoformat() if d is not None else None


# --------------------------------------------------------------------------- #
# Export rows (built from the DTOs, so both adapters emit identical rows)
# --------------------------------------------------------------------------- #
def project_settings(dto) -> dict:
    return {"claim_prefers_active_sprint": bool(getattr(dto, "claim_prefers_active_sprint", False)),
            "sprint_policy": getattr(dto, "sprint_policy", None),
            "sprint_enforce_after": getattr(dto, "sprint_enforce_after", None)}


def milestone_row(dto) -> dict:
    return {"public_id": dto.public_id, "key": dto.key, "title": dto.title,
            "description": dto.description, "due_date": dto.due_date, "state": dto.state}


def sprint_row(dto) -> dict:
    return {"public_id": dto.public_id, "key": dto.key, "name": dto.name, "goal": dto.goal,
            "start_date": dto.start_date, "end_date": dto.end_date, "state": dto.state,
            "kind": dto.kind, "milestone_key": dto.milestone_key,
            "carry_over_to": dto.carry_over_to, "closed_at": dto.closed_at}


def export_plan(be, slug: str) -> dict:
    """The ``milestones`` and ``sprints`` sections of an export document."""
    return {"milestones": [milestone_row(m) for m in be.list_milestones(slug)],
            "sprints": [sprint_row(s) for s in be.list_sprints(slug)]}


# --------------------------------------------------------------------------- #
# Import: validation
# --------------------------------------------------------------------------- #
def _setting(name: str, v):
    if name == "claim_prefers_active_sprint":
        if not isinstance(v, bool):
            raise InvalidInput("claim_prefers_active_sprint must be true or false.")
        return v
    if name == "sprint_policy":
        if v is not None and v not in _POLICIES:
            raise InvalidInput("sprint_policy must be off, advisory, enforced or null.")
        return v
    if v is None or (isinstance(v, date) and not isinstance(v, datetime)):
        return v
    if isinstance(v, str) and len(v) == 10:
        try:
            return date.fromisoformat(v)
        except ValueError:
            pass
    raise InvalidInput("sprint_enforce_after must be a calendar date (YYYY-MM-DD) or null.")


def settings_patch(project_dto, doc_project) -> dict:
    """The settings ``doc_project`` sets that differ from the project's: only
    keys PRESENT in the document, validated (``InvalidInput``)."""
    if not isinstance(doc_project, dict):
        return {}
    current = project_settings(project_dto)
    out = {}
    for name in SETTINGS:
        if name in doc_project:
            v = _setting(name, doc_project[name])
            if v != current[name]:
                out[name] = v
    return out


def clean_sprint(row) -> dict:
    """An imported sprint row, validated like a create plus its state. A
    ``backlog`` row is ``{"kind": "backlog"}`` (the backlog is never copied:
    it is ensured)."""
    if not isinstance(row, dict):
        raise InvalidInput("A sprint must be an object.")
    kind = row.get("kind") or SP.KIND_ITERATION
    if kind not in SP.KINDS:
        raise InvalidInput("kind must be iteration or backlog.")
    if kind == SP.KIND_BACKLOG or row.get("key") == SP.BACKLOG_KEY:
        if kind != SP.KIND_BACKLOG or row.get("key") != SP.BACKLOG_KEY:
            raise InvalidInput("Only the backlog sprint may use the key 'backlog'.")
        return {"kind": SP.KIND_BACKLOG, "key": SP.BACKLOG_KEY}
    clean = SP.validate_new({"key": row.get("key"), "name": row.get("name"),
                             "goal": row.get("goal"), "start_date": row.get("start_date"),
                             "end_date": row.get("end_date"),
                             "milestone": row.get("milestone_key")})
    state = row.get("state") or SP.PLANNED
    if state not in SP.STATES:
        raise InvalidInput("state must be one of: " + ", ".join(SP.STATES) + ".")
    carry = row.get("carry_over_to")
    if carry is not None and not MS.key_ok(carry):
        raise InvalidInput("carry_over_to must be a sprint key or null.")
    closed_at = row.get("closed_at")
    if closed_at is not None and not isinstance(closed_at, datetime):
        raise InvalidInput("closed_at must be a timestamp or null.")
    return {**clean, "kind": SP.KIND_ITERATION, "state": state,
            "carry_over_to": carry if state in (SP.CLOSING, SP.CLOSED, SP.CANCELLED) else None,
            "closed_at": closed_at if state == SP.CLOSED else None}


# --------------------------------------------------------------------------- #
# Import: the decisions
# --------------------------------------------------------------------------- #
def _terminal() -> frozenset:
    from ..models import TERMINAL_STATUSES
    return frozenset(s.value for s in TERMINAL_STATUSES)


@dataclass
class Plan:
    """The sprints an import may assign to (key -> SprintDTO) and whether the
    policy places open unscheduled tasks. ``causes`` records, per entity, why
    the LAST decision put it in ``backlog`` (an adapter may re-decide a task
    after a lost race; only the final decision counts)."""
    sprints: dict = field(default_factory=dict)
    policy_on: bool = False
    causes: dict = field(default_factory=dict)
    unknown_epics: int = 0
    epic_unknown: dict = field(default_factory=dict)

    targets: set = field(default_factory=set)

    @property
    def noop(self) -> bool:
        return not self.policy_on and not self.sprints

    def sprint(self, key):
        return self.sprints.get(key) if key is not None else None

    def task_target(self, pubid: str, *, has_field: bool, wanted, current, status):
        """The sprint key a task should end the import in (or ``None``)."""
        target = wanted if has_field else current
        cause = None
        if target is not None and target != current and target not in self.sprints:
            target, cause = SP.BACKLOG_KEY, UNKNOWN
        if self.policy_on and (status or "todo") not in _terminal():
            s = self.sprints.get(target)
            if target is None or (s is not None and s.state in _GONE):
                if target != SP.BACKLOG_KEY:
                    target, cause = SP.BACKLOG_KEY, PLACED
        if target == current:
            cause = None   # nothing moves: nothing to count
        if cause is None:
            self.causes.pop(pubid, None)
        else:
            self.causes[pubid] = cause
        return target

    def forget(self, pubid: str) -> None:
        """The task was not written after all (deleted, or became unchanged)."""
        self.causes.pop(pubid, None)

    def epic_targets(self, epic_key: str, wanted) -> list:
        """The sprint keys an epic row asks for, unknown ones as ``backlog``,
        de-duplicated, sorted. Whether an unknown one was asked for is kept per
        epic: it is COUNTED only when the backlog membership is actually added
        (``epic_backlog_added``), so a re-import counts nothing."""
        out = set()
        self.epic_unknown.pop(epic_key, None)
        for k in wanted or ():
            if isinstance(k, str) and k in self.sprints:
                out.add(k)
            else:
                out.add(SP.BACKLOG_KEY)
                self.epic_unknown[epic_key] = True
        return sorted(out)

    def epic_backlog_added(self, epic_key: str) -> None:
        if self.epic_unknown.pop(epic_key, False):
            self.unknown_epics += 1

    def counts(self) -> dict:
        causes = list(self.causes.values())
        return {"sprint_unknown_to_backlog": causes.count(UNKNOWN) + self.unknown_epics,
                "tasks_placed_in_backlog": causes.count(PLACED)}


def _refs_sprints(doc) -> bool:
    return (any(t.get("sprint") for t in doc.get("tasks") or () if isinstance(t, dict))
            or any(e.get("sprints") for e in doc.get("epics") or () if isinstance(e, dict)))


@dataclass
class Prepared:
    plan: Plan
    counts: dict
    failed: list
    #: SPRINT-13: a switch to ``enforced`` held back from step 1 and applied
    #: by ``finish`` after the import's writes (``None`` = nothing held).
    deferred_policy: str | None = None


def settings_moved() -> Conflict:
    return Conflict("The project's sprint settings changed while this import was "
                    "checked; nothing was written. Re-send it.")


def prepare(be, slug: str, doc: dict, allowed_settings=None) -> Prepared:
    """Steps 1-3 of the module docstring (each its own write) and the
    ``Plan`` for steps 4-5. ``be._import_sprint(slug, clean)`` is the
    adapter's raw sprint create. ``allowed_settings`` (the HTTP import: the
    settings the caller may change, decided on an earlier read) refuses a
    change set that grew since then with ``settings_moved`` (409), before any
    write; ``None`` (an operator script) allows every setting."""
    from ..sprint_policy import OFF, effective_policy

    doc = doc or {}
    project = be.get_project(slug)
    patch = settings_patch(project, doc.get("project"))
    if allowed_settings is not None and not set(patch) <= set(allowed_settings):
        raise settings_moved()
    # SPRINT-13: a switch to ``enforced`` is held back and applied by
    # ``finish``, AFTER the import has placed its tasks and epic memberships,
    # so the precondition's live count sees the imported state (a copy of an
    # enforced project, or a round trip of its export, then switches; an
    # import that leaves something unscheduled is refused for that setting).
    deferred = patch.pop("sprint_policy") if patch.get("sprint_policy") == ENFORCED else None
    if patch:
        project = be.update_project(slug, patch, client_change_allowed=False)
    policy_on = effective_policy(project) != OFF or deferred is not None
    counts = {"project_settings_updated": sorted(patch), "milestones_created": 0,
              "sprints_created": 0}
    failed: list = []
    rows_m = [r for r in doc.get("milestones") or () if isinstance(r, dict)]
    rows_s = [r for r in doc.get("sprints") or () if isinstance(r, dict)]
    if not (rows_m or rows_s or policy_on or _refs_sprints(doc)):
        return Prepared(Plan(), counts, failed, deferred)

    milestones = {m.key: m for m in be.list_milestones(slug)}
    for row in rows_m:
        key = row.get("key")
        if key in milestones:
            continue
        try:
            m = be.create_milestone(slug, {k: row[k] for k in
                                           ("key", "title", "description", "due_date", "state")
                                           if k in row})
        except InvalidInput as exc:
            failed.append({"item": f"milestone {str(key)[:64]}", "error": str(exc)})
            continue
        except Conflict:   # created meanwhile: it exists, leave it
            continue
        milestones[m.key] = m
        counts["milestones_created"] += 1

    sprints = {s.key: s for s in be.list_sprints(slug)}
    for row in rows_s:
        key = row.get("key")
        if key in sprints:
            continue
        try:
            clean = clean_sprint(row)
            if clean["kind"] == SP.KIND_BACKLOG:
                continue   # ensured below when anything needs it
            m = milestones.get(clean["milestone"])
            if m is None:
                raise SP.milestone_not_found()
            if clean["state"] in SP.MILESTONE_BLOCKING_STATES and m.state != MS.STATE_OPEN:
                raise SP.milestone_closed()
            s = be._import_sprint(slug, clean)
        except (InvalidInput, SP.SprintConflict, NotFound) as exc:
            if isinstance(exc, NotFound) and str(exc) != str(SP.milestone_not_found()):
                raise   # the project itself is gone
            failed.append({"item": f"sprint {str(key)[:64]}", "error": str(exc)})
            continue
        except Conflict:   # created meanwhile
            continue
        sprints[s.key] = s
        counts["sprints_created"] += 1

    if policy_on or _refs_sprints(doc):
        b = be.ensure_backlog_sprint(slug)
        sprints[b.key] = b
    # The sprints this import may JOIN: those its rows name, and the backlog.
    wanted = {t.get("sprint") for t in doc.get("tasks") or () if isinstance(t, dict)}
    for e in doc.get("epics") or ():
        if isinstance(e, dict):
            wanted.update(k for k in e.get("sprints") or () if isinstance(k, str))
    targets = {k for k in wanted if k in sprints}
    if SP.BACKLOG_KEY in sprints:
        targets.add(SP.BACKLOG_KEY)
    return Prepared(Plan(sprints=sprints, policy_on=policy_on, targets=targets),
                    counts, failed, deferred)


def prepare_spec(be, slug: str) -> Prepared:
    """The SPEC.md import's plan: placement only (step 5)."""
    return prepare(be, slug, {})


def finish(counts: dict, prepared: Prepared, be=None, slug: str | None = None) -> dict:
    """Merge the plan's counts into an adapter's import counts, after applying
    a held-back switch to ``enforced`` (SPRINT-13) through ``update_project``.
    Its precondition refusing (409 ``sprint_backfill_required`` /
    ``epic_markers_not_ready``) leaves the policy as it was and is reported in
    ``plan_failed`` (so the import answers 207); everything else the import
    wrote is kept."""
    out = dict(counts)
    out.update(prepared.counts)
    out.update(prepared.plan.counts())
    out["plan_failed"] = list(prepared.failed)
    if prepared.deferred_policy is not None and be is not None:
        try:
            be.update_project(slug, {"sprint_policy": prepared.deferred_policy},
                              client_change_allowed=False)
        except SP.SprintConflict as exc:
            out["plan_failed"].append({"item": "project sprint_policy",
                                       "error": f"{exc.code}: {exc}"})
        except Exception as exc:  # noqa: BLE001 - the import is committed
            # reliability r2 P2-A: the import's writes have COMMITTED; a 503/404/
            # 500 now would invite a retry of the whole import (which duplicates
            # an id-less document). Report it and say what to retry instead.
            # security/reliability r3: only an app-authored domain message is
            # echoed; a backend error (botocore/driver text can name ARNs, the
            # account id, hosts) is logged and replaced, as SEC-FIX-6 does.
            if isinstance(exc, _SAFE_TEXT):
                why = f"{type(exc).__name__}: {exc}"
            else:
                _log.error("import %r: the held-back sprint_policy switch failed: %r",
                           slug, exc)
                why = "The backend is temporarily unavailable."
            out["plan_failed"].append({
                "item": "project sprint_policy",
                "error": (f"{why} The import is committed; retry PATCH "
                          f"/api/v1/projects/{slug} with sprint_policy enforced, not "
                          "the import.")[:500]})
        else:
            out["project_settings_updated"] = sorted(
                {*out.get("project_settings_updated", ()), "sprint_policy"})
    return out
