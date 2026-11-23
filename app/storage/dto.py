"""Backend-neutral Data Transfer Objects (SLS-2.1).

The storage layer returns these frozen dataclasses instead of live SQLAlchemy
ORM objects, decoupling the HTTP/serialization layer from any one backend. Both
the reference PostgreSQL adapter and the DynamoDB adapter (`dynamo.py`) build these.

Attribute names are chosen to match the source fields the Marshmallow ``*Out``
schemas dump, so ``SomeOut().dump(dto)`` produces byte-for-byte the same JSON the
API returned when it dumped an ORM object.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from ..models import Priority, TaskStatus
from .clients import effective_client_id as _effective_client_id


@dataclass(frozen=True)
class ProjectDTO:
    public_id: str
    slug: str
    name: str
    description: str | None
    default_branch: str
    created_at: datetime
    updated_at: datetime
    #: CLIENT-1: the project's own client override (the client's ``public_id``),
    #: or ``None``. A project's effective client IS this value (CLIENT-4).
    client_id: str | None = None
    #: SPRINT-11 (H-S9): claim-next with no ``sprint`` filter tries the project's
    #: active sprint first, then falls back to the unfiltered claim. Default off.
    claim_prefers_active_sprint: bool = False
    #: SPRINT-12 (H-S6): the STORED policy (``off``/``advisory``/``enforced``),
    #: ``None`` = never set (the server default applies; ``app/sprint_policy.py``).
    sprint_policy: str | None = None
    #: SPRINT-12: informational date agents are told enforcement may start.
    sprint_enforce_after: date | None = None


@dataclass(frozen=True)
class ClientDTO:
    """A client of the studio (CLIENT-1). ``public_id`` is the cross-backend id
    (a canonical uuid). ``currency`` is one ISO 4217 code. ``portal_settings`` is
    PER PROJECT (task 18b3aaaf): the settings of the (client, project) pair when
    the DTO was read THROUGH a project (``list_project_clients``,
    ``set_client_portal_settings``, ``client_billing_inputs``), and always
    ``None`` from a global client read (``get_client``, ``list_clients``,
    create/update/archive), which has no project. ``None`` is the defaults,
    which show the client nothing of time or money (H3). ``archived_at`` is set
    once archived; clients are never hard-deleted.
    Built by both adapters from CLIENT-2."""
    public_id: str
    name: str
    currency: str
    portal_settings: dict | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ClientMemberDTO:
    """A client USER linked to a client (ACCESS-5). ``principal_sub`` is the
    verified Cognito ``sub``; a principal is linked to at most one client.
    ``client_id`` is the client's ``public_id``."""
    principal_sub: str
    client_id: str
    created_at: datetime


@dataclass(frozen=True)
class AgentDTO:
    public_id: str
    project: str | None          # the owning project's slug
    slug: str
    display_name: str | None
    kind: str
    created_at: datetime


@dataclass(frozen=True)
class EpicDTO:
    public_id: str
    key: str
    title: str
    description: str | None
    section: str
    position: float
    #: CLIENT-1: the epic's client override (``None`` = inherit the project's).
    client_id: str | None = None
    #: CLIENT-4: ``client_id ?? project.client_id``, computed on read, never
    #: stored and never in a change snapshot.
    effective_client_id: str | None = None
    #: SPRINT-6: the KEYS of the epic's current sprints, sorted (a set; H-S3).
    sprints: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CommitRefDTO:
    sha: str
    repo: str | None
    test_summary: str | None
    created_at: datetime


@dataclass(frozen=True)
class NoteDTO:
    author: str | None
    body: str
    created_at: datetime
    #: ACCESS-7: ``internal`` (default) or ``client`` (``storage.clients``).
    visibility: str = "internal"
    #: L8 (ACCESS-7): the ASSERTED author, unverified (``storage.authorship``);
    #: ``author`` is the verified caller when a token was present.
    author_label: str | None = None
    #: PORTAL-2: the client a note was made AS (a portal comment), else ``None``
    #: (staff notes). Never on a schema.
    client_id: str | None = None


@dataclass(frozen=True)
class ClientApprovalDTO:
    """PORTAL-2: one client sign-off on a task (``record_client_approval``)."""
    public_id: str
    task_pubid: str
    client_id: str
    decision: str  # "approve" | "request_changes"
    comment: str | None
    agent_sub: str | None
    created_at: datetime


@dataclass(frozen=True)
class ProjectNoteDTO:
    """A note in the merged project-wide feed, tagged with its scope/source."""
    scope: str                   # "task" | "epic"
    task: str | None
    epic: str | None
    author: str | None
    body: str
    created_at: datetime
    visibility: str = "internal"  # ACCESS-7
    author_label: str | None = None  # L8 (ACCESS-7), see NoteDTO


@dataclass(frozen=True)
class TaskDTO:
    public_id: str
    display_id: str
    key: str | None
    epic_key: str | None
    title: str
    description: str | None
    status: TaskStatus
    priority: Priority | None
    component: str | None
    proof_cmd: str | None
    status_note: str | None
    section: str
    owner: str | None
    lease_expires_at: datetime | None
    position: float
    version: int
    jira_issue_key: str | None = None
    jira_sync_error: str | None = None
    tags: list[str] = field(default_factory=list)
    commits: list[CommitRefDTO] = field(default_factory=list)
    notes: list[NoteDTO] = field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    #: CLIENT-1: the task's OWN client override (``None`` = inherit the epic's,
    #: then the project's). Never the effective client, which CLIENT-4 computes
    #: on read (``effective_client_id``).
    client_id: str | None = None
    #: STATUSLOG-3: the read view of the status clock, built by both adapters
    #: through ``status_clock.read_clock`` (``None`` = no clock recorded, or a
    #: clock that is not timing the current status). ``status_seconds`` is the
    #: cumulative CLOSED whole seconds per status; the open interval is not in it.
    status_entered_at: datetime | None = None
    status_seconds: dict | None = None
    #: CLIENT-4: ``client_id ?? epic.client_id ?? project.client_id``, computed
    #: on read, never stored and never in a change snapshot. ``iter_tasks``
    #: (export / SPEC render) leaves it ``None``.
    effective_client_id: str | None = None
    #: SPRINT-5: the KEY of the task's current sprint (``None`` = no sprint) and
    #: when it joined it (the open membership interval). Sprint keys are
    #: immutable, so the key is a stable pointer.
    sprint_key: str | None = None
    sprint_entered_at: datetime | None = None


@dataclass(frozen=True)
class ProjectFoldersDTO:
    """One principal's whole project-folder layout (``/me/project-folders``).

    ``folders`` is the STORED list of ``{"id", "name", "position", "projects"}``
    dicts, unfiltered -- the HTTP layer filters ``projects`` against the caller's
    current visible-project set before dumping. ``version`` is 0 (and ``folders``
    empty, ``updated_at`` None) for a principal who has never saved a layout."""
    folders: list
    version: int
    updated_at: datetime | None = None


@dataclass(frozen=True)
class MemberDTO:
    """A membership of a principal (an immutable Cognito ``sub``) in a project
    (ISO-1). Dormant: nothing enforces authorization from it yet. ``role`` is one
    of ``reader``/``writer``/``admin``; ``principal_name`` is an informational
    display label only (never an identity — authorization keys off ``principal_sub``)."""
    project_slug: str
    principal_sub: str
    principal_name: str | None
    role: str
    created_at: datetime
    #: ACCESS-4: explicit per-project ``billing`` grant (independent of role).
    #: Absent on legacy rows/items -> False. Billing is held iff
    #: ``role == "manager"`` or this is True; never implied by a global group.
    billing: bool = False


@dataclass(frozen=True)
class ReservationDTO:
    namespace: str
    value: int
    reserved_by: str | None
    note: str | None
    created_at: datetime


@dataclass(frozen=True)
class CounterDTO:
    namespace: str
    current_value: int


@dataclass(frozen=True)
class LockDTO:
    """An advisory lease over a caller-named resource OUTSIDE the server (LOCK-2).

    Not to be confused with either of the server's two existing exclusivity
    mechanisms: ``If-Match``/``version`` optimistic locking (per task, -> 412), and
    the per-task ``Lease`` behind ``claim-next``. This one keys on an arbitrary
    string — ``deploy:prod``, ``preview-env:<branch>``, ``worktree:<abs-path>`` —
    naming something the server does not own.

    ``holder`` is a SERVER-DERIVED identity. It must never be echoed from a
    request body: a client-supplied holder would let any writer renew or release
    anybody else's lease (``AGENT_MUTEX_DEEPDIVE.md`` §4.9.1). ``fence`` is the
    monotonic fencing token from the ``lock-fence`` counter; it is what makes a
    *stale* holder's renew/release fail loudly instead of stomping the agent that
    legitimately stole the resource after expiry.

    ``state`` is the EFFECTIVE state (``storage.locks.effective_state``): an
    expired-but-not-yet-reaped lease reports ``expired`` on both backends, so
    what a caller sees never depends on whether a sweep has run.

    ``ttl_seconds`` is the GRANTED TTL after clamping to ``LOCK_MAX_TTL`` — which
    may be less than the caller asked for. ``expires_at`` is server-authoritative;
    holders must re-read it from every renew response and never compute it locally.
    """
    resource: str
    holder: str
    fence: int
    state: str
    acquired_at: datetime
    expires_at: datetime
    ttl_seconds: int
    released_at: datetime | None
    note: str | None
    # Transport-only discriminator, NOT persisted and not part of the serialised
    # lock representation: True when this acquire created or STOLE the lease
    # (-> HTTP 201), False when it was an idempotent re-acquire by the holder that
    # already had it (-> HTTP 200 with the SAME fence and an extended expires_at,
    # §4.3). Only ``acquire_lock`` sets it; every read path leaves the default.
    is_new: bool = True


@dataclass(frozen=True)
class EventDTO:
    event_type: str
    agent: str | None
    # ``task_pubid`` is the related task's stable, cross-backend ``public_id``
    # (a uuid string), or ``None`` for events that reference no task. This is the
    # single task pointer exposed by ``EventOut`` and it is populated IDENTICALLY
    # on both backends (Postgres derives it from ``Event.task.public_id``; DynamoDB
    # surfaces the ``task_pubid`` stored on the event item). The old integer
    # ``task_id`` (a Postgres-only surrogate that was always ``None`` on DynamoDB)
    # is deliberately not carried into the response — it was never a stable
    # cross-backend pointer.
    task_pubid: str | None
    message: str | None
    payload: dict
    created_at: datetime
    #: L8 (ACCESS-7): the VERIFIED caller's Cognito sub (``storage.authorship``);
    #: ``agent`` stays the asserted value. Per-person time: the events read
    #: shows it only to billing holders or the caller themselves.
    agent_sub: str | None = None


@dataclass(frozen=True)
class StatusIntervalDTO:
    """One CLOSED status interval of a task (STATUSLOG-1): in ``status`` from
    ``entered_at`` until ``left_at``, then moved to ``to_status`` (``None`` when
    the task was deleted). ``task_pubid`` is the stable cross-backend task
    pointer and outlives the task. ``epic_key`` is as of the transition.
    ``actor_sub`` is the server-verified caller or ``None``; ``actor_label`` is a
    display label only, never an identity. ``source`` is one of
    ``models.STATUS_INTERVAL_SOURCES``. ``task_version`` is the task's version
    BEFORE the transition (unique per transition). Built identically by both
    adapters."""
    task_pubid: str
    epic_key: str | None
    status: TaskStatus
    entered_at: datetime
    left_at: datetime
    to_status: TaskStatus | None
    actor_sub: str | None
    actor_label: str | None
    source: str
    task_version: int


@dataclass(frozen=True)
class ReportTupleDTO:
    """One clipped slice of time for a report (BILLING-4), built by the shared
    ``app/storage/report.py`` from both adapters' range reads, so the two
    backends return identical lists.

    ``kind`` is ``"tracked"`` (a person's time entry; ``principal_sub`` set,
    ``status`` ``None``) or ``"status"`` (a task's time in ``status``;
    ``principal_sub`` always ``None``: time-in-status is the task's, not a
    person's). ``status`` is never a terminal one (``done``, ``superseded``,
    ``cancelled``): time spent finished is not reported, open or closed
    (``report.TERMINAL_STATUSES``, task 061273c8).
    ``start``/``end`` are aware UTC, already clipped to the report
    range ``[start, end)``; ``seconds`` is that span in whole seconds (floored
    once per slice, never 0). One tuple per source item (time entry, closed
    interval, or the task's open interval), so later code can price each slice
    at its own time (H6 effective-dated rates; a slice that crosses a rate
    change is BILLING-3's to split) and group however it needs
    (``report.totals``). ``open`` is True when the source is still running at
    the read's ``now`` (a timer under the cap, or the task's current status):
    its unclipped end is ``now``, so a later read can grow it. Open slices
    are provisional: invoicing prices closed slices only.

    Effective client (CLIENT-4's rule, computed on read and never stored):
    ``task_client_id ?? epic_client_id ?? project_client_id`` -- the
    ``effective_client_id`` property. These are the RAW client ``public_id``
    overrides as stored at READ time (current state, not as-of the work:
    re-running last month after a reassignment moves the time to the new
    client). Resolve them against the project's live attachments before
    scoping anything by client. ``epic_key`` is ``None`` when it names no
    existing epic. ``task_exists`` is False when the task has been deleted:
    then ``task_client_id`` and ``epic_key`` are the task's override and epic
    AT THE DELETE (its deleted-task record, task faffc225; the epic's client
    is still the epic's current override), so the cascade is the same one a
    report run just before the delete would have used. The override may
    name a client DETACHED since (it is history, not an override, and does
    not block a detach), which a live task's override never can. Then
    ``effective_client_id`` is that detached client: a consumer MUST NOT
    bill it or show it on that client's portal for this project, and MUST
    NOT re-cascade such a slice to the epic or project client either (that
    would misbill the other way). Treat it as unattributed until a human
    decides (``d851eae2``, gating BILLING-5). Only a task deleted
    before those records existed has none (until ``75df6bc4`` backfills):
    then ``task_client_id`` is ``None`` and ``epic_key`` is the interval's
    snapshot (status) or ``None`` (tracked), and the time falls back to the
    epic or project client.

    Money-adjacent (H1, ACCESS-11, H3): a tracked tuple is a person's time.
    Serve tuples only behind ``require_project_billing``, or for staff with
    ``principal_sub`` forced to their own verified sub and ``include=
    {"tracked"}``. A client (portal) surface may only show totals grouped by
    client/project/epic/task, never by principal, and only when the (client,
    project) ``show_hours`` is set. Status tuples carry no person, but an
    ``in_progress`` slice equals the mover's TIME-5 auto-timer on a task one
    person works alone (the STATUSLOG-3 single-person collapse): serve status
    slices to a non-billing caller only at the level STATUSLOG-3 allows."""
    project: str
    kind: str
    task_pubid: str
    epic_key: str | None
    principal_sub: str | None
    status: str | None
    start: datetime
    end: datetime
    seconds: int
    open: bool
    task_exists: bool
    task_client_id: str | None
    epic_client_id: str | None
    project_client_id: str | None

    @property
    def effective_client_id(self) -> str | None:
        """CLIENT-4's cascade, through its ONE implementation (9be0e876)."""
        return _effective_client_id(self.task_client_id, self.epic_client_id,
                                   self.project_client_id)


@dataclass(frozen=True)
class ClientBillingInputsDTO:
    """PORTAL-3: everything one client's billing summary needs for one project,
    built by ``app/storage/client_billing.py`` (one implementation for both
    adapters). H3: only the client's OWN effective work, only AFTER the
    hand-over, only closed tracked time, never a person.

    ``client``: the client (its currency). ``tasks``: ``{task public_id: (title,
    epic_key or None)}`` for every existing task whose effective client is the
    client (``epic_key`` None when its epic is not visible to the client);
    ``sinces``: ``{task public_id: hand-over time or None}`` for the same keys.
    ``epics``: ``{epic_key: (epic public_id, title)}`` for the epics visible to
    the client. ``epic_ids``: ``{epic_key: epic public_id}`` for every epic key on
    ``tuples`` (visible or not; PRICING only, the key of an invisible epic must
    never reach a response). ``tuples``: closed tracked slices of those tasks,
    clipped at each task's ``since``, with ``principal_sub`` removed.
    ``rates``: the project's rates plus the client's own (``RateDTO``; pricing
    input only, never serialised to a client)."""
    client: ClientDTO
    tasks: dict
    sinces: dict
    epics: dict
    epic_ids: dict
    tuples: list
    rates: list


@dataclass(frozen=True)
class AuditEntryDTO:
    """One append-only audit entry (ACCESS-2). Exactly one of ``project`` (the
    owning project's slug) and ``client_id`` (a client ``public_id``) is set.
    ``actor_sub`` is the VERIFIED Cognito ``sub`` of whoever made the change.
    ``before``/``after`` are the JSON-object snapshots (``None`` when the action
    has none: ``create`` has no ``before``, ``delete`` no ``after``). ``at`` is
    the server clock, aware UTC. Audit entries are money data: serve them only
    behind the billing guard (H1, ACCESS-11). Built identically by both
    adapters."""
    public_id: str
    project: str | None
    client_id: str | None
    entity_type: str
    entity_id: str
    action: str
    actor_sub: str
    before: dict | None
    after: dict | None
    at: datetime


@dataclass(frozen=True)
class MilestoneDTO:
    """A per-project milestone (SPRINT-2; ``SPRINTS_DEEPDIVE.md`` §4.1): the
    target a sprint aims at. ``key`` is unique per project and immutable;
    ``state`` is ``open`` or ``closed``; ``version`` is the ETag (starts at 1,
    every update bumps it). ``due_date`` is informational, a calendar date.
    ``created_by_sub``/``created_by_label`` are the verified caller at create
    (``None`` in open local mode). Built identically by both adapters."""
    public_id: str
    key: str
    title: str
    description: str | None
    due_date: date | None
    state: str
    version: int
    created_at: datetime
    updated_at: datetime
    created_by_sub: str | None
    created_by_label: str | None


@dataclass(frozen=True)
class SprintDTO:
    """A per-project sprint (SPRINT-3; ``SPRINTS_DEEPDIVE.md`` §4.2). ``kind``
    is ``iteration`` (``milestone_key`` and both dates set) or ``backlog``
    (all three ``None``, state ``active``). ``state`` is ``planned``,
    ``active``, ``closing``, ``closed`` or ``cancelled``; ``version`` is the
    ETag. ``carry_over_to``/``closed_at`` are written by close (SPRINT-9).
    Built identically by both adapters."""
    public_id: str
    key: str
    name: str
    goal: str | None
    start_date: date | None
    end_date: date | None
    state: str
    kind: str
    milestone_key: str | None
    carry_over_to: str | None
    closed_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    created_by_sub: str | None
    created_by_label: str | None


@dataclass(frozen=True)
class SprintMembershipDTO:
    """One CLOSED sprint-membership interval (SPRINT-5; ``SPRINTS_DEEPDIVE.md``
    §4.4): ``entity_type`` (``task``/``epic``) ``entity_pubid`` was in
    ``sprint_key`` from ``joined_at`` until ``left_at``, then left for
    ``left_reason`` (to ``to_sprint_key``, ``None`` when removed or deleted).
    ``entity_pubid`` is the stable pointer and outlives the entity;
    ``entity_key`` is display only, as of the move. ``actor_sub`` is the verified
    caller or ``None``; ``actor_label`` is display only. ``entity_version`` is
    the task's version BEFORE the move (``None`` for epics). Append-only; built
    identically by both adapters.

    SPRINT-7: a history READ also returns the OPEN interval(s) synthesized from
    the current membership: ``left_at``, ``left_reason``, ``to_sprint_key``,
    the actor fields and ``entity_version`` are then all ``None``."""
    entity_type: str
    entity_pubid: str
    entity_key: str | None
    sprint_key: str
    sprint_pubid: str | None
    joined_at: datetime
    left_at: datetime | None
    left_reason: str | None
    to_sprint_key: str | None
    actor_sub: str | None
    actor_label: str | None
    entity_version: int | None


@dataclass(frozen=True)
class RateDTO:
    """One insert-only, effective-dated billing rate (BILLING-2; H6-H8).
    ``scope_type`` is ``client``/``project``/``epic``/``task`` and ``scope_id``
    that entity's ``public_id``. ``rate_kind`` is ``tracked``, ``agent`` or
    ``status:<status>``. ``amount_minor_per_hour`` is an integer in the minor
    units of ``currency`` (the scope's effective client's currency when the
    rate was written). ``effective_from``/``created_at`` are aware UTC;
    ``created_by_sub`` is the verified Cognito ``sub`` of the manager who set
    it. Money (H1, ACCESS-11): serve only behind the billing guard, through
    ``schemas.RateOut`` (money-marked). Built identically by both adapters."""
    public_id: str
    scope_type: str
    scope_id: str
    rate_kind: str
    amount_minor_per_hour: int
    currency: str
    effective_from: datetime
    created_by_sub: str
    created_at: datetime


@dataclass(frozen=True)
class TimeEntryDTO:
    """One span of a person's time on a task (TIME-2). ``ended_at`` is ``None``
    while the timer runs. ``task_pubid`` is the stable task pointer and outlives
    the task. ``principal_sub`` is the server-verified person (never an agent
    ``owner`` slug); ``principal_label`` is a display label only. ``source`` is
    one of ``models.TIME_ENTRY_SOURCES``. ``invoiced_at`` set means the entry is
    locked (Q2). ``version`` is the If-Match ETag. Per-person time is
    money-adjacent: serve it to its own person, and to anyone else only with
    billing on the project (ACCESS-11, TIME-4). Built identically by both
    adapters from TIME-3."""
    public_id: str
    project: str                  # the owning project's slug (billing is checked on it)
    task_pubid: str
    principal_sub: str
    principal_label: str | None
    started_at: datetime
    ended_at: datetime | None
    source: str
    note: str | None
    invoiced_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    # Transport-only discriminator, NOT persisted (the ``LockDTO.is_new``
    # pattern): True when ``start_timer`` started a timer (-> 201), False when it
    # was already running on this task (-> 200). Read paths leave the default.
    is_new: bool = False


@dataclass(frozen=True)
class ChangeDTO:
    """One entry in a project's change-log (UI-DELTA). ``seq`` is the per-project
    monotonic cursor; ``entity_pubid`` is the stable cross-backend ``public_id`` of
    the changed entity; ``snapshot`` is the entity's current lean DTO for
    ``op=upsert`` and ``None`` for ``op=delete`` (a tombstone). Built identically by
    both adapters, so the delta feed is byte-for-byte parity across backends."""
    seq: int
    entity_type: str
    entity_pubid: str
    op: str                       # "upsert" | "delete"
    version: int | None
    occurred_at: datetime
    snapshot: dict | None


@dataclass(frozen=True)
class DecisionDTO:
    public_id: str
    key: str | None
    title: str
    decision: str
    context: str | None
    consequences: str | None
    agent: str | None
    created_at: datetime


@dataclass(frozen=True)
class ChainStepDTO:
    step_name: str
    step_order: int
    agent: str | None
    status: str
    skip_justification: str | None
    output_ref: str | None


@dataclass(frozen=True)
class ChainRunDTO:
    public_id: str
    status: str
    started_by: str | None
    started_at: datetime
    finished_at: datetime | None
    steps: list[ChainStepDTO] = field(default_factory=list)


@dataclass(frozen=True)
class JiraConfigDTO:
    """Per-project Jira integration config (SLS-J3).

    Carries ONLY the ENCRYPTED token ciphertext (``api_token_encrypted``) — it
    must NEVER hold the plaintext token. The crypto boundary (``encrypt``/
    ``decrypt``) stays in the ``jira_config`` blueprint, so storage only ever
    persists/returns ciphertext and the plaintext never enters the storage layer.
    ``has_token`` is derived downstream from ``api_token_encrypted is not None``;
    the raw ciphertext is never dumped to API responses (see ``_config_to_out``).
    """
    base_url: str
    email: str
    api_token_encrypted: str | None
    jira_project_key: str
    enabled: bool
    cached_transitions: dict | None
    updated_at: datetime


@dataclass(frozen=True)
class IdempotentOutcome:
    """Result of an idempotency-guarded operation (claim-next / reserve).

    * ``replay_body`` set  -> a stored response was replayed; return it verbatim
      with ``replay_status``.
    * ``result`` set       -> a fresh DTO (TaskDTO / ReservationDTO).
    * both ``None``        -> nothing to do (e.g. claim-next found no task -> 204).
    """
    result: object | None = None
    replay_body: dict | None = None
    replay_status: int | None = None


@dataclass(frozen=True)
class ModelPriceDTO:
    """One insert-only, effective-dated model price row (TELEM-3). Global (no
    project). Amounts are integer minor units of ``currency``."""
    public_id: str
    price_class: str
    currency: str
    effective_from: datetime
    per_mtok_minor: dict
    per_request_minor: dict
    created_by: str
    created_at: datetime
