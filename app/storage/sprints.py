"""SPRINT-3: shared rules for the Sprint entity (``SPRINTS_DEEPDIVE.md`` §4.2,
§4.3, §4.6). Both adapters import this so the two backends behave identically.

* ``key`` follows ``milestones.KEY_RE`` and is immutable. ``backlog`` (in any
  case) is RESERVED for the per-project backlog pseudo-sprint (H-S5).
* ``kind`` is ``iteration`` (created by callers; needs a milestone and dates)
  or ``backlog`` (exactly one per project, created lazily by
  ``ensure_backlog_sprint``; no milestone, no dates, never closed, state
  ``active``).
* State machine (explicit actions only; nothing flips on dates):
  ``planned -> active`` (``start``; at most ONE active-or-closing iteration
  per project, H-S4), ``planned -> cancelled`` (``cancel``). ``active ->
  closing -> closed`` belongs to SPRINT-9.
* A sprint targets an OPEN milestone at create and at a milestone change
  (planned only); a milestone cannot close while a planned/active/closing
  sprint targets it. Both checks are atomic with the write.
* ``version`` is the ETag: starts at 1, every mutation bumps it; a stale
  ``If-Match`` is ``VersionConflict`` (412).
"""
from __future__ import annotations

from datetime import date, datetime

from . import milestones as MS
from .errors import Conflict, InvalidInput, NotFound, VersionConflict

KIND_ITERATION = "iteration"
KIND_BACKLOG = "backlog"
KINDS = (KIND_ITERATION, KIND_BACKLOG)
BACKLOG_KEY = "backlog"
BACKLOG_NAME = "Backlog"

PLANNED, ACTIVE, CLOSING, CLOSED, CANCELLED = (
    "planned", "active", "closing", "closed", "cancelled")
STATES = (PLANNED, ACTIVE, CLOSING, CLOSED, CANCELLED)
#: Iteration states that hold the project's single active slot.
ACTIVE_SLOT_STATES = (ACTIVE, CLOSING)
#: Iteration states that keep their milestone from closing.
MILESTONE_BLOCKING_STATES = (PLANNED, ACTIVE, CLOSING)

NAME_MAX = 200
GOAL_MAX = 4000
PATCHABLE = ("name", "goal", "start_date", "end_date", "milestone")
_CREATE_FIELDS = ("key", *PATCHABLE)


class SprintConflict(Conflict):
    """A 409 with a stable string ``code`` (the ``lock_held`` convention), so
    the HTTP layer (SPRINT-4) can answer ``{"code": "<code>", ...}``."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def not_found() -> NotFound:
    return NotFound("Sprint not found.")


def milestone_not_found() -> NotFound:
    return NotFound("Milestone not found.")


def duplicate(key: str) -> Conflict:
    return Conflict(f"Sprint '{key}' already exists.")


def active_exists(active_key: str | None) -> SprintConflict:
    named = f" ('{active_key}')" if active_key else ""
    return SprintConflict(
        "sprint_active_exists",
        f"This project already has an active sprint{named}. Close it first.",
        active_sprint=active_key)


def not_planned(action: str) -> SprintConflict:
    return SprintConflict("sprint_not_planned",
                          f"Only a planned sprint can be {action}.")


def milestone_closed() -> SprintConflict:
    return SprintConflict("milestone_closed",
                          "The milestone is closed; a sprint cannot target it.")


def milestone_has_open_sprints() -> SprintConflict:
    return SprintConflict(
        "milestone_has_open_sprints",
        "A planned, active or closing sprint targets this milestone; "
        "close or cancel it first.")


def backlog_immutable() -> SprintConflict:
    return SprintConflict("sprint_is_backlog",
                          "The backlog sprint cannot be started, cancelled, "
                          "re-dated or given a milestone.")


def version_conflict(current: int, expected: str) -> VersionConflict:
    return VersionConflict(
        f"Version conflict: sprint is at v{current}, you sent If-Match "
        f"{str(expected)[:32]!r}. Re-read and retry.")


def check_version(current: int, expected: str | None) -> None:
    if expected is not None and str(current) != str(expected):
        raise version_conflict(current, expected)


#: Keys an iteration may not take (any case): the backlog's, and the SPRINT-8
#: ``?sprint=`` filter keywords, which would otherwise shadow a sprint's key.
RESERVED_KEYS = (BACKLOG_KEY, "none", "active")


def is_reserved(key) -> bool:
    return isinstance(key, str) and key.lower() in RESERVED_KEYS


def _name(v) -> str:
    if not isinstance(v, str) or not v.strip():
        raise InvalidInput("name is required and must be a non-empty string.")
    MS.require_storable("name", v)
    if len(v) > NAME_MAX:
        raise InvalidInput(f"name must be at most {NAME_MAX} characters.")
    return v


def _goal(v):
    if v is None:
        return None
    if not isinstance(v, str):
        raise InvalidInput("goal must be a string or null.")
    MS.require_storable("goal", v)
    if len(v) > GOAL_MAX:
        raise InvalidInput(f"goal must be at most {GOAL_MAX} characters.")
    return v


def _date(name: str, v) -> date:
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, str) and len(v) == 10:
        try:
            return date.fromisoformat(v)
        except ValueError:
            pass
    raise InvalidInput(f"{name} must be a calendar date (YYYY-MM-DD).")


def _milestone(v) -> str:
    if not MS.key_ok(v):
        raise InvalidInput("milestone must be a milestone key.")
    return v


def _unknown(fields) -> InvalidInput:
    names = sorted(str(f)[:64] for f in fields)[:5]
    more = "" if len(fields) <= 5 else ", ..."
    return InvalidInput(f"Unknown sprint field(s): {', '.join(names)}{more}.")


def _check_dates(start: date, end: date) -> None:
    if end < start:
        raise InvalidInput("end_date must not be before start_date.")


def validate_new(data: dict) -> dict:
    """Clean create fields of an ITERATION: ``key``, ``name``, ``start_date``,
    ``end_date`` and ``milestone`` (a milestone key) required, ``goal``
    optional."""
    if not isinstance(data, dict):
        raise InvalidInput("A sprint must be an object.")
    unknown = set(data) - set(_CREATE_FIELDS)
    if unknown:
        raise _unknown(unknown)
    key = MS.require_key(data.get("key"))
    if is_reserved(key):
        raise InvalidInput("The keys 'backlog', 'none' and 'active' are reserved.")
    clean = {"key": key, "name": _name(data.get("name")),
             "goal": _goal(data.get("goal")),
             "start_date": _date("start_date", data.get("start_date")),
             "end_date": _date("end_date", data.get("end_date"))}
    if data.get("milestone") is None:
        raise InvalidInput("milestone is required for an iteration.")
    clean["milestone"] = _milestone(data["milestone"])
    _check_dates(clean["start_date"], clean["end_date"])
    return clean


def validate_patch(patch: dict) -> dict:
    if not isinstance(patch, dict):
        raise InvalidInput("A sprint update must be an object.")
    for frozen in ("key", "kind", "state"):
        if frozen in patch:
            raise InvalidInput(f"A sprint's {frozen} cannot be changed by an update.")
    unknown = set(patch) - set(PATCHABLE)
    if unknown:
        raise _unknown(unknown)
    clean = {}
    for k, v in patch.items():
        if k == "name":
            clean[k] = _name(v)
        elif k == "goal":
            clean[k] = _goal(v)
        elif k in ("start_date", "end_date"):
            clean[k] = _date(k, v)
        else:
            clean[k] = _milestone(v)
    return clean


def check_patch_allowed(current, clean: dict) -> dict:
    """Apply the state rules for a patch to ``current`` (a SprintDTO) and
    return the merged dates check. Dates change only while planned or active;
    the milestone only while planned; the backlog only by name/goal."""
    if current.kind == KIND_BACKLOG and (set(clean) - {"name", "goal"}):
        raise backlog_immutable()
    if ({"start_date", "end_date"} & set(clean)
            and current.state not in (PLANNED, ACTIVE)):
        raise SprintConflict("sprint_not_open",
                             "Only a planned or active sprint can be re-dated.")
    if "milestone" in clean and current.state != PLANNED:
        raise not_planned("moved to another milestone")
    if current.kind == KIND_ITERATION:
        _check_dates(clean.get("start_date", current.start_date),
                     clean.get("end_date", current.end_date))
    return clean


def require_state_filter(state):
    """The ``state`` filter of ``list_sprints`` as a tuple of states, or
    ``None`` for no filter. Takes one state or a comma-separated list
    (``"active,closing"``): every listed value must be a known state, empty
    items and whitespace are refused, at most ``len(STATES)`` items are
    accepted, and a repeat is ignored. Shared by both backends and by the
    ``SprintQuery`` schema so they refuse alike."""
    if state is None:
        return None
    parts = state.split(",") if isinstance(state, str) else list(state)
    if not parts or len(parts) > len(STATES) or any(p not in STATES for p in parts):
        raise InvalidInput("state must be one of, or a comma-separated list of: "
                           + ", ".join(STATES) + ".")
    return tuple(dict.fromkeys(parts))


def sort_rows(rows):
    """Backlog first, then by ``(start_date, key)``; identical on both backends."""
    return sorted(rows, key=lambda s: (s.kind != KIND_BACKLOG,
                                       s.start_date or date.min, s.key))
