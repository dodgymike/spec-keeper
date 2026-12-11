"""SPRINT-9: shared rules for CLOSING a sprint with carry-over, and for the same
sweep when a planned sprint is CANCELLED (``SPRINTS_DEEPDIVE.md`` §5.3, decision
H-S10 A). Both adapters run ``run`` with their own storage operations, so the
decisions (which target, which error, when to resume) are the same code on both
backends.

* **Close** (``POST /sprints/{key}/close``): ``active -> closing`` (recording
  ``carry_over_to``), then the sweep, then ``closing -> closed`` (``closed_at``
  set; the project's active slot released: Postgres by the partial unique index,
  DynamoDB by deleting ``SPACTIVE`` in the SAME transaction that sets
  ``closed``). **Cancel** (``POST /sprints/{key}/cancel``): ``planned ->
  cancelled`` (recording ``carry_over_to``), then the same sweep.
* **The sweep** moves every NON-terminal task of the sprint to the target, in
  chunks of ``CHUNK`` tasks per transaction, each move conditioned on the task
  still being in the sprint, bumping its ``version`` and writing its closed
  history interval (``carried_over`` / ``sprint_cancelled``) and change entry.
  Terminal tasks (``done``, ``cancelled``, ``superseded``) stay: a done task's
  sprint is the one it was finished in. An epic with a carried task joins the
  target (its membership of the swept sprint stays). Nothing can join a
  closing or cancelled sprint, so the sweep terminates.
* **Target** (H-S10 A): ``carry_over_to`` (a sprint key, public_id or
  ``backlog``) or, when omitted, the ONE other ``planned`` iteration of the same
  milestone. With no target and unfinished work: 422
  ``carry_over_target_required``, nothing written. With no unfinished work no
  target is needed. Unknown, or the sprint itself: 422
  ``carry_over_target_invalid``; not open: 409 ``sprint_not_open``.
* **Resumable**: one request sweeps for about ``TIME_BUDGET_S``; a request
  that stops early (budget, a 503, a crash) leaves the sprint ``closing`` (or
  ``cancelled`` with unfinished members). Re-sending the close (or cancel)
  resumes with the RECORDED target; ``If-Match`` is not checked on a resume (the
  close was already decided). A different target is 409 ``close_in_progress``,
  unless the recorded one is no longer open, in which case the new one (or the
  default) replaces it. A resend after the work is done answers as a repeated
  start does: 409 ``sprint_not_active`` (close) / ``sprint_not_planned``
  (cancel).
* Every sprint transition bumps the sprint's ``version`` (a retarget too); the
  sweep itself does not. Which tasks a partial (202) sweep moved first is
  unspecified (Postgres takes them by row id, DynamoDB by public_id).
* A 422 ``carry_over_target_required`` normally means nothing was written. The
  exception: unfinished work appearing after a target-less start committed (a
  reopen racing it, or on DynamoDB a join); that 422 carries ``state``
  (``closing``/``cancelled``) and a re-send with a target finishes it.
* **Cross-milestone close** (close only, never cancel): a target that is the
  backlog, or whose milestone is not the closing sprint's (an unknown milestone
  on either side counts as different), is 409 ``carry_over_cross_milestone``
  unless the request sends ``confirm_cross_milestone``. It is checked on a fresh
  close and on every resume (the confirmation is not recorded), after the
  If-Match and target-validity checks, and before any task or sprint-close
  state is written (resolving ``backlog`` may create the backlog sprint, as any
  reference to it does). Accepted
  window: the check is per request (re-run on every Restart and 202 re-send),
  not conditioned inside each chunk transaction, so a PATCH retargeting the
  planned sprint into another milestone DURING one request is not caught for
  that request's remaining chunks; that equals the same PATCH landing just
  after the close finishes, which the server has never refused.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from . import sprint_membership as SM
from . import sprints as SP
from .errors import InvalidInput

CLOSE, CANCEL = "close", "cancel"
#: Tasks moved per transaction. DynamoDB: 2 sprint checks + 5 items per task +
#: 2 per epic joining the target (Update + pointer) + 1 change entry per epic +
#: the META guard = at most 83 of 100 (tested).
CHUNK = 10
#: Wall-clock a single request may spend sweeping before it answers 202 and
#: asks to be re-sent. Well under the 15 s LAMBDA timeout (``lambda.tf``),
#: which is the limit that applies (API Gateway's 29 s is never reached): the
#: clock starts after auth and the first member read, and a chunk already
#: started runs to its end (reliability P1-1).
TIME_BUDGET_S = 8.0
#: Most serialized bytes of change snapshots one DynamoDB chunk carries, under
#: the 4 MB TransactWriteItems cap (data P2-2 / reliability P2-4).
CHUNK_BYTES = 2_500_000
#: Consecutive failed chunk attempts (lost task guards, transient
#: cancellations) before a retry-safe 503.
CHUNK_ATTEMPTS = 8
#: Bounded re-decisions when the sprint or its target moves under a request.
RESTARTS = 5

TERMINAL = ("done", "cancelled", "superseded")
DONE = ("done",)
EXCLUDED = ("cancelled", "superseded")


class SprintUnprocessable(InvalidInput):
    """A 422 with a stable string ``code`` (the ``report_too_large`` shape)."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details


#: Sentinels a sweep chunk may return instead of a moved count.
NEEDS_TARGET = object()
OUT_OF_BUDGET = object()


class Restart(Exception):
    """Internal: the sprint or its target moved under this request; decide
    again from a fresh read (bounded by ``RESTARTS``)."""


def target_required(recorded: str | None = None) -> SprintUnprocessable:
    why = (f"The recorded carry-over target '{recorded}' is no longer open. "
           if recorded else "")
    return SprintUnprocessable(
        "carry_over_target_required",
        why + "This sprint has unfinished tasks and no carry-over target: send "
        "\"carry_over_to\" (a sprint key or \"backlog\"). A default is used only "
        "when the milestone has exactly one other planned sprint.")


def target_required_after_start(state: str) -> SprintUnprocessable:
    """Unfinished work appeared after a target-less start had committed (a
    reopen, or on DynamoDB a join racing the start): unlike
    ``target_required``, the sprint HAS changed state (reliability P2-3)."""
    return SprintUnprocessable(
        "carry_over_target_required",
        f"The sprint is now {state}, but unfinished tasks appeared after it started "
        "and it has no carry-over target. Re-send with \"carry_over_to\" (a sprint "
        "key or \"backlog\") to finish.", state=state)


def target_invalid(message: str) -> SprintUnprocessable:
    return SprintUnprocessable("carry_over_target_invalid", message)


def unknown_target() -> SprintUnprocessable:
    return target_invalid("carry_over_to names no sprint of this project.")


def close_in_progress(recorded: str) -> SP.SprintConflict:
    return SP.SprintConflict(
        "close_in_progress",
        f"This sprint is already being swept into '{recorded}'. Re-send without "
        "carry_over_to (or with that target) to finish it.",
        carry_over_to=recorded)


def not_active(state: str) -> SP.SprintConflict:
    return SP.SprintConflict("sprint_not_active",
                             f"Only an active sprint can be closed; this one is {state}.")


def parse_target(value):
    """``carry_over_to`` from a request body: absent/None or a sprint ref."""
    if value is None:
        return None
    try:
        return SM.require_ref(value)
    except InvalidInput:
        raise target_invalid("carry_over_to must be a sprint key, public_id or "
                             "'backlog'.") from None


def reason(action: str) -> str:
    return SM.CARRIED_OVER if action == CLOSE else SM.SPRINT_CANCELLED


def sweeping_state(action: str) -> str:
    return SP.CLOSING if action == CLOSE else SP.CANCELLED


def default_target(cur, sprints):
    """H-S10 A: the ONE other planned iteration of ``cur``'s milestone, else
    None (never a guess between several). A sprint with no milestone gets no
    default: two unknown milestones are never the same."""
    if cur.milestone_key is None:
        return None
    cands = [s for s in sprints
             if s.kind == SP.KIND_ITERATION and s.state == SP.PLANNED
             and s.milestone_key == cur.milestone_key and s.public_id != cur.public_id]
    return cands[0] if len(cands) == 1 else None


def check_target(cur, target) -> None:
    if target.public_id == cur.public_id:
        raise target_invalid("A sprint cannot carry over into itself.")
    SM.require_joinable(target.key, target.state, target.kind)


def joinable(target) -> bool:
    return target is not None and (target.kind == SP.KIND_BACKLOG
                                   or target.state in SM.JOINABLE_STATES)


def tally(counts) -> tuple[int, int]:
    """``(stayed_done, stayed_excluded)`` from ``(status, count)`` pairs of a
    sprint's tasks."""
    done = excl = 0
    for s, n in counts:
        if s in DONE:
            done += n
        elif s in EXCLUDED:
            excl += n
    return done, excl


@dataclass(frozen=True)
class CloseResult:
    """``sprint`` as it stands after this request; ``carried`` = tasks THIS
    request moved; ``stayed_*`` = the sprint's terminal tasks at the end of this
    request; ``complete`` False = re-send the same request to finish."""
    sprint: object
    carried: int
    stayed_done: int
    stayed_excluded: int
    complete: bool


class Budget:
    """One request's sweep allowance: wall-clock and (tests) a chunk count."""

    def __init__(self, seconds: float | None = None, max_chunks: int | None = None):
        if seconds is None:
            seconds = TIME_BUDGET_S  # read at call time
        self._deadline = time.monotonic() + seconds
        self._left = max_chunks

    def take(self) -> bool:
        """True when another chunk may run (and counts it)."""
        if time.monotonic() >= self._deadline:
            return False
        if self._left is not None:
            if self._left <= 0:
                return False
            self._left -= 1
        return True


@dataclass
class SweepOutcome:
    moved: int = 0
    #: Unfinished tasks were found but the sprint records no target.
    needs_target: bool = False
    #: The budget ran out with work (possibly) left.
    out_of_budget: bool = False


def cross_milestone(cur, target) -> bool:
    """True when carrying ``cur``'s tasks into ``target`` leaves ``cur``'s
    milestone: the backlog, an unknown milestone on either side (two unknown
    milestones are never "the same"), or a different milestone."""
    return (target.kind == SP.KIND_BACKLOG or cur.milestone_key is None
            or target.milestone_key is None
            or cur.milestone_key != target.milestone_key)


def cross_milestone_refused(cur, target) -> SP.SprintConflict:
    where = "the backlog" if target.kind == SP.KIND_BACKLOG else (
        f"another milestone ('{target.milestone_key}')" if target.milestone_key
        else "a sprint outside this milestone")
    return SP.SprintConflict(
        "carry_over_cross_milestone",
        f"Closing into '{target.key}' moves the unfinished tasks into {where}, "
        "not this sprint's milestone. Re-send with \"confirm_cross_milestone\": "
        "true to do it.",
        carry_over_to=target.key, milestone=cur.milestone_key,
        target_milestone=target.milestone_key)


def run(ops, *, action: str, ref, expected_version, budget: Budget,
        confirm_cross_milestone: bool = False) -> CloseResult:
    """Drive a close or cancel through ``ops`` (one adapter's operations):

    * ``read()`` -> SprintDTO (strong);
    * ``resolve(ref)`` -> SprintDTO of the target (``backlog`` ensured), or
      ``unknown_target()``;
    * ``sprints()`` -> every SprintDTO of the project (for the default);
    * ``has_unfinished(cur)`` -> bool (an advisory read; ``begin`` decides
      atomically where the backend can);
    * ``begin(cur, expected_version, target_or_None)`` -> SprintDTO: the
      guarded ``active -> closing`` / ``planned -> cancelled`` transition with
      ``carry_over_to``; raises ``Restart`` if the state moved, and
      ``target_required()`` when ``target`` is None and the sprint has
      unfinished work;
    * ``retarget(cur, target)`` -> SprintDTO: record a new target on a sprint
      being swept (``Restart`` if it moved);
    * ``sweep(cur, target_or_None, budget)`` -> ``SweepOutcome``; raises
      ``Restart`` if the sprint or target moved;
    * ``finish(cur)`` -> SprintDTO (close only): ``closing -> closed`` and the
      slot release; ``Restart`` if unfinished work appeared or it moved;
    * ``stayed(cur)`` -> ``(done, excluded)``.
    """
    carried = 0
    for _ in range(RESTARTS):
        try:
            cur = ops.read()
            target = _decide(ops, cur, action=action, ref=ref,
                             expected_version=expected_version)
            if (action == CLOSE and target is not None and not confirm_cross_milestone
                    and cross_milestone(cur, target)):
                raise cross_milestone_refused(cur, target)
            if cur.state == (SP.ACTIVE if action == CLOSE else SP.PLANNED):
                cur = ops.begin(cur, expected_version, target)
            elif target is not None and cur.carry_over_to != target.key:
                cur = ops.retarget(cur, target)
            while True:
                out = ops.sweep(cur, target, budget)
                carried += out.moved
                if out.out_of_budget:
                    done, excl = ops.stayed(cur)
                    return CloseResult(cur, carried, done, excl, complete=False)
                if out.needs_target:
                    # Unfinished work appeared after a target-less start (a
                    # reopen, or a DynamoDB join that raced the start).
                    target = default_target(cur, ops.sprints())
                    if target is None:
                        raise target_required_after_start(cur.state)
                    cur = ops.retarget(cur, target)
                    continue
                break
            if action == CLOSE:
                cur = ops.finish(cur)
            done, excl = ops.stayed(cur)
            return CloseResult(cur, carried, done, excl, complete=True)
        except Restart:
            continue
    from .errors import BackendUnavailable
    raise BackendUnavailable("The sprint kept changing while it was closed; retry.")


def _decide(ops, cur, *, action, ref, expected_version):
    """The target for this request, after the state rules; raises the domain
    error a caller should see."""
    if cur.kind == SP.KIND_BACKLOG:
        raise SP.backlog_immutable()
    starting_state = SP.ACTIVE if action == CLOSE else SP.PLANNED
    if cur.state == starting_state:
        SP.check_version(cur.version, expected_version)
        if ref is not None:
            target = ops.resolve(ref)
            check_target(cur, target)
            return target
        target = default_target(cur, ops.sprints())
        if target is None and ops.has_unfinished(cur):
            raise target_required()
        return target
    if cur.state != sweeping_state(action):
        if action == CLOSE:
            raise not_active(cur.state)
        raise SP.not_planned("cancelled")
    # A resume. A cancelled sprint with no unfinished work is a finished
    # cancel: answer as a repeated cancel always has.
    if action == CANCEL and not ops.has_unfinished(cur):
        raise SP.not_planned("cancelled")
    recorded = None
    if cur.carry_over_to:
        try:
            recorded = ops.resolve(cur.carry_over_to)
        except InvalidInput:
            recorded = None
    asked = ops.resolve(ref) if ref is not None else None
    if recorded is not None and joinable(recorded) and recorded.public_id != cur.public_id:
        if asked is not None and asked.public_id != recorded.public_id:
            raise close_in_progress(recorded.key)
        return recorded
    # No target recorded, or the recorded one is no longer open: take the
    # asked one, else the default (None is fine while nothing is unfinished).
    target = asked if asked is not None else default_target(cur, ops.sprints())
    if target is not None:
        check_target(cur, target)
        return target
    if cur.carry_over_to and ops.has_unfinished(cur):
        raise target_required(cur.carry_over_to)
    return None
