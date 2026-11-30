"""Backend-neutral storage errors (SLS-2.1).

Adapters raise these instead of leaking SQLAlchemy ``IntegrityError`` or calling
``flask_smorest.abort`` directly. ``create_app`` registers one HTTP error handler
per type so status codes stay identical across backends:

    NotFound            -> 404
    Conflict            -> 409
      LockHeld          -> 409   (resource lease taken;    code="lock_held")
      LockNotHeld       -> 409   (not the lease's holder;  code="lock_not_held")
        LeaseNotHeld    -> 409   (not the TASK lease's owner/no lease/expired; code="lease_not_held")
        AlreadyComplete -> 409   (task already done;       code="already_complete")
        TaskHeld        -> 409   (claim-by-id: another owner holds the task; code="task_held")
        NotClaimable    -> 409   (claim-by-id: the task is not todo;          code="not_claimable")
      TimerRunning      -> 409   (TIME-3: the principal's timer runs on another task; code="timer_running")
      MemberChanged     -> 409   (2484f2cf: the membership changed between the route's read and its write)
    VersionConflict     -> 412   (optimistic-lock / If-Match mismatch)
    InvalidInput        -> 422   (TIME-3: a value the storage layer refuses, e.g. a non-conforming project slug)
      ReportTooLarge    -> 422   (BILLING-4: a report read would exceed its source-item bound; ``code`` is
                                  for the route to send: the generic 422 handler does not put it on the wire)
    NotPermitted        -> 403   (TIME-3: the actor may not do this at all, e.g. an agent starting a timer)
    BackendUnavailable  -> 503   (Postgres down / DynamoDB throttle after retries)

The two lock errors are ``Conflict`` SUBCLASSES on purpose: Flask resolves an
error handler by walking the exception's MRO, so the already-registered 409
handler covers them and no new status code enters the contract.
"""
from __future__ import annotations

import re


class StorageError(Exception):
    """Base class for all backend-neutral storage errors."""


class NotFound(StorageError):
    """A requested entity (project/epic/task/... by slug/key/public_id) is absent."""


class Conflict(StorageError):
    """A uniqueness constraint was violated (duplicate key / reservation value)."""


class LockHeld(Conflict):
    """Acquire lost: the resource lease is held by a live holder (-> 409).

    Deliberately a ``Conflict`` subclass, so the existing 409 handler catches it
    and NO new HTTP code is introduced. It is NOT a ``VersionConflict``: 412 is
    reserved for ``If-Match`` optimistic locking and overloading it would blur two
    different contracts. Callers disambiguate on the machine-readable ``code``.

    Carries the current holder so the blueprint can answer the only question the
    loser actually has — who has it and until when (``{"code", "resource",
    "holder", "expires_at", "fence"}`` + a ``Retry-After``).
    """

    code = "lock_held"

    def __init__(self, resource: str, holder: str | None = None,
                 expires_at=None, fence: int | None = None):
        super().__init__(f"Resource lease '{resource}' is held.")
        self.resource = resource
        self.holder = holder
        self.expires_at = expires_at
        self.fence = fence


class LockNotHeld(Conflict):
    """Renew/release rejected: the caller is not the current holder (-> 409).

    Raised when the holder or the fence does not match, or the lease already
    expired. Renew NEVER resurrects an expired lease — a paused holder must not
    silently reclaim a resource another agent has already taken.
    """

    code = "lock_not_held"

    def __init__(self, resource: str, message: str | None = None):
        super().__init__(message or f"Resource lease '{resource}' is not held by you.")
        self.resource = resource


class LeaseNotHeld(LockNotHeld):
    """Task-lease renew rejected: not the owner, no lease, or already expired (-> 409).

    A ``LockNotHeld`` SUBCLASS purely so the ``_lock_conflict`` handler already
    registered in ``create_app`` serves it unchanged (Flask walks the MRO): same
    409, same envelope, no ``Retry-After`` (a lost task lease is not retryable —
    re-claim via ``claim-next`` instead), and 412 stays reserved for ``If-Match``.
    ``code`` distinguishes it from the resource-lease conflict.
    """

    code = "lease_not_held"

    @classmethod
    def for_task(cls, display: str, *, agent: str, owner: str | None,
                 lease_expires_at, now, status: str | None = None,
                 terminal_statuses: tuple = ()) -> "LeaseNotHeld":
        """Build the 409 with a message that is BYTE-IDENTICAL on both backends.

        Both adapters call this with their own pre-read state, so the observable
        error body cannot drift between Postgres and DynamoDB (backend parity is a
        hard rule). Timestamps are deliberately NOT interpolated: Postgres stores
        the lease naive-UTC and DynamoDB stores an offset-bearing ISO string, so
        embedding one would make the two messages differ.

        Both ``lease_expires_at`` and ``now`` MUST be passed as aware-UTC (each
        adapter normalises with ``storage.locks.as_utc``): the Postgres
        ``tasks.lease_expires_at`` column is ``TIMESTAMP WITHOUT TIME ZONE`` and
        reads back NAIVE, while ``models.utcnow()`` is aware, so comparing the
        raw pair would raise ``TypeError`` instead of returning a 409.

        The reason it is a diagnosis rather than a single flat message: on a 409
        the agent has to decide whether to re-claim (expired/reclaimed) or to
        stop entirely (never was its task), and those are opposite actions.
        """
        if owner != agent:
            message = (f"Task lease for '{display}' is not held by '{agent}' "
                       f"(owner: {owner!r}).")
        elif status is not None and status in terminal_statuses:
            message = (f"Task '{display}' is already '{status}' — a finished "
                       f"task's lease cannot be renewed. Stop beating on it.")
        elif lease_expires_at is None:
            message = (f"Task '{display}' has no active lease — claim it with "
                       f"claim-next before renewing.")
        elif lease_expires_at <= now:
            message = (f"The lease on task '{display}' has already expired — a "
                       f"renew never revives an expired lease, because the task "
                       f"may already have been reclaimed. Re-claim it with "
                       f"claim-next.")
        else:
            # The pre-read says owner+live, yet the guarded write still lost:
            # the row moved between the read and the write (a concurrent
            # complete/release/re-claim). Deliberately generic — the caller's
            # only safe move is to re-read — and identical on both backends.
            message = (f"The lease on task '{display}' changed while renewing it "
                       f"— re-read the task and re-claim it if you still need it.")
        return cls(f"task:{display}", message)

    @classmethod
    def for_completion(cls, display: str, *, agent: str | None,
                        owner: str | None) -> "LeaseNotHeld":
        """Build the 409 for a guarded ``complete`` that lost, byte-identical on
        both backends (same rationale as ``for_task``: both adapters classify
        from a FRESH re-read after the guarded write loses, and no timestamp
        is interpolated — the guard is time-independent, see ``complete_task``).

        Three shapes: the caller asserted no agent at all (reachable on the
        DEFAULT local config — auth off, ``agent`` omitted — so it is the
        first message a human is likely to see); the owner genuinely differs
        from the asserted agent; or the row moved between the read and the
        write (a concurrent claim-next/release/complete) — the generic
        catch-all."""
        if agent is None:
            message = (f"Task '{display}' is owned by {owner!r} and the "
                       f"request asserted no agent, so it cannot be "
                       f"completed. Send 'agent' naming yourself as the "
                       f"owner, or 'on_behalf_of' naming the current owner, "
                       f"or re-claim it with claim-next.")
        elif owner != agent:
            message = (f"Task '{display}' is owned by {owner!r} — {agent!r} "
                       f"cannot complete it. Re-claim it with claim-next, or "
                       f"complete it deliberately with 'on_behalf_of' naming "
                       f"the current owner.")
        else:
            message = (f"The claim on task '{display}' changed while completing "
                       f"it — re-read the task and re-claim it if you still "
                       f"need it.")
        return cls(f"task:{display}", message)


    @classmethod
    def for_change(cls, display: str, *, agent: str | None, owner: str,
                   release: bool = False) -> "LeaseNotHeld":
        """1db68968 / 5d0a60ff: a release, ``/status`` or PATCH refused because
        the task is held by another owner. Byte-identical on both backends:
        built from the same read the guard was evaluated on, no timestamp."""
        verb = "released" if release else "changed"
        # Lead with the owner's fix, ``agent``, in BOTH shapes: on the deployed
        # server the identity fallback is a namespaced alias, so an owner that
        # omits ``agent`` lands in the second shape, and must not be steered
        # to the take-over (reliability-reviewer F1 on 55c6f11).
        fix = ("If it is your task, send 'agent' with your agent slug. If it is "
               "not, ")
        how = ("take it over deliberately: send the release with the If-Match "
               "of a read you have checked" if release else
               "take it over first with a release that sends If-Match")
        who = ("the request named no agent" if agent is None
               else f"not {agent!r}")
        message = (f"Task '{display}' is held by {owner!r}, {who}, so it "
                   f"cannot be {verb}. {fix}{how}, or ask a project admin or "
                   f"manager.")
        return cls(f"task:{display}", message)


class AlreadyComplete(LockNotHeld):
    """Re-completion rejected: the task is already terminal (-> 409, code="already_complete").

    A ``LockNotHeld`` SUBCLASS purely so the already-registered ``_lock_conflict``
    handler serves it unchanged (Flask walks the MRO): same 409 envelope with a
    machine-readable ``code`` and ``resource``, no ``Retry-After`` (not
    retryable), and 412 stays reserved for ``If-Match``.
    """

    code = "already_complete"

    @classmethod
    def for_task(cls, display: str, *, status: str = "done") -> "AlreadyComplete":
        """``status`` is any of ``TERMINAL_STATUSES`` (``done``, ``superseded``,
        ``cancelled``) — completing a task is rejected once it has reached
        ANY of them, not just ``done``."""
        if status == "done":
            message = (f"Task '{display}' is already done — completing it "
                       f"again would overwrite its completion and attribute "
                       f"this commit to whoever actually finished it. If "
                       f"this is a retry of your own completion, treat this "
                       f"409 as success: the task is done, and its recorded "
                       f"commit is on the task.")
        else:
            message = (f"Task '{display}' is already '{status}' — a "
                       f"finished task cannot be completed. Re-open it with "
                       f"POST /status sending reopen: true first if that is "
                       f"really what you mean.")
        return cls(f"task:{display}", message)

    @classmethod
    def for_release(cls, display: str, *, status: str) -> "AlreadyComplete":
        """Release of a task already in ``TERMINAL_STATUSES`` (3961c535): same
        409 ``already_complete`` envelope as a re-completion, with a release-
        specific message. Releasing it would reset it to an open status and let
        claim-next hand finished or replaced work out again."""
        message = (f"Task '{display}' is already '{status}' — a finished task "
                   f"cannot be released (that would hand finished or replaced "
                   f"work out again). Re-open it with POST /status sending "
                   f"reopen: true first if that is really what you mean.")
        return cls(f"task:{display}", message)


class TaskHeld(LockNotHeld):
    """9e44bf07: ``POST /tasks/{id}/claim`` lost because the task is held
    (-> 409, code="task_held").

    Held means it has an owner and ``claim-next`` would not hand it out either:
    a ``todo`` task owned by someone else, or an ``in_progress`` task whose
    lease is live (or which has no lease at all — a task claimed by
    ``PATCH owner`` is never reclaimable). A ``LockNotHeld`` subclass so the
    registered ``_lock_conflict`` handler serves it unchanged, with no
    ``Retry-After``: the caller should pick other work, or re-try after the
    owner's lease could have expired. The message names no timestamp, so it
    is byte-identical on both backends."""

    code = "task_held"

    def __init__(self, resource: str, message: str | None = None, *,
                 owner: str | None = None):
        super().__init__(resource, message)
        # Rides the 409 body (``_lock_conflict``) so a client can tell "held
        # by me" — a retried claim that already landed — from "held by
        # someone else" without parsing the message (reliability P2-2).
        self.owner = owner


class NotClaimable(LockNotHeld):
    """9e44bf07: ``POST /tasks/{id}/claim`` refused because the task is in a
    status ``claim-next`` never hands out (-> 409, code="not_claimable").

    ``blocked``/``deferred``/``done``/``superseded``/``cancelled``, or an
    ``in_progress`` task with no owner. Distinct from ``task_held`` because
    the two need opposite actions: ``task_held`` may become claimable when the
    owner's lease lapses, ``not_claimable`` never will until someone changes
    its status. 409 (not 422) to match ``already_complete``: the request is
    well-formed, the task's state conflicts with it."""

    code = "not_claimable"


def claim_refusal(display: str, *, status: str, owner: str | None,
                  lease_expires_at, now, agent: str) -> LockNotHeld | None:
    """The claim-by-id decision, shared by both adapters (9e44bf07).

    Returns ``None`` when ``claim-next`` would consider this task claimable
    by ``agent`` — EXACTLY its predicate (``services.claim_next_task``,
    ``DynamoStorage._claim_candidate``):

        (status = todo AND (owner IS NULL OR owner = agent))
        OR (status = in_progress AND lease_expires_at IS NOT NULL
            AND lease_expires_at < now)

    so an expired lease held by ANYONE is stealable, as claim-next steals it.
    Otherwise returns the 409 to raise, with a message that is identical on
    both backends (no timestamp interpolated). ``lease_expires_at`` and ``now``
    MUST be aware UTC (``locks.as_utc``), for the reason ``LeaseNotHeld.for_task``
    gives.

    This is a classification of a read, NOT the guard: each adapter's
    atomic write (a row lock on Postgres, a ``ConditionExpression`` on
    DynamoDB) is what makes a claim exclusive."""
    if status == "todo" and (owner is None or owner == agent):
        return None
    if (status == "in_progress" and lease_expires_at is not None
            and lease_expires_at < now):
        return None
    resource = f"task:{display}"
    if status not in ("todo", "in_progress") or owner is None:
        return NotClaimable(resource, (
            f"Task '{display}' is '{status}', not todo, so it cannot be "
            f"claimed. Only a todo task (or an in_progress task whose lease "
            f"has expired) is claimable; change its status first if you mean "
            f"to work it."))
    if owner == agent:
        return TaskHeld(resource, (
            f"Task '{display}' is already held by you ({agent!r}). Keep it "
            f"alive with POST /renew; a second claim does not extend it (a task "
            f"with no lease cannot be renewed: release it and claim it again)."),
            owner=owner)
    if status == "todo" or lease_expires_at is None:
        # Neither shape is ever reclaimed by claim-next: its reclaim branch
        # covers only an in_progress task with an expired lease.
        return TaskHeld(resource, (
            f"Task '{display}' is held by {owner!r} and will not be reclaimed "
            f"automatically (only an in_progress task's expired lease is). "
            f"Ask its owner to release it, or "
            f"take it over with a release that sends If-Match."), owner=owner)
    return TaskHeld(resource, (
        f"Task '{display}' is held by {owner!r}. Pick other work, or claim it "
        f"again after its lease has expired."), owner=owner)


class TimerRunning(Conflict):
    """TIME-3: ``start_timer`` without ``switch`` while the principal's one
    running timer (H9) is on ANOTHER task (-> 409, code="timer_running").

    ``entry`` is the running ``TimeEntryDTO``. It may belong to a different
    project. The HTTP layer (``app/__init__.py`` ``_timer_running``, TIME-4) puts
    it in the body ONLY when it is the verified caller's own entry (a person's
    own time needs no billing, human decision 2026-11-16); never otherwise.
    ``str(err)`` never names it."""

    code = "timer_running"

    def __init__(self, entry):
        super().__init__("A timer is already running on another task. Stop it, "
                         "or start this one with switch to stop it and start "
                         "this one atomically.")
        self.entry = entry


class MemberChanged(Conflict):
    """A conditional membership write lost a race (2484f2cf) (-> 409).

    The members routes decide what a caller may do from the membership they
    READ; the write is then conditional on that membership being unchanged
    (still absent, or the same role, billing and name). When it is not, this
    request's write is refused and the caller must re-read and decide again.
    (On DynamoDB a write that landed but whose response was lost can, after
    botocore's automatic retry, fail its own condition, so the message does not
    claim "nothing was written"; a re-read shows the true state.) A ``Conflict``
    subclass, so the existing generic 409 handler renders it and no new status
    code or body shape enters the contract."""

    def __init__(self, message: str | None = None):
        super().__init__(message or (
            "The membership changed while this request was in flight. Re-read "
            "it and retry."))


class InvalidInput(StorageError):
    """TIME-3: a value the storage layer refuses (-> 422). The message is safe
    to return to the caller verbatim."""


class ReportTooLarge(InvalidInput):
    """BILLING-4: a report's range reads would exceed
    ``report.MAX_SOURCE_ITEMS`` (-> 422 through the ``InvalidInput`` handler).
    Raised instead of returning a partial result: a truncated report would
    silently under-bill. The caller narrows the date range."""

    code = "report_too_large"


class RunReadTooLarge(ReportTooLarge):
    """CCPLUGIN-12/13: an agent-run list or summary would read more than
    ``telemetry.MAX_RUNS_READ`` runs (-> 422 ``code=too_many_runs`` through the
    ``ReportTooLarge`` handler). Never a partial result: narrow the range."""

    code = "too_many_runs"


class NotPermitted(StorageError):
    """TIME-3: the actor may not perform this operation at all (-> 403), e.g. an
    agent starting a timer (H10). The message is safe to return verbatim."""


class VersionConflict(StorageError):
    """Optimistic-lock mismatch: the caller's If-Match version is stale (-> 412)."""


_VERSION_TOKEN_RE = re.compile(r"[0-9]+")


def version_token_matches(current: int, expected: str) -> bool:
    """True iff the parsed ``If-Match`` token names ``current`` numerically
    (``"03"`` == ``3``). ASCII digits only; deliberately no ``int()`` (Python
    raises ValueError on >4300 digits, which would turn a long header into a
    500) and no ``str.isdigit`` (it accepts ``'³'``). Anything else -- ``*``,
    junk, `` 3``, ``+3`` -- is a mismatch, i.e. the same 412 as before."""
    if not isinstance(expected, str) or not _VERSION_TOKEN_RE.fullmatch(expected):
        return False
    return (expected.lstrip("0") or "0") == str(current)


class BackendUnavailable(StorageError):
    """The backend is unreachable/throttled after retries (-> 503)."""


class RunFrozen(Conflict):
    """TELEM-2: a post with a HIGHER seq to an agent run its producer already
    closed (completed/released/aborted) -> 409 ``code=run_frozen``. An equal or
    lower seq is not this error: it is a 200 ``applied: false`` retry. A run the
    reaper closed is a soft freeze and never raises it. Permanent for a spool:
    drop the post, never retry it."""

    code = "run_frozen"

    def __init__(self, run_id: str):
        super().__init__("This agent run is closed; a later post cannot change it.")
        self.run_id = run_id
