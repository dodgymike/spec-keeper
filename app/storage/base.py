"""The backend-neutral storage port (SLS-2).

``StorageBackend`` is the full method set the blueprints call via
``current_app.storage.<method>()``. It is defined as a ``typing.Protocol`` so an
adapter need only provide matching methods (structural typing) — the reference
``PostgresBackend`` and the ``DynamoBackend`` (SLS-3..SLS-6) both satisfy it.

Every method takes/returns backend-neutral values: primitives, ``dict`` payloads
already validated by Marshmallow, and the frozen DTOs from ``dto.py``. Methods
raise the backend-neutral errors from ``errors.py`` (never SQLAlchemy exceptions
or ``flask_smorest.abort``); the app maps those to HTTP status codes.

The method list is derived from the exhaustive access-pattern audit of every
blueprint (see ``STORAGE_ABSTRACTION_DEEPDIVE.md`` §1.2).
"""
from __future__ import annotations

from typing import Iterator, Protocol, runtime_checkable

from .dto import (
    AgentDTO,
    ChainRunDTO,
    ChainStepDTO,
    ChangeDTO,
    CounterDTO,
    DecisionDTO,
    EpicDTO,
    EventDTO,
    IdempotentOutcome,
    JiraConfigDTO,
    LockDTO,
    MemberDTO,
    NoteDTO,
    ProjectDTO,
    ProjectNoteDTO,
    ReservationDTO,
    TaskDTO,
)


@runtime_checkable
class StorageBackend(Protocol):
    # --- health ---------------------------------------------------------
    def ping(self) -> None: ...                                           # BackendUnavailable
    """Cheap liveness probe used by /readyz; returns None on success,
    raises BackendUnavailable on failure."""

    # --- projects -------------------------------------------------------
    def list_projects(self) -> list[ProjectDTO]: ...
    def get_project(self, slug: str) -> ProjectDTO: ...                       # NotFound
    def create_project(self, data: dict, *, creator_sub: str | None = None,
                       creator_name: str | None = None) -> ProjectDTO: ...     # Conflict; creator->admin member (atomic)
    def update_project(self, slug: str, patch: dict) -> ProjectDTO: ...       # NotFound
    def delete_project(self, slug: str) -> None: ...                          # NotFound; cascade

    # --- agents ---------------------------------------------------------
    def list_agents(self, slug: str) -> list[AgentDTO]: ...
    def upsert_agent(self, slug: str, data: dict) -> AgentDTO: ...

    # --- project membership (ISO-1; dormant — no enforcement yet) -------
    # ``principal_sub`` is the server-verified, immutable Cognito ``sub``; callers
    # MUST pass the identity proven by the auth layer, never a client-supplied one.
    def get_membership(self, project_slug: str,
                       principal_sub: str) -> MemberDTO | None: ...          # NotFound (project)
    def list_members(self, project_slug: str) -> list[MemberDTO]: ...        # NotFound (project)
    def add_member(self, project_slug: str, principal_sub: str,
                   principal_name: str | None, role: str) -> MemberDTO: ...  # NotFound; idempotent upsert
    def remove_member(self, project_slug: str, principal_sub: str) -> None: ...  # NotFound (project); idempotent
    def list_projects_for_principal(self,
                                    principal_sub: str) -> list[MemberDTO]: ...

    # --- epics ----------------------------------------------------------
    def list_epics(self, slug: str) -> list[EpicDTO]: ...
    def create_epic(self, slug: str, data: dict) -> EpicDTO: ...              # Conflict
    def get_epic(self, slug: str, key: str) -> EpicDTO: ...                   # NotFound
    def update_epic(self, slug: str, key: str, patch: dict) -> EpicDTO: ...   # NotFound
    def list_epic_notes(self, slug: str, key: str) -> list[NoteDTO]: ...
    def append_epic_note(self, slug: str, key: str, data: dict) -> NoteDTO: ...

    # --- tasks: CRUD ----------------------------------------------------
    def list_tasks(self, slug: str, flt: dict) -> list[TaskDTO]: ...
    def iter_tasks(self, slug: str) -> Iterator[TaskDTO]: ...                  # NotFound (project)
    """Yield EVERY task in the project in a single O(n) cursor pass (Postgres
    keyset ``id > last`` / DynamoDB ``ExclusiveStartKey``) — the scalable read for
    whole-project aggregation. Use this instead of offset-paging ``list_tasks`` to
    completion, which is O(n^2) on DynamoDB (offset re-reads from the start each
    page). Order is unspecified. The per-task nested COLLECTIONS
    (``commits``/``notes``) are NOT populated — they are the expensive per-task
    fan-out and aggregation callers don't need them; scalar fields and ``tags`` are
    populated. Identical contract on both backends."""
    def create_task(self, slug: str, data: dict) -> TaskDTO: ...             # Conflict/NotFound
    def get_task(self, slug: str, ident: str) -> TaskDTO: ...                # NotFound
    def update_task(self, slug: str, ident: str, patch: dict,
                    expected_version: str | None) -> TaskDTO: ...            # VersionConflict
    def delete_task(self, slug: str, ident: str) -> None: ...

    # --- tasks: the two atomic guarantees + lifecycle -------------------
    def claim_next(self, slug: str, agent: str, *, epic: str | None = None,
                   priority_max: str | None = None, component: str | None = None,
                   lease_ttl: int | None = None, idempotency_key: str | None = None,
                   serialize=None) -> IdempotentOutcome: ...
    def complete_task(self, slug: str, ident: str, data: dict,
                      expected_version: str | None) -> TaskDTO: ...
    def release_task(self, slug: str, ident: str, reset_to: str) -> TaskDTO: ...
    # Heartbeat for the PER-TASK lease that ``claim-next`` takes (LOCK-10) —
    # distinct from the advisory resource lease's ``renew_lock`` above, which
    # guards a caller-named resource OUTSIDE the server. One guarded write; the
    # guard is ``owner = :agent AND lease_expires_at IS NOT NULL AND
    # lease_expires_at > now AND status NOT IN <TERMINAL_STATUSES>`` (Postgres
    # ``UPDATE ... WHERE ... RETURNING``, DynamoDB ``UpdateItem``
    # ``ConditionExpression``) — never a read-then-write. The ``status`` term is
    # needed because ``set_status`` does NOT clear owner/lease the way
    # ``complete_task`` does, so a task set ``done`` that way would otherwise keep
    # a live, indefinitely extendable lease.
    # Raises NotFound (unknown project/task) and LeaseNotHeld (409) when the
    # caller is not the owner, the task is finished, has no lease, or the lease
    # already expired. An expired lease is NEVER revived — the task may already
    # have been legitimately reclaimed by claim-next, and reviving it would cause
    # exactly the double-work the heartbeat exists to prevent. (Precisely: ``now``
    # is captured at handler entry, so a lease that expires DURING the request
    # can still be extended if nobody has taken it — the ``owner`` term rejects
    # the beat the instant a reclaim lands, which is what makes the guarantee
    # safe. The property is "never revived once anyone else has taken it".)
    # It MUST NOT bump ``tasks.version``, MUST NOT write a change-log entry, and
    # MUST NOT touch ``updated_at`` — same carve-out and rationale as
    # ``record_jira_sync``'s D2 rule: a heartbeat beats every TTL/3 and would
    # otherwise invalidate every agent's cached ETag and flood the UI delta feed.
    # ``agent`` is keyword-only and REQUIRED so a blueprint cannot forget to pass
    # one and fall back to trusting a stale value.
    def renew_task_lease(self, slug: str, ident: str, *, agent: str,
                         lease_ttl: int | None = None) -> TaskDTO: ...
    def set_status(self, slug: str, ident: str, status: str, note: str | None,
                   has_note: bool, expected_version: str | None) -> TaskDTO: ...
    def add_commit(self, slug: str, ident: str, data: dict) -> TaskDTO: ...
    def list_task_notes(self, slug: str, ident: str) -> list[NoteDTO]: ...
    def append_task_note(self, slug: str, ident: str, data: dict) -> NoteDTO: ...
    def add_relation(self, slug: str, ident: str, target: str, kind: str) -> str: ...
    def list_relations(self, slug: str, ident: str) -> list[dict]: ...           # NotFound
    """Every edge touching task ``ident``, from that task's perspective. Each
    dict is ``{direction: "outgoing"|"incoming", kind, task, created_at}`` where
    ``task`` is the OTHER task's display id (its ``RelationOut`` representation)."""

    # --- reservations / counters (atomic reservation) ------------------
    def reserve_number(self, slug: str, namespace: str, *, reserved_by: str | None = None,
                       task_key: str | None = None, note: str | None = None,
                       idempotency_key: str | None = None,
                       serialize=None) -> IdempotentOutcome: ...
    def list_reservations(self, slug: str, namespace: str | None) -> list[ReservationDTO]: ...
    def list_counters(self, slug: str) -> list[CounterDTO]: ...

    # --- resource leases (advisory named-resource mutual exclusion) -----
    # The FOURTH concurrency guarantee: at most one live holder per
    # ``(project, resource)``, with a TTL, a monotonic fence, renew, release,
    # steal-on-expiry and admin force-break. Distinct from the other three —
    # ``claim-next`` hands you WORK, ``reserve_number`` hands you a NAME, this
    # hands you PERMISSION to touch something outside the server.
    #
    #   Postgres:  INSERT ... ON CONFLICT (project_id, resource) DO UPDATE ...
    #              WHERE state <> 'active' OR expires_at <= :now OR holder = :h
    #              RETURNING   -- zero rows => held-and-live => LockHeld (409)
    #   DynamoDB:  conditional PutItem on PK=P#<slug>, SK=LOCK#<resource> with
    #              attribute_not_exists(PK) OR #state <> :active
    #              OR expires_at <= :now OR holder = :holder
    #              -- ConditionalCheckFailedException => LockHeld (409)
    #
    # It is ADVISORY: it coordinates agents that call the API before touching the
    # resource; nothing intercepts `terraform apply`, `git commit`, or an editor.
    #
    # ``holder`` is keyword-ONLY and REQUIRED on every method that mutates a
    # lease, so a blueprint physically cannot forget to pass one and fall back to
    # a body field. It MUST be the server-verified identity (``current_identity()``),
    # NEVER echoed from the request body the way ``reserve_number``'s purely
    # informational ``reserved_by`` is — for a lease, trusting the body would let
    # any writer renew or release anybody else's lease (§4.9.1).
    #
    # Expiry is enforced INLINE by the conditional write on every acquire, never
    # by a sweep: DynamoDB's ``ttl`` attribute is GC-only (deletion lags up to
    # ~48 h) and ``reap_locks`` is hygiene. Errors are ``Conflict`` subclasses
    # (409) — deliberately never 412, which stays reserved for If-Match.
    def acquire_lock(self, slug: str, resource: str, *, holder: str,
                     ttl_seconds: int | None = None, note: str | None = None,
                     idempotency_key: str | None = None,
                     serialize=None) -> IdempotentOutcome: ...
    """Take (or steal an expired) lease. ``result`` is a LockDTO whose ``is_new``
    is True for a fresh acquire/steal and False for an idempotent re-acquire by
    the holder that already had it (SAME fence, extended ``expires_at``; not
    reentrant, no depth counter). ``ttl_seconds`` is clamped to LOCK_MAX_TTL, not
    rejected. Raises NotFound (project) / LockHeld (held by a live other)."""

    def renew_lock(self, slug: str, resource: str, *, holder: str, fence: int,
                   ttl_seconds: int | None = None) -> LockDTO: ...
    """Heartbeat: extend ``expires_at``. Raises LockNotHeld if the caller is not
    the holder, the fence is stale, or the lease already expired — a renew NEVER
    resurrects an expired lease, or a paused holder could silently reclaim a
    resource another agent has already taken."""

    def release_lock(self, slug: str, resource: str, *, holder: str,
                     fence: int) -> None: ...
    """Idempotent release: returns None whether the lease was active or already
    gone. Raises LockNotHeld when the resource is currently held LIVE by someone
    else (or by a later acquisition) — releasing another agent's lease must fail
    loudly, never succeed silently."""

    def break_lock(self, slug: str, resource: str, *, broken_by: str,
                   reason: str | None = None) -> None: ...
    """Admin force-break (the human escape hatch; agents must never call it).
    Unconditional. Raises NotFound when no lease row/item exists."""

    def get_lock(self, slug: str, resource: str) -> LockDTO | None: ...
    """Read one lease, or None if the resource has never been leased. Raises
    NotFound only for an unknown project."""

    def list_locks(self, slug: str, *, holder: str | None = None,
                   include_expired: bool = False) -> list[LockDTO]: ...
    """Leases for a project, ordered by ``resource``. Default: only LIVE ones
    (effective state ``active``). ``include_expired`` also returns expired /
    released / broken ones."""

    def reap_locks(self, slug: str, *, now=None) -> int: ...
    """Hygiene sweep: flip stored state ``active`` -> ``expired`` for leases past
    ``expires_at``; returns how many. Purely cosmetic — reclaim already happens
    inline in acquire, and every read path reports the effective state, so
    running this NEVER changes observable behaviour."""

    # --- events / notes-feed / decisions -------------------------------
    def create_event(self, slug: str, data: dict) -> EventDTO: ...
    def list_events(self, slug: str, flt: dict) -> list[EventDTO]: ...
    def list_project_notes(self, slug: str, flt: dict) -> list[ProjectNoteDTO]: ...
    def iter_project_notes(self, slug: str,
                           scope: str) -> Iterator[ProjectNoteDTO]: ...        # NotFound (project)
    """Yield EVERY note in the merged project feed for ``scope`` (``task``/``epic``/
    ``all``) in a single O(n) cursor pass — the scalable read for whole-project
    aggregation. Same rationale as ``iter_tasks``: replaces offset-paging
    ``list_project_notes`` to completion (O(n^2) on DynamoDB). Order is
    unspecified. Identical contract on both backends."""
    def list_decisions(self, slug: str) -> list[DecisionDTO]: ...
    def create_decision(self, slug: str, data: dict) -> DecisionDTO: ...

    # --- change-log (UI-DELTA) -----------------------------------------
    # Every UI-relevant mutation writes a change entry in the SAME transaction /
    # TransactWriteItems as the entity write (no lost-write gap). ``changes_head``
    # is the cheap cursor read; ``list_changes`` is the ascending delta query
    # (its HTTP endpoint lands in UI-DELTA-5).
    def changes_head(self, slug: str) -> int: ...                             # NotFound
    def list_changes(self, slug: str, since: int, limit: int) -> list[ChangeDTO]: ...  # NotFound
    # Batched fan-out head poll (UI-DELTA-10): the head map for MANY projects in one
    # call, so a multi-project dashboard replaces N per-project ``changes_head`` polls
    # with a single request. Returns ``{slug: {"cursor", "min_retained_seq"}}`` for
    # each EXISTING slug in ``slugs`` (unknown slugs are omitted, never errored — the
    # caller has already isolation-scoped the input to visible projects). Each value
    # is identical to what ``changes_head`` + the ``min_retained_seq`` watermark yield
    # for that project alone.
    def changes_heads_for(self, slugs: list[str]) -> dict[str, dict]: ...

    # --- chains ---------------------------------------------------------
    def create_chain_run(self, slug: str, ident: str, started_by: str | None) -> ChainRunDTO: ...
    def list_chain_runs(self, slug: str, task_ident: str | None = None, *,
                        limit: int = 200, offset: int = 0) -> list[ChainRunDTO]: ...
    def get_chain_run(self, slug: str, run_pubid: str) -> ChainRunDTO: ...
    def update_chain_run(self, slug: str, run_pubid: str, status: str | None) -> ChainRunDTO: ...
    def upsert_chain_step(self, slug: str, run_pubid: str, step_name: str,
                          data: dict) -> ChainStepDTO: ...

    # --- jira integration config (SLS-J3) ------------------------------
    # A per-project singleton. The stored token is ALWAYS ciphertext
    # (``api_token_encrypted``); the plaintext never crosses this port — the
    # blueprint encrypts before calling and decrypts (only for outbound Jira
    # calls) after reading. Create-once (Conflict) / update-existing (NotFound)
    # semantics are identical on both backends.
    def get_jira_config(self, slug: str) -> JiraConfigDTO | None: ...          # NotFound (project); None if unset
    def create_jira_config(self, slug: str, data: dict) -> JiraConfigDTO: ...  # NotFound (project); Conflict if one exists
    def update_jira_config(self, slug: str, data: dict) -> JiraConfigDTO: ...  # NotFound (project or config)
    def set_jira_transitions(self, slug: str, transitions: dict) -> None: ...  # NotFound (project or config)
    # Best-effort write-back of a Jira sync result (SLS-J4). Updates ONLY the two
    # task attributes ``jira_issue_key`` (set when ``issue_key`` is given) and
    # ``jira_sync_error`` (set to ``error``, i.e. cleared to None on success).
    # D2 (hard rule): it MUST NOT bump ``task.version`` and MUST NOT write a
    # change-log entry — this is best-effort background metadata that must not
    # perturb optimistic-locking (If-Match) or the UI delta feed. On error it MAY
    # emit the existing ``jira_sync_error`` audit event (the /events path — events
    # are NOT the change-log delta feed). Identical behaviour on both backends.
    def record_jira_sync(self, slug: str, task_ident: str, *,
                         issue_key: str | None = None,
                         error: str | None = None) -> None: ...                # NotFound (project or task)

    # --- ports (SPEC.md round-trip) ------------------------------------
    def import_spec(self, slug: str, parsed) -> dict: ...
    def render_spec_text(self, slug: str) -> str: ...

    # --- ports (PORT-8: full-fidelity JSON migration transport) --------
    # Lossless: carries EVERY task (keyed AND keyless); import is idempotent on
    # each task's stable ``public_id`` (not its key), so keyless tasks round-trip.
    def export_doc(self, slug: str) -> dict: ...
    def import_doc(self, slug: str, doc: dict) -> dict: ...
