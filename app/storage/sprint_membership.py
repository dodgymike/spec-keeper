"""SPRINT-5: shared rules for sprint MEMBERSHIP (``SPRINTS_DEEPDIVE.md`` §4.4,
§4.6, §5.2). Both adapters import this so the two backends behave identically.

* A task is in at most ONE sprint at a time (H-S3 A): ``sprint_key`` on the
  task, plus ``sprint_entered_at`` (when it joined). ``None`` = no sprint.
* The value a caller sends is a sprint key, ``backlog`` (the project's backlog
  sprint, created on first use) or ``null`` (leave every sprint). A canonical
  sprint ``public_id`` also resolves; the task always reads back the KEY.
* Only an OPEN sprint can be joined: ``planned`` or ``active`` (the backlog is
  always ``active``). Joining a ``closing``/``closed``/``cancelled`` sprint is
  409 ``sprint_not_open``; an unknown sprint is 404. The check is atomic with
  the write on both backends (Postgres ``FOR SHARE`` on the sprint row,
  DynamoDB a ``ConditionCheck`` on the sprint item). Sending the sprint the task
  is ALREADY in changes nothing and is never refused, whatever its state.
* Leaving a sprint writes ONE closed, append-only history interval
  (``SprintMembershipDTO``) in the same transaction as the move. The open
  interval is the task's current ``sprint_key``/``sprint_entered_at``; history
  rows are never updated or deleted (only a project delete removes them).
* ``left_reason``: ``moved`` (to another sprint), ``removed`` (``null``),
  ``deleted`` (the task was deleted). ``carried_over``, ``sprint_cancelled`` and
  ``backfill`` are written by SPRINT-9/SPRINT-13.
"""
from __future__ import annotations

from datetime import datetime

from . import milestones as MS
from . import sprints as SP
from .errors import InvalidInput

ENTITY_TASK = "task"
ENTITY_EPIC = "epic"
ENTITY_TYPES = (ENTITY_TASK, ENTITY_EPIC)
#: The one-letter entity code used inside DynamoDB keys.
ENTITY_CODE = {ENTITY_TASK: "T", ENTITY_EPIC: "E"}

MOVED, REMOVED, DELETED = "moved", "removed", "deleted"
CARRIED_OVER, SPRINT_CANCELLED, BACKFILL = "carried_over", "sprint_cancelled", "backfill"
LEFT_REASONS = (MOVED, CARRIED_OVER, SPRINT_CANCELLED, REMOVED, DELETED, BACKFILL)

#: Sprint states a task or epic may JOIN.
JOINABLE_STATES = (SP.PLANNED, SP.ACTIVE)


def parse_ref(value):
    """The ``sprint`` value of a task create/patch: ``None`` (no sprint) or a
    string that is a sprint key or canonical public_id. ``backlog`` is a key."""
    if value is None:
        return None
    if isinstance(value, str) and (MS.key_ok(value) or MS.public_id_ok(value)):
        return value
    raise InvalidInput("sprint must be a sprint key, 'backlog' or null.")


#: Most sprints an epic may be created in at once.
EPIC_CREATE_SPRINTS_MAX = 20


def require_ref(value) -> str:
    """A non-null sprint reference (the epic add/remove calls)."""
    if value is None:
        raise InvalidInput("sprint must be a sprint key or 'backlog'.")
    return parse_ref(value)


def parse_ref_list(value) -> list:
    """The initial ``sprints`` of an epic create: ``None``/absent or a list of
    at most ``EPIC_CREATE_SPRINTS_MAX`` non-null references, de-duplicated in
    order (two refs that resolve to one sprint are de-duplicated later)."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) > EPIC_CREATE_SPRINTS_MAX:
        raise InvalidInput(f"sprints must be a list of at most "
                           f"{EPIC_CREATE_SPRINTS_MAX} sprint keys.")
    return list(dict.fromkeys(require_ref(v) for v in value))


def wants_backlog(ref) -> bool:
    """Exactly ``backlog`` names the backlog sprint (created on first use)."""
    return ref == SP.BACKLOG_KEY


def not_open(key: str, state: str | None = None) -> SP.SprintConflict:
    named = f" is {state}" if state else " is not open"
    return SP.SprintConflict(
        "sprint_not_open",
        f"Sprint '{key}'{named}; only a planned or active sprint (or the backlog) "
        "can be joined.", sprint=key)


def require_joinable(key: str, state: str, kind: str) -> None:
    if kind == SP.KIND_BACKLOG or state in JOINABLE_STATES:
        return
    raise not_open(key, state)


def move_time(now: datetime, old_joined_at) -> datetime:
    """The ONE timestamp of a move: the old interval's ``left_at`` AND the new
    one's ``joined_at``. Never before the interval it closes, so a clock that
    steps backwards between servers cannot invert an entity's history
    (reliability P3)."""
    return old_joined_at if old_joined_at is not None and old_joined_at > now else now


#: SPRINT-8 ``?sprint=`` keywords on the task list. Reserved as sprint keys
#: (``sprints.validate_new``) so a key never shadows a keyword.
FILTER_NONE, FILTER_ACTIVE = "none", "active"
FILTER_KEYWORDS = (FILTER_NONE, FILTER_ACTIVE)


def parse_filter(value) -> str:
    """A ``?sprint=`` value: ``none`` (no sprint), ``active`` (the project's
    active-or-closing iteration; nothing when there is none), or a sprint key /
    public_id (``backlog`` included). Keywords win over keys."""
    if value in FILTER_KEYWORDS:
        return value
    return require_ref(value)


#: SPRINT-11: the steps of ``claim_attempts``. ``("key", ref)`` = only tasks in
#: that sprint (``ref`` as given, or the active sprint's key); ``("none",)`` =
#: only tasks in no sprint; ``("any",)`` = no sprint filter.
CLAIM_ANY = ("any",)
CLAIM_NONE = ("none",)


def claim_attempts(sprint, prefers_active: bool, active_key) -> list[tuple]:
    """SPRINT-11 (``SPRINTS_DEEPDIVE.md`` §5.5, H-S9): the ordered sprint
    filters one ``claim-next`` tries, the SAME decision table on both backends
    (each adapter maps a step to its own filter and runs one ordinary atomic
    claim per step, stopping at the first win).

    * an explicit ``sprint``: one filtered step (``none``; ``active`` = the
      active sprint, NO step when there is none, i.e. 204; else the key, which
      the adapter resolves and 404s); no fallback;
    * none sent and ``prefers_active``: the active sprint, then ``any``;
    * otherwise one ``any`` step (today's claim).

    ``active_key`` is a zero-argument callable returning the active (or
    closing) iteration's key or ``None``; it is called at most once, and never
    on the default path.
    """
    if sprint is not None:
        mode = parse_filter(sprint)
        if mode == FILTER_NONE:
            return [CLAIM_NONE]
        if mode == FILTER_ACTIVE:
            key = active_key()
            return [("key", key)] if key else []
        return [("key", mode)]
    if prefers_active:
        key = active_key()
        if key:
            return [("key", key), CLAIM_ANY]
    return [CLAIM_ANY]


def left_reason_for(to_key) -> str:
    return MOVED if to_key is not None else REMOVED


def require_trackable_task(pubid) -> None:
    """Membership keys need a canonical uuid task/epic id. Postgres ids always
    are; a DynamoDB item imported before STATUSLOG-5 may not be."""
    from .status_clock import is_trackable
    if not is_trackable(pubid):
        raise InvalidInput("This item's id predates sprint tracking; it cannot be "
                           "put in a sprint. Re-create it.")


def interval(*, entity_type: str, entity_pubid: str, entity_key, sprint_key: str,
             sprint_pubid, joined_at: datetime, left_at: datetime, left_reason: str,
             to_sprint_key, entity_version, actor) -> dict:
    """One closed history interval as plain fields (both adapters store these).
    ``left_at`` is clamped to ``joined_at`` so the order CHECK can never fail
    on a clock step backwards between two servers."""
    if left_reason not in LEFT_REASONS:  # pragma: no cover - programming error
        raise ValueError("unknown left_reason")
    if left_at < joined_at:
        left_at = joined_at
    return {"entity_type": entity_type, "entity_pubid": entity_pubid,
            "entity_key": entity_key, "sprint_key": sprint_key,
            "sprint_pubid": sprint_pubid, "joined_at": joined_at, "left_at": left_at,
            "left_reason": left_reason, "to_sprint_key": to_sprint_key,
            "actor_sub": actor[0], "actor_label": actor[1],
            "entity_version": entity_version}


def sort_history(rows):
    """Oldest first, by ``joined_at``; a closed interval before an open one
    that joined at the same instant; then ``left_at``, the sprint key and the
    remaining fields, so the order is total (identical on both backends)."""
    return sorted(rows, key=lambda r: (r.joined_at, r.left_at is None,
                                       r.left_at or r.joined_at, r.sprint_key,
                                       r.left_reason or "", r.to_sprint_key or "",
                                       r.entity_version or -1))


def past_member_key(r):
    """The TOTAL order of a sprint's past members, by ``left_at`` first. The
    Postgres ORDER BY mirrors it (``C`` collation, NULLS FIRST): ``""`` and
    ``-1`` stand for NULL and sort before every real value."""
    return (r.left_at, r.entity_type, r.entity_pubid, r.joined_at, r.left_reason or "",
            r.to_sprint_key or "", r.entity_version if r.entity_version is not None else -1)


def sort_past_members(rows):
    return sorted(rows, key=past_member_key)


#: Attempts at a torn-free history read before a retry-safe 503.
HISTORY_READ_ATTEMPTS = 4


def consistent_history(read_open, read_closed):
    """Closed + open intervals that describe ONE moment. Every move writes its
    closed interval and the new current membership atomically, so if the open
    state is the same before and after the closed read, nothing moved in
    between (data-reviewer P1 / reliability P2). Otherwise re-read, bounded."""
    from .errors import BackendUnavailable
    for _ in range(HISTORY_READ_ATTEMPTS):
        before = read_open()
        closed = read_closed()
        if read_open() == before:
            return sort_history(closed + before)
    raise BackendUnavailable("Sprint history kept changing while it was read; retry.")


def open_row(*, entity_type: str, entity_pubid: str, entity_key, sprint_key: str,
             sprint_pubid, joined_at):
    """SPRINT-7: the OPEN interval of a current membership, as a history row
    (``left_at`` and everything about leaving ``None``)."""
    from .dto import SprintMembershipDTO
    return SprintMembershipDTO(
        entity_type=entity_type, entity_pubid=entity_pubid, entity_key=entity_key,
        sprint_key=sprint_key, sprint_pubid=sprint_pubid, joined_at=joined_at,
        left_at=None, left_reason=None, to_sprint_key=None, actor_sub=None,
        actor_label=None, entity_version=None)


def in_left_range(row, start, end) -> bool:
    return ((start is None or row.left_at >= start)
            and (end is None or row.left_at <= end))
