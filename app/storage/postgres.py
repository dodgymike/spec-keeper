"""Reference storage adapter: PostgreSQL + SQLAlchemy (SLS-2).

This adapter is a *verbatim behaviour lift* of the logic that used to live in the
blueprints, ``services.py``, ``helpers.py`` and ``idempotency.py``. It keeps the
three concurrency guarantees exactly as they were:

* atomic claim   — delegates to ``services.claim_next_task`` (FOR UPDATE SKIP LOCKED)
* atomic reserve — delegates to ``services.reserve_number`` (INSERT ... ON CONFLICT)
* optimistic lock — ``_check_version`` mirrors the old ``check_if_match`` (-> 412),
  but compares numerically via ``version_token_matches``,
  run under a ``SELECT ... FOR UPDATE`` row lock (``_task(for_update=True)``,
  BOARDS-PRE-1) so the compare and the ``version`` bump are atomic

Blueprints now call ``current_app.storage.<method>()`` and receive frozen DTOs.
Each mutating method owns its transaction (flush -> build DTO -> commit) so the
returned DTO carries server-populated defaults (public_id, timestamps, version).
"""
from __future__ import annotations

import contextlib
import dataclasses
import json as _json
import uuid as _uuid
from collections.abc import Mapping
from datetime import timedelta
from datetime import timezone as _timezone

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from flask import current_app, has_app_context
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import aliased, joinedload, selectinload
from sqlalchemy.orm.exc import StaleDataError

from ..extensions import db
from ..idempotency import lookup_idempotent, store_idempotent
from ..models import (
    Agent,
    AgentRun,
    ModelPrice,
    AuditLog,
    ChainRun,
    ChainStep,
    Change,
    Client,
    ClientApproval,
    ClientMember,
    CommitRef,
    Counter,
    Decision,
    DeletedTask,
    Epic,
    EpicNote,
    Event,
    JiraProjectConfig,
    Lease,
    LeaseState,
    Milestone,
    Sprint,
    SprintMembership,
    EpicSprint,
    Priority,
    Project,
    ProjectClient,
    ProjectMember,
    Rate,
    RelationKind,
    Reservation,
    ResourceLock,
    StatusInterval,
    Tag,
    Task,
    TaskNote,
    TaskRelation,
    TaskStatus,
    TERMINAL_STATUSES,
    TimeEntry,
    UserProjectFolders,
    utcnow,
)
from ..services import (
    _next_lock_fence,
    apply_status_change,
    apply_timer_rules,
    claim_next_task,
    close_time_entry,
    insert_status_interval,
    task_epic_key,
    close_active_lease,
    import_doc as _import_doc_svc,
    import_spec as _import_spec_svc,
    log_event,
    record_change,
    reserve_number as _reserve_number_svc,
    stamp_claim,
    stop_task_timers,
)
from ..specmd import render_spec
from . import agent_runs as AR
from . import audit as AU
from . import client_billing as CBL
from . import model_prices as MP
from . import clients as CL
from . import keys as K
from . import locks as L
from . import milestones as MS
from . import sprints as SP
from . import sprint_close as SC_
from . import sprint_backfill as SB
from . import sprint_progress as SPG
from . import sprint_membership as SM
from . import sprint_port as SPP
from . import rates as RT
from . import reopen as RO
from . import report as RP
from . import status_clock as SC
from . import timers as T
from .base import (
    ANY_MEMBERSHIP,
    RESERVE_AUTOSEED_MAX_ITEMS,
    TIMER_MAX_RUNNERS_PER_TASK,
    ListPage,
    folders_conflict_message,
    max_task_key_number,
    reserve_autoseed_scan_exceeded_message,
    shaped_prefix_candidates,
    task_held_by_other,
)
from . import authorship as AUTH
from .changelog import (epic_snapshot, milestone_snapshot, project_snapshot,
                        sprint_snapshot, task_snapshot)
from .dto import (
    ModelPriceDTO,
    AgentDTO,
    AuditEntryDTO,
    ChainRunDTO,
    ChainStepDTO,
    ChangeDTO,
    ClientApprovalDTO,
    ClientDTO,
    ClientMemberDTO,
    CommitRefDTO,
    CounterDTO,
    DecisionDTO,
    EpicDTO,
    EventDTO,
    IdempotentOutcome,
    JiraConfigDTO,
    LockDTO,
    MemberDTO,
    MilestoneDTO,
    NoteDTO,
    ProjectDTO,
    ProjectFoldersDTO,
    ProjectNoteDTO,
    RateDTO,
    SprintDTO,
    SprintMembershipDTO,
    ReservationDTO,
    StatusIntervalDTO,
    TaskDTO,
    TimeEntryDTO,
)
from .errors import (
    AlreadyComplete,
    BackendUnavailable,
    Conflict,
    InvalidInput,
    LeaseNotHeld,
    LockHeld,
    LockNotHeld,
    MemberChanged,
    NotFound,
    NotPermitted,
    TimerRunning,
    VersionConflict,
    claim_refusal,
    version_token_matches,
)


# Format marker stamped on / accepted by the full-fidelity JSON document (PORT-8).
_EXPORT_FORMAT = "spec-server-full/v1"

# Keyset batch size for the cursor iterators (iter_tasks / iter_project_notes):
# each batch is one indexed ``id > last`` query, so the whole pass is O(n).
_ITER_BATCH = 500


# --------------------------------------------------------------------------- #
# ORM -> DTO converters
# --------------------------------------------------------------------------- #
# CLIENT-4: the composite override FKs to ``project_clients`` (models.py). An
# IntegrityError naming one of them means the client was detached between the
# override's attachment lookup and its write.
_CLIENT_OVERRIDE_FKS = frozenset({
    "fk_projects_client_attached", "fk_epics_client_attached", "fk_tasks_client_attached"})


class _ImportFkTrip(InvalidInput):
    """CLIENT-6: a JSON import tripped a client-override composite FK (a client
    detached after it was resolved). The ONLY error the import re-runs on; same
    body as ``CL.override_rejected()`` when it escapes (a 422)."""

    def __init__(self):
        super().__init__(CL.CLIENT_NOT_FOUND)


def _client_pubids(ids) -> dict:
    """CLIENT-4: integer client id -> public_id for ``ids`` in ONE query, and no
    query at all when none is set. Postgres stores the integer FK; the API speaks
    public_ids. List paths build one map per request, never a lookup per row."""
    want = {i for i in ids if i is not None}
    if not want:
        return {}
    rows = db.session.execute(
        sa.select(Client.id, Client.public_id).where(Client.id.in_(want))).all()
    return {i: str(pub) for i, pub in rows}


def _task_client_ids(t: Task) -> tuple:
    """(task, epic, project) integer overrides of a task. The epic hop counts only
    an epic in the task's OWN project: ``tasks.epic_id`` is a plain FK, so the
    schema does not enforce it (CLIENT-1, security P2)."""
    e = t.epic
    epic_cid = e.client_id if e is not None and e.project_id == t.project_id else None
    return t.client_id, epic_cid, t.project.client_id


def _task_clients(t: Task, cmap=None) -> tuple:
    """``(client_id, effective_client_id)`` public ids of a task."""
    ids = _task_client_ids(t)
    if cmap is None:
        cmap = _client_pubids(ids)
    own, epic_cid, project_cid = (cmap.get(i) if i is not None else None for i in ids)
    return own, CL.effective_client_id(own, epic_cid, project_cid)


def _project_dto(p: Project, cmap=None) -> ProjectDTO:
    if cmap is None:
        cmap = _client_pubids([p.client_id])
    return ProjectDTO(
        public_id=p.public_id, slug=p.slug, name=p.name, description=p.description,
        default_branch=p.default_branch, created_at=p.created_at, updated_at=p.updated_at,
        client_id=cmap.get(p.client_id) if p.client_id is not None else None,
        claim_prefers_active_sprint=bool(p.claim_prefers_active_sprint),
        sprint_policy=p.sprint_policy, sprint_enforce_after=p.sprint_enforce_after,
    )


def _agent_dto(a: Agent) -> AgentDTO:
    return AgentDTO(
        public_id=a.public_id, project=a.project.slug if a.project else None,
        slug=a.slug, display_name=a.display_name, kind=a.kind, created_at=a.created_at,
    )


def _member_dto(m: ProjectMember, slug: str) -> MemberDTO:
    return MemberDTO(
        project_slug=slug, principal_sub=m.principal_sub,
        principal_name=m.principal_name, role=m.role, created_at=m.created_at,
        billing=bool(m.billing),
    )


def _epic_dto(e: Epic, cmap=None) -> EpicDTO:
    project_cid = e.project.client_id
    if cmap is None:
        cmap = _client_pubids([e.client_id, project_cid])
    own = cmap.get(e.client_id) if e.client_id is not None else None
    return EpicDTO(
        public_id=e.public_id, key=e.key, title=e.title, description=e.description,
        section=e.section, position=e.position, client_id=own,
        effective_client_id=CL.effective_client_id(
            own, None, cmap.get(project_cid) if project_cid is not None else None),
        sprints=sorted(s.key for s in e.sprints),
    )


def _commit_dto(c: CommitRef) -> CommitRefDTO:
    return CommitRefDTO(sha=c.sha, repo=c.repo, test_summary=c.test_summary,
                        created_at=c.created_at)


def _note_dto(n, cmap=None) -> NoteDTO:
    """``cmap`` is the caller's ``_client_pubids`` of the notes' ``client_id``s
    (PORTAL-2); epic notes have no such column."""
    cid = getattr(n, "client_id", None)
    if cid is not None:
        cid = (cmap if cmap is not None else _client_pubids([cid])).get(cid)
    return NoteDTO(author=n.author, body=n.body, created_at=n.created_at,
                   visibility=CL.stored_note_visibility(n.visibility),
                   author_label=n.author_label, client_id=cid)


def _note_dtos(notes) -> list:
    """``_note_dto`` for each note with ONE client lookup for the lot."""
    notes = list(notes)
    cmap = _client_pubids(getattr(n, "client_id", None) for n in notes)
    return [_note_dto(n, cmap) for n in notes]


def _approval_dto(r: ClientApproval, client_pubid: str) -> ClientApprovalDTO:
    return ClientApprovalDTO(
        public_id=str(r.public_id), task_pubid=str(r.task_public_id),
        client_id=client_pubid, decision=r.decision, comment=r.comment,
        agent_sub=r.agent_sub, created_at=_utc(r.created_at))


def _task_since(t: Task):
    """PORTAL-2: ``CL.client_since`` of a task from the rows ``_task_client_ids``
    reads (the epic counts only in the task's own project)."""
    epic = t.epic
    if epic is not None and epic.project_id != t.project_id:
        epic = None
    return CL.client_since(
        t.client_changed_at, t.client_id is not None, epic is not None,
        epic.client_changed_at if epic is not None else None,
        epic is not None and epic.client_id is not None,
        t.project.client_changed_at)


def _clock_fields(t: Task) -> dict:
    """STATUSLOG-3: the task's status clock as a response shows it (the shared
    read rule, ``status_clock.read_clock``; DynamoDB builds it the same way)."""
    at, secs = SC.read_clock(t.status, t.status_entered_at,
                             t.status_entered_status, t.status_seconds)
    return {"status_entered_at": at, "status_seconds": secs}


def _sprint_fields(t: Task) -> dict:
    """SPRINT-5: the task's current sprint KEY and when it joined. A NULL
    ``sprint_id`` loads nothing; list paths eager-load ``Task.sprint``."""
    if t.sprint_id is None:
        return {"sprint_key": None, "sprint_entered_at": None}
    return {"sprint_key": t.sprint.key, "sprint_entered_at": _utc(t.sprint_entered_at)}


def _membership_dto(r: SprintMembership, sprint_pubid) -> SprintMembershipDTO:
    return SprintMembershipDTO(
        entity_type=r.entity_type, entity_pubid=str(r.entity_pubid),
        entity_key=r.entity_key, sprint_key=r.sprint_key,
        sprint_pubid=str(sprint_pubid) if sprint_pubid else None, joined_at=_utc(r.joined_at), left_at=_utc(r.left_at),
        left_reason=r.left_reason, to_sprint_key=r.to_sprint_key,
        actor_sub=r.actor_sub, actor_label=r.actor_label,
        entity_version=r.entity_version)


def _task_dto(t: Task, cmap=None) -> TaskDTO:
    client_id, effective = _task_clients(t, cmap)
    return TaskDTO(
        public_id=t.public_id, display_id=t.display_id, key=t.key,
        epic_key=t.epic.key if t.epic else None,
        title=t.title, description=t.description, status=t.status, priority=t.priority,
        component=t.component, proof_cmd=t.proof_cmd, status_note=t.status_note,
        section=t.section, owner=t.owner, lease_expires_at=t.lease_expires_at,
        position=t.position, version=t.version,
        jira_issue_key=t.jira_issue_key, jira_sync_error=t.jira_sync_error,
        tags=[tag.key for tag in t.tags],
        commits=[_commit_dto(c) for c in t.commits],
        notes=_note_dtos(t.notes),
        created_at=t.created_at, updated_at=t.updated_at, completed_at=t.completed_at,
        **_clock_fields(t),
        client_id=client_id, effective_client_id=effective,
        **_sprint_fields(t),
    )


def _status_interval_dto(r: StatusInterval) -> StatusIntervalDTO:
    return StatusIntervalDTO(
        task_pubid=r.task_public_id, epic_key=r.epic_key, status=r.status,
        entered_at=r.entered_at, left_at=r.left_at, to_status=r.to_status,
        actor_sub=r.actor_sub, actor_label=r.actor_label, source=r.source,
        task_version=r.task_version)


def _utc(dt):
    return dt.astimezone(_timezone.utc) if dt is not None else None


def _time_entry_dto(r: TimeEntry, slug: str, *, is_new: bool = False) -> TimeEntryDTO:
    """A ``time_entries`` row as stored (NOT capped; readers apply
    ``timers.capped``). Times normalised to aware UTC, as DynamoDB returns them."""
    return TimeEntryDTO(
        public_id=str(r.public_id), project=slug, task_pubid=str(r.task_public_id),
        principal_sub=r.principal_sub, principal_label=r.principal_label,
        started_at=_utc(r.started_at), ended_at=_utc(r.ended_at), source=r.source,
        note=r.note, invoiced_at=_utc(r.invoiced_at), version=int(r.version),
        created_at=_utc(r.created_at), updated_at=_utc(r.updated_at), is_new=is_new)


def _task_core_dto(t: Task, cmap: dict, *, effective: bool = True) -> TaskDTO:
    """Like ``_task_dto`` but WITHOUT the per-task ``commits``/``notes`` fan-out.
    For the ``iter_tasks`` cursor pass and the ``list_tasks``/``list_tasks_page``
    LIST projection, which populate scalar fields + ``tags`` (both loaded eagerly
    by the caller) but leave the two note/commit collections empty — see the
    ``iter_tasks`` Protocol contract and the list-endpoint docstrings.

    ``cmap`` is the caller's ONE per-request client map (``_client_pubids``).
    ``effective=False`` (``iter_tasks``) leaves ``effective_client_id`` None, as
    the DynamoDB adapter does there."""
    if effective:
        client_id, eff = _task_clients(t, cmap)
    else:
        client_id, eff = (cmap.get(t.client_id) if t.client_id is not None else None), None
    return TaskDTO(
        public_id=t.public_id, display_id=t.display_id, key=t.key,
        epic_key=t.epic.key if t.epic else None,
        title=t.title, description=t.description, status=t.status, priority=t.priority,
        component=t.component, proof_cmd=t.proof_cmd, status_note=t.status_note,
        section=t.section, owner=t.owner, lease_expires_at=t.lease_expires_at,
        position=t.position, version=t.version,
        jira_issue_key=t.jira_issue_key, jira_sync_error=t.jira_sync_error,
        tags=[tag.key for tag in t.tags], commits=[], notes=[],
        created_at=t.created_at, updated_at=t.updated_at, completed_at=t.completed_at,
        **_clock_fields(t),
        client_id=client_id, effective_client_id=eff,
        **_sprint_fields(t),
    )


def _reservation_dto(r: Reservation) -> ReservationDTO:
    return ReservationDTO(namespace=r.namespace, value=r.value,
                          reserved_by=r.reserved_by, note=r.note, created_at=r.created_at)


def _counter_dto(c: Counter) -> CounterDTO:
    return CounterDTO(namespace=c.namespace, current_value=c.current_value)


def _replay(stored) -> IdempotentOutcome:
    """The stored response for an idempotency key, as a replay outcome."""
    return IdempotentOutcome(replay_body=stored.response_json,
                             replay_status=stored.status_code)


def _lock_dto(resource: str, src, *, now=None, is_new: bool = True) -> LockDTO:
    """Build a LockDTO from either a ``ResourceLock`` ORM row or the ``RETURNING``
    RowMapping of a conditional write, so the read and write paths cannot drift.

    Two normalisations make this byte-comparable with the DynamoDB adapter's DTO:
    timestamps are forced to aware UTC, and ``state`` is the EFFECTIVE state, so
    an expired lease reads ``expired`` whether or not a reaper has run."""
    get = src.__getitem__ if isinstance(src, Mapping) else lambda k: getattr(src, k)
    expires_at = L.as_utc(get("expires_at"))
    return LockDTO(
        resource=resource,
        holder=get("holder"),
        fence=int(get("fence")),
        state=L.effective_state(get("state"), expires_at, now),
        acquired_at=L.as_utc(get("acquired_at")),
        expires_at=expires_at,
        ttl_seconds=int(get("ttl_seconds")),
        released_at=L.as_utc(get("released_at")),
        note=get("note"),
        is_new=is_new,
    )


def _event_dto(e: Event) -> EventDTO:
    return EventDTO(event_type=e.event_type, agent=e.agent,
                    task_pubid=e.task.public_id if e.task else None,
                    message=e.message, payload=e.payload, created_at=e.created_at,
                    agent_sub=e.agent_sub)


def _change_dto(c: Change) -> ChangeDTO:
    return ChangeDTO(seq=c.seq, entity_type=c.entity_type,
                     entity_pubid=c.entity_pubid, op=c.op, version=c.version,
                     occurred_at=c.occurred_at, snapshot=c.snapshot)


def _decision_dto(d: Decision) -> DecisionDTO:
    return DecisionDTO(public_id=d.public_id, key=d.key, title=d.title,
                       decision=d.decision, context=d.context,
                       consequences=d.consequences, agent=d.agent, created_at=d.created_at)


def _chain_step_dto(s: ChainStep) -> ChainStepDTO:
    return ChainStepDTO(step_name=s.step_name, step_order=s.step_order, agent=s.agent,
                        status=s.status, skip_justification=s.skip_justification,
                        output_ref=s.output_ref)


def _chain_run_dto(r: ChainRun) -> ChainRunDTO:
    return ChainRunDTO(public_id=r.public_id, status=r.status, started_by=r.started_by,
                       started_at=r.started_at, finished_at=r.finished_at,
                       steps=[_chain_step_dto(s) for s in r.steps])


# --------------------------------------------------------------------------- #
# Adapter
# --------------------------------------------------------------------------- #
#: Report step 2 (061273c8): the statuses whose tasks can carry a reported
#: open slice. A positive IN so ``ix_tasks_claim (project_id, status, ...)``
#: serves it as index ranges (a NOT IN would filter every heap row).
_REPORTED_TASK_STATUSES = tuple(s for s in TaskStatus if s not in TERMINAL_STATUSES)


class PostgresBackend:
    """The reference ``StorageBackend`` over Flask-SQLAlchemy's ``db.session``."""

    # ----- health --------------------------------------------------------
    def ping(self) -> None:
        """Cheap liveness check for /readyz: the database answers ``SELECT 1``.

        Returns ``None`` on success; on failure rolls back the (now-poisoned)
        session and raises the neutral ``BackendUnavailable``."""
        try:
            db.session.execute(sa.text("SELECT 1"))
        except Exception as exc:
            db.session.rollback()
            raise BackendUnavailable(str(exc)) from exc

    # ----- internal lookups (raise backend-neutral errors) -------------
    def _project(self, slug: str) -> Project:
        project = db.session.execute(
            sa.select(Project).where(Project.slug == slug)
        ).scalar_one_or_none()
        if project is None:
            raise NotFound(f"Project '{slug}' not found.")
        return project

    @staticmethod
    def _flush_patch(obj, not_found_msg: str) -> None:
        """Flush a project/epic PATCH (BOARDS-PRE-3) with DynamoDB-identical
        semantics.

        * ``updated_at`` is set explicitly, so EVERY PATCH (even ``{}`` or a no-op)
          issues an UPDATE and bumps it, as the DynamoDB ``UpdateItem`` does —
          ``onupdate`` alone skips an UPDATE that changes nothing.
        * That UPDATE takes the row lock, waiting for any concurrent PATCH to
          commit. The ORM object still holds the columns as WE read them, so
          ``refresh`` re-reads (READ COMMITTED: the other writer's committed fields
          plus ours) before the caller builds the DTO / change-log snapshot.
        * A row deleted between our read and our UPDATE matches 0 rows
          (``StaleDataError``): roll back and 404, as DynamoDB's
          ``attribute_exists(PK)`` does — never an unhandled 500."""
        obj.updated_at = utcnow()
        try:
            db.session.flush()
        except StaleDataError as exc:
            db.session.rollback()
            raise NotFound(not_found_msg) from exc
        db.session.refresh(obj)

    def _epic(self, project_id: int, key: str) -> Epic:
        epic = db.session.execute(
            sa.select(Epic).where(Epic.project_id == project_id, Epic.key == key)
        ).scalar_one_or_none()
        if epic is None:
            raise NotFound(f"Epic '{key}' not found.")
        return epic

    def _task(self, project_id: int, ident: str, *, for_update: bool = False,
              no_key: bool = False, share: bool = False) -> Task:
        """Resolve a task by key or public_id.

        ``for_update=True`` takes a ``SELECT ... FOR UPDATE`` row lock (BOARDS-PRE-1)
        held until the caller's commit/rollback. Every version-bumping mutation
        must use it: without the lock ``_check_version`` is a read-then-write —
        two racers carrying the same ``If-Match`` both read v<n>, both pass the
        Python compare, and the second silently overwrites the first (a lost
        update; DynamoDB's conditional write 412s it). Under READ COMMITTED the
        blocked racer wakes to the winner's COMMITTED row, so it sees the bumped
        version and 412s. ``populate_existing`` makes the locked re-read
        overwrite any stale copy already in the session's identity map.

        ``no_key=True`` (with ``for_update``) takes ``FOR NO KEY UPDATE``
        instead: it still conflicts with itself and with ``FOR UPDATE``, but NOT
        with the ``FOR KEY SHARE`` a foreign-key check takes on a referenced
        row. Use it when the transaction will also write a row referencing
        ANOTHER task (``supersedes``), or two such writes forming a cycle
        deadlock on each other's FK check."""
        def _select(*where):
            stmt = sa.select(Task).where(Task.project_id == project_id, *where)
            if for_update:
                stmt = stmt.with_for_update(key_share=no_key).execution_options(
                    populate_existing=True)
            elif share:  # PORTAL-2: FOR SHARE, blocks every task writer
                stmt = stmt.with_for_update(read=True).execution_options(
                    populate_existing=True)
            return db.session.execute(stmt).scalar_one_or_none()

        task = _select(Task.key == ident)
        if task is None:
            # public_id is UUID-typed, so only a string Postgres's uuid_in accepts may
            # reach the cast (else DataError -> 500). K.canonical_uuid implements that
            # exact grammar and is shared with the DynamoDB adapter (backend parity).
            canon = K.canonical_uuid(ident)
            if canon is not None:
                task = _select(Task.public_id == canon)
        if task is None:
            raise NotFound(f"Task '{ident}' not found.")
        return task

    @staticmethod
    def _check_version(task: Task, expected: str | None) -> None:
        """Mirror of the old ``helpers.check_if_match``: a parsed If-Match token
        (quotes/leading ``v`` already stripped) must name the current version
        numerically (``"03"`` == 3; see ``storage.errors.version_token_matches``)."""
        if expected is None:
            return
        if not version_token_matches(task.version, expected):
            raise VersionConflict(
                f"Version conflict: task is at v{task.version}, you sent "
                f"If-Match {expected!r}. Re-read and retry."
            )

    @staticmethod
    def _check_owner(task: Task, agent: str | None, require_owner: bool, *,
                     release: bool = False) -> None:
        """1db68968 / 5d0a60ff: refuse a change to a task held by another owner
        (``task_held_by_other``). Evaluated on the row as read under
        ``FOR UPDATE``, so no concurrent claim can slip in between."""
        if not require_owner:
            return
        status = task.status.value if task.status is not None else None
        if not task_held_by_other(task.owner, status, agent,
                                  (t.value for t in TERMINAL_STATUSES)):
            return
        # Capture BEFORE the rollback, which expires the ORM object.
        display, owner = task.display_id, task.owner
        db.session.rollback()
        raise LeaseNotHeld.for_change(display, agent=agent, owner=owner,
                                      release=release)

    def _get_or_create_tag(self, project_id: int, key: str) -> Tag:
        tag = db.session.execute(
            sa.select(Tag).where(Tag.project_id == project_id, Tag.key == key)
        ).scalar_one_or_none()
        if tag is None:
            # d0aacd6f: ON CONFLICT DO NOTHING, then read back, so two writers
            # introducing the same new tag both get the one row instead of the
            # loser 500ing on uq_tag_project_key (the INSERT waits for the
            # winner; READ COMMITTED lets the next SELECT see its row).
            db.session.execute(
                pg_insert(Tag).values(project_id=project_id, key=key)
                .on_conflict_do_nothing(constraint="uq_tag_project_key"))
            tag = db.session.execute(
                sa.select(Tag).where(Tag.project_id == project_id, Tag.key == key)
            ).scalar_one()
        return tag

    # ----- projects ----------------------------------------------------
    def list_projects(self) -> list[ProjectDTO]:
        rows = db.session.execute(
            sa.select(Project).order_by(Project.slug)
        ).scalars().all()
        cmap = _client_pubids(p.client_id for p in rows)
        return [_project_dto(p, cmap) for p in rows]

    def get_project(self, slug: str, *, consistent: bool = False) -> ProjectDTO:
        # ``consistent``: DynamoDB's strong read; a Postgres read is always current.
        return _project_dto(self._project(slug))

    def create_project(self, data: dict, *, creator_sub: str | None = None,
                       creator_name: str | None = None) -> ProjectDTO:
        existing = db.session.execute(
            sa.select(Project).where(Project.slug == data["slug"])
        ).scalar_one_or_none()
        if existing is not None:
            raise Conflict(f"Project '{data['slug']}' already exists.")
        project = Project(**data)
        db.session.add(project)
        # Backend parity (ISO-8): the pre-check above is racy — a concurrent create
        # can slip a duplicate slug past it, and the UNIQUE(projects.slug) constraint
        # then trips as an IntegrityError. Postgres enforces it immediately, so the
        # violation can surface either on the flush (INSERT ... RETURNING) or on the
        # commit; guard the whole write. Catch it, roll back the entire transaction
        # (project row AND any creator-admin member, so no partial state survives),
        # and re-raise the SAME Conflict the DynamoDB adapter raises -> identical 409
        # on both backends.
        try:
            db.session.flush()
            # Creator-auto-admin (ISO-4): stamp the verified creator as an ``admin``
            # member in the SAME transaction as the project row — a project must never
            # exist without an admin member (that is a lockout). Skipped when there is
            # no authenticated identity (local/auth-off, ``creator_sub`` is None).
            if creator_sub:
                db.session.add(ProjectMember(
                    project_id=project.id, principal_sub=creator_sub,
                    principal_name=creator_name, role="admin",
                ))
            dto = _project_dto(project)
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            raise Conflict(f"Project '{data['slug']}' already exists.") from exc
        return dto

    def update_project(self, slug: str, patch: dict, *,
                       client_change_allowed: bool = True) -> ProjectDTO:
        """BOARDS-PRE-3: see ``_flush_patch`` — always bumps ``updated_at``
        (DynamoDB parity), returns the row as committed (a concurrent writer's
        field included), and maps a PATCH racing a DELETE to 404.

        BOARDS-PRE-5: records one ``project`` upsert in the change feed, in the
        same transaction, from the refreshed row (so the snapshot is what was
        committed), so a delta-synced client sees project-level changes.

        SPRINT-13: a switch to ``sprint_policy=enforced`` is refused first
        (``sprint_backfill.check_enforce_switch``), before any write."""
        SB.check_enforce_switch(self, slug, patch)
        project = self._project(slug)
        patch = dict(patch)
        if "client_id" in patch:  # CLIENT-4: resolved through the attachment
            new = CL.parse_override_client_id(patch["client_id"])
            if not client_change_allowed:
                # cb325a28: the project's client IS its effective client. The
                # row is locked so a concurrent PATCH cannot slip in between:
                # FOR NO KEY UPDATE (key_share=True), which conflicts with any
                # other UPDATE of the row but NOT with the FOR KEY SHARE every
                # FK insert into the project takes (a FOR UPDATE here deadlocked
                # with a writer holding the change-seq counter; data-reviewer and
                # reliability-reviewer P1).
                project = db.session.execute(
                    sa.select(Project).where(Project.id == project.id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)).scalar_one_or_none()
                if project is None:  # deleted meanwhile: 404, as DynamoDB
                    db.session.rollback()
                    raise NotFound(f"Project '{slug}' not found.")
                if new != self._client_snapshot(project.id, ())[0]:
                    self._refuse_change()
            patch["client_id"] = self._override_pk(project.id, new)
        for k, v in patch.items():
            setattr(project, k, v)
        with self._override_write():
            self._flush_patch(project, f"Project '{slug}' not found.")
            dto = _project_dto(project)
            record_change(project.id, "project", project.public_id, "upsert",
                          snapshot=project_snapshot(dto))
            db.session.commit()
        return dto

    def delete_project(self, slug: str, *, allow_audit_erasure: bool = False,
                       allow_price_audit_erasure: bool = False) -> None:
        project = self._project(slug)
        try:
            # c3cd9384 (reliability P2-1): keep the pre-existing lock order --
            # children (the ORM cascade over epics and tasks) BEFORE the
            # project row -- so a claim/complete/timer start that holds a task
            # row and then takes KEY SHARE on the project (its FK insert) can
            # never form a cycle with this delete. A bounded lock wait, and a
            # deadlock or lock timeout is a retry-safe 503 (rolled back).
            db.session.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            # PORTAL-2: the unit of work deletes the tasks before the epics
            # (tasks depend on epics), so the effective order is task -> epic
            # -> project; ``_lock_client_task`` takes the SAME order (FOR
            # SHARE) and must keep doing so, or the two can deadlock.
            for child in [*project.epics, *project.tasks]:
                db.session.delete(child)
            db.session.flush()
            # The children are gone: drop the loaded collections, or the
            # project's own cascade below would DELETE them again (0 rows).
            db.session.expire(project, ["epics", "tasks"])
            # c3cd9384: THEN lock the project row. An audit insert's FK check
            # takes KEY SHARE on it, so one in flight finishes before the
            # EXISTS below reads (a fresh snapshot per statement), and a later
            # one waits for this delete and then fails its FK.
            db.session.execute(
                sa.select(Project.id).where(Project.id == project.id).with_for_update())
            if not allow_audit_erasure and db.session.execute(
                sa.select(sa.exists().where(AuditLog.project_id == project.id))
            ).scalar():
                db.session.rollback()
                raise NotPermitted(AU.AUDITED_PROJECT_DELETE_MSG)
            if not allow_price_audit_erasure and db.session.execute(
                sa.select(sa.exists().where(AuditLog.project_id == project.id,
                                            AuditLog.entity_type == MP.AUDIT_ENTITY))
            ).scalar():
                db.session.rollback()
                raise NotPermitted(MP.PRICE_AUDIT_DELETE_MSG)  # 7e71f6fa
            db.session.delete(project)
            db.session.commit()
        except OperationalError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code in ("40P01", "40001", "55P03"):  # deadlock / serialization / lock timeout
                raise BackendUnavailable(
                    f"Project '{slug}' delete was blocked by concurrent writes; "
                    "nothing was deleted, repeat the DELETE.") from None
            raise
        except NotPermitted:
            raise
        except Exception:
            db.session.rollback()
            raise

    # ----- clients (CLIENT-2) ------------------------------------------- #
    # Shared rules (validators, fixed messages, sort order) live in
    # app/storage/clients.py so DynamoDB behaves identically.
    @staticmethod
    def _client_dto(c: Client, portal_settings=None) -> ClientDTO:
        """``portal_settings`` is the ATTACHMENT's (task 18b3aaaf), passed by a
        read made through a project; a global read leaves it ``None``. The
        legacy ``clients.portal_settings`` column is never read."""
        return ClientDTO(
            public_id=str(c.public_id), name=c.name, currency=c.currency,
            portal_settings=CL.portal_settings_out(portal_settings),
            archived_at=c.archived_at, created_at=c.created_at, updated_at=c.updated_at,
        )

    @staticmethod
    def _client_row(client_id: str, *, for_update: bool = False) -> Client:
        cid = CL.parse_client_id(client_id)
        stmt = sa.select(Client).where(Client.public_id == cid)
        if for_update:
            stmt = stmt.with_for_update()
        row = db.session.execute(stmt).scalar_one_or_none()
        if row is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        return row

    def list_clients(self, *, include_archived: bool = False) -> list[ClientDTO]:
        stmt = sa.select(Client)
        if not include_archived:
            stmt = stmt.where(Client.archived_at.is_(None))
        rows = db.session.execute(stmt).scalars().all()
        return CL.sort_clients([self._client_dto(c) for c in rows])

    def get_client(self, client_id: str) -> ClientDTO:
        return self._client_dto(self._client_row(client_id))

    def create_client(self, data: dict) -> ClientDTO:
        clean = CL.validate_client_fields(data, partial=False)
        row = Client(name=clean["name"], currency=clean["currency"])
        try:
            db.session.add(row)
            db.session.flush()
            db.session.refresh(row)
            dto = self._client_dto(row)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return dto

    @staticmethod
    def _client_projects(client_pk: int) -> set[tuple[str, str]]:
        """``(slug, project public_id)`` of every project the client is attached to."""
        return {(slug, str(pid)) for slug, pid in db.session.execute(
            sa.select(Project.slug, Project.public_id)
            .join(ProjectClient, ProjectClient.project_id == Project.id)
            .where(ProjectClient.client_id == client_pk)
        ).all()}

    def list_client_projects(self, client_id: str) -> list[tuple[str, str]]:
        cid = CL.parse_client_id(client_id)
        pk = db.session.execute(
            sa.select(Client.id).where(Client.public_id == cid)).scalar_one_or_none()
        return [] if pk is None else sorted(self._client_projects(pk))

    def update_client(self, client_id: str, patch: dict, *,
                      attached_within: frozenset | None = None) -> ClientDTO:
        clean = CL.validate_client_fields(patch, partial=True)
        try:
            row = self._client_row(client_id, for_update=True)
            # 8f18886d: re-read the attachments while holding the client row's
            # FOR UPDATE. attach_client takes FOR SHARE on that row before it
            # inserts, so no attach can commit between this read and our commit;
            # one that committed while we waited for the lock is visible here
            # (READ COMMITTED: a fresh snapshot per statement). This DEPENDS on
            # READ COMMITTED: under REPEATABLE READ the snapshot taken by the
            # route's earlier list_client_projects would be reused and miss it.
            # Pairs, not slugs: a project deleted and re-created under the same
            # slug is a different project (a new public_id), so it is refused.
            if (attached_within is not None
                    and not self._client_projects(row.id) <= attached_within):
                raise Conflict(CL.CLIENT_ATTACH_CHANGED)
            for k, v in clean.items():
                setattr(row, k, v)
            row.updated_at = utcnow()
            db.session.flush()
            db.session.refresh(row)
            dto = self._client_dto(row)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return dto

    @staticmethod
    def _attachment_row(project_id: int, client_public_id: str, *,
                        for_update: bool = False):
        """``(Client, ProjectClient)`` resolved THROUGH the attachment in one
        lookup, else ``NotFound(CLIENT_NOT_FOUND)`` (unknown, unattached and
        malformed alike). ``for_update`` locks the attachment row only."""
        cid = CL.parse_client_id(client_public_id)
        stmt = (sa.select(Client, ProjectClient)
                .join(ProjectClient, ProjectClient.client_id == Client.id)
                .where(ProjectClient.project_id == project_id, Client.public_id == cid))
        if for_update:
            stmt = stmt.with_for_update(of=ProjectClient)
        got = db.session.execute(stmt).one_or_none()
        if got is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        return got

    def client_portal_settings(self, slug: str, client_id: str) -> dict | None:
        """Task 18b3aaaf; contract on ``StorageBackend``."""
        project = self._project(slug)
        _c, pc = self._attachment_row(project.id, client_id)
        return CL.portal_settings_out(pc.portal_settings)

    def set_client_portal_settings(self, slug: str, client_id: str, settings, *,
                                   actor_sub: str) -> ClientDTO:
        """PORTAL-3, the H3 opt-in setter, per (client, project) pair (task
        18b3aaaf); contract on ``StorageBackend``. Writes ONLY this project's
        attachment row, under its FOR UPDATE (a concurrent detach waits, or
        won and this is NotFound), and its ``client`` audit entry in the same
        transaction; a write that changes nothing (same normalised settings)
        writes neither. The client row is not touched (its ``updated_at``
        does not move)."""
        clean = CBL.validate_settings(settings)
        AU.require_actor(actor_sub)
        try:
            project = self._project(slug)
            client, pc = self._attachment_row(project.id, client_id, for_update=True)
            before = CBL.settings_snapshot(pc.portal_settings)
            after = CBL.settings_snapshot(clean)
            if before == after:
                dto = self._client_dto(client, pc.portal_settings)
                db.session.rollback()  # release the row lock; nothing written
                return dto
            now = AU.now()
            pc.portal_settings = clean if clean is not None else sa.null()
            db.session.flush()
            dto = self._client_dto(client, clean)
            entry = AU.new_entry(actor_sub=actor_sub, entity_type="client",
                                 entity_id=str(client.public_id), action="update",
                                 before=before, after=after, at=now)
            self._audit_add(entry, project_id=project.id)  # LAST, then commit
            db.session.commit()
            return dto
        except Exception:
            db.session.rollback()
            raise

    def archive_client(self, client_id: str) -> ClientDTO:
        try:
            row = self._client_row(client_id, for_update=True)
            if row.archived_at is None:
                now = utcnow()
                row.archived_at = now
                row.updated_at = now
                db.session.flush()
                db.session.refresh(row)
            dto = self._client_dto(row)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return dto

    def list_project_clients(self, slug: str) -> list[ClientDTO]:
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(Client, ProjectClient.portal_settings)
            .join(ProjectClient, ProjectClient.client_id == Client.id)
            .where(ProjectClient.project_id == project.id)
        ).all()
        return CL.sort_clients([self._client_dto(c, ps) for c, ps in rows])

    def attach_client(self, slug: str, client_id: str, *,
                      allow_archived: bool = False) -> None:
        project = self._project(slug)
        cid = CL.parse_client_id(client_id)
        live = sa.true() if allow_archived else Client.archived_at.is_(None)
        pk = db.session.execute(
            sa.select(Client.id).where(Client.public_id == cid, live)
            # FOR SHARE: serialises with archive_client's FOR UPDATE, so an attach
            # cannot commit against a client that is being archived.
            .with_for_update(read=True)
        ).scalar_one_or_none()
        if pk is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        try:
            db.session.execute(
                pg_insert(ProjectClient)
                .values(project_id=project.id, client_id=pk, created_at=utcnow())
                .on_conflict_do_nothing()
            )
            db.session.commit()
        except IntegrityError as exc:  # project (or client) deleted concurrently
            db.session.rollback()
            raise NotFound(f"Project '{slug}' not found.") from exc
        except Exception:
            db.session.rollback()
            raise

    @staticmethod
    def _attached_client_pk(project_id: int, client_public_id: str) -> int:
        """Resolve a client id THROUGH a project's attachment in ONE lookup
        (``project_clients`` JOIN ``clients``). CLIENT-4 override writes MUST use
        this, never a global client lookup followed by an FK error. Unknown,
        unattached and malformed ids all raise the identical
        ``NotFound(CLIENT_NOT_FOUND)``. Archived clients still resolve (they stay
        attached; only a NEW attach refuses them)."""
        cid = CL.parse_client_id(client_public_id)
        pk = db.session.execute(
            sa.select(Client.id)
            .join(ProjectClient, ProjectClient.client_id == Client.id)
            .where(ProjectClient.project_id == project_id, Client.public_id == cid)
        ).scalar_one_or_none()
        if pk is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        return pk

    @staticmethod
    def _client_snapshot(project_id: int, epic_ids) -> tuple:
        """cb325a28: ``(project client public id, {epic id: client public id})``
        for ``epic_ids`` of THIS project, read in ONE statement (one snapshot),
        so an effect check never mixes two moments. An epic of another project
        is absent (the epic hop only counts the task's own project)."""
        ids = [i for i in epic_ids if i is not None]
        pc, ec = aliased(Client), aliased(Client)
        epic_on = sa.and_(Epic.project_id == Project.id, Epic.id.in_(ids)) if ids else sa.false()
        rows = db.session.execute(
            sa.select(Epic.id, pc.public_id, ec.public_id)
            .select_from(Project)
            .outerjoin(pc, pc.id == Project.client_id)
            .outerjoin(Epic, epic_on)
            .outerjoin(ec, ec.id == Epic.client_id)
            .where(Project.id == project_id)).all()
        proj = str(rows[0][1]) if rows and rows[0][1] is not None else None
        return proj, {eid: (str(c) if c is not None else None)
                      for eid, _, c in rows if eid is not None}

    @staticmethod
    def _refuse_change():
        db.session.rollback()
        raise CL.change_refused()

    def _override_pk(self, project_id: int, value) -> int | None:
        """CLIENT-4: an override write's ``client_id`` (a public id, or None to
        clear) as the integer stored in the column, resolved THROUGH the project's
        attachment. Unknown, unattached and malformed ids are all
        ``CL.override_rejected()`` (422, one body)."""
        cid = CL.parse_override_client_id(value)
        if cid is None:
            return None
        try:
            return self._attached_client_pk(project_id, cid)
        except NotFound:
            raise CL.override_rejected() from None

    @staticmethod
    @contextlib.contextmanager
    def _override_write(fk_error=None):
        """CLIENT-4: wrap an override write's flush + commit. The composite FK
        rejects a client detached after ``_override_pk`` resolved it: that is the
        same 422 as never attached. Losing a deadlock to a concurrent detach (each
        waits on the other's attachment / referencing row) is a retry-safe 503:
        the transaction rolled back and wrote nothing."""
        try:
            yield
        except IntegrityError as exc:
            db.session.rollback()
            diag = getattr(exc.orig, "diag", None)
            if getattr(diag, "constraint_name", None) in _CLIENT_OVERRIDE_FKS:
                raise (fk_error or CL.override_rejected)() from None
            raise
        except OperationalError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            # deadlock / serialization failure / lock timeout (PORTAL-2 sets
            # ``lock_timeout`` on a client write): the transaction wrote nothing.
            if code in ("40P01", "40001", "55P03"):
                raise BackendUnavailable(
                    "The write was blocked by a concurrent write; retry.") from None
            raise

    def detach_client(self, slug: str, client_id: str) -> None:
        """Remove the attachment. The composite FKs from projects/epics/tasks to
        ``project_clients`` are ON DELETE RESTRICT, so a DELETE while any of them
        still names the client fails with sqlstate 23503 -> ``Conflict``. The same
        FKs take a KEY SHARE lock on the attachment row for every override write,
        so detach and an override write are serialised by Postgres itself."""
        project = self._project(slug)
        try:
            pk = self._attached_client_pk(project.id, client_id)
            res = db.session.execute(
                sa.delete(ProjectClient).where(
                    ProjectClient.project_id == project.id,
                    ProjectClient.client_id == pk)
            )
            if res.rowcount == 0:  # lost to a concurrent detach
                db.session.rollback()
                raise NotFound(CL.CLIENT_NOT_FOUND)
            db.session.flush()
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code == "23503":
                raise Conflict(CL.CLIENT_REFERENCED) from None
            current_app.logger.error(
                "detach_client: unexpected integrity error (sqlstate %s)", code)
            raise BackendUnavailable("Storage backend unavailable.") from None
        except OperationalError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code in ("40P01", "40001"):  # deadlock / serialization failure
                raise Conflict(CL.CLIENT_DETACH_BUSY) from None
            raise
        except Exception:
            db.session.rollback()
            raise

    # ----- client users (ACCESS-5) -------------------------------------- #
    def _client_member_dto(self, sub: str) -> ClientMemberDTO | None:
        row = db.session.execute(
            sa.select(ClientMember.principal_sub, Client.public_id, ClientMember.created_at)
            .join(Client, Client.id == ClientMember.client_id)
            .where(ClientMember.principal_sub == sub)
        ).first()
        if row is None:
            return None
        return ClientMemberDTO(principal_sub=row[0], client_id=str(row[1]),
                               created_at=row[2])

    def add_client_member(self, client_id: str, principal_sub: str, *,
                          allow_archived: bool = False) -> ClientMemberDTO:
        sub = CL.parse_member_sub(principal_sub)
        cid = CL.parse_client_id(client_id)
        live = sa.true() if allow_archived else Client.archived_at.is_(None)
        try:
            pk = db.session.execute(
                sa.select(Client.id).where(Client.public_id == cid, live)
                # FOR SHARE: serialises with archive_client's FOR UPDATE, so a
                # link cannot commit against a client that is being archived.
                .with_for_update(read=True)
            ).scalar_one_or_none()
            if pk is None:
                raise NotFound(CL.CLIENT_NOT_FOUND)
            # The PK on principal_sub is the one-client-per-principal rule. A
            # racing insert of the same sub blocks here until it commits, then
            # DO NOTHING; the re-read below sees whichever link won.
            db.session.execute(
                pg_insert(ClientMember)
                .values(principal_sub=sub, client_id=pk, created_at=utcnow())
                .on_conflict_do_nothing(index_elements=["principal_sub"]))
            dto = self._client_member_dto(sub)
            if dto is None:
                # A racing link committed and was removed again between our
                # DO NOTHING and this read: the principal is free now. Retryable,
                # as DynamoDB's retry loop would find it free too.
                raise Conflict(CL.CLIENT_MEMBER_BUSY)
            if dto.client_id != cid:
                raise Conflict(CL.CLIENT_MEMBER_TAKEN)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return dto

    def remove_client_member(self, client_id: str, principal_sub: str) -> None:
        sub = CL.parse_member_sub(principal_sub)
        cid = CL.parse_client_id(client_id)
        try:
            db.session.execute(
                sa.delete(ClientMember).where(
                    ClientMember.principal_sub == sub,
                    ClientMember.client_id == sa.select(Client.id)
                    .where(Client.public_id == cid).scalar_subquery()))
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    def get_client_member(self, principal_sub: str) -> ClientMemberDTO | None:
        try:
            sub = CL.parse_member_sub(principal_sub)
        except InvalidInput:
            return None
        return self._client_member_dto(sub)

    def list_client_members(self, client_id: str) -> list[ClientMemberDTO]:
        cid = CL.parse_client_id(client_id)
        rows = db.session.execute(
            sa.select(ClientMember.principal_sub, ClientMember.created_at)
            .join(Client, Client.id == ClientMember.client_id)
            .where(Client.public_id == cid)
        ).all()
        return CL.sort_client_members(
            ClientMemberDTO(principal_sub=r[0], client_id=cid, created_at=r[1])
            for r in rows)

    def client_attached(self, slug: str, client_id: str) -> bool:
        try:
            cid = CL.parse_client_id(client_id)
        except NotFound:
            return False
        return db.session.execute(
            sa.select(sa.literal(1))
            .select_from(ProjectClient)
            .join(Project, Project.id == ProjectClient.project_id)
            .join(Client, Client.id == ProjectClient.client_id)
            .where(Project.slug == slug, Client.public_id == cid)
        ).first() is not None

    # ----- agents ------------------------------------------------------
    def list_agents(self, slug: str) -> list[AgentDTO]:
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(Agent).where(Agent.project_id == project.id).order_by(Agent.slug)
        ).scalars().all()
        return [_agent_dto(a) for a in rows]

    def upsert_agent(self, slug: str, data: dict) -> AgentDTO:
        project = self._project(slug)
        agent = db.session.execute(
            sa.select(Agent).where(
                Agent.project_id == project.id, Agent.slug == data["slug"]
            )
        ).scalar_one_or_none()
        if agent is None:
            agent = Agent(project_id=project.id, **data)
            db.session.add(agent)
        else:
            for k, v in data.items():
                setattr(agent, k, v)
        db.session.flush()
        dto = _agent_dto(agent)
        db.session.commit()
        return dto

    # ----- project membership (ISO-1; dormant) -------------------------
    def get_membership(self, project_slug: str, principal_sub: str) -> MemberDTO | None:
        project = self._project(project_slug)
        member = db.session.execute(
            sa.select(ProjectMember).where(
                ProjectMember.project_id == project.id,
                ProjectMember.principal_sub == principal_sub,
            )
        ).scalar_one_or_none()
        return _member_dto(member, project_slug) if member is not None else None

    def list_members(self, project_slug: str) -> list[MemberDTO]:
        project = self._project(project_slug)
        rows = db.session.execute(
            sa.select(ProjectMember)
            .where(ProjectMember.project_id == project.id)
            .order_by(ProjectMember.principal_sub)
        ).scalars().all()
        return [_member_dto(m, project_slug) for m in rows]

    @staticmethod
    def _member_matches(t, expected: MemberDTO):
        """SQL predicate: the stored row still has ``expected``'s role, billing
        and name (2484f2cf). Bound parameters only."""
        return sa.and_(
            t.c.role == expected.role,
            t.c.billing == bool(expected.billing),
            t.c.principal_name.is_not_distinct_from(expected.principal_name),
        )

    def add_member(self, project_slug: str, principal_sub: str,
                   principal_name: str | None, role: str,
                   billing: bool = False, *,
                   expected=ANY_MEMBERSHIP) -> MemberDTO:
        project = self._project(project_slug)
        if expected is not ANY_MEMBERSHIP:
            # 2484f2cf: ONE conditional statement, so the route's decision and
            # the write cannot be split by a concurrent grant. Under READ
            # COMMITTED the UPDATE re-checks its WHERE against the latest
            # committed row after waiting on a concurrent writer's row lock, and
            # ON CONFLICT DO NOTHING waits on a concurrent insert of the key.
            t = ProjectMember.__table__
            created_at = utcnow()
            if expected is None:
                stmt = (pg_insert(t).values(
                    project_id=project.id, principal_sub=principal_sub,
                    principal_name=principal_name, role=role,
                    billing=bool(billing), created_at=created_at,
                ).on_conflict_do_nothing(
                    index_elements=[t.c.project_id, t.c.principal_sub],
                ).returning(*t.c))
            else:
                stmt = (sa.update(t).where(
                    t.c.project_id == project.id,
                    t.c.principal_sub == principal_sub,
                    self._member_matches(t, expected),
                ).values(principal_name=principal_name, role=role,
                         billing=bool(billing)).returning(*t.c))
            try:
                row = db.session.execute(stmt).first()
            except IntegrityError:
                # Only the project FK can fail here (the unique key is ON
                # CONFLICT): the project was deleted after _project() -> 404.
                db.session.rollback()
                raise NotFound(f"Project '{project_slug}' not found.") from None
            if row is None:
                db.session.rollback()
                raise MemberChanged()
            dto = _member_dto(row, project_slug)
            if expected is None:
                # The create body carries the aware instant written, exactly as
                # the ORM create path did (the column is timestamp w/o tz), so
                # the 201 matches DynamoDB's aware created_at.
                dto = dataclasses.replace(dto, created_at=created_at)
            db.session.commit()
            return dto
        member = db.session.execute(
            sa.select(ProjectMember).where(
                ProjectMember.project_id == project.id,
                ProjectMember.principal_sub == principal_sub,
            )
        ).scalar_one_or_none()
        if member is None:
            member = ProjectMember(
                project_id=project.id, principal_sub=principal_sub,
                principal_name=principal_name, role=role, billing=bool(billing),
            )
            db.session.add(member)
        else:
            member.principal_name = principal_name
            member.role = role
            member.billing = bool(billing)
        db.session.flush()
        dto = _member_dto(member, project_slug)
        db.session.commit()
        return dto

    def remove_member(self, project_slug: str, principal_sub: str, *,
                      expected=ANY_MEMBERSHIP) -> None:
        project = self._project(project_slug)
        if expected is None:
            # Read as absent: removing it is a no-op that linearizes at that
            # read, so there is nothing to write (and nothing to overwrite).
            return
        if expected is not ANY_MEMBERSHIP:
            t = ProjectMember.__table__
            key = sa.and_(t.c.project_id == project.id,
                          t.c.principal_sub == principal_sub)
            gone = db.session.execute(
                sa.delete(t).where(key, self._member_matches(t, expected))
                .returning(t.c.id)
            ).first()
            if gone is None:
                still_there = db.session.execute(
                    sa.select(t.c.id).where(key)).first()
                if still_there is not None:
                    db.session.rollback()
                    raise MemberChanged()
                # Already removed by someone else: the idempotent no-op, which
                # still leaves no timer of theirs running here (cfd836f3).
            self._stop_member_timer(project.id, principal_sub)
            db.session.commit()
            return
        member = db.session.execute(
            sa.select(ProjectMember).where(
                ProjectMember.project_id == project.id,
                ProjectMember.principal_sub == principal_sub,
            )
        ).scalar_one_or_none()
        if member is not None:
            db.session.delete(member)
            db.session.flush()
        self._stop_member_timer(project.id, principal_sub)
        db.session.commit()

    @staticmethod
    def _stop_member_timer(project_id: int, principal_sub: str) -> int:
        """cfd836f3: close ``principal_sub``'s running entry in THIS project, in
        the caller's (the removal's) transaction, AFTER the membership DELETE.

        Ordering is what makes it race-free under READ COMMITTED: a member-
        checked start (``start_timer(require_member=True)``) takes ``FOR KEY
        SHARE`` on the membership row first. If the start holds it, the DELETE
        waits for the start to commit and this statement (a new snapshot) then
        sees and closes the new entry; if the DELETE holds it, the start's
        re-check finds the row gone and refuses. H9 allows at most one running
        entry per person; the row lock skips one a concurrent stop closed."""
        rows = db.session.execute(
            sa.select(TimeEntry).where(TimeEntry.project_id == project_id,
                                       TimeEntry.principal_sub == principal_sub,
                                       TimeEntry.ended_at.is_(None))
            .with_for_update().execution_options(populate_existing=True)
        ).scalars().all()
        if rows:
            at = T.now()
            for row in rows:
                close_time_entry(row, at)
            db.session.flush()
        return len(rows)

    def list_projects_for_principal(self, principal_sub: str) -> list[MemberDTO]:
        rows = db.session.execute(
            sa.select(ProjectMember, Project.slug)
            .join(Project, Project.id == ProjectMember.project_id)
            .where(ProjectMember.principal_sub == principal_sub)
            .order_by(Project.slug)
        ).all()
        return [_member_dto(m, slug) for m, slug in rows]

    # ----- per-principal project folders (/me/project-folders) ---------
    def get_project_folders(self, principal_sub: str) -> ProjectFoldersDTO:
        row = db.session.execute(
            sa.select(UserProjectFolders).where(
                UserProjectFolders.principal_sub == principal_sub)
        ).scalar_one_or_none()
        if row is None:
            return ProjectFoldersDTO(folders=[], version=0, updated_at=None)
        return ProjectFoldersDTO(folders=list(row.layout), version=row.version,
                                 updated_at=row.updated_at)

    def put_project_folders(self, principal_sub: str, folders: list, *,
                            expected_version: int) -> ProjectFoldersDTO:
        # ONE guarded statement either way -- never read-then-write. Zero rows
        # RETURNING => the stored version is not ``expected_version`` => 412.
        tbl = UserProjectFolders.__table__
        now = utcnow()
        new_version = expected_version + 1
        if expected_version == 0:
            # First write: the PK makes the create race-free -- of N racing
            # version-0 creators exactly one INSERT lands; the rest hit the
            # conflict, DO NOTHING, return no row, and 412.
            stmt = (
                pg_insert(tbl)
                .values(principal_sub=principal_sub, layout=folders,
                        version=new_version, updated_at=now)
                .on_conflict_do_nothing(index_elements=[tbl.c.principal_sub])
                .returning(tbl.c.version, tbl.c.updated_at)
            )
        else:
            stmt = (
                sa.update(tbl)
                .where(tbl.c.principal_sub == principal_sub,
                       tbl.c.version == expected_version)
                .values(layout=folders, version=new_version, updated_at=now)
                .returning(tbl.c.version, tbl.c.updated_at)
            )
        row = db.session.execute(stmt).first()
        if row is None:
            db.session.rollback()
            raise VersionConflict(folders_conflict_message(
                lambda: self.get_project_folders(principal_sub).version,
                expected_version))
        db.session.commit()
        return ProjectFoldersDTO(folders=list(folders), version=row.version,
                                 updated_at=row.updated_at)

    # ----- epics -------------------------------------------------------
    def list_epics(self, slug: str, *, client_scope: str | None = None) -> list[EpicDTO]:
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(Epic).where(Epic.project_id == project.id)
            .options(selectinload(Epic.sprints))
            .order_by(Epic.position, Epic.key)
        ).scalars().all()
        cmap = _client_pubids([project.client_id, *(e.client_id for e in rows)])
        dtos = [_epic_dto(e, cmap) for e in rows]
        # ACCESS-6: in Python over the whole (unpaged) list, as DynamoDB does.
        return [d for d in dtos if CL.in_scope(d.effective_client_id, client_scope)]

    def _scoped_epic(self, project: Project, key: str, client_scope: str | None) -> Epic:
        """ACCESS-6: ``_epic``, but an epic outside ``client_scope`` is the SAME
        missing-epic NotFound (no existence oracle)."""
        epic = self._epic(project.id, key)
        if client_scope is not None and not CL.in_scope(
                _epic_dto(epic).effective_client_id, client_scope):
            raise NotFound(f"Epic '{key}' not found.")
        return epic

    def _visible_epic_keys(self, project: Project, client_scope: str | None) -> frozenset:
        """ACCESS-6: keys of the project's epics whose effective client is
        ``client_scope`` (empty when unscoped; callers skip it then)."""
        if client_scope is None:
            return frozenset()
        return frozenset(d.key for d in self.list_epics(project.slug,
                                                        client_scope=client_scope))

    def create_epic(self, slug: str, data: dict, *,
                    client_change_allowed: bool = True) -> EpicDTO:
        # SPRINT-9 (data P1 / reliability NEW-1): an initial ``sprints`` list
        # joins under the bounded lock wait, so a timeout or deadlock is a
        # retry-safe 503 here too, never a 500.
        return self._sprint_join_txn(self._create_epic, slug, data,
                                     client_change_allowed=client_change_allowed)

    def _create_epic(self, slug: str, data: dict, *,
                     client_change_allowed: bool = True) -> EpicDTO:
        project = self._project(slug)
        existing = db.session.execute(
            sa.select(Epic).where(
                Epic.project_id == project.id, Epic.key == data["key"]
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise Conflict(f"Epic '{data['key']}' already exists.")
        data = dict(data)
        new = CL.parse_override_client_id(data.pop("client_id", None))
        # 6f8752fc: ANY explicit epic override needs billing, even one equal to
        # the project's client (it would stop following a later project change).
        if new is not None and not client_change_allowed:
            self._refuse_change()
        # SPRINT-6: the initial sprints, each FOR SHARE until commit (after the
        # duplicate-key and client checks; their errors win).
        joined = []
        refs = SM.parse_ref_list(data.pop("sprints", None))
        if any(SM.wants_backlog(r) for r in refs):
            # Its own short transaction: BEFORE any FOR SHARE below, or its
            # commit would release the locks of sprints already checked
            # (reviewer P1, SPRINT-6).
            self.ensure_backlog_sprint(slug)
            project = self._project_after_join(slug, SP.BACKLOG_KEY)
        for ref in refs:
            row = self._join_sprint_row(project, slug, ref, ensure=False)
            SM.require_joinable(row.key, row.state, row.kind)
            if row.id not in {r.id for r in joined}:
                joined.append(row)
        client_pk = self._override_pk(project.id, new)
        epic = Epic(project_id=project.id, client_id=client_pk, **data)
        db.session.add(epic)
        with self._override_write():
            db.session.flush()
            now = utcnow()
            for row in joined:
                db.session.add(EpicSprint(epic_id=epic.id, sprint_id=row.id, joined_at=now))
            if joined:
                db.session.flush()
                db.session.expire(epic, ["sprints"])
            dto = _epic_dto(epic)
            record_change(project.id, "epic", epic.public_id, "upsert",
                          snapshot=epic_snapshot(dto))
            db.session.commit()
        return dto

    def get_epic(self, slug: str, key: str, *, client_scope: str | None = None,
                 consistent: bool = False) -> EpicDTO:
        project = self._project(slug)  # ``consistent``: always, on Postgres
        return _epic_dto(self._scoped_epic(project, key, client_scope))

    # ----- epics: sprint membership (SPRINT-6) -------------------------- #
    # Shared rules: app/storage/sprint_membership.py. Lock order sprint (FOR
    # SHARE) -> epic (FOR NO KEY UPDATE), as for tasks.
    def _lock_epic(self, epic_id: int, key: str) -> Epic:
        epic = db.session.execute(
            sa.select(Epic).where(Epic.id == epic_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if epic is None:  # deleted meanwhile (its project is being deleted)
            db.session.rollback()
            raise NotFound(f"Epic '{key}' not found.")
        return epic

    def add_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO:
        return self._epic_membership_txn(self._add_epic_sprint, slug, key, sprint_ref)

    def remove_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO:
        return self._epic_membership_txn(self._remove_epic_sprint, slug, key, sprint_ref)

    @staticmethod
    def _epic_membership_txn(fn, slug, key, sprint_ref) -> EpicDTO:
        """A deadlock or lock timeout (e.g. against a concurrent project delete,
        whose cascade needs the sprint row this holds FOR SHARE) is a
        retry-safe 503: both calls are idempotent (reliability P3)."""
        try:
            return fn(slug, key, sprint_ref)
        except OperationalError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code in ("40P01", "40001", "55P03"):
                raise BackendUnavailable(
                    f"Epic '{key}' sprint change was blocked by concurrent writes; "
                    "nothing was written, retry.") from None
            raise

    def _add_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO:
        project = self._project(slug)
        epic_id = self._epic(project.id, key).id
        ref = SM.require_ref(sprint_ref)
        row = self._join_sprint_row(project, slug, ref)
        if SM.wants_backlog(ref):
            project = self._project_after_join(slug, ref)
        epic = self._lock_epic(epic_id, key)
        present = db.session.execute(
            sa.select(EpicSprint.epic_id).where(EpicSprint.epic_id == epic.id,
                                                EpicSprint.sprint_id == row.id)).first()
        if present is not None:  # idempotent: already a member, never refused
            dto = _epic_dto(epic)
            db.session.commit()
            return dto
        SM.require_joinable(row.key, row.state, row.kind)
        db.session.add(EpicSprint(epic_id=epic.id, sprint_id=row.id, joined_at=utcnow()))
        return self._commit_epic_membership(project, epic)

    def _remove_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO:
        project = self._project(slug)
        epic_id = self._epic(project.id, key).id
        ref = SM.require_ref(sprint_ref)
        row = self._sprint_row(project.id, ref)
        epic = self._lock_epic(epic_id, key)
        joined_at = db.session.execute(
            sa.delete(EpicSprint)
            .where(EpicSprint.epic_id == epic.id, EpicSprint.sprint_id == row.id)
            .returning(EpicSprint.joined_at)).scalar_one_or_none()
        if joined_at is None:  # idempotent: not a member
            dto = _epic_dto(epic)
            db.session.commit()
            return dto
        iv = SM.interval(
            entity_type=SM.ENTITY_EPIC, entity_pubid=str(epic.public_id),
            entity_key=epic.key, sprint_key=row.key, sprint_pubid=row.public_id,
            joined_at=joined_at, left_at=utcnow(), left_reason=SM.REMOVED,
            to_sprint_key=None, entity_version=None, actor=SC.current_actor())
        iv.pop("sprint_pubid")
        db.session.add(SprintMembership(project_id=project.id, sprint_id=row.id, **iv))
        return self._commit_epic_membership(project, epic)

    def _commit_epic_membership(self, project: Project, epic: Epic) -> EpicDTO:
        db.session.flush()
        db.session.expire(epic, ["sprints"])
        dto = _epic_dto(epic)
        record_change(project.id, "epic", epic.public_id, "upsert",
                      snapshot=epic_snapshot(dto))
        db.session.commit()
        return dto

    def update_epic(self, slug: str, key: str, patch: dict, *,
                    client_change_allowed: bool = True) -> EpicDTO:
        project = self._project(slug)
        epic = self._epic(project.id, key)
        patch = dict(patch)
        if "client_id" in patch:  # CLIENT-4: resolved through the attachment
            new = CL.parse_override_client_id(patch["client_id"])
            if new is not None and not client_change_allowed:
                # 6f8752fc: setting ANY explicit override needs billing.
                self._refuse_change()
            if not client_change_allowed:
                # Here ``new`` is None. 90788b5e (2026-11-21): clearing an explicit
                # override needs billing whatever its effect; null on an epic
                # with no override is a no-op and passes. Read from the epic row
                # locked so a concurrent PATCH cannot slip in. FOR NO KEY
                # UPDATE: see update_project (FK inserts into the epic, e.g. a
                # task create under it, must not be blocked).
                epic = db.session.execute(
                    sa.select(Epic).where(Epic.id == epic.id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)).scalar_one_or_none()
                if epic is None:  # deleted meanwhile: 404, as DynamoDB
                    db.session.rollback()
                    raise NotFound(f"Epic '{key}' not found.")
                if epic.client_id is not None:
                    self._refuse_change()
            patch["client_id"] = self._override_pk(project.id, new)
        for k, v in patch.items():
            setattr(epic, k, v)
        # BOARDS-PRE-3: the refreshed row is what the change-log snapshot carries,
        # so a concurrent PATCH's committed fields are never replayed away.
        with self._override_write():
            self._flush_patch(epic, f"Epic '{key}' not found.")
            dto = _epic_dto(epic)
            record_change(project.id, "epic", epic.public_id, "upsert",
                          snapshot=epic_snapshot(dto))
            db.session.commit()
        return dto

    def list_epic_notes(self, slug: str, key: str, *,
                        client_scope: str | None = None) -> list[NoteDTO]:
        project = self._project(slug)
        epic = self._scoped_epic(project, key, client_scope)
        notes = _note_dtos(epic.notes)
        if client_scope is None:
            return notes
        # ACCESS-7: a scoped (client) read gets client-visible notes only,
        # PORTAL-2: clipped at the epic's hand-over (unknown: none).
        since = CL.epic_since(epic.client_changed_at, epic.client_id is not None,
                              project.client_changed_at)
        if since is None:
            CL.log_history_unknown("list_epic_notes")
        return CL.clip_notes(notes, since, client_scope)

    def append_epic_note(self, slug: str, key: str, data: dict, *,
                         author_label=AUTH.DERIVE) -> NoteDTO:
        project = self._project(slug)
        epic = self._epic(project.id, key)
        author, label = AUTH.note_author(data.get("author"), author_label)
        visibility = CL.note_visibility_for_write(data.get("visibility"))
        note = EpicNote(epic_id=epic.id, body=data["body"], author=author,
                        author_label=label, visibility=visibility)
        db.session.add(note)
        log_event(project.id, "note", agent=data.get("author"),
                  message=f"note on epic {epic.key}: {data['body'][:120]}",
                  payload={"visibility": visibility})
        db.session.flush()
        dto = _note_dto(note)
        record_change(project.id, "epic", epic.public_id, "upsert",
                      snapshot=epic_snapshot(_epic_dto(epic)))
        db.session.commit()
        return dto

    # ----- tasks: CRUD -------------------------------------------------
    @staticmethod
    def _effective_client_is(query, project: Project, client_pubid: str):
        """CLIENT-5 / ACCESS-6: ``query`` narrowed to tasks whose EFFECTIVE client
        (task ?? epic of the task's OWN project ?? project) is ``client_pubid``,
        in SQL, so the one predicate feeds both the COUNT and the page. Each call
        joins its OWN aliased epic, so the reader's ``?client=`` filter and the
        server's client scope can both apply without clashing."""
        # The epic hop is an ALIASED outer join (never clashes with
        # joinedload(Task.epic)) that counts only an epic of the task's OWN
        # project, as ``_task_client_ids``; a join, not a correlated subquery
        # per row (data-reviewer: ~15x cheaper at 2k tasks). The project hop is
        # the ``project`` row this request already loaded, the same value
        # ``_task_client_ids`` shows on each row, so a row never matches on a
        # client it does not display. An id with no client row compares NULL:
        # no rows, never an error.
        ec = aliased(Epic)
        want = (sa.select(Client.id).where(Client.public_id == client_pubid)
                .scalar_subquery())
        return (query.outerjoin(ec, sa.and_(ec.id == Task.epic_id,
                                            ec.project_id == Task.project_id))
                .where(sa.func.coalesce(Task.client_id, ec.client_id,
                                        sa.literal(project.client_id, sa.Integer))
                       == want))

    def _task_query(self, project: Project, flt: dict, client_scope: str | None = None):
        """The filtered (but UNordered, UNpaged) task select shared by
        ``list_tasks`` and ``list_tasks_page`` — factored so the latter can
        run it twice (once as a COUNT, once ordered/paged) without the two
        filter sets ever drifting apart. ``client_scope`` (ACCESS-6) is the
        server-forced client confinement, separate from the reader's
        ``flt["client"]`` and applied in addition to it."""
        query = sa.select(Task).where(Task.project_id == project.id)
        if "status" in flt:
            query = query.where(Task.status == TaskStatus(flt["status"]))
        if "owner" in flt:
            query = query.where(Task.owner == flt["owner"])
        if "priority" in flt:
            query = query.where(Task.priority == Priority(flt["priority"]))
        if "epic" in flt:
            epic = self._scoped_epic(project, flt["epic"], client_scope)
            query = query.where(Task.epic_id == epic.id)
        if "tag" in flt:
            query = query.where(Task.tags.any(Tag.key == flt["tag"]))
        if "sprint" in flt:
            # SPRINT-8: a key (404 if unknown), ``none`` or ``active``.
            mode = SM.parse_filter(flt["sprint"])
            if mode == SM.FILTER_NONE:
                query = query.where(Task.sprint_id.is_(None))
            elif mode == SM.FILTER_ACTIVE:
                active = db.session.execute(
                    sa.select(Sprint.id).where(
                        Sprint.project_id == project.id,
                        Sprint.kind == SP.KIND_ITERATION,
                        Sprint.state.in_(SP.ACTIVE_SLOT_STATES))).scalar_one_or_none()
                query = query.where(Task.sprint_id == active if active is not None
                                    else sa.false())
            else:
                query = query.where(Task.sprint_id == self._sprint_row(project.id, mode).id)
        if "q" in flt:
            # LIKE wildcards in the needle are literal (DynamoDB's ``contains``).
            like = f"%{self._escape_like(flt['q'])}%"
            query = query.where(
                sa.or_(Task.title.ilike(like, escape="\\"),
                       Task.description.ilike(like, escape="\\"))
            )
        if "client" in flt:
            # CLIENT-5: effective client = task ?? epic ?? project, in SQL so the
            # filter runs before the COUNT and the page.
            query = self._effective_client_is(query, project, flt["client"])
        if client_scope is not None:
            # ACCESS-6: the same predicate, forced by the server for a client
            # caller, before the COUNT and the page.
            query = self._effective_client_is(query, project, client_scope)
        return query

    def _scope_rows(self, project: Project, dtos: list, client_scope: str | None, *,
                    rows=None, read: str | None = None) -> list:
        """ACCESS-6: a scoped reader sees a task under an epic outside its scope
        ungrouped (``epic_key`` None). Rows are already in scope (SQL).
        PORTAL-2: with ``rows`` (the Task rows behind ``dtos``) the timestamps
        are also clamped to when each task became the client's (one log line
        per call, ``read``, when any is unknown)."""
        if client_scope is None:
            return dtos
        visible = self._visible_epic_keys(project, client_scope)
        out = [d if CL.scoped_epic_key(d.epic_key, visible, client_scope) == d.epic_key
               else dataclasses.replace(d, epic_key=None) for d in dtos]
        if rows is None:
            return out
        sinces = [_task_since(t) for t in rows]
        if any(sn is None for sn in sinces):
            CL.log_history_unknown(read)
        return [CL.clamp_task_times(d, sn) for d, sn in zip(out, sinces)]

    def list_tasks(self, slug: str, flt: dict, *,
                   client_scope: str | None = None) -> list[TaskDTO]:
        project = self._project(slug)
        query = (
            self._task_query(project, flt, client_scope)
            .options(selectinload(Task.tags), joinedload(Task.epic),
                     joinedload(Task.sprint))
            .order_by(Task.position, Task.id)
            .offset(flt["offset"]).limit(flt["limit"])
        )
        rows = db.session.execute(query).scalars().all()
        cmap = _client_pubids(i for t in rows for i in _task_client_ids(t))
        return self._scope_rows(project, [_task_core_dto(t, cmap) for t in rows],
                                client_scope, rows=rows, read="list_tasks")

    def list_tasks_page(self, slug: str, flt: dict, *,
                        client_scope: str | None = None) -> ListPage:
        """Same filtering/ordering/paging as ``list_tasks``, plus a count
        (ignoring limit/offset) for the ``X-Total-Count`` truncation header —
        one extra COUNT query over the same filtered select, never a
        read-max-plus-one or an unbounded scan. That extra query is NOT
        index-only in any measured filter shape, and exactly doubles buffer
        reads; on the ``q`` (ILIKE) filter it costs MORE than the page query
        itself (measured: 0.783 ms vs 0.532 ms). The count is a separate
        statement under READ COMMITTED, so it is a snapshot, NOT atomic with
        the page returned alongside it — see ``ListPage``. Rows use
        ``_task_core_dto`` (LIST projection, no notes/commits) — the COUNT
        subquery below stays a plain count and does NOT get the eager-load
        options, which only apply to the row-fetching query."""
        project = self._project(slug)
        base = self._task_query(project, flt, client_scope)
        total = db.session.scalar(
            sa.select(sa.func.count()).select_from(base.subquery())
        )
        query = (
            base.options(selectinload(Task.tags), joinedload(Task.epic),
                     joinedload(Task.sprint))
            .order_by(Task.position, Task.id)
            .offset(flt["offset"]).limit(flt["limit"])
        )
        rows = db.session.execute(query).scalars().all()
        cmap = _client_pubids(i for t in rows for i in _task_client_ids(t))
        return ListPage(items=self._scope_rows(
            project, [_task_core_dto(t, cmap) for t in rows], client_scope,
            rows=rows, read="list_tasks_page"), total=total)

    def iter_tasks(self, slug: str):
        """Single O(n) keyset pass over every task (``id > last``). Eager-loads
        ``tags`` (selectinload, one extra query per batch) and ``epic``
        (joinedload) so ``_task_core_dto`` fires no per-row query; ``commits`` and
        ``notes`` are deliberately not touched (empty in the result)."""
        project = self._project(slug)
        last_id = 0
        while True:
            rows = db.session.execute(
                sa.select(Task)
                .options(selectinload(Task.tags), joinedload(Task.epic),
                     joinedload(Task.sprint))
                .where(Task.project_id == project.id, Task.id > last_id)
                .order_by(Task.id)
                .limit(_ITER_BATCH)
            ).scalars().all()
            if not rows:
                return
            cmap = _client_pubids(t.client_id for t in rows)
            for t in rows:
                yield _task_core_dto(t, cmap, effective=False)
            if len(rows) < _ITER_BATCH:
                return
            last_id = rows[-1].id

    # ----- tasks: sprint membership (SPRINT-5) -------------------------- #
    # Shared rules: app/storage/sprint_membership.py.
    def _join_sprint_row(self, project: Project, slug: str, ref: str, *,
                         ensure: bool = True) -> Sprint:
        """The sprint ``ref`` names, locked FOR SHARE until the caller commits
        (a cancel/close takes FOR NO KEY UPDATE, which conflicts with FOR SHARE,
        so it waits for this transaction and this one sees its committed
        state). SPRINT-9: a bounded lock wait (5 s, then a retry-safe 503). ``backlog`` creates the backlog
        sprint on first use in its OWN short transaction (idempotent): callers
        must therefore take no lock and write nothing before this call, and
        re-read the project afterwards (``_project_after_join``).
        ``ensure=False``: the caller already ensured it (never commits)."""
        if ensure and SM.wants_backlog(ref):
            self.ensure_backlog_sprint(slug)
        db.session.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
        conds = [Sprint.key == ref] if MS.key_ok(ref) else []
        if MS.public_id_ok(ref):
            conds.append(Sprint.public_id == ref)
        row = db.session.execute(
            sa.select(Sprint)
            .where(Sprint.project_id == project.id, sa.or_(*conds))
            .order_by(sa.case((Sprint.key == ref, 0), else_=1)).limit(1)
            .with_for_update(read=True, of=Sprint)
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if row is None:
            db.session.rollback()
            raise SP.not_found()
        return row

    def _project_after_join(self, slug: str, ref) -> Project:
        """After a ``backlog`` join committed the backlog sprint, the session's
        ``project`` is expired; re-read it so a project deleted meanwhile is the
        usual 404, never an ObjectDeletedError 500 (reliability P3)."""
        return self._project(slug)

    def _move_task_sprint(self, project: Project, task: Task, to: Sprint | None,
                          reason: str, *, require_open: bool = True) -> None:
        """Move the LOCKED ``task`` to sprint ``to`` (``None`` = no sprint),
        writing the closed interval of the sprint it leaves. Sending the sprint
        it is already in is a no-op (never refused). ``to`` must be locked FOR
        SHARE by the caller; whether it may be joined is checked here, except
        for an import (``require_open=False``, SPRINT-15: it restores where a
        task WAS, a closed sprint included)."""
        if to is not None and task.sprint_id == to.id:
            return
        if to is not None and require_open:
            SM.require_joinable(to.key, to.state, to.kind)
        now = SM.move_time(utcnow(), _utc(task.sprint_entered_at)
                           if task.sprint_id is not None else None)
        if task.sprint_id is not None:
            left = db.session.get(Sprint, task.sprint_id)
            iv = SM.interval(
                entity_type=SM.ENTITY_TASK, entity_pubid=str(task.public_id),
                entity_key=task.key, sprint_key=left.key, sprint_pubid=left.public_id,
                joined_at=task.sprint_entered_at or now, left_at=now, left_reason=reason,
                to_sprint_key=to.key if to is not None else None,
                entity_version=task.version, actor=SC.current_actor())
            iv.pop("sprint_pubid")
            db.session.add(SprintMembership(project_id=project.id, sprint_id=left.id, **iv))
        task.sprint_id = to.id if to is not None else None
        task.sprint = to
        task.sprint_entered_at = now if to is not None else None

    def list_sprint_memberships(self, slug: str, entity_type: str,
                                entity_pubid: str) -> list[SprintMembershipDTO]:
        project = self._project(slug)
        if entity_type not in SM.ENTITY_TYPES or not MS.public_id_ok(entity_pubid):
            return []
        rows = db.session.execute(
            sa.select(SprintMembership, Sprint.public_id)
            .join(Sprint, Sprint.id == SprintMembership.sprint_id)
            .where(SprintMembership.project_id == project.id,
                   SprintMembership.entity_type == entity_type,
                   SprintMembership.entity_pubid == entity_pubid)
            .order_by(SprintMembership.joined_at, SprintMembership.id)).all()
        db.session.commit()
        return SM.sort_history([_membership_dto(r, pub) for r, pub in rows])

    def sprint_enforce_state(self, slug: str) -> tuple:
        """SPRINT-13: ``(stored sprint_policy, epic markers ready)``; always
        ready (the EXISTS pair needs no markers). 404 for an unknown project."""
        project = self._project(slug)
        out = (project.sprint_policy, True)
        db.session.commit()
        return out

    def task_sprint_state(self, slug: str, pubid: str):
        """SPRINT-13: ``(status, sprint key, version)`` of task ``pubid`` as
        committed now, or None when it is gone (404 for an unknown project)."""
        project = self._project(slug)
        try:
            uid = str(_uuid.UUID(str(pubid)))
        except ValueError:
            uid = None
        if uid != pubid:   # only the canonical form names a task (DynamoDB parity)
            db.session.commit()
            return None
        row = db.session.execute(
            sa.select(Task.status, Sprint.key, Task.version)
            .outerjoin(Sprint, Sprint.id == Task.sprint_id)
            .where(Task.project_id == project.id, Task.public_id == uid)).first()
        db.session.commit()
        if row is None:
            return None
        return (row[0].value, row[1], int(row[2]))

    def task_sprint_states(self, slug: str, pubids) -> dict:
        """SPRINT-13 (performance r3): ``{public_id: (status, sprint key,
        version)}`` for the tasks of ``pubids`` that exist, ONE committed
        ``IN`` query. Only canonical ids name a task (DynamoDB parity). 404 for
        an unknown project."""
        project = self._project(slug)
        ids = []
        for p in dict.fromkeys(pubids):
            try:
                if str(_uuid.UUID(str(p))) == p:
                    ids.append(p)
            except ValueError:
                pass
        rows = db.session.execute(
            sa.select(Task.public_id, Task.status, Sprint.key, Task.version)
            .outerjoin(Sprint, Sprint.id == Task.sprint_id)
            .where(Task.project_id == project.id, Task.public_id.in_(ids))).all() if ids else []
        db.session.commit()
        return {str(p): (st.value, k, int(v)) for p, st, k, v in rows}

    def unscheduled_open(self, slug: str) -> SB.Unscheduled:
        """SPRINT-13 (``sprint_backfill``): two statements, the rule in SQL."""
        project = self._project(slug)
        gone = sa.select(Sprint.id).where(Sprint.project_id == project.id,
                                          Sprint.state.in_(SB.GONE))
        tasks = db.session.execute(
            sa.select(Task.public_id, Task.version)
            .where(Task.project_id == project.id,
                   Task.status.not_in(TERMINAL_STATUSES),
                   sa.or_(Task.sprint_id.is_(None), Task.sprint_id.in_(gone)))
            .order_by(Task.id)).all()
        in_open = (sa.select(EpicSprint.epic_id)
                   .join(Sprint, Sprint.id == EpicSprint.sprint_id)
                   .where(EpicSprint.epic_id == Epic.id, Sprint.state.not_in(SB.GONE))
                   .exists())
        # Scoped to the project (performance P3-1: there is no epic_id index).
        any_task = sa.select(Task.id).where(Task.project_id == project.id,
                                            Task.epic_id == Epic.id).exists()
        open_task = (sa.select(Task.id)
                     .where(Task.project_id == project.id, Task.epic_id == Epic.id,
                            Task.status.not_in(TERMINAL_STATUSES)).exists())
        epics = db.session.execute(
            sa.select(Epic.key, Epic.public_id)
            .where(Epic.project_id == project.id, ~in_open,
                   sa.or_(open_task, ~any_task))
            .order_by(Epic.id)).all()
        db.session.commit()
        return SB.Unscheduled(tasks=[(str(p), int(v)) for p, v in tasks],
                              epics=[(k, str(p)) for k, p in epics])

    def epic_open_state(self, slug: str, key: str) -> str:
        """SPRINT-12 (``StorageBackend.epic_open_state``)."""
        project = self._project(slug)
        epic = self._epic(project.id, key)
        tasks = sa.select(Task.id).where(Task.epic_id == epic.id)
        any_task, any_open = db.session.execute(sa.select(
            sa.exists(tasks),
            sa.exists(tasks.where(Task.status.not_in(TERMINAL_STATUSES))))).one()
        return "open" if any_open else ("closed" if any_task else "empty")

    def list_sprint_epics(self, slug: str, ref: str) -> list[EpicDTO]:
        """SPRINT-8: the epics in sprint ``ref`` now (``parse_filter``)."""
        project = self._project(slug)
        mode = SM.parse_filter(ref)
        stmt = (sa.select(Epic).where(Epic.project_id == project.id)
                .options(selectinload(Epic.sprints)).order_by(Epic.position, Epic.key))
        in_any = sa.exists().where(EpicSprint.epic_id == Epic.id)
        if mode == SM.FILTER_NONE:
            stmt = stmt.where(~in_any)
        else:
            if mode == SM.FILTER_ACTIVE:
                sid = db.session.execute(
                    sa.select(Sprint.id).where(
                        Sprint.project_id == project.id, Sprint.kind == SP.KIND_ITERATION,
                        Sprint.state.in_(SP.ACTIVE_SLOT_STATES))).scalar_one_or_none()
                if sid is None:
                    db.session.commit()
                    return []
            else:
                sid = self._sprint_row(project.id, mode).id
            stmt = stmt.where(sa.exists().where(EpicSprint.epic_id == Epic.id,
                                                EpicSprint.sprint_id == sid))
        rows = db.session.execute(stmt).scalars().all()
        cmap = _client_pubids([project.client_id, *(e.client_id for e in rows)])
        dtos = [_epic_dto(e, cmap) for e in rows]
        db.session.commit()
        return dtos

    # ----- sprint history reads (SPRINT-7) ------------------------------ #
    def sprint_history(self, slug: str, entity_type: str, entity_pubid: str, *,
                       entity_key: str | None = None) -> list[SprintMembershipDTO]:
        project = self._project(slug)
        if entity_type not in SM.ENTITY_TYPES or not MS.public_id_ok(entity_pubid):
            return []
        pid = project.id

        def read_open():
            if entity_type == SM.ENTITY_TASK:
                stmt = (sa.select(Task.key, Task.sprint_entered_at, Sprint.key, Sprint.public_id)
                        .join(Sprint, Sprint.id == Task.sprint_id)
                        .where(Task.project_id == pid, Task.public_id == entity_pubid))
            else:
                stmt = (sa.select(Epic.key, EpicSprint.joined_at, Sprint.key, Sprint.public_id)
                        .join(EpicSprint, EpicSprint.epic_id == Epic.id)
                        .join(Sprint, Sprint.id == EpicSprint.sprint_id)
                        .where(Epic.project_id == pid, Epic.public_id == entity_pubid))
            rows = db.session.execute(stmt).all()
            db.session.commit()
            return sorted((SM.open_row(entity_type=entity_type, entity_pubid=entity_pubid,
                                       entity_key=ekey, sprint_key=skey,
                                       sprint_pubid=str(spub), joined_at=_utc(joined))
                           for ekey, joined, skey, spub in rows),
                          key=lambda r: r.sprint_key)

        return SM.consistent_history(
            read_open, lambda: self.list_sprint_memberships(slug, entity_type, entity_pubid))

    def list_sprint_past_members(self, slug: str, sprint_ident: str, *,
                                 entity_type: str | None = None, start=None, end=None,
                                 limit: int = 200, offset: int = 0) -> ListPage:
        """Paged in SQL (``ix_sprint_memberships_sprint_left``), in the total
        order of ``sprint_membership.past_member_key``, plus a COUNT."""
        project = self._project(slug)
        sprint = self._sprint_row(project.id, sprint_ident)
        conds = [SprintMembership.sprint_id == sprint.id]
        if entity_type is not None:
            conds.append(SprintMembership.entity_type == entity_type)
        if start is not None:
            conds.append(SprintMembership.left_at >= start)
        if end is not None:
            conds.append(SprintMembership.left_at <= end)
        total = db.session.scalar(sa.select(sa.func.count()).select_from(
            sa.select(SprintMembership.id).where(*conds).subquery()))
        rows = db.session.execute(
            sa.select(SprintMembership).where(*conds)
            .order_by(SprintMembership.left_at,
                      SprintMembership.entity_type.collate("C"),
                      SprintMembership.entity_pubid, SprintMembership.joined_at,
                      SprintMembership.left_reason.collate("C"),
                      SprintMembership.to_sprint_key.collate("C").nulls_first(),
                      SprintMembership.entity_version.nulls_first(),
                      SprintMembership.id)
            .offset(offset).limit(limit)).scalars().all()
        db.session.commit()
        return ListPage(items=[_membership_dto(r, sprint.public_id) for r in rows], total=total)

    @staticmethod
    def _sprint_join_txn(fn, *args, **kwargs):
        """SPRINT-9 (SPRINT-5 reliability note): a task create/PATCH or epic
        create that joins a sprint holds it FOR SHARE, so a deadlock or lock timeout against
        a concurrent close or delete is a retry-safe 503 (rolled back, nothing
        written), as for the epic add/remove paths."""
        try:
            return fn(*args, **kwargs)
        except OperationalError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code in ("40P01", "40001", "55P03"):
                raise BackendUnavailable(
                    "The write was blocked by concurrent writes; nothing was "
                    "written, retry.") from None
            raise

    def lookup_task_create_replay(self, slug: str, idempotency_key: str,
                                  idempotency_principal: str | None = None):
        """The stored task-create replay for this key, or ``None`` (6183a460)."""
        project = self._project(slug)
        existing = lookup_idempotent(
            project.id, K.task_create_idem_endpoint(idempotency_principal),
            idempotency_key)
        return None if existing is None else _replay(existing)

    def create_task(self, slug: str, data: dict, *,
                    client_change_allowed: bool = True) -> TaskDTO:
        return self.create_task_idempotent(
            slug, data, client_change_allowed=client_change_allowed).result

    def create_task_idempotent(self, slug: str, data: dict, *,
                               client_change_allowed: bool = True,
                               idempotency_key: str | None = None,
                               idempotency_principal: str | None = None,
                               serialize=None) -> IdempotentOutcome:
        return self._sprint_join_txn(
            self._create_task, slug, data,
            client_change_allowed=client_change_allowed,
            idempotency_key=idempotency_key,
            idempotency_principal=idempotency_principal, serialize=serialize)

    def _create_task(self, slug: str, data: dict, *,
                     client_change_allowed: bool = True,
                     idempotency_key: str | None = None,
                     idempotency_principal: str | None = None,
                     serialize=None) -> IdempotentOutcome:
        project = self._project(slug)
        # 6183a460: a re-send replays BEFORE the epic/key/client/sprint checks
        # (else it would answer 409 "Task key already exists").
        keyed = bool(idempotency_key) and serialize is not None
        endpoint = K.task_create_idem_endpoint(idempotency_principal)
        if keyed:
            existing = lookup_idempotent(project.id, endpoint, idempotency_key)
            if existing is not None:
                db.session.rollback()
                return _replay(existing)
        data = dict(data)
        tags = data.pop("tags", [])
        epic_key = data.pop("epic_key", None)
        epic_id = epic = None
        if epic_key:
            epic = self._epic(project.id, epic_key)
            epic_id = epic.id
        if data.get("key"):
            dup = db.session.execute(
                sa.select(Task).where(
                    Task.project_id == project.id, Task.key == data["key"]
                )
            ).scalar_one_or_none()
            if dup is not None:
                if keyed:
                    # A same-key create that committed after the early lookup
                    # (its record commits WITH its task): replay it. A fresh
                    # READ COMMITTED statement, so it sees the commit.
                    existing = lookup_idempotent(project.id, endpoint,
                                                 idempotency_key)
                    if existing is not None:
                        db.session.rollback()
                        return _replay(existing)
                raise Conflict(f"Task key '{data['key']}' already exists.")
        if data.get("status"):
            data["status"] = TaskStatus(data["status"])
        if data.get("priority"):
            data["priority"] = Priority(data["priority"])
        # CLIENT-4: after the project, epic and key checks (their 404/409 win).
        new = CL.parse_override_client_id(data.pop("client_id", None))
        if not client_change_allowed:
            # 6f8752fc (human decision 2026-11-20): ANY explicit override needs
            # billing, even one equal to what the task would inherit; so does a
            # placement whose effective client (epic ?? project) is not the
            # project's own, which closes delete + re-create under another
            # client's epic. A plain inherit-the-project create needs write.
            if new is not None:
                self._refuse_change()
            # An epic with no override inherits the project's client by
            # definition: no snapshot (reliability P3-2). Otherwise compare
            # project + epic from ONE statement.
            if epic is not None and epic.client_id is not None:
                proj, epics = self._client_snapshot(project.id, (epic_id,))
                if epic_id not in epics:  # deleted since the 404 check
                    db.session.rollback()
                    raise NotFound(f"Epic '{epic_key}' not found.")
                if CL.effective_client_id(None, epics[epic_id], proj) != proj:
                    self._refuse_change()
        data["client_id"] = self._override_pk(project.id, new)
        # SPRINT-5: after the project/epic/key/client checks (their errors win),
        # the sprint row FOR SHARE until commit, so a concurrent cancel/close
        # cannot slip between the open check and this insert.
        sprint_row = None
        if "sprint" in data:
            ref = SM.parse_ref(data.pop("sprint"))
            if ref is not None:
                sprint_row = self._join_sprint_row(project, slug, ref)
                if SM.wants_backlog(ref):
                    project = self._project_after_join(slug, ref)
                SM.require_joinable(sprint_row.key, sprint_row.state, sprint_row.kind)
        task = Task(project_id=project.id, epic_id=epic_id, **data)
        if sprint_row is not None:
            task.sprint_id = sprint_row.id
            task.sprint = sprint_row
            task.sprint_entered_at = utcnow()
        # STATUSLOG-2: a new task opens its status clock; creation closes no
        # interval.
        clock = SC.opened(task.status or TaskStatus.todo, utcnow())
        task.status_entered_at = clock.status_entered_at
        task.status_entered_status = clock.status_entered_status
        task.status_seconds = clock.status_seconds
        # d0aacd6f: de-duplicated and SORTED: the order tags read back in, and
        # the one lock order every tag-creating writer takes (no deadlock
        # against a concurrent PATCH or create introducing the same tags).
        for key in sorted(dict.fromkeys(tags or [])):
            task.tags.append(self._get_or_create_tag(project.id, key))
        db.session.add(task)
        pid = project.id
        try:
            with self._override_write():
                db.session.flush()
                dto = _task_dto(task)
                record_change(pid, "task", task.public_id, "upsert",
                              version=task.version, snapshot=task_snapshot(dto))
                # 1eb7386d: the route answers from this DTO (no re-read after the
                # commit), so build it from the row as stored, read back INSIDE the
                # transaction: identical to a later GET (timestamps included), and
                # nothing left to read once the create has committed.
                db.session.refresh(task)
                dto = _task_dto(task)
                if keyed:
                    # 6183a460: the replay record commits WITH the task. A
                    # same-key winner makes this roll back the whole create
                    # (the task row too) and hands back the winner's record.
                    stored, won = store_idempotent(
                        pid, endpoint, idempotency_key, serialize(dto), 201)
                    if not won:
                        return _replay(stored)
                db.session.commit()
        except IntegrityError as exc:
            # ``_override_write`` rolled back. A concurrent same-key create of a
            # task with the same ``key`` loses here, on uq_task_project_key,
            # before reaching the idempotency insert: replay its record. Any
            # other integrity error re-raises untouched.
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if keyed and getattr(diag, "constraint_name", None) == "uq_task_project_key":
                existing = lookup_idempotent(pid, endpoint, idempotency_key)
                if existing is not None:
                    return _replay(existing)
            raise
        return IdempotentOutcome(result=dto)

    def get_task(self, slug: str, ident: str, *, client_scope: str | None = None,
                 consistent: bool = False) -> TaskDTO:
        project = self._project(slug)  # ``consistent``: always, on Postgres
        task = self._task(project.id, ident)
        if client_scope is None:
            return _task_dto(task)
        self._check_task_scope(task, ident, client_scope)
        dto = self._scope_rows(project, [_task_dto(task)], client_scope,
                               rows=[task], read="get_task")[0]
        # ACCESS-7: the detail's notes hydration is confined like the notes read,
        # PORTAL-2: and clipped at the hand-over (unknown: none; no second log).
        return dataclasses.replace(
            dto, notes=CL.clip_notes(dto.notes, _task_since(task), client_scope))

    @staticmethod
    def _check_task_scope(task: Task, ident: str, client_scope: str | None) -> None:
        """ACCESS-6: a task outside ``client_scope`` is the SAME missing-task
        NotFound ``_task`` raises for ``ident`` (no existence oracle). Decided
        from the client ids alone, BEFORE notes/commits are loaded, so an
        out-of-scope 404 does no more work than a missing one (security P2-1)."""
        if not CL.in_scope(_task_clients(task)[1], client_scope):
            raise NotFound(f"Task '{ident}' not found.")

    def update_task(self, slug: str, ident: str, patch: dict,
                    expected_version: str | None, *, agent: str | None = None,
                    require_owner: bool = False,
                    client_change_allowed: bool = True,
                    sprint_reason: str | None = None) -> TaskDTO:
        return self._sprint_join_txn(
            self._update_task, slug, ident, patch, expected_version, agent=agent,
            require_owner=require_owner, client_change_allowed=client_change_allowed,
            sprint_reason=sprint_reason)

    def _update_task(self, slug: str, ident: str, patch: dict,
                     expected_version: str | None, *, agent: str | None = None,
                     require_owner: bool = False,
                     client_change_allowed: bool = True,
                     sprint_reason: str | None = None) -> TaskDTO:
        project = self._project(slug)
        data = dict(patch)
        # SPRINT-5: the target sprint is resolved (404) and locked FOR SHARE
        # BEFORE the task row (lock order sprint -> task, the order a sprint
        # close takes them). Whether it may be joined is decided after the 412
        # and owner checks, as on DynamoDB.
        move_sprint, sprint_row = "sprint" in data, None
        if move_sprint:
            ref = SM.parse_ref(data.pop("sprint"))
            if ref is not None:
                sprint_row = self._join_sprint_row(project, slug, ref)
                if SM.wants_backlog(ref):
                    project = self._project_after_join(slug, ref)
        task = self._task(project.id, ident, for_update=True)
        self._check_version(task, expected_version)
        self._check_owner(task, agent, require_owner)
        new_epic_id = None
        if "epic_key" in data:
            ek = data.pop("epic_key")
            new_epic_id = self._epic(project.id, ek).id if ek else None
        if "priority" in data and data["priority"]:
            data["priority"] = Priority(data["priority"])
        # CLIENT-4: after the 412 and owner checks. Every PATCH bumps version
        # below, so a client_id change does too.
        if "client_id" in data:
            data["client_id"] = CL.parse_override_client_id(data["client_id"])
        if not client_change_allowed and "client_id" in data and (
                data["client_id"] is not None or task.client_id is not None):
            # 6f8752fc: setting ANY explicit override needs billing, even one
            # equal to the inherited client or to the stored override.
            # 90788b5e (2026-11-21): so does CLEARING one (null over a stored
            # override); null with no override is a no-op and passes. The task
            # row is locked above, so ``task.client_id`` is current.
            self._refuse_change()
        if not client_change_allowed and ("client_id" in data or "epic_key" in patch):
            # cb325a28: effective (task ?? epic ?? project) before vs after, the
            # task row locked, the epic and project levels from ONE snapshot.
            to_epic = new_epic_id if "epic_key" in patch else task.epic_id
            proj, epics = self._client_snapshot(project.id, (task.epic_id, to_epic))
            own = (_client_pubids([task.client_id]).get(task.client_id)
                   if task.client_id is not None else None)
            new_own = data["client_id"] if "client_id" in data else own
            if (CL.effective_client_id(own, epics.get(task.epic_id), proj)
                    != CL.effective_client_id(new_own, epics.get(to_epic), proj)):
                self._refuse_change()
        if "client_id" in data:
            data["client_id"] = self._override_pk(project.id, data["client_id"])
        # STATUSLOG-2: the status goes through the clock (interval + clock in
        # this transaction, pre-bump version). It runs BEFORE the epic moves,
        # so the interval records the epic the time was spent under, the same
        # as the DynamoDB adapter.
        if "status" in data:
            apply_status_change(task, TaskStatus(data.pop("status")),
                                source="patch", now=utcnow(), project_slug=slug)
        if "epic_key" in patch:
            task.epic_id = new_epic_id
        if move_sprint:
            # Before the version bump: the interval records the version the
            # move was guarded by.
            # SPRINT-13: the backfill passes ``sprint_reason`` (``backfill``).
            self._move_task_sprint(project, task, sprint_row, sprint_reason or SM.left_reason_for(
                sprint_row.key if sprint_row is not None else None))
        if "tags" in data:
            # d0aacd6f: REPLACE the tag set (import's semantics), de-duplicated
            # and SORTED, under the row lock and the version bump below. Sorted
            # is the order tags read back in (``Task.tags`` order_by) and the
            # one lock order every tag-creating writer takes (no deadlock).
            task.tags = [self._get_or_create_tag(project.id, k)
                         for k in sorted(dict.fromkeys(data.pop("tags") or []))]
        for k, v in data.items():
            setattr(task, k, v)
        task.version += 1
        with self._override_write():
            db.session.flush()
            dto = _task_dto(task)
            record_change(project.id, "task", task.public_id, "upsert",
                          version=task.version, snapshot=task_snapshot(dto))
            db.session.commit()
        return dto

    def delete_task(self, slug: str, ident: str) -> None:
        project = self._project(slug)
        # STATUSLOG-7: take the row lock first, like every other task mutation,
        # so a concurrent second DELETE waits and then finds no row (404, not a
        # flush error) and a concurrent PATCH serialises against this delete.
        task = self._task(project.id, ident, for_update=True)
        pubid = task.public_id
        # TIME-3: stop every running timer on the task in this transaction,
        # under the row lock that start_timer's FOR NO KEY UPDATE conflicts
        # with, so no start can slip in between. The FK would otherwise only
        # SET NULL the task pointer and leave the timers running.
        self._stop_task_timers(task, T.now())
        # STATUSLOG-2: close the open interval (to_status NULL) in this
        # transaction, under the row lock. Delete does not bump the version, so
        # the interval carries the version the task died at.
        apply_status_change(task, None, source="delete", now=utcnow(),
                            project_slug=slug)
        # faffc225: record what the task was attributed to, so the time entries
        # and intervals that outlive it keep task ?? epic ?? project. Read under
        # the row lock; the epic hop is pinned to the task's own project, as
        # the report's live read pins it. One row per pubid (upsert).
        # The epic key is a scalar subquery inside the upsert: no extra round
        # trip (apply_status_change above already looked it up once).
        gone_epic = (None if task.epic_id is None else
                     sa.select(Epic.key).where(Epic.id == task.epic_id,
                                               Epic.project_id == task.project_id)
                     .scalar_subquery())
        gone = {"epic_key": gone_epic, "client_id": task.client_id,
                "deleted_at": utcnow()}
        db.session.execute(
            pg_insert(DeletedTask)
            .values(project_id=project.id, task_public_id=pubid, **gone)
            .on_conflict_do_update(constraint="uq_deleted_tasks_project_task",
                                   set_=gone))
        # SPRINT-5: close the open sprint interval (left_reason ``deleted``) in
        # this transaction, under the row lock, at the version the task died at.
        self._move_task_sprint(project, task, None, SM.DELETED)
        db.session.delete(task)
        # Flush BEFORE record_change (data-reviewer, STATUSLOG-7): the ORM
        # cascades and the FK actions (e.g. SET NULL on a superseded
        # neighbour's ``superseded_by_task_id``) take their row locks here, so
        # the lock order is task -> children/neighbours -> change counter, the
        # same as every other mutation. Taking the counter first deadlocked a
        # delete against a PATCH of the task it supersedes.
        db.session.flush()
        # Tombstone the deletion in the SAME transaction so a delta client can
        # evict the task; ``op=delete`` carries no snapshot.
        record_change(project.id, "task", pubid, "delete")
        db.session.commit()

    # ----- tasks: atomic guarantees + lifecycle ------------------------
    def claim_next(self, slug: str, agent: str, *, epic=None, priority_max=None,
                   component=None, lease_ttl=None, idempotency_key=None,
                   serialize=None, sprint=None) -> IdempotentOutcome:
        project = self._project(slug)
        if idempotency_key:
            existing = lookup_idempotent(project.id, "claim-next", idempotency_key)
            if existing is not None:
                return IdempotentOutcome(replay_body=existing.response_json,
                                         replay_status=existing.status_code)
        epic_id = None
        if epic:
            epic_id = self._epic(project.id, epic).id
        pmax = Priority(priority_max) if priority_max else None
        # SPRINT-11: the filters to try, in order. Each is one ordinary
        # SKIP LOCKED claim; the preference adds a second only on a miss.
        attempts = self._claim_sprint_attempts(project, sprint)
        task = None
        for sprint_id, sprint_none in attempts:
            task = claim_next_task(
                project_id=project.id, agent=agent, epic_id=epic_id,
                priority_max=pmax, component=component, lease_ttl=lease_ttl,
                project_slug=slug, sprint_id=sprint_id, sprint_none=sprint_none,
            )
            if task is not None:
                break
        if task is None:
            db.session.commit()
            return IdempotentOutcome()
        dto = _task_dto(task)
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(dto))
        if idempotency_key and serialize is not None:
            pid = project.id
            stored, won = store_idempotent(pid, "claim-next", idempotency_key,
                                           serialize(dto), 200)
            if not won:
                # A same-key request committed first; ours was rolled back, so
                # the task we picked is still ``todo``. Replay the winner. The
                # session's ORM objects are expired now: touch none of them.
                return _replay(stored)
        db.session.commit()
        return IdempotentOutcome(result=dto)

    def claim_task(self, slug: str, ident: str, agent: str, *,
                   lease_ttl: int | None = None,
                   expected_version: str | None = None) -> TaskDTO:
        """9e44bf07: claim ONE named task, with claim-next's atomicity.

        The row is taken with a BLOCKING ``FOR UPDATE`` (not SKIP LOCKED: the
        caller named this task, so a racer waits for the winner's commit and
        then, under READ COMMITTED, re-reads the committed row). Every check —
        If-Match first, then claim-next's own claimability predicate
        (``claim_refusal``) — runs under that lock, so N racers on one id
        give exactly one winner and N-1 ``task_held`` (or 412, if they sent the
        now-stale If-Match). The write is ``stamp_claim``, the same one
        claim-next uses."""
        project = self._project(slug)
        task = self._task(project.id, ident, for_update=True)        # 404
        self._check_version(task, expected_version)                  # 412
        now = utcnow()
        refusal = claim_refusal(
            task.display_id, status=task.status.value, owner=task.owner,
            lease_expires_at=L.as_utc(task.lease_expires_at), now=now,
            agent=agent)
        if refusal is not None:
            db.session.rollback()   # release the row lock; nothing was written
            raise refusal
        ttl = L.clamp_ttl(lease_ttl,
                          default=int(current_app.config["LEASE_DEFAULT_TTL"]),
                          maximum=int(current_app.config["LEASE_MAX_TTL"]))
        stamp_claim(task, project.id, agent, ttl=ttl, now=now, project_slug=slug)
        dto = _task_dto(task)
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(dto))
        db.session.commit()
        return dto

    def _claim_sprint_attempts(self, project: Project, sprint) -> list[tuple]:
        """SPRINT-11: ``SM.claim_attempts`` (the shared decision table) as
        ``[(sprint_id, sprint_none), ...]`` for ``claim_next_task``."""
        steps = SM.claim_attempts(
            sprint, bool(project.claim_prefers_active_sprint),
            lambda: self._active_sprint_key(project.id))
        out = []
        for step in steps:
            if step == SM.CLAIM_ANY:
                out.append((None, False))
            elif step == SM.CLAIM_NONE:
                out.append((None, True))
            else:  # ("key", ref): 404 for an unknown sprint, before any write
                out.append((self._sprint_row(project.id, step[1]).id, False))
        return out

    @staticmethod
    def _active_sprint_key(project_id: int) -> str | None:
        """The project's active-or-closing iteration (H-S4: at most one; the
        partial unique index ``uq_sprints_one_active`` has this predicate)."""
        return db.session.execute(
            sa.select(Sprint.key).where(
                Sprint.project_id == project_id,
                Sprint.kind == SP.KIND_ITERATION,
                Sprint.state.in_(SP.ACTIVE_SLOT_STATES))).scalar_one_or_none()

    def complete_task(self, slug: str, ident: str, data: dict,
                      expected_version: str | None, *,
                      agent: str | None = None) -> TaskDTO:
        """Complete a task (see the guard contract on ``StorageBackend.complete_task``).

        Guarded like ``renew_task_lease``: one conditional write, guard in the
        WHERE, never a read-then-write. ``_check_version`` (412 / ``If-Match``)
        runs FIRST, before any guard state is captured, because that is the
        caller's explicit precondition and unrelated to the ownership guard
        below.

        A note on why ``sa.update(Task)`` (Core, ORM-mapped) rather than the
        raw ``sa.text`` UPDATE ``renew_task_lease`` uses 60 lines below: this
        write WANTS ``Task.updated_at``'s ``onupdate`` to fire (the DynamoDB
        adapter also writes ``updated_at`` on complete), whereas the renew
        heartbeat deliberately must NOT bump it. Don't "fix" one to match the
        other — they differ on purpose."""
        project = self._project(slug)
        task = self._task(project.id, ident, for_update=True)
        self._check_version(task, expected_version)
        now = utcnow()

        # THE guard, in the WHERE — no read-then-write gap against a concurrent
        # claim-next/release/complete:
        #   * ``status NOT IN TERMINAL_STATUSES`` rejects completing a task
        #     that is already done, superseded, or cancelled (-> AlreadyComplete):
        #     completing it again would silently attribute it to whoever calls
        #     complete last, or resurrect work a ``supersedes`` relation already
        #     replaced (``supersedes`` flips the destination to ``superseded``
        #     and, since BOARDS-PRE-4, also clears its owner/lease — the status
        #     term is still what rejects a late complete).
        #   * The ownership term: nobody owns the task (``owner IS NULL``), or
        #     the asserted ``agent`` matches the current owner. There is
        #     deliberately NO lease-liveness term (``lease_expires_at <= now``)
        #     — that would let a stranger complete a task the moment its lease
        #     lapses, one lease-expiry after the exact defect this guard fixes:
        #     A claims (L1) -> L1 expires -> B re-claims (L2) -> L2 also expires
        #     (nothing auto-heartbeats) -> A's late complete arrives, sees
        #     "lease expired", and wins — B's ownership erased, A's commit
        #     recorded against B's work. An owner completing their OWN
        #     expired-lease task already passes via ``owner = agent``, so the
        #     lease term buys nothing legitimate; it is only ever load-bearing
        #     for a NON-owner, which is exactly the dangerous case. This is
        #     STRICTER than a lease-liveness check and time-independent — no
        #     clock skew, no representation-compare subtleties. A genuinely
        #     dead owner is recovered by ``claim-next`` (which reclaims the
        #     expired lease and re-stamps ``owner``) or ``POST /release``.
        #   * ``version`` is deliberately NOT part of this guard on either
        #     backend — ``_check_version`` above already owns 412, and adding
        #     a version term here would turn a benign concurrent write (e.g. a
        #     Jira sync note) into a spurious 409.
        guards = [sa.not_(Task.status.in_(TERMINAL_STATUSES))]
        owner_ok = [Task.owner.is_(None)]
        if agent:
            owner_ok.append(Task.owner == agent)
        guards.append(sa.or_(*owner_ok))

        values = dict(status=TaskStatus.done, completed_at=now,
                     lease_expires_at=None, owner=None,
                     version=Task.version + 1)
        # STATUSLOG-2: the clock and interval come from the state read under
        # the row lock above (the Core UPDATE cannot change it in between), and
        # are written only if the guarded UPDATE matches. The task is not in a
        # terminal status here or the guard rejects it, so this always closes
        # the interval of a non-done status.
        clock = SC.transition(
            project=slug, task_pubid=task.public_id,
            epic_key=task_epic_key(task),
            from_status=task.status, to_status=TaskStatus.done,
            task_version=task.version, entered_at=task.status_entered_at,
            entered_status=task.status_entered_status,
            seconds=task.status_seconds, now=now, source="complete",
            # The label is the agent that says it IS the completer, never
            # ``on_behalf_of`` (which names the owner, not the caller).
            actor=SC.current_actor(data.get("agent") or None))
        if clock is not None:
            values.update(status_entered_at=clock.status_entered_at,
                          status_entered_status=clock.status_entered_status,
                          status_seconds=clock.status_seconds)
        if data.get("proof_cmd"):
            values["proof_cmd"] = data["proof_cmd"]
        stmt = (
            sa.update(Task)
            .where(Task.id == task.id, Task.project_id == project.id, *guards)
            .values(**values)
            .returning(Task.version)
        )
        row = db.session.execute(
            stmt, execution_options={"synchronize_session": False}
        ).first()
        if row is None:
            db.session.rollback()
            # Classify from a FRESH re-read, not the stale pre-write state —
            # a concurrent write between the read above and this UPDATE could
            # otherwise misclassify (e.g. report "lease_not_held" for a task
            # that just became done). A concurrent delete surfacing NotFound
            # here is correct and matches the DynamoDB adapter.
            fresh = self._task(project.id, ident)
            if fresh.status in TERMINAL_STATUSES:
                raise AlreadyComplete.for_task(
                    fresh.display_id, status=fresh.status.value)
            raise LeaseNotHeld.for_completion(
                fresh.display_id, agent=agent, owner=fresh.owner)
        # TIME-5 (H10): completing stops every running timer on the task, in
        # this transaction, under the row lock taken above (before the expire,
        # while ``task`` still holds the status it was completed FROM).
        apply_timer_rules(task, task.status, TaskStatus.done, project_slug=slug)
        db.session.expire(task)   # the Core UPDATE bypassed the identity map
        if clock is not None and clock.interval is not None:
            insert_status_interval(project.id, task.id, clock.interval)

        if data.get("commit_sha"):
            db.session.add(CommitRef(
                task_id=task.id, sha=data["commit_sha"],
                repo=data.get("repo"), test_summary=data.get("test_summary"),
            ))
        close_active_lease(task.id, LeaseState.completed)
        log_event(project.id, "completed", task_id=task.id,
                  message=f"completed {task.display_id}",
                  payload={k: v for k, v in data.items() if v})
        db.session.flush()
        dto = _task_dto(task)
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(dto))
        db.session.commit()
        return dto

    def release_task(self, slug: str, ident: str, reset_to: str,
                     expected_version: str | None = None, *,
                     agent: str | None = None,
                     require_owner: bool = False) -> TaskDTO:
        project = self._project(slug)
        task = self._task(project.id, ident, for_update=True)
        # BOARDS-PRE-6: checked under the row lock, so a stale board card's
        # release 412s instead of clobbering a concurrent change.
        self._check_version(task, expected_version)
        # 3961c535: a finished task (done/superseded/cancelled) is never
        # released back to an open status; checked under the same lock, after
        # If-Match (the order complete uses), so nothing is written.
        if task.status in TERMINAL_STATUSES:
            # Capture BEFORE the rollback, which expires the ORM object (the
            # renew_task_lease convention): a re-load after it would be an
            # unlocked read, and a concurrent delete would surface as a 500.
            display, status = task.display_id, task.status.value
            db.session.rollback()
            raise AlreadyComplete.for_release(display, status=status)
        # 1db68968: ownership, under the same lock, after the finished check.
        self._check_owner(task, agent, require_owner, release=True)
        # STATUSLOG-2: a release that changes the status writes the interval
        # (a board take-over with reset_to=in_progress from todo is a human
        # move INTO in_progress, BOARDUI-6); reset_to == status writes none.
        apply_status_change(task, TaskStatus(reset_to), source="release",
                            now=utcnow(), project_slug=slug)
        task.owner = None
        task.lease_expires_at = None
        task.version += 1
        close_active_lease(task.id, LeaseState.released)
        db.session.flush()
        dto = _task_dto(task)
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(dto))
        db.session.commit()
        return dto

    def renew_task_lease(self, slug: str, ident: str, *, agent: str,
                         lease_ttl: int | None = None) -> TaskDTO:
        """Heartbeat: extend a claimed task's lease (LOCK-10).

        Twin of ``renew_lock`` above, but for the per-task lease ``claim-next``
        takes, not an advisory resource lease. A raw ``sa.text`` UPDATE (not
        ``sa.update(Task)``) is deliberate: ``Task.updated_at`` carries
        ``onupdate=utcnow`` (app/models.py), which fires on ANY ORM-issued update
        of the row regardless of which columns changed — that would bump
        ``updated_at`` on Postgres only (the DynamoDB heartbeat below leaves it
        alone), a parity divergence. ``version`` is likewise NOT in the SET list
        and ``record_change`` is NOT called (D2-style carve-out, see
        ``record_jira_sync``): a heartbeat every TTL/3 must not perturb
        optimistic-locking or flood the UI delta feed."""
        project = self._project(slug)
        task = self._task(project.id, ident)          # 404 on unknown task
        # CLAMPED, exactly like ``renew_lock``'s TTL: uncapped, one caller could
        # park a task's lease years out and permanently disable the expired-lease
        # reclaim that is the only thing returning an abandoned task to the pool
        # — and a big enough value would reach ``timedelta`` and raise
        # OverflowError (an unhandled 500) instead of a 200.
        ttl = L.clamp_ttl(lease_ttl,
                          default=int(current_app.config["LEASE_DEFAULT_TTL"]),
                          maximum=int(current_app.config["LEASE_MAX_TTL"]))
        now = utcnow()
        expires = now + timedelta(seconds=ttl)
        # Capture the pre-write state for the 409 message BEFORE the UPDATE (and
        # before a rollback expires the ORM object out from under us).
        display, owner, current_expiry = task.display_id, task.owner, task.lease_expires_at
        status = task.status.value
        terminal = [s.value for s in TERMINAL_STATUSES]
        # THE guarded heartbeat: every guard lives in the WHERE, so this is one
        # statement with no read-then-write gap. ``lease_expires_at > :now`` is
        # what stops a renew RESURRECTING an expired lease — the task may
        # already have been legitimately reclaimed by claim-next.
        #
        # A task claimed by ``PATCH owner`` rather than ``claim-next`` has
        # ``lease_expires_at IS NULL`` (and so no ``leases`` row) and therefore
        # cannot be renewed here — nor is it reclaimable by claim-next, so it
        # needs no heartbeat.
        #
        # The ``status`` term: ``complete`` clears owner+lease, but
        # ``POST /status {"status": "done"}`` does NOT, so without this a
        # finished task would keep a live, indefinitely extendable lease and go
        # on looking like in-flight work. ``blocked``/``deferred`` stay
        # renewable on purpose (see TERMINAL_STATUSES).
        #
        # All values BOUND (:tid, :agent, expanding :terminal, ...) — never
        # f-string user input into SQL.
        stmt = sa.text(
            """
            UPDATE tasks
               SET lease_expires_at = :exp
             WHERE id = :tid AND project_id = :pid AND owner = :agent
               AND lease_expires_at IS NOT NULL AND lease_expires_at > :now
               AND status::text NOT IN :terminal
            RETURNING lease_expires_at
            """
        ).bindparams(
            tid=task.id, pid=project.id, agent=agent, now=now, exp=expires,
        ).bindparams(sa.bindparam("terminal", value=terminal, expanding=True))
        row = db.session.execute(stmt).mappings().first()
        if row is None:
            db.session.rollback()
            # ``as_utc``: the column is TIMESTAMP WITHOUT TIME ZONE, so it reads
            # back NAIVE while ``now`` is aware — comparing the raw pair inside
            # for_task would raise TypeError instead of returning the 409.
            raise LeaseNotHeld.for_task(display, agent=agent, owner=owner,
                                        lease_expires_at=L.as_utc(current_expiry),
                                        now=now, status=status,
                                        terminal_statuses=tuple(terminal))
        # Keep the lease-history row in step with the base task row so the two
        # never disagree about when the current lease dies.
        db.session.execute(
            sa.update(Lease).where(Lease.task_id == task.id,
                                   Lease.state == LeaseState.active)
            .values(expires_at=expires)
        )
        db.session.expire(task)   # the raw UPDATE bypassed the identity map
        dto = _task_dto(task)
        # Return the new expiry as AWARE UTC. The re-read above comes back NAIVE
        # (the column is TIMESTAMP WITHOUT TIME ZONE) while the DynamoDB adapter
        # returns an offset-bearing value, and a heartbeat client's whole job is
        # `fromisoformat(lease_expires_at) - now(utc)` to schedule its next beat
        # — which TypeErrors on a naive value. That divergence exists across the
        # whole task surface today (a follow-up: the column wants
        # `timezone=True`), but it is NOT allowed on the endpoint whose entire
        # payload is this field. ``row`` is the authoritative RETURNING value.
        dto = dataclasses.replace(
            dto, lease_expires_at=L.as_utc(row["lease_expires_at"]))
        db.session.commit()
        return dto

    def set_status(self, slug: str, ident: str, status: str, note, has_note: bool,
                   expected_version: str | None, *, agent: str | None = None,
                   require_owner: bool = False, reopen: bool = False) -> TaskDTO:
        project = self._project(slug)
        task = self._task(project.id, ident, for_update=True)
        self._check_version(task, expected_version)
        self._check_owner(task, agent, require_owner)
        now = utcnow()
        from_status = task.status        # under the row lock: what we commit FROM
        apply_status_change(task, TaskStatus(status), source="set_status",
                            now=now, project_slug=slug)
        if has_note:
            task.status_note = note
        if task.status == TaskStatus.done:
            task.completed_at = now
        task.version += 1
        db.session.flush()
        dto = _task_dto(task)
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(dto))
        db.session.commit()
        RO.warn_if_unflagged(project=slug, task_pubid=dto.public_id,
                             from_status=from_status, to_status=status,
                             reopen=reopen, agent=agent)
        return dto

    def add_commit(self, slug: str, ident: str, data: dict) -> TaskDTO:
        project = self._project(slug)
        task = self._task(project.id, ident)
        exists = db.session.execute(
            sa.select(CommitRef).where(
                CommitRef.task_id == task.id, CommitRef.sha == data["sha"]
            )
        ).scalar_one_or_none()
        added = exists is None
        if added:
            db.session.add(CommitRef(task_id=task.id, **data))
        db.session.flush()
        dto = _task_dto(task)
        # A duplicate (task, sha) is a genuine no-op (dedupe) -> no change entry,
        # so the seq stays gap-free; a new commit records one task upsert.
        if added:
            record_change(project.id, "task", task.public_id, "upsert",
                          version=task.version, snapshot=task_snapshot(dto))
        db.session.commit()
        return dto

    def list_task_notes(self, slug: str, ident: str, *,
                        client_scope: str | None = None) -> list[NoteDTO]:
        project = self._project(slug)
        task = self._task(project.id, ident)
        if client_scope is None:
            return _note_dtos(task.notes)
        self._check_task_scope(task, ident, client_scope)
        # ACCESS-7: a scoped (client) read gets client-visible notes only,
        # PORTAL-2: clipped at the hand-over (unknown: none).
        since = _task_since(task)
        if since is None:
            CL.log_history_unknown("list_task_notes")
        return CL.clip_notes(_note_dtos(task.notes), since, client_scope)

    def append_task_note(self, slug: str, ident: str, data: dict, *,
                         author_label=AUTH.DERIVE) -> NoteDTO:
        project = self._project(slug)
        task = self._task(project.id, ident)
        author, label = AUTH.note_author(data.get("author"), author_label)
        visibility = CL.note_visibility_for_write(data.get("visibility"))
        note = TaskNote(task_id=task.id, body=data["body"], author=author,
                        author_label=label, visibility=visibility)
        db.session.add(note)
        log_event(project.id, "note", agent=data.get("author"), task_id=task.id,
                  message=f"note on {task.display_id}: {data['body'][:120]}",
                  payload={"visibility": visibility})
        db.session.flush()
        dto = _note_dto(note)
        # A note is part of the task aggregate: record it as a task upsert so the
        # delta client refetches the task detail (notes are omitted from the lean
        # snapshot). Same transaction -> atomic with the note write.
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(_task_dto(task)))
        db.session.commit()
        return dto

    # ----- PORTAL-2: client-scoped writes ------------------------------
    @staticmethod
    def _client_lock_timeout():
        """First statement of a client write's transaction: a long-held row
        lock fails it with 55P03 (a retry-safe 503) instead of blocking it."""
        db.session.execute(sa.text("SET LOCAL lock_timeout = '5s'"))

    def _lock_client_task(self, project: Project, ident: str, scope: str):
        """The task for a client-only write, with its EFFECTIVE client decided
        INSIDE this transaction from rows it holds ``FOR SHARE`` (the task, its
        epic, the project): a concurrent writer of any of the three (a hand-over)
        waits for our commit, so the scope cannot change between this check and
        the write. Returns ``(task, client row id)``. A task out of scope, a
        missing one and an unknown client are the SAME missing-task NotFound,
        raised after a rollback (the share locks are released)."""
        def refuse():
            db.session.rollback()
            return NotFound(f"Task '{ident}' not found.")
        # BOTTOM-UP (task, epic, project), the order every other writer here
        # takes: ``delete_project`` deletes the children BEFORE it locks the
        # project row (c3cd9384), and claim/complete/timer writes hold a task
        # row and then take KEY SHARE on the project. Locking the project
        # first would form a cycle with ``delete_project`` (architecture N4's
        # premise that it is top-down is wrong: see its comment). A residual
        # deadlock or a lock timeout is still a retry-safe 503 (the caller's
        # OperationalError mapping).
        try:
            task = self._task(project.id, ident, share=True)
        except NotFound:
            raise refuse() from None
        epic_cid = None
        if task.epic_id is not None:
            epic = db.session.execute(
                sa.select(Epic).where(Epic.id == task.epic_id,
                                      Epic.project_id == task.project_id)
                .with_for_update(read=True).execution_options(populate_existing=True)
            ).scalar_one_or_none()
            epic_cid = epic.client_id if epic is not None else None
        proj_cid = db.session.execute(
            sa.select(Project.client_id).where(Project.id == project.id)
            .with_for_update(read=True).execution_options(populate_existing=True)
        ).scalar_one()
        ids = (task.client_id, epic_cid, proj_cid)
        pub = _client_pubids(ids)
        own, ecid, pcid = (pub.get(i) if i is not None else None for i in ids)
        if CL.effective_client_id(own, ecid, pcid) != scope:
            raise refuse()
        row_id = db.session.execute(
            sa.select(Client.id).where(Client.public_id == scope)).scalar_one_or_none()
        if row_id is None:  # pragma: no cover - the effective client exists
            raise refuse()
        return task, row_id

    def record_client_approval(self, slug: str, ident: str, data: dict, *,
                               client_scope: str | None = None) -> ClientApprovalDTO:
        scope = CL.require_client_scope(client_scope)
        decision, comment = CL.validate_approval(data)
        with self._override_write():
            return self._record_client_approval(slug, ident, scope, decision, comment)

    def _record_client_approval(self, slug, ident, scope, decision, comment):
        self._client_lock_timeout()
        project = self._project(slug)
        task, client_row = self._lock_client_task(project, ident, scope)
        row = ClientApproval(
            project_id=project.id, task_public_id=task.public_id,
            client_id=client_row, decision=decision, comment=comment,
            agent_sub=AUTH.verified_sub(), created_at=utcnow())
        db.session.add(row)
        # The staff event feed still shows it (H11), in the SAME transaction.
        log_event(project.id, CL.APPROVAL_EVENT, agent=None, task_id=task.id,
                  message=f"client {decision}",
                  payload={"decision": decision, "comment": comment,
                           "client_id": scope})
        db.session.flush()
        dto = _approval_dto(row, scope)
        db.session.commit()
        return dto

    def list_client_approvals(self, slug: str, ident: str, *,
                              client_scope: str | None = None, limit: int = 50,
                              offset: int = 0) -> list[ClientApprovalDTO]:
        scope = CL.require_client_scope(client_scope)
        project = self._project(slug)
        task = self._task(project.id, ident)
        self._check_task_scope(task, ident, scope)
        client_row = db.session.execute(
            sa.select(Client.id).where(Client.public_id == scope)).scalar_one_or_none()
        if client_row is None:  # pragma: no cover
            raise NotFound(f"Task '{ident}' not found.")
        rows = db.session.execute(
            sa.select(ClientApproval).where(
                ClientApproval.project_id == project.id,
                ClientApproval.task_public_id == task.public_id,
                ClientApproval.client_id == client_row,
            ).order_by(ClientApproval.created_at.desc(), ClientApproval.public_id.desc())
            .offset(max(int(offset), 0)).limit(max(int(limit), 0))
        ).scalars().all()
        return [_approval_dto(r, scope) for r in rows]

    def append_client_note(self, slug: str, ident: str, body: str, *,
                           client_scope: str | None = None) -> NoteDTO:
        scope = CL.require_client_scope(client_scope)
        body = CL.validate_client_note_body(body)
        with self._override_write():
            return self._append_client_note(slug, ident, scope, body)

    def _append_client_note(self, slug, ident, scope, body):
        self._client_lock_timeout()
        project = self._project(slug)
        task, client_row = self._lock_client_task(project, ident, scope)
        note = TaskNote(task_id=task.id, body=body, author=AUTH.verified_caller(),
                        author_label=None, visibility=CL.NOTE_CLIENT,
                        client_id=client_row)
        db.session.add(note)
        log_event(project.id, "note", agent=None, task_id=task.id,
                  message=f"note on {task.display_id}: {body[:120]}",
                  payload={"visibility": CL.NOTE_CLIENT})
        db.session.flush()
        dto = _note_dto(note, {client_row: scope})
        record_change(project.id, "task", task.public_id, "upsert",
                      version=task.version, snapshot=task_snapshot(_task_dto(task)))
        db.session.commit()
        return dto

    def add_relation(self, slug: str, ident: str, target: str, kind: str) -> str:
        project = self._project(slug)
        src = self._task(project.id, ident)
        kind_enum = RelationKind(kind)
        # BOARDS-PRE-4 / STATUSLOG-6: ``supersedes`` mutates the destination task,
        # so it takes the row lock every version-bumping mutation takes (see
        # ``_task``). The lock is taken BEFORE the duplicate-edge check below, so
        # a concurrent duplicate supersede blocks here and then sees the winner's
        # committed edge (READ COMMITTED) -> a destination no-op, instead of both
        # racers passing the check and double-flipping the destination.
        # ``no_key``: the edge INSERT and ``superseded_by_task_id`` both reference
        # the SOURCE, so their FK checks take KEY SHARE on it; a plain FOR UPDATE
        # here would deadlock "A supersedes B" against a concurrent "B supersedes
        # A" (reliability-reviewer, reproduced 14/25).
        is_sup = kind_enum == RelationKind.supersedes
        dst = self._task(project.id, target, for_update=is_sup, no_key=is_sup)
        exists = db.session.execute(
            sa.select(TaskRelation).where(
                TaskRelation.src_task_id == src.id,
                TaskRelation.dst_task_id == dst.id,
                TaskRelation.kind == kind_enum,
            )
        ).scalar_one_or_none()
        if exists is None:
            db.session.add(TaskRelation(
                src_task_id=src.id, dst_task_id=dst.id, kind=kind_enum
            ))
        flipped = exists is None and kind_enum == RelationKind.supersedes
        if flipped:
            # Identical destination effects on both backends (BOARDS-PRE-4): a
            # superseded task is finished, so its owner and lease are cleared
            # (and its active lease-history row closed), and the flip bumps
            # ``version`` and records a change entry like every other task
            # mutation. Re-adding an EXISTING supersedes edge leaves the
            # destination untouched on both backends.
            # STATUSLOG-2: the destination's interval, under its row lock and
            # before its version bump; a destination already superseded (by
            # another source) changes no status and writes none.
            apply_status_change(dst, TaskStatus.superseded, source="supersede",
                                now=utcnow(), project_slug=slug)
            dst.superseded_by_task_id = src.id
            dst.owner = None
            dst.lease_expires_at = None
            dst.version += 1
            close_active_lease(dst.id, LeaseState.released)
        message = f"{src.display_id} {kind_enum.value} {dst.display_id}"
        db.session.flush()
        # One change for the relation's subject (source) task, plus one for the
        # destination when it was flipped, in the same transaction as the
        # relation write.
        record_change(project.id, "task", src.public_id, "upsert",
                      version=src.version, snapshot=task_snapshot(_task_dto(src)))
        if flipped:
            record_change(project.id, "task", dst.public_id, "upsert",
                          version=dst.version, snapshot=task_snapshot(_task_dto(dst)))
        db.session.commit()
        return message

    def delete_relation(self, slug: str, ident: str, target: str, kind: str, *,
                        actor: str | None = None) -> bool:
        """Remove the single edge ``(src, dst, kind)``. Idempotent: deleting zero
        rows is a success (``False``), never an error — ``self._task(...)`` above
        has already 404'd if either endpoint task is missing, so a retried/
        duplicate delete of an already-gone edge is the only way to land here
        with no matching row.

        ``supersedes``: clears the destination's ``superseded_by`` pointer (the FK
        is ``ondelete=SET NULL`` at app/models.py:254-256, but that only fires when
        the SOURCE task row itself is deleted — not here — so it must be cleared
        explicitly or the pointer strands). This runs whenever the pointer still
        names ``src`` REGARDLESS of whether a relation row was actually found and
        deleted — the ghost state P0 ``a476c215`` / reconciler ``2a2875ad`` produce
        is exactly a stranded ``superseded_by_task_id`` with NO surviving relation
        row, and this is the repair path for it; nesting the clear inside
        ``if removed`` would silently skip that repair. Deliberately does NOT
        revert ``dst.status`` back off ``superseded`` — see DECISIONS.md's
        REL-MIRROR-DELETE entry for why ``delete_task`` refused that same revert;
        the documented way back is an explicit ``POST /tasks/<id>/status``.
        """
        project = self._project(slug)
        src = self._task(project.id, ident)
        dst = self._task(project.id, target)
        kind_enum = RelationKind(kind)
        rel = db.session.execute(
            sa.select(TaskRelation).where(
                TaskRelation.src_task_id == src.id,
                TaskRelation.dst_task_id == dst.id,
                TaskRelation.kind == kind_enum,
            )
        ).scalar_one_or_none()
        removed = rel is not None
        pointer_cleared = False
        if removed:
            db.session.delete(rel)
        if kind_enum == RelationKind.supersedes:
            # Raw conditioned UPDATE, not an ORM assignment -- two defects,
            # both fixed by one statement:
            #  (a) ``Task.updated_at`` carries ``onupdate=utcnow``
            #      (app/models.py:259-261), which fires on ANY ORM-issued
            #      UPDATE regardless of which columns changed. The DynamoDB
            #      twin's targeted ``REMOVE #sb`` touches nothing else, so an
            #      ORM assignment here would bump ``updated_at`` on Postgres
            #      only -- a parity divergence (the mirror image of the one
            #      just fixed on the DynamoDB side).
            #  (b) a read-then-write (``if dst.superseded_by_task_id ==
            #      src.id: dst.superseded_by_task_id = None``) is unguarded
            #      under READ COMMITTED: a concurrent ``add_relation`` could
            #      re-supersede ``dst`` with a DIFFERENT source in the gap,
            #      and this would wipe that new, valid pointer.
            # The WHERE clause closes both -- it only fires when the pointer
            # STILL names ``src`` at UPDATE time, and touches no other
            # column. Precedent: ``renew_task_lease`` (~postgres.py:830-842),
            # whose docstring already names this exact mechanic "a parity
            # divergence". Must be ``sa.text``, not ``sa.update(Task)`` --
            # SQLAlchemy applies the column-level ``onupdate`` to Core
            # UPDATEs on a mapped table too, so ``updated_at`` would still
            # bump. ``pointer_cleared`` comes from the RETURNING row rather
            # than a prior read, which is what closes (b). All values BOUND
            # -- never f-string user input into SQL.
            row = db.session.execute(
                sa.text(
                    "UPDATE tasks SET superseded_by_task_id = NULL "
                    " WHERE id = :dst AND superseded_by_task_id = :src "
                    "RETURNING id"
                ).bindparams(dst=dst.id, src=src.id)
            ).first()
            pointer_cleared = row is not None
            if pointer_cleared:
                db.session.expire(dst)   # the raw UPDATE bypassed the identity map
        # Only write a change entry (and burn a seq) when something actually
        # changed -- gap-free, parity with the DynamoDB adapter's no-op branch.
        if removed or pointer_cleared:
            db.session.flush()
            # Record one change for the relation's subject (source) task, in the
            # same transaction as the relation delete.
            record_change(project.id, "task", src.public_id, "upsert",
                          version=src.version, snapshot=task_snapshot(_task_dto(src)))
            src_disp = src.display_id
            dst_disp = dst.display_id
            log_event(project.id, "relation_deleted", agent=actor, task_id=src.id,
                      message=f"{src_disp} -{kind_enum.value}-> {dst_disp} removed")
        db.session.commit()
        return removed

    def list_relations(self, slug: str, ident: str, *,
                       client_scope: str | None = None) -> list[dict]:
        project = self._project(slug)
        task = self._task(project.id, ident)
        since = None
        if client_scope is not None:
            self._check_task_scope(task, ident, client_scope)
            since = _task_since(task)
            if since is None:
                CL.log_history_unknown("list_relations")

        def hidden(other: Task) -> bool:
            # ACCESS-6: an edge is listed only when its OTHER end is in scope.
            return client_scope is not None and not CL.in_scope(
                _task_clients(other)[1], client_scope)
        out: list[dict] = []
        # Outgoing: this task is the source; the OTHER task is the destination.
        outgoing = db.session.execute(
            sa.select(TaskRelation).where(TaskRelation.src_task_id == task.id)
            .order_by(TaskRelation.created_at)
        ).scalars().all()
        for rel in outgoing:
            if hidden(rel.dst_task):
                continue
            out.append({
                "direction": "outgoing",
                "kind": rel.kind.value,
                "task": rel.dst_task.display_id,
                "task_id": rel.dst_task.public_id,  # 21c38083: the client ident
                "created_at": (rel.created_at if client_scope is None else
                               CL.clamp_relation_time(rel.created_at, since)),
            })
        # Incoming: this task is the destination; the OTHER task is the source.
        incoming = db.session.execute(
            sa.select(TaskRelation).where(TaskRelation.dst_task_id == task.id)
            .order_by(TaskRelation.created_at)
        ).scalars().all()
        for rel in incoming:
            if hidden(rel.src_task):
                continue
            out.append({
                "direction": "incoming",
                "kind": rel.kind.value,
                "task": rel.src_task.display_id,
                "task_id": rel.src_task.public_id,  # 21c38083
                "created_at": (rel.created_at if client_scope is None else
                               CL.clamp_relation_time(rel.created_at, since)),
            })
        return out

    # ----- reservations / counters -------------------------------------
    @staticmethod
    def _escape_like(value: str) -> str:
        """Escape ``\\``/``%``/``_`` so ``value`` is safe inside a ``LIKE ...
        ESCAPE '\\'`` pattern. Forward-defence: the prefix is derived from the
        caller-controlled ``namespace``, whose charset currently excludes ``%``
        and ``\\`` — so this is unobservable today and exists so a future
        widening of that charset cannot silently turn a prefix into a wildcard.
        ``max_task_key_number``'s exact set-membership test remains the
        authoritative filter; this only narrows what SQL pre-fetches."""
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _auto_seed(self, project_id: int, namespace: str,
                   initial_value: int) -> int:
        """RES-SEED (2b): when the caller passed NO explicit seed (see below)
        and ``namespace``'s counter does not yet exist AND at least one
        ``-``-boundary suffix of ``namespace`` (a) looks like a task-key
        prefix (the free ``shaped_prefix_candidates`` shape gate — zero
        storage reads) and (b) has a matching ``<prefix>-<n>`` task key
        somewhere in the project, derive a seed from the highest such ``n`` —
        so a first-use reservation in a namespace like ``task-key-AUTH``
        cannot collide with a pre-existing task ``AUTH-8``. The match is
        prefix-based and PROJECT-WIDE; it does NOT depend on an epic row
        named ``AUTH`` existing (an earlier revision gated on epics instead —
        see ``storage/base.py``'s module docstring for why that was wrong).

        Returns ``initial_value`` unchanged (a no-op, no reads at all) when:
        the caller supplied a non-zero ``initial_value`` (an explicit seed
        SUPPRESSES auto-seed entirely — the caller's word is taken outright,
        it is not ``max()``-combined with the derived seed); no candidate
        prefix survives the FREE shape gate (checked FIRST, before any
        storage read — a shape-rejected namespace such as ``lock:<path>`` or
        plain ``migration`` costs zero reads, not even the counter-exists
        probe); or the counter already exists. The RESULT is therefore
        unobservable for every namespace already in use — but note that is a
        statement about the value handed back, NOT about cost: a namespace
        that PASSES the shape gate still pays the counter-exists probe on
        every reservation, for the life of the namespace (its DynamoDB twin
        pays a strongly-consistent GetItem). Bounding that away is the
        maintained-max follow-up, not this. Purely advisory INPUT to the
        caller's single atomic upsert; never allocates, locks, or writes
        anything itself.

        Raises ``Conflict`` (fail CLOSED, never a silent low seed) if the
        scan for matching task keys exceeds ``RESERVE_AUTOSEED_MAX_ITEMS`` —
        the remedy it names is an explicit ``initial_value``, which (per the
        paragraph above) also skips the scan entirely."""
        if initial_value:
            return initial_value
        candidates = shaped_prefix_candidates(namespace)
        if not candidates:
            return initial_value
        exists = db.session.execute(
            sa.select(Counter.namespace).where(
                Counter.project_id == project_id, Counter.namespace == namespace
            )
        ).first() is not None
        if exists:
            return initial_value
        patterns = [self._escape_like(prefix) + "-%" for prefix in candidates]
        rows = db.session.execute(
            sa.select(Task.key).where(
                Task.project_id == project_id,
                Task.key.is_not(None),
                sa.or_(*(Task.key.like(p, escape="\\") for p in patterns)),
            ).limit(RESERVE_AUTOSEED_MAX_ITEMS + 1)
        ).scalars().all()
        if len(rows) > RESERVE_AUTOSEED_MAX_ITEMS:
            raise Conflict(reserve_autoseed_scan_exceeded_message(
                namespace, RESERVE_AUTOSEED_MAX_ITEMS,
            ))
        auto_seed = max_task_key_number(rows, set(candidates))
        if auto_seed:
            current_app.logger.info(
                "reserve_number: namespace=%s auto-seeded from matched "
                "prefix(es) %s, seed=%d", namespace, sorted(candidates), auto_seed,
            )
        return auto_seed

    def reserve_number(self, slug: str, namespace: str, *, reserved_by=None,
                       task_key=None, note=None, initial_value: int = 0,
                       idempotency_key=None,
                       serialize=None) -> IdempotentOutcome:
        project = self._project(slug)
        if idempotency_key:
            existing = lookup_idempotent(project.id, "reserve", idempotency_key)
            if existing is not None:
                return IdempotentOutcome(replay_body=existing.response_json,
                                         replay_status=existing.status_code)
        task_id = None
        if task_key:
            task_id = self._task(project.id, task_key).id
        effective_seed = self._auto_seed(project.id, namespace, initial_value)
        reservation = _reserve_number_svc(
            project_id=project.id, namespace=namespace,
            reserved_by=reserved_by, task_id=task_id, note=note,
            initial_value=effective_seed,
        )
        dto = _reservation_dto(reservation)
        if idempotency_key and serialize is not None:
            pid = project.id
            stored, won = store_idempotent(pid, "reserve", idempotency_key,
                                           serialize(dto), 201)
            if not won:
                # Our counter bump was rolled back with the rest, so our number
                # is unissued. Replay the winner's number instead.
                return _replay(stored)
        db.session.commit()
        return IdempotentOutcome(result=dto)

    def list_reservations(self, slug: str, namespace) -> list[ReservationDTO]:
        project = self._project(slug)
        query = sa.select(Reservation).where(Reservation.project_id == project.id)
        if namespace:
            query = query.where(Reservation.namespace == namespace)
        rows = db.session.execute(
            query.order_by(Reservation.namespace, Reservation.value)
        ).scalars().all()
        return [_reservation_dto(r) for r in rows]

    def list_counters(self, slug: str) -> list[CounterDTO]:
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(Counter).where(Counter.project_id == project.id)
            .order_by(Counter.namespace)
        ).scalars().all()
        return [_counter_dto(c) for c in rows]

    # ----- resource leases (LOCK-3) ------------------------------------- #
    def _lock_ttls(self):
        """(default, max) TTL from the live Flask config, falling back to the
        shared constants so both backends clamp identically."""
        cfg = current_app.config if has_app_context() else {}
        return (int(cfg.get("LOCK_DEFAULT_TTL", L.DEFAULT_TTL_SECONDS)),
                int(cfg.get("LOCK_MAX_TTL", L.MAX_TTL_SECONDS)))

    def _lock_row(self, project_id: int, resource: str):
        return db.session.execute(
            sa.select(ResourceLock)
            .where(ResourceLock.project_id == project_id)
            .where(ResourceLock.resource == resource)
        ).scalar_one_or_none()

    def acquire_lock(self, slug: str, resource: str, *, holder: str,
                     ttl_seconds=None, note=None, idempotency_key=None,
                     serialize=None) -> IdempotentOutcome:
        project = self._project(slug)
        # Capture the id up front: the LockHeld path rolls back, which EXPIRES
        # every ORM object in the session, so touching project.id afterwards
        # would silently re-issue a SELECT.
        pid = project.id
        # Scoped to (holder, resource) INSIDE the adapter, so the mutex-safety of
        # a replay does not depend on any caller remembering to pre-scope its key
        # (L.acquire_idem_endpoint explains the scoping and the hashing).
        idem_endpoint = L.acquire_idem_endpoint(holder, resource)
        if idempotency_key:
            existing = lookup_idempotent(pid, idem_endpoint, idempotency_key)
            if existing is not None:
                return IdempotentOutcome(replay_body=existing.response_json,
                                         replay_status=existing.status_code)
        default_ttl, max_ttl = self._lock_ttls()
        ttl = L.clamp_ttl(ttl_seconds, default=default_ttl, maximum=max_ttl)
        now = utcnow()
        expires = now + timedelta(seconds=ttl)
        fence = _next_lock_fence(pid)

        # THE atomic acquire. One statement, so there is no read-then-write gap:
        # ON CONFLICT DO UPDATE takes the row lock and re-reads the LATEST
        # committed row version before evaluating its WHERE, so of N racing
        # callers exactly one can satisfy "free, expired, or already mine".
        #
        # The CASE arms implement §4.3 (not reentrant, but idempotent): a
        # re-acquire by the SAME holder while the lease is still live keeps the
        # existing fence and acquired_at and only pushes expires_at out; a fresh
        # acquire or a steal-on-expiry takes the newly allocated, strictly greater
        # fence. ``is_reacquire`` below reads that back rather than re-deriving it.
        #
        # Values are BOUND (:res, :holder, ...) — never formatted in. ``resource``
        # is caller-controlled text.
        #
        # The ``prior`` CTE is LOCK-7 observability: it reads the lease this
        # acquire is about to overwrite, so the log line can name the holder a
        # steal displaced. Deliberately a CTE rather than a preceding SELECT, for
        # three reasons: acquire stays ONE round trip and ONE statement (the
        # parity story in §4.8 is "one statement <-> one conditional API call");
        # every CTE shares the statement-start snapshot, so ``prior`` cannot see
        # this statement's own write; and no ``ResourceLock`` ORM instance is
        # loaded into the session, which a plain SELECT would leave behind stale
        # (the raw UPDATE below bypasses the identity map).
        #
        # It changes NOTHING about the guarantee: the ``ON CONFLICT ... WHERE``
        # still re-reads the latest committed row on its own, so exactly one of N
        # racers wins. ``prior`` is advisory text for a log line and is never
        # consulted for a decision. Two accepted inaccuracies, both needing a racer
        # to commit inside this statement's window: the logged ``previous_holder``
        # can be one generation stale; and if the row did not exist at the snapshot
        # but existed and was already non-live when ON CONFLICT resolved, ``prior``
        # is empty and a genuine steal is logged as a plain ``lock_acquired`` — the
        # WARNING is lost, not wrong. Vanishingly rare, and observability-only.
        mine = ("resource_locks.state = :active "
                "AND resource_locks.expires_at > :now "
                "AND resource_locks.holder = :holder")
        stmt = sa.text(
            f"""
            WITH prior AS (
                SELECT holder      AS prior_holder,
                       fence       AS prior_fence,
                       state       AS prior_state,
                       expires_at  AS prior_expires_at
                  FROM resource_locks
                 WHERE project_id = :pid AND resource = :res
            ), upsert AS (
                INSERT INTO resource_locks (project_id, resource, holder, fence,
                                            state, acquired_at, expires_at,
                                            released_at, ttl_seconds, note)
                VALUES (:pid, :res, :holder, :fence, :active, :now, :exp,
                        NULL, :ttl, :note)
                ON CONFLICT (project_id, resource) DO UPDATE SET
                    holder      = :holder,
                    fence       = CASE WHEN {mine} THEN resource_locks.fence
                                       ELSE :fence END,
                    state       = :active,
                    acquired_at = CASE WHEN {mine} THEN resource_locks.acquired_at
                                       ELSE :now END,
                    expires_at  = :exp,
                    released_at = NULL,
                    ttl_seconds = :ttl,
                    note        = COALESCE(:note, resource_locks.note)
                WHERE resource_locks.state <> :active
                   OR resource_locks.expires_at <= :now
                   OR resource_locks.holder = :holder
                RETURNING holder, fence, state, acquired_at, expires_at,
                          released_at, ttl_seconds, note
            )
            SELECT upsert.*, prior.prior_holder, prior.prior_fence,
                   prior.prior_state, prior.prior_expires_at
              FROM upsert LEFT JOIN prior ON TRUE
            """
        ).bindparams(pid=pid, res=resource, holder=holder, fence=fence,
                     active=L.LOCK_ACTIVE, now=now, exp=expires, ttl=ttl, note=note)
        row = db.session.execute(stmt).mappings().first()

        if row is None:
            # Zero rows == held-and-live by someone else. Roll back so the
            # unused fence bump is not committed, then read the winner to build
            # an actionable 409 (who holds it, until when).
            db.session.rollback()
            cur = self._lock_row(pid, resource)
            raise LockHeld(
                resource,
                holder=cur.holder if cur else None,
                expires_at=L.as_utc(cur.expires_at) if cur else None,
                fence=int(cur.fence) if cur else None,
            )

        dto = _lock_dto(resource, row, now=now, is_new=int(row["fence"]) == fence)
        if idempotency_key and serialize is not None:
            stored, won = store_idempotent(pid, idem_endpoint, idempotency_key,
                                           serialize(dto), 201 if dto.is_new else 200)
            if not won:
                # Our acquire/re-acquire was rolled back; the winner's lease
                # stands. Replay its stored response (and skip the acquire log).
                return _replay(stored)
        db.session.commit()
        # After the commit: the lease is held whatever logging does next. Raw row
        # values — every coercion happens inside the contained helper.
        L.log_acquire(slug, dto, prior_holder=row["prior_holder"],
                      prior_fence=row["prior_fence"],
                      prior_state=row["prior_state"],
                      prior_expires_at=row["prior_expires_at"], now=now)
        return IdempotentOutcome(result=dto)

    def renew_lock(self, slug: str, resource: str, *, holder: str, fence: int,
                   ttl_seconds=None) -> LockDTO:
        project = self._project(slug)
        default_ttl, max_ttl = self._lock_ttls()
        ttl = L.clamp_ttl(ttl_seconds, default=default_ttl, maximum=max_ttl)
        now = utcnow()
        expires = now + timedelta(seconds=ttl)
        # ``expires_at > :now`` is what stops a renew RESURRECTING an expired
        # lease: a paused holder must not silently reclaim a resource another
        # agent has already stolen. Zero rows -> 409, never a 412.
        stmt = sa.text(
            """
            UPDATE resource_locks
               SET expires_at = :exp, ttl_seconds = :ttl
             WHERE project_id = :pid AND resource = :res
               AND holder = :holder AND fence = :fence
               AND state = :active AND expires_at > :now
            RETURNING holder, fence, state, acquired_at, expires_at,
                      released_at, ttl_seconds, note
            """
        ).bindparams(pid=project.id, res=resource, holder=holder, fence=fence,
                     active=L.LOCK_ACTIVE, now=now, exp=expires, ttl=ttl)
        row = db.session.execute(stmt).mappings().first()
        if row is None:
            db.session.rollback()
            raise LockNotHeld(resource)
        dto = _lock_dto(resource, row, now=now)
        db.session.commit()
        L.log_renew(slug, dto)
        return dto

    def release_lock(self, slug: str, resource: str, *, holder: str,
                     fence: int) -> None:
        project = self._project(slug)
        pid = project.id   # see acquire_lock: the 409 path rolls back
        now = utcnow()
        # A stored `expired` state alone proves no live lease exists: acquire_lock
        # only ever writes `active` on success, and reap_locks is the only writer
        # of `expired`, always over `active` — so admitting it here can never drop
        # a live lease, whatever holder/fence say.
        #
        # Holder AND fence must still both match, to stop a stale acquisition
        # dropping the lease its successor now owns: a steal always changes the
        # holder, and a takeover by a DIFFERENT holder always burns a strictly
        # greater fence from the atomic `lock-fence` counter (guaranteed here
        # atomically — the `mine` CASE arm is evaluated inside this one
        # statement). A same-holder re-acquire while still live instead
        # PRESERVES the fence (§4.3 heartbeat), which makes that generation and
        # the one before it indistinguishable to release: a duplicated or
        # retried release from an earlier work unit can drop a lease the same
        # holder has since extended. Callers must not retry a release after a
        # timeout without re-reading the lease first.
        #
        # `expired` is allowed alongside `active` so a holder whose work outran
        # its TTL still records a real `released` + `released_at` + exactly one
        # `lock_released` line, whether or not reap_locks swept it first — that
        # timing dependence was the bug (DECISIONS.md, LOCK-release-expired).
        # `released`/`broken` stay excluded: the former keeps a double release a
        # silent single-shot, the latter stops a late release erasing an admin
        # force-break's audit record.
        stmt = sa.text(
            """
            UPDATE resource_locks
               SET state = :released, released_at = :now
             WHERE project_id = :pid AND resource = :res
               AND holder = :holder AND fence = :fence
               AND state IN (:active, :expired)
            RETURNING 1
            """
        ).bindparams(pid=pid, res=resource, holder=holder, fence=fence,
                     active=L.LOCK_ACTIVE, expired=L.LOCK_EXPIRED,
                     released=L.LOCK_RELEASED, now=now)
        if db.session.execute(stmt).first() is not None:
            db.session.commit()
            L.log_release(slug, resource, holder=holder, fence=fence)
            return
        # Nothing updated: idempotent success UNLESS the resource is currently
        # held live by somebody else (or by a later acquisition of ours), which
        # must fail loudly rather than silently no-op.
        db.session.rollback()
        cur = self._lock_row(pid, resource)
        if cur is not None and L.is_live(cur.state, cur.expires_at, now):
            raise LockNotHeld(resource)
        return

    def break_lock(self, slug: str, resource: str, *, broken_by: str,
                   reason=None) -> None:
        project = self._project(slug)
        now = utcnow()
        # Unconditional by design — the admin escape hatch for a wedged holder.
        #
        # The ``prior`` CTE is a true PRE-image of the victim, for the LOCK-7 audit
        # log line: whose lease this was, which fence, and what state it was in.
        # Deliberately NOT read from the UPDATE's own ``RETURNING``: that is a
        # POST-image, correct today only because the SET clause happens not to touch
        # holder/fence/state — and task 47cf218b is going to edit exactly this SET
        # clause. A post-image read would then start misreporting on Postgres while
        # the DynamoDB adapter (``ReturnValues="ALL_OLD"``, a real pre-image) kept
        # reporting correctly: a one-backend divergence, which is a bug and not a
        # "backend difference". Structure beats a comment nobody re-reads.
        #
        # LEFT JOIN (not INNER): if the row did not exist at the statement snapshot
        # but did when the UPDATE ran, the break still succeeds and simply logs
        # without a victim, rather than 404-ing a break that happened.
        stmt = sa.text(
            """
            WITH prior AS (
                SELECT holder     AS prior_holder,
                       fence      AS prior_fence,
                       state      AS prior_state,
                       expires_at AS prior_expires_at
                  FROM resource_locks
                 WHERE project_id = :pid AND resource = :res
            ), broken AS (
                UPDATE resource_locks
                   SET state = :broken, released_at = :now,
                       note = COALESCE(:reason, note)
                 WHERE project_id = :pid AND resource = :res
                RETURNING 1 AS hit
            )
            SELECT broken.hit, prior.prior_holder, prior.prior_fence,
                   prior.prior_state, prior.prior_expires_at
              FROM broken LEFT JOIN prior ON TRUE
            """
        ).bindparams(pid=project.id, res=resource, broken=L.LOCK_BROKEN,
                     now=now, reason=reason)
        victim = db.session.execute(stmt).mappings().first()
        if victim is None:
            db.session.rollback()
            raise NotFound(f"No resource lease for '{resource}'.")
        db.session.commit()
        L.log_break(slug, resource, broken_by=broken_by,
                    previous_holder=victim["prior_holder"],
                    previous_fence=victim["prior_fence"],
                    previous_state=victim["prior_state"],
                    previous_expires_at=victim["prior_expires_at"],
                    reason=reason, now=now)

    def get_lock(self, slug: str, resource: str) -> LockDTO | None:
        project = self._project(slug)
        row = self._lock_row(project.id, resource)
        return None if row is None else _lock_dto(resource, row)

    def list_locks(self, slug: str, *, holder=None,
                   include_expired: bool = False) -> list[LockDTO]:
        project = self._project(slug)
        now = utcnow()
        query = sa.select(ResourceLock).where(
            ResourceLock.project_id == project.id)
        if holder is not None:
            query = query.where(ResourceLock.holder == holder)
        if not include_expired:
            # The "live" predicate, identical to L.is_live, pushed into SQL.
            query = query.where(ResourceLock.state == L.LOCK_ACTIVE)
            query = query.where(ResourceLock.expires_at > now)
        rows = db.session.execute(
            query.order_by(ResourceLock.resource)).scalars().all()
        return [_lock_dto(r.resource, r, now=now) for r in rows]

    def reap_locks(self, slug: str, *, now=None) -> int:
        project = self._project(slug)
        now = L.as_utc(now) or utcnow()
        # Hygiene sweep. Reclaim already happens inline in acquire and every read
        # path reports the effective state, so no lease OUTCOME depends on
        # whether this ran — GIVEN a `now` consistent with the readers' clock.
        # `now` is caller-supplied (`flask reap-locks`, an operator shell against
        # the live table) and acquire's condition keys off `state` alone once it
        # is not `active`, ignoring `expires_at` — so a sweeper running ahead of
        # the fleet's clock can hand a still-live lease to a second holder; its
        # own follow-up, not fixed here. Since the release_lock state-allowlist
        # fix, the terminal state of a late release no longer depends on sweep
        # timing either. The sweep itself IS visible though: it tidies the
        # stored `state` column and emits its own `lock_expired`/`lock_reaped`
        # lines below, which is the point of it.
        #
        # RETURNING (LOCK-7) makes the sweep a REPORT as well as a tidy-up: every
        # row it flips is a lease whose holder never released, logged individually
        # so the resource and the holder are named. Same information the DynamoDB
        # sweep has from its per-item loop, so both backends log the same lines.
        stmt = sa.text(
            """
            UPDATE resource_locks
               SET state = :expired
             WHERE project_id = :pid AND state = :active AND expires_at <= :now
            RETURNING resource, holder, fence, expires_at
            """
        ).bindparams(pid=project.id, active=L.LOCK_ACTIVE,
                     expired=L.LOCK_EXPIRED, now=now)
        stale = db.session.execute(stmt).mappings().all()
        db.session.commit()
        for row in sorted(stale, key=lambda r: r["resource"]):
            L.log_expired(slug, row["resource"], holder=row["holder"],
                          fence=row["fence"],
                          expires_at=row["expires_at"], now=now)
        L.log_reaped(slug, reaped=len(stale))
        return len(stale)

    # ----- events / notes-feed / decisions -----------------------------
    def create_event(self, slug: str, data: dict, *, agent_sub=AUTH.DERIVE) -> EventDTO:
        project = self._project(slug)
        task_id = None
        if data.get("task_key"):
            task_id = self._task(project.id, data["task_key"]).id
        event = log_event(
            project.id, data["event_type"], agent=data.get("agent"),
            task_id=task_id, message=data.get("message"),
            payload=data.get("payload") or {}, agent_sub=agent_sub,
        )
        db.session.flush()
        dto = _event_dto(event)
        db.session.commit()
        return dto

    def list_events(self, slug: str, flt: dict) -> list[EventDTO]:
        project = self._project(slug)
        query = sa.select(Event).where(Event.project_id == project.id)
        if "event_type" in flt:
            query = query.where(Event.event_type == flt["event_type"])
        if "agent" in flt:
            query = query.where(Event.agent == flt["agent"])
        if "task" in flt:
            task = self._task(project.id, flt["task"])
            query = query.where(Event.task_id == task.id)
        query = (
            query.order_by(Event.created_at.desc(), Event.id.desc())
            .offset(flt["offset"]).limit(flt["limit"])
        )
        rows = db.session.execute(query).scalars().all()
        return [_event_dto(e) for e in rows]

    def list_project_notes(self, slug: str, flt: dict) -> list[ProjectNoteDTO]:
        project = self._project(slug)
        scope = flt["scope"]
        cap = flt["offset"] + flt["limit"]
        rows: list[ProjectNoteDTO] = []

        want_task = scope in ("task", "all") and "epic" not in flt
        want_epic = scope in ("epic", "all") and "task" not in flt

        if want_task:
            q = (
                sa.select(TaskNote, Task.key, Task.public_id)
                .join(Task, Task.id == TaskNote.task_id)
                .where(Task.project_id == project.id)
            )
            if "author" in flt:
                q = q.where(sa.or_(TaskNote.author == flt["author"],
                                   TaskNote.author_label == flt["author"]))
            if "task" in flt:
                t = self._task(project.id, flt["task"])
                q = q.where(TaskNote.task_id == t.id)
            if "since" in flt:
                q = q.where(TaskNote.created_at >= flt["since"])
            q = q.order_by(TaskNote.created_at.desc(), TaskNote.id.desc()).limit(cap)
            for n, key, pub in db.session.execute(q):
                rows.append(ProjectNoteDTO(
                    scope="task", task=key or pub, epic=None,
                    author=n.author, body=n.body, created_at=n.created_at,
                    visibility=CL.stored_note_visibility(n.visibility),
                    author_label=n.author_label,
                ))

        if want_epic:
            q = (
                sa.select(EpicNote, Epic.key)
                .join(Epic, Epic.id == EpicNote.epic_id)
                .where(Epic.project_id == project.id)
            )
            if "author" in flt:
                q = q.where(sa.or_(EpicNote.author == flt["author"],
                                   EpicNote.author_label == flt["author"]))
            if "epic" in flt:
                q = q.where(Epic.key == flt["epic"])
            if "since" in flt:
                q = q.where(EpicNote.created_at >= flt["since"])
            q = q.order_by(EpicNote.created_at.desc(), EpicNote.id.desc()).limit(cap)
            for n, key in db.session.execute(q):
                rows.append(ProjectNoteDTO(
                    scope="epic", task=None, epic=key,
                    author=n.author, body=n.body, created_at=n.created_at,
                    visibility=CL.stored_note_visibility(n.visibility),
                    author_label=n.author_label,
                ))

        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows[flt["offset"]: flt["offset"] + flt["limit"]]

    def iter_project_notes(self, slug: str, scope: str):
        """Single O(n) keyset pass over the merged note feed for ``scope``. Each
        feed (task-notes, epic-notes) is walked by its own ``id > last`` cursor;
        order across the two feeds is unspecified (aggregation callers only)."""
        project = self._project(slug)
        want_task = scope in ("task", "all")
        want_epic = scope in ("epic", "all")

        if want_task:
            last_id = 0
            while True:
                batch = db.session.execute(
                    sa.select(TaskNote, Task.key, Task.public_id)
                    .join(Task, Task.id == TaskNote.task_id)
                    .where(Task.project_id == project.id, TaskNote.id > last_id)
                    .order_by(TaskNote.id)
                    .limit(_ITER_BATCH)
                ).all()
                if not batch:
                    break
                for n, key, pub in batch:
                    yield ProjectNoteDTO(
                        scope="task", task=key or pub, epic=None,
                        author=n.author, body=n.body, created_at=n.created_at,
                        visibility=CL.stored_note_visibility(n.visibility),
                        author_label=n.author_label,
                    )
                if len(batch) < _ITER_BATCH:
                    break
                last_id = batch[-1][0].id

        if want_epic:
            last_id = 0
            while True:
                batch = db.session.execute(
                    sa.select(EpicNote, Epic.key)
                    .join(Epic, Epic.id == EpicNote.epic_id)
                    .where(Epic.project_id == project.id, EpicNote.id > last_id)
                    .order_by(EpicNote.id)
                    .limit(_ITER_BATCH)
                ).all()
                if not batch:
                    break
                for n, key in batch:
                    yield ProjectNoteDTO(
                        scope="epic", task=None, epic=key,
                        author=n.author, body=n.body, created_at=n.created_at,
                        visibility=CL.stored_note_visibility(n.visibility),
                        author_label=n.author_label,
                    )
                if len(batch) < _ITER_BATCH:
                    break
                last_id = batch[-1][0].id

    # ----- report tuples (BILLING-4; contract on StorageBackend, rules: report)
    def report_tuples(self, slug: str, *, start, end, include=None,
                      principal_sub=None, now=None, budget=None) -> list:
        project = self._te_project(slug)
        start, end = RP.check_range(start, end)
        inc = RP.check_include(include)
        sub = T.require_principal(principal_sub) if principal_sub is not None else None
        at = T.aware(now) if now is not None else T.now()
        budget = budget if budget is not None else RP.Budget()

        def bounded(stmt):
            rows = db.session.execute(stmt.limit(budget.remaining + 1)).all()
            budget.take(len(rows), project=slug)
            return rows

        project_client = None
        if project.client_id is not None:
            project_client = db.session.execute(
                sa.select(Client.public_id).where(Client.id == project.client_id)
            ).scalar_one_or_none()
        # 1. Epics (every one counts, as on DynamoDB).
        epic_keys, epic_clients = set(), {}
        for key, cid in bounded(
                sa.select(Epic.key, Client.public_id)
                .outerjoin(Client, Client.id == Epic.client_id)
                .where(Epic.project_id == project.id).order_by(Epic.id)):
            epic_keys.add(key)
            if cid is not None:
                epic_clients[key] = str(cid)
        # 2. Open-slice tasks (non-terminal; status reports only): the
        # snapshot. The epic hop is pinned to the task's own project
        # (models.ProjectClient). Every other task is read by key in step 5.
        tasks = [] if RP.KIND_STATUS not in inc else [RP.TaskSrc(
            task_pubid=str(r[0]), epic_key=r[1],
            client_id=str(r[2]) if r[2] is not None else None,
            status=TaskStatus(r[3]).value,
            open_since=SC.read_clock(r[3], r[4], r[5], None)[0],
            version=int(r[6]),
        ) for r in bounded(
            sa.select(Task.public_id, Epic.key, Client.public_id, Task.status,
                      Task.status_entered_at, Task.status_entered_status,
                      Task.version)
            .outerjoin(Epic, sa.and_(Epic.id == Task.epic_id,
                                     Epic.project_id == Task.project_id))
            .outerjoin(Client, Client.id == Task.client_id)
            .where(Task.project_id == project.id,
                   Task.status.in_(_REPORTED_TASK_STATUSES)).order_by(Task.id))]
        # 3. Entries by start time.
        entries: list = []
        if RP.KIND_TRACKED in inc:
            where = [TimeEntry.project_id == project.id,
                     TimeEntry.started_at >= start - RP.entry_lookback(),
                     TimeEntry.started_at < end]
            if sub is not None:
                where.append(TimeEntry.principal_sub == sub)
            entries = [RP.EntrySrc(str(r[0]), str(r[1]), r[2], _utc(r[3]), _utc(r[4]))
                       for r in bounded(
                           sa.select(TimeEntry.public_id, TimeEntry.task_public_id,
                                     TimeEntry.principal_sub,
                                     TimeEntry.started_at, TimeEntry.ended_at)
                           .where(*where)
                           .order_by(TimeEntry.started_at, TimeEntry.public_id))]
        # 4. Overlapping closed intervals, LAST.
        intervals: list = []
        if RP.KIND_STATUS in inc:
            intervals = [RP.IntervalSrc(str(r[0]), r[1], TaskStatus(r[2]).value,
                                        _utc(r[3]), _utc(r[4]), int(r[5]))
                         for r in bounded(
                             sa.select(StatusInterval.task_public_id,
                                       StatusInterval.epic_key, StatusInterval.status,
                                       StatusInterval.entered_at, StatusInterval.left_at,
                                       StatusInterval.task_version)
                             .where(StatusInterval.project_id == project.id,
                                    StatusInterval.left_at >= start,
                                    StatusInterval.entered_at < end)
                             .order_by(StatusInterval.left_at, StatusInterval.id))]
        # 5. By key, the SHARED key set (RP.by_key_reads): tasks the reads
        # name that step 2 did not see (finished, created since, or a
        # tracked-only report) and step-2 tasks that moved since step 2.
        have = {t.task_pubid for t in tasks}
        missing = RP.by_key_reads(tasks, entries, intervals)
        for i in range(0, len(missing), 100):
            tasks.extend(RP.TaskSrc(
                task_pubid=str(r[0]), epic_key=r[1],
                client_id=str(r[2]) if r[2] is not None else None,
                status=TaskStatus(r[3]).value,
                open_since=SC.read_clock(r[3], r[4], r[5], None)[0],
                version=int(r[6]),
            ) for r in bounded(
                sa.select(Task.public_id, Epic.key, Client.public_id, Task.status,
                          Task.status_entered_at, Task.status_entered_status,
                          Task.version)
                .outerjoin(Epic, sa.and_(Epic.id == Task.epic_id,
                                         Epic.project_id == Task.project_id))
                .outerjoin(Client, Client.id == Task.client_id)
                .where(Task.project_id == project.id,
                       Task.public_id.in_(missing[i:i + 100]))
                .order_by(Task.id)))
        # 6. Still missing: deleted. What each was attributed to (faffc225).
        have = {t.task_pubid for t in tasks}
        dead = [p for p in missing if p not in have]  # a moved task is in have
        gone: dict = {}
        for i in range(0, len(dead), 100):
            for r in bounded(
                    sa.select(DeletedTask.task_public_id, DeletedTask.epic_key,
                              Client.public_id)
                    .outerjoin(Client, Client.id == DeletedTask.client_id)
                    .where(DeletedTask.project_id == project.id,
                           DeletedTask.task_public_id.in_(dead[i:i + 100]))
                    .order_by(DeletedTask.id)):
                gone[str(r[0])] = RP.GoneSrc(
                    task_pubid=str(r[0]), epic_key=r[1],
                    client_id=str(r[2]) if r[2] is not None else None)
        return RP.build(slug,
                        project_client_id=str(project_client) if project_client else None,
                        epic_clients=epic_clients, epic_keys=epic_keys, tasks=tasks,
                        entries=entries, intervals=intervals, gone=gone.values(),
                        start=start, end=end, now=at, include=inc)

    # ----- PORTAL-3: client billing inputs (contract on StorageBackend) --
    def client_billing_inputs(self, slug: str, *, client_scope, start, end):
        return CBL.build(self, slug, client_scope=client_scope, start=start, end=end)

    def _client_task_sinces(self, slug: str, client_scope: str,
                            budget=None) -> tuple[dict, dict]:
        """``({task public_id: (title, epic_key or None)}, {task public_id:
        since or None})`` of every existing task whose effective client is
        ``client_scope``, in one task query (the epic and project rows the
        hand-over time needs are joined, not read per row). ``epic_key`` is None
        for an epic the client cannot see (ACCESS-6)."""
        project = self._project(slug)
        stmt = (self._task_query(project, {}, client_scope)
                .options(joinedload(Task.epic)).order_by(Task.id))
        if budget is not None:
            # Data-reviewer round 2 P1-A (parity): charge the PROJECT's task count,
            # the quantity DynamoDB charges (every task item of the partition, read
            # before the client filter), so the cap trips at the same project size
            # on both backends. Bounded: at most one row past the cap is counted.
            n = db.session.execute(sa.select(sa.func.count()).select_from(
                sa.select(Task.id).where(Task.project_id == project.id)
                .limit(budget.remaining + 1).subquery())).scalar_one()
            budget.take(n, project=slug)
        rows = db.session.execute(stmt).scalars().all()  # <= the count just charged
        visible = self._visible_epic_keys(project, client_scope)
        tasks, sinces = {}, {}
        for t in rows:
            pid = str(t.public_id)
            ek = (t.epic.key if t.epic is not None and t.epic.project_id == t.project_id
                  else None)
            tasks[pid] = (t.title, CL.scoped_epic_key(ek, visible, client_scope))
            sinces[pid] = _task_since(t)
        return tasks, sinces

    # ----- status intervals (STATUSLOG-2; contract on StorageBackend) ----
    def list_status_intervals(self, slug: str, *, start, end) -> list[StatusIntervalDTO]:
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(StatusInterval).where(
                StatusInterval.project_id == project.id,
                StatusInterval.left_at >= start,
                StatusInterval.entered_at <= end,
            ).order_by(StatusInterval.left_at, StatusInterval.task_public_id,
                       StatusInterval.task_version)
        ).scalars().all()
        return [_status_interval_dto(r) for r in rows]

    def list_task_status_intervals(self, slug: str, task_pubid: str, *,
                                   client_scope: str | None = None
                                   ) -> list[StatusIntervalDTO]:
        project = self._project(slug)
        # The DynamoDB key layer accepts only a canonical uuid; anything else
        # has no history there, so it has none here either (and a non-uuid
        # would be a DataError against the UUID column).
        if not SC.is_trackable(task_pubid):
            return []
        rows = db.session.execute(
            sa.select(StatusInterval).where(
                StatusInterval.project_id == project.id,
                StatusInterval.task_public_id == task_pubid,
            ).order_by(StatusInterval.entered_at, StatusInterval.task_version)
        ).scalars().all()
        dtos = [_status_interval_dto(r) for r in rows]
        if client_scope is None:
            return dtos
        # ACCESS-6 (architecture P1-1): confine by the task itself, so a caller
        # holding only a pubid never gets another client's timeline. A task
        # that is gone (deleted, history kept) is never shown to a client.
        task = self._task(project.id, task_pubid)
        self._check_task_scope(task, task_pubid, client_scope)
        # PORTAL-2: clip to when the task became this client's (fails closed on
        # an unknown marker); the same rows ``_task_client_ids`` reads.
        since = _task_since(task)
        if since is None:
            CL.log_history_unknown("list_task_status_intervals")
        dtos = CL.clip_intervals(dtos, since)
        # ACCESS-6: the epic a task left a status under is shown to a scoped
        # reader only if that epic is in its scope now (the task-row rule).
        visible = self._visible_epic_keys(project, client_scope)
        return [d if CL.scoped_epic_key(d.epic_key, visible, client_scope) == d.epic_key
                else dataclasses.replace(d, epic_key=None) for d in dtos]

    def list_decisions(self, slug: str) -> list[DecisionDTO]:
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(Decision).where(Decision.project_id == project.id)
            .order_by(Decision.created_at.desc(), Decision.id.desc())
        ).scalars().all()
        return [_decision_dto(d) for d in rows]

    def create_decision(self, slug: str, data: dict) -> DecisionDTO:
        project = self._project(slug)
        data = dict(data)
        task_id = None
        if data.get("task_key"):
            task_id = self._task(project.id, data.pop("task_key")).id
        else:
            data.pop("task_key", None)
        decision = Decision(project_id=project.id, task_id=task_id, **data)
        db.session.add(decision)
        log_event(project.id, "decision", agent=data.get("agent"), task_id=task_id,
                  message=f"decision: {data['title']}")
        db.session.flush()
        dto = _decision_dto(decision)
        db.session.commit()
        return dto

    # ----- time entries and running timers (TIME-3) ---------------------
    # Contract: base.py "time entries and running timers"; shared rules:
    # ``timers``. H9 is the partial unique index ``uq_one_running_timer``: the
    # running row IS the lock. Start serialises against every stopper by
    # taking ``FOR NO KEY UPDATE`` on the task row.
    def _te_project(self, slug: str) -> Project:
        T.require_slug(slug)
        return self._project(slug)

    def _te_row(self, project_id: int, entry_id, *, lock: bool = False):
        eid = T.require_entry_id(entry_id)
        if eid is None:
            return None
        stmt = sa.select(TimeEntry).where(TimeEntry.project_id == project_id,
                                          TimeEntry.public_id == eid)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return db.session.execute(stmt).scalar_one_or_none()

    @staticmethod
    def _close_entry(row: TimeEntry, at) -> None:
        """Close a running row: ``max(now, started_at)``, or the cap."""
        close_time_entry(row, at)

    def _stop_task_timers(self, task: Task, at) -> int:
        """THE STOPPER: close every running entry on ``task``
        (``services.stop_task_timers``). The caller holds the task row lock.
        Used by delete_task here; TIME-5's status changes reach the same
        function through ``services.apply_timer_rules``."""
        return stop_task_timers(task.id, at)

    def start_timer(self, slug: str, task_pubid: str, *, principal_sub: str,
                    actor_kind: str, principal_label=None, source: str = "manual",
                    switch: bool = False, idempotency_key=None,
                    serialize=None, require_member: bool = False) -> IdempotentOutcome:
        project = self._te_project(slug)
        sub = T.require_principal(principal_sub)
        T.require_human(actor_kind)
        if source not in ("manual", "auto"):
            raise InvalidInput("source must be manual or auto.")
        label = T.clean_label(principal_label)
        pid = project.id
        if T.require_entry_id(task_pubid) is None:
            raise NotFound(f"Task '{task_pubid}' not found.")
        if require_member:
            # cfd836f3: the start is conditional on the membership, in THIS
            # transaction. FOR KEY SHARE conflicts with a removal's DELETE
            # (not with a role UPDATE, nor with another KEY SHARE), and it is
            # taken FIRST, before the idempotency replay and before the task
            # row, so a removal (membership row, then running entries) can
            # never wait in a cycle with a start (membership, task, entry).
            member = db.session.execute(
                sa.select(ProjectMember.id).where(
                    ProjectMember.project_id == pid,
                    ProjectMember.principal_sub == sub)
                .with_for_update(read=True, key_share=True)
            ).first()
            if member is None:
                db.session.rollback()
                raise NotFound(f"Project '{slug}' not found.")
        endpoint = T.start_idem_endpoint(sub, task_pubid)
        if idempotency_key:
            existing = lookup_idempotent(pid, endpoint, idempotency_key)
            if existing is not None:
                return _replay(existing)
        # Bounded like DynamoDB (parity, reviewer P2): one racer wins each
        # round. Relies on READ COMMITTED (the default; nothing here sets
        # another level): after a lost unique-index race the re-read must see
        # the winner's committed row, and FOR UPDATE's re-check must drop a
        # running row a concurrent switch closed.
        for _attempt in range(T.START_ATTEMPTS):
            # The task row lock: conflicts with every stopper (FOR UPDATE) and
            # with another start, so the runner count below is exact; not with
            # an FK's KEY SHARE. Held only for this short transaction.
            task = db.session.execute(
                sa.select(Task).where(Task.project_id == pid,
                                      Task.public_id == task_pubid)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if task is None:
                db.session.rollback()
                raise NotFound(f"Task '{task_pubid}' not found.")
            if task.status in TERMINAL_STATUSES:
                status = task.status.value
                db.session.rollback()
                raise Conflict(f"Task is '{status}'; a finished task cannot be timed.")
            at = T.now()
            running = db.session.execute(
                sa.select(TimeEntry).where(TimeEntry.principal_sub == sub,
                                           TimeEntry.ended_at.is_(None))
                .with_for_update().execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if running is not None:
                past_cap = T.is_past_cap(_utc(running.started_at), at)
                if (not past_cap and str(running.task_public_id) == task_pubid
                        and running.project_id == pid):
                    dto = _time_entry_dto(running, slug)
                    return self._start_outcome(pid, endpoint, idempotency_key,
                                               serialize, dto)
                if not past_cap and not switch:
                    other = db.session.get(Project, running.project_id)
                    dto = _time_entry_dto(running, other.slug)
                    db.session.rollback()
                    raise TimerRunning(dto)
                self._close_entry(running, at)
                db.session.flush()
            live = db.session.execute(
                sa.select(sa.func.count()).select_from(TimeEntry).where(
                    TimeEntry.task_id == task.id, TimeEntry.ended_at.is_(None))
            ).scalar_one()
            if live >= TIMER_MAX_RUNNERS_PER_TASK:
                db.session.rollback()
                raise Conflict(f"At most {TIMER_MAX_RUNNERS_PER_TASK} people can "
                               "time one task at once.")
            row = TimeEntry(project_id=pid, task_id=task.id,
                            task_public_id=task_pubid, principal_sub=sub,
                            principal_label=label, started_at=at, ended_at=None,
                            source=source, note=None, version=1,
                            created_at=at, updated_at=at)
            sp = db.session.begin_nested()
            try:
                db.session.add(row)
                db.session.flush()
                sp.commit()
            except IntegrityError as exc:
                sp.rollback()
                diag = getattr(getattr(exc, "orig", None), "diag", None)
                constraint = getattr(diag, "constraint_name", None)
                sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
                if constraint == "uq_one_running_timer":
                    # Lost the H9 race to a start that committed after our
                    # read: re-read (we still hold the task lock) and answer
                    # as that start's outcome dictates.
                    continue
                db.session.rollback()
                if sqlstate == "23503":  # foreign_key_violation
                    raise NotFound(f"Task '{task_pubid}' not found.") from exc
                raise
            dto = _time_entry_dto(row, slug, is_new=True)
            return self._start_outcome(pid, endpoint, idempotency_key, serialize, dto)
        db.session.rollback()
        raise BackendUnavailable("start_timer: the running-timer race did not "
                                 "settle; retry.")

    def _start_outcome(self, pid, endpoint, idempotency_key, serialize, dto):
        if idempotency_key and serialize is not None:
            stored, won = store_idempotent(pid, endpoint, idempotency_key,
                                           serialize(dto), 201 if dto.is_new else 200)
            if not won:
                return _replay(stored)
        db.session.commit()
        return IdempotentOutcome(result=dto)

    def stop_timer(self, slug: str, entry_id: str, *, principal_sub: str,
                   cap_only: bool = False) -> TimeEntryDTO:
        project = self._te_project(slug)
        sub = T.require_principal(principal_sub)
        row = self._te_row(project.id, entry_id, lock=True)
        if row is None or row.principal_sub != sub:
            db.session.rollback()
            raise NotFound("Time entry not found.")
        at = T.now()
        # TIME-6: ``cap_only`` decides on the LOCKED row, so a PATCH of
        # ``started_at`` the reaper's list did not see cannot be overridden.
        if row.ended_at is None and (
                not cap_only or T.is_past_cap(_utc(row.started_at), at)):
            self._close_entry(row, at)
            db.session.flush()
        dto = _time_entry_dto(row, slug)
        db.session.commit()
        return dto

    def get_running_timer(self, principal_sub: str) -> TimeEntryDTO | None:
        sub = T.require_principal(principal_sub)
        found = db.session.execute(
            sa.select(TimeEntry, Project.slug).join(
                Project, Project.id == TimeEntry.project_id).where(
                TimeEntry.principal_sub == sub, TimeEntry.ended_at.is_(None))
        ).first()
        if found is None:
            return None
        return T.capped(_time_entry_dto(found[0], found[1]))

    def get_time_entry(self, slug: str, entry_id: str) -> TimeEntryDTO:
        project = self._te_project(slug)
        row = self._te_row(project.id, entry_id)
        if row is None:
            raise NotFound("Time entry not found.")
        return T.capped(_time_entry_dto(row, slug))

    def list_time_entries(self, slug: str, *, start, end,
                          principal_sub=None) -> list[TimeEntryDTO]:
        project = self._te_project(slug)
        start, end = T.aware(start), T.aware(end)
        where = [TimeEntry.project_id == project.id,
                 TimeEntry.started_at >= start, TimeEntry.started_at <= end]
        if principal_sub is not None:
            where.append(TimeEntry.principal_sub == T.require_principal(principal_sub))
        rows = db.session.execute(
            sa.select(TimeEntry).where(*where)
            .order_by(TimeEntry.started_at, TimeEntry.public_id)
        ).scalars().all()
        at = T.now()
        return [T.capped(_time_entry_dto(r, slug), at) for r in rows]

    def list_task_time_entries(self, slug: str, task_pubid: str) -> list[TimeEntryDTO]:
        project = self._te_project(slug)
        if T.require_entry_id(task_pubid) is None:
            return []
        rows = db.session.execute(
            sa.select(TimeEntry).where(TimeEntry.project_id == project.id,
                                       TimeEntry.task_public_id == task_pubid)
            .order_by(TimeEntry.started_at, TimeEntry.public_id)
        ).scalars().all()
        at = T.now()
        return [T.capped(_time_entry_dto(r, slug), at) for r in rows]

    def create_time_entry(self, slug: str, task_pubid: str, data: dict, *,
                          principal_sub: str, principal_label=None) -> TimeEntryDTO:
        project = self._te_project(slug)
        sub = T.require_principal(principal_sub)
        extra = set(data) - {"started_at", "ended_at", "note"}
        if extra:
            raise InvalidInput(f"Unknown time-entry field(s): {', '.join(sorted(extra))}.")
        at = T.now()
        started, ended = T.check_manual_times(data.get("started_at"),
                                              data.get("ended_at"), at)
        note = T.clean_note(data.get("note"))
        if T.require_entry_id(task_pubid) is None:
            raise NotFound(f"Task '{task_pubid}' not found.")
        # KEY SHARE: the task cannot be deleted under us (the FK's own lock),
        # without blocking status changes.
        task = db.session.execute(
            sa.select(Task).where(Task.project_id == project.id,
                                  Task.public_id == task_pubid)
            .with_for_update(read=True, key_share=True)
        ).scalar_one_or_none()
        if task is None:
            db.session.rollback()
            raise NotFound(f"Task '{task_pubid}' not found.")
        row = TimeEntry(project_id=project.id, task_id=task.id,
                        task_public_id=task_pubid, principal_sub=sub,
                        principal_label=T.clean_label(principal_label),
                        started_at=started, ended_at=ended, source="edit",
                        note=note, version=1, created_at=at, updated_at=at)
        db.session.add(row)
        db.session.flush()
        dto = _time_entry_dto(row, slug)
        db.session.commit()
        return dto

    def update_time_entry(self, slug: str, entry_id: str, patch: dict, *,
                          expected_version: int) -> TimeEntryDTO:
        project = self._te_project(slug)
        row = self._te_row(project.id, entry_id, lock=True)
        if row is None:
            db.session.rollback()
            raise NotFound("Time entry not found.")
        if int(row.version) != int(expected_version):
            v = row.version
            db.session.rollback()
            raise VersionConflict(f"Version conflict: time entry is at v{v}, "
                                  f"you sent v{expected_version}. Re-read and retry.")
        try:
            changes = T.plan_update(_time_entry_dto(row, slug), patch, T.now())
        except Exception:
            db.session.rollback()
            raise
        for k, v in changes.items():
            setattr(row, k, v)
        row.version = int(row.version) + 1
        row.updated_at = T.now()
        db.session.flush()
        dto = _time_entry_dto(row, slug)
        db.session.commit()
        return dto

    def delete_time_entry(self, slug: str, entry_id: str, *,
                          expected_version: int) -> None:
        project = self._te_project(slug)
        row = self._te_row(project.id, entry_id, lock=True)
        if row is None:
            db.session.rollback()
            raise NotFound("Time entry not found.")
        if int(row.version) != int(expected_version):
            v = row.version
            db.session.rollback()
            raise VersionConflict(f"Version conflict: time entry is at v{v}, "
                                  f"you sent v{expected_version}. Re-read and retry.")
        if row.invoiced_at is not None:
            db.session.rollback()
            raise Conflict("This time entry has been invoiced and is locked.")
        db.session.delete(row)
        db.session.commit()

    # ----- audit log (ACCESS-2) -----------------------------------------
    # Shared rules: app/storage/audit.py; contract: the "audit log" block in
    # base.py. The write is a helper for the audited change's OWN transaction.
    @staticmethod
    def _audit_add(entry: AU.AuditEntry, *, project_id: int | None = None,
                   client_id: int | None = None) -> None:
        """Add ``entry`` to the caller's open transaction (no flush, no commit:
        the caller's commit or rollback decides the change and its entry
        together). Exactly one of ``project_id``/``client_id`` (row ids)."""
        if (project_id is None) == (client_id is None):
            raise InvalidInput("an audit entry belongs to exactly one of a "
                               "project or a client.")
        db.session.add(AuditLog(
            public_id=entry.public_id, project_id=project_id, client_id=client_id,
            entity_type=entry.entity_type, entity_id=entry.entity_id,
            action=entry.action, actor_sub=entry.actor_sub,
            before=(_json.loads(entry.before_json)
                    if entry.before_json is not None else sa.null()),
            after=(_json.loads(entry.after_json)
                   if entry.after_json is not None else sa.null()),
            at=entry.at))

    def list_audit_entries(self, *, project=None, client_id=None, entity_type,
                           entity_id) -> list[AuditEntryDTO]:
        kind, ident = AU.parse_scope(project, client_id)
        AU.require_entity_type(entity_type)
        if kind == AU.SCOPE_PROJECT:
            scope_col, scope_id = AuditLog.project_id, self._project(ident).id
        else:
            scope_col, scope_id = AuditLog.client_id, self._client_row(ident).id
        if not AU.entity_id_ok(entity_id):
            return []
        rows = db.session.execute(
            sa.select(AuditLog).where(scope_col == scope_id,
                                      AuditLog.entity_type == entity_type,
                                      AuditLog.entity_id == entity_id)
            .order_by(AuditLog.at, AuditLog.public_id)
        ).scalars().all()
        return [AuditEntryDTO(
            public_id=str(r.public_id),
            project=ident if kind == AU.SCOPE_PROJECT else None,
            client_id=ident if kind == AU.SCOPE_CLIENT else None,
            entity_type=r.entity_type, entity_id=r.entity_id, action=r.action,
            actor_sub=r.actor_sub, before=r.before, after=r.after, at=_utc(r.at))
            for r in rows]

    # ----- milestones (SPRINT-2) ---------------------------------------- #
    # Contract: the "milestones (SPRINT-2)" block in base.py; shared rules:
    # app/storage/milestones.py.
    @staticmethod
    def _milestone_dto(row: Milestone) -> MilestoneDTO:
        return MilestoneDTO(
            public_id=str(row.public_id), key=row.key, title=row.title,
            description=row.description, due_date=row.due_date, state=row.state,
            version=row.version, created_at=_utc(row.created_at), updated_at=_utc(row.updated_at),
            created_by_sub=row.created_by_sub, created_by_label=row.created_by_label)

    @staticmethod
    def _milestone_row(project_id: int, ident: str, *, for_update: bool = False) -> Milestone:
        """By key first, then (canonical uuid only) by public_id; else 404."""
        if not isinstance(ident, str):
            raise MS.not_found()
        conds = [Milestone.key == ident] if MS.key_ok(ident) else []
        if MS.public_id_ok(ident):
            conds.append(Milestone.public_id == ident)
        if not conds:
            raise MS.not_found()
        stmt = (sa.select(Milestone)
                .where(Milestone.project_id == project_id, sa.or_(*conds))
                # A key match outranks a public_id match (a key may look like
                # a uuid): order the key row first.
                .order_by(sa.case((Milestone.key == ident, 0), else_=1)))
        if for_update:
            # populate_existing: a copy already in the identity map must be
            # overwritten by the locked re-read, or the If-Match check and the
            # version bump would use stale values (reliability F1).
            stmt = (stmt.with_for_update(of=Milestone)
                    .execution_options(populate_existing=True))
        row = db.session.execute(stmt.limit(1)).scalar_one_or_none()
        if row is None:
            raise MS.not_found()
        return row

    @staticmethod
    def _record_milestone(project_id: int, dto: MilestoneDTO) -> None:
        """SPRINT-15: the milestone's change-feed upsert, in the caller's
        transaction (so the write and its entry commit or roll back together)."""
        record_change(project_id, "milestone", dto.public_id, "upsert",
                      version=dto.version, snapshot=milestone_snapshot(dto))

    @staticmethod
    def _record_sprint(project_id: int, dto: SprintDTO) -> None:
        """SPRINT-15: the sprint's change-feed upsert, in the caller's transaction."""
        record_change(project_id, "sprint", dto.public_id, "upsert",
                      version=dto.version, snapshot=sprint_snapshot(dto))

    def create_milestone(self, slug: str, data: dict, *, actor_sub: str | None = None,
                         actor_label: str | None = None) -> MilestoneDTO:
        clean = MS.validate_new(data)
        project = self._project(T.require_slug(slug))
        now = utcnow()
        try:
            # ON CONFLICT DO NOTHING on the unique key: zero rows back means the
            # key exists (also when a concurrent create won the race).
            row_id = db.session.execute(
                pg_insert(Milestone)
                .values(project_id=project.id, key=clean["key"], title=clean["title"],
                        description=clean["description"], due_date=clean["due_date"],
                        state=clean["state"], version=1, created_at=now,
                        updated_at=now, created_by_sub=MS.actor(actor_sub),
                        created_by_label=MS.actor(actor_label))
                .on_conflict_do_nothing(constraint="uq_milestones_project_key")
                .returning(Milestone.id)
            ).scalar_one_or_none()
            if row_id is None:
                db.session.rollback()
                raise MS.duplicate(clean["key"])
            row = db.session.get(Milestone, row_id)
            dto = self._milestone_dto(row)
            self._record_milestone(project.id, dto)
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if (getattr(diag, "constraint_name", None) or "").endswith("project_id_fkey"):
                # The project was deleted concurrently.
                raise NotFound(f"Project '{slug}' not found.") from exc
            # A CHECK backstop fired: validation should have caught it first.
            raise InvalidInput("Milestone is invalid.") from exc
        except Exception:
            db.session.rollback()
            raise
        return dto

    def get_milestone(self, slug: str, ident: str) -> MilestoneDTO:
        project = self._project(T.require_slug(slug))
        return self._milestone_dto(self._milestone_row(project.id, ident))

    def list_milestones(self, slug: str, *, state: str | None = None) -> list[MilestoneDTO]:
        MS.require_state_filter(state)
        project = self._project(T.require_slug(slug))
        stmt = sa.select(Milestone).where(Milestone.project_id == project.id)
        if state is not None:
            stmt = stmt.where(Milestone.state == state)
        return MS.sort_rows([self._milestone_dto(r)
                             for r in db.session.execute(stmt).scalars()])

    def update_milestone(self, slug: str, ident: str, patch: dict,
                         expected_version: str | None = None) -> MilestoneDTO:
        clean = MS.validate_patch(patch)
        try:
            project = self._project(T.require_slug(slug))
            row = self._milestone_row(project.id, ident, for_update=True)
            MS.check_version(row.version, expected_version)
            # SPRINT-3: no close while a planned/active/closing sprint targets
            # it. The FOR UPDATE above serialises with create/retarget, which
            # take FOR SHARE on the milestone row.
            if clean.get("state") == MS.STATE_CLOSED and row.state != MS.STATE_CLOSED:
                blocking = db.session.execute(
                    sa.select(Sprint.id).where(
                        Sprint.milestone_id == row.id,
                        Sprint.kind == SP.KIND_ITERATION,
                        Sprint.state.in_(SP.MILESTONE_BLOCKING_STATES)).limit(1)
                ).first()
                if blocking is not None:
                    raise SP.milestone_has_open_sprints()
            for k, v in clean.items():
                setattr(row, k, v)
            row.version += 1
            row.updated_at = utcnow()
            db.session.flush()
            dto = self._milestone_dto(row)
            self._record_milestone(project.id, dto)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return dto

    # ----- sprints (SPRINT-3) ------------------------------------------- #
    # Contract: the "sprints (SPRINT-3)" block in base.py; shared rules:
    # app/storage/sprints.py.
    @staticmethod
    def _sprint_dto(row: Sprint, milestone_key: str | None) -> SprintDTO:
        return SprintDTO(
            public_id=str(row.public_id), key=row.key, name=row.name, goal=row.goal,
            start_date=row.start_date, end_date=row.end_date, state=row.state,
            kind=row.kind, milestone_key=milestone_key, carry_over_to=row.carry_over_to,
            closed_at=_utc(row.closed_at) if row.closed_at else None,
            version=row.version, created_at=_utc(row.created_at),
            updated_at=_utc(row.updated_at), created_by_sub=row.created_by_sub,
            created_by_label=row.created_by_label)

    @staticmethod
    def _milestone_key_of(milestone_id) -> str | None:
        if milestone_id is None:
            return None
        return db.session.execute(
            sa.select(Milestone.key).where(Milestone.id == milestone_id)).scalar_one()

    @staticmethod
    def _sprint_row(project_id: int, ident, *, for_update: bool = False) -> Sprint:
        """By key first, then (canonical uuid only) by public_id; else 404."""
        conds = [Sprint.key == ident] if MS.key_ok(ident) else []
        if MS.public_id_ok(ident):
            conds.append(Sprint.public_id == ident)
        if not conds:
            raise SP.not_found()
        stmt = (sa.select(Sprint)
                .where(Sprint.project_id == project_id, sa.or_(*conds))
                .order_by(sa.case((Sprint.key == ident, 0), else_=1)).limit(1))
        if for_update:
            # FOR NO KEY UPDATE (SPRINT-9): conflicts with a join's FOR SHARE,
            # but not with the FOR KEY SHARE of a task move's FK check.
            stmt = (stmt.with_for_update(of=Sprint, key_share=True)
                    .execution_options(populate_existing=True))
        row = db.session.execute(stmt).scalar_one_or_none()
        if row is None:
            raise SP.not_found()
        return row

    @staticmethod
    def _open_milestone_for_share(project_id: int, key: str) -> Milestone:
        """The milestone row under FOR SHARE (blocks a concurrent close), else
        404 / ``milestone_closed``."""
        m = db.session.execute(
            sa.select(Milestone).where(Milestone.project_id == project_id,
                                       Milestone.key == key)
            .with_for_update(read=True, of=Milestone)
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if m is None:
            raise SP.milestone_not_found()
        if m.state != MS.STATE_OPEN:
            raise SP.milestone_closed()
        return m

    def create_sprint(self, slug: str, data: dict, *, actor_sub: str | None = None,
                      actor_label: str | None = None) -> SprintDTO:
        clean = SP.validate_new(data)
        try:
            project = self._project(T.require_slug(slug))
            m = self._open_milestone_for_share(project.id, clean["milestone"])
            now = utcnow()
            row_id = db.session.execute(
                pg_insert(Sprint)
                .values(project_id=project.id, key=clean["key"], name=clean["name"],
                        goal=clean["goal"], start_date=clean["start_date"],
                        end_date=clean["end_date"], state=SP.PLANNED,
                        kind=SP.KIND_ITERATION, milestone_id=m.id, version=1,
                        created_at=now, updated_at=now,
                        created_by_sub=MS.actor(actor_sub),
                        created_by_label=MS.actor(actor_label))
                .on_conflict_do_nothing(constraint="uq_sprints_project_key")
                .returning(Sprint.id)).scalar_one_or_none()
            if row_id is None:
                raise SP.duplicate(clean["key"])
            dto = self._sprint_dto(db.session.get(Sprint, row_id), m.key)
            self._record_sprint(project.id, dto)
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if (getattr(diag, "constraint_name", None) or "").endswith("project_id_fkey"):
                raise NotFound(f"Project '{slug}' not found.") from exc
            raise InvalidInput("Sprint is invalid.") from exc
        except Exception:
            db.session.rollback()
            raise
        return dto

    def ensure_backlog_sprint(self, slug: str, *, actor_sub: str | None = None,
                              actor_label: str | None = None) -> SprintDTO:
        try:
            project = self._project(T.require_slug(slug))
            existing = db.session.execute(
                sa.select(Sprint).where(Sprint.project_id == project.id,
                                        Sprint.kind == SP.KIND_BACKLOG)).scalar_one_or_none()
            if existing is not None:   # the common case: no insert, no id burnt
                dto = self._sprint_dto(existing, None)
                db.session.commit()
                return dto
            now = utcnow()
            # Any unique conflict (the key, or the one-backlog index) means a
            # backlog already exists: read it back.
            inserted = db.session.execute(
                pg_insert(Sprint)
                .values(project_id=project.id, key=SP.BACKLOG_KEY, name=SP.BACKLOG_NAME,
                        state=SP.ACTIVE, kind=SP.KIND_BACKLOG, version=1,
                        created_at=now, updated_at=now,
                        created_by_sub=MS.actor(actor_sub),
                        created_by_label=MS.actor(actor_label))
                .on_conflict_do_nothing()
                .returning(Sprint.id)).scalar_one_or_none()
            row = db.session.execute(
                sa.select(Sprint).where(Sprint.project_id == project.id,
                                        Sprint.kind == SP.KIND_BACKLOG)).scalar_one()
            dto = self._sprint_dto(row, None)
            if inserted is not None:   # only the call that created it
                self._record_sprint(project.id, dto)
            db.session.commit()
        except IntegrityError as exc:  # the project was deleted concurrently
            db.session.rollback()
            raise NotFound(f"Project '{slug}' not found.") from exc
        except Exception:
            db.session.rollback()
            raise
        return dto

    def get_sprint(self, slug: str, ident: str) -> SprintDTO:
        project = self._project(T.require_slug(slug))
        row = self._sprint_row(project.id, ident)
        return self._sprint_dto(row, self._milestone_key_of(row.milestone_id))

    def list_sprints(self, slug: str, *, state: str | None = None,
                     milestone: str | None = None) -> list[SprintDTO]:
        states = SP.require_state_filter(state)
        project = self._project(T.require_slug(slug))
        stmt = (sa.select(Sprint, Milestone.key)
                .outerjoin(Milestone, Milestone.id == Sprint.milestone_id)
                .where(Sprint.project_id == project.id))
        if states is not None:
            stmt = stmt.where(Sprint.state.in_(states))
        if milestone is not None:
            stmt = stmt.where(Milestone.key == milestone)
        return SP.sort_rows([self._sprint_dto(r, mk)
                             for r, mk in db.session.execute(stmt).all()])

    def _sprint_mutate(self, slug: str, ident: str, expected_version, apply) -> SprintDTO:
        """Lock the sprint, check If-Match, ``apply(row, dto, project)``,
        bump version, commit. ``apply`` returns the milestone key to report."""
        try:
            project = self._project(T.require_slug(slug))
            row = self._sprint_row(project.id, ident, for_update=True)
            SP.check_version(row.version, expected_version)
            current = self._sprint_dto(row, self._milestone_key_of(row.milestone_id))
            mkey = apply(row, current, project)
            row.version += 1
            row.updated_at = utcnow()
            db.session.flush()
            dto = self._sprint_dto(row, mkey)
            self._record_sprint(project.id, dto)
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if getattr(diag, "constraint_name", None) == "uq_sprints_one_active":
                active = db.session.execute(
                    sa.select(Sprint.key).join(Project, Project.id == Sprint.project_id)
                    .where(Project.slug == slug, Sprint.kind == SP.KIND_ITERATION,
                           Sprint.state.in_(SP.ACTIVE_SLOT_STATES))).scalar_one_or_none()
                db.session.rollback()
                raise SP.active_exists(active) from exc
            raise InvalidInput("Sprint is invalid.") from exc
        except Exception:
            db.session.rollback()
            raise
        return dto

    def update_sprint(self, slug: str, ident: str, patch: dict,
                      expected_version: str | None = None) -> SprintDTO:
        clean = SP.validate_patch(patch)

        def apply(row, current, project):
            SP.check_patch_allowed(current, clean)
            mkey = current.milestone_key
            for k, v in clean.items():
                if k == "milestone":
                    m = self._open_milestone_for_share(project.id, v)
                    row.milestone_id, mkey = m.id, m.key
                else:
                    setattr(row, k, v)
            return mkey
        return self._sprint_mutate(slug, ident, expected_version, apply)

    def start_sprint(self, slug: str, ident: str,
                     expected_version: str | None = None) -> SprintDTO:
        def apply(row, current, project):
            if current.kind == SP.KIND_BACKLOG:
                raise SP.backlog_immutable()
            if current.state != SP.PLANNED:
                raise SP.not_planned("started")
            row.state = SP.ACTIVE
            return current.milestone_key
        return self._sprint_mutate(slug, ident, expected_version, apply)

    # ----- progress (SPRINT-10) ----------------------------------------- #
    # Shared rules: app/storage/sprint_progress.py. ONE grouped statement per
    # milestone (sprints LEFT JOIN their current tasks), so the sprint list
    # and the counts come from one snapshot.
    def _milestone_progress(self, project: Project, m: Milestone):
        rows = db.session.execute(
            sa.select(Sprint, Task.status, sa.func.count(Task.id))
            .outerjoin(Task, sa.and_(Task.sprint_id == Sprint.id,
                                     Task.project_id == project.id))
            .where(Sprint.project_id == project.id, Sprint.milestone_id == m.id)
            .group_by(Sprint.id, Task.status)).all()
        sprints = {}
        tally = []
        for sp, status, n in rows:
            sprints[sp.id] = self._sprint_dto(sp, m.key)
            if status is not None:
                tally.append((sp.key, status.value, n))
        return SPG.build_milestone(self._milestone_dto(m), list(sprints.values()), tally)

    def milestone_progress(self, slug: str, ident: str):
        project = self._project(T.require_slug(slug))
        out = self._milestone_progress(project, self._milestone_row(project.id, ident))
        db.session.commit()
        return out

    def sprint_progress(self, slug: str, ident: str):
        project = self._project(T.require_slug(slug))
        row = self._sprint_row(project.id, ident)

        def own():
            pairs = db.session.execute(
                sa.select(Task.status, sa.func.count(Task.id))
                .where(Task.sprint_id == row.id, Task.project_id == project.id)
                .group_by(Task.status)).all()
            return [(st.value, n) for st, n in pairs]
        m = (db.session.get(Milestone, row.milestone_id)
             if row.milestone_id is not None else None)
        if m is not None and m.project_id == project.id:
            out = SPG.build_sprint(self._sprint_dto(row, m.key), own,
                                   self._milestone_progress(project, m))
        else:
            out = SPG.build_sprint(self._sprint_dto(row, None), own, None)
        db.session.commit()
        return out

    # ----- sprint close / cancel with carry-over (SPRINT-9) ------------- #
    # Shared rules: app/storage/sprint_close.py (``run`` decides; ``_PgSweep``
    # does the writes). Lock order in EVERY transaction here: the swept sprint
    # FOR NO KEY UPDATE (so the FOR KEY SHARE a task move's FK check takes on it
    # never waits on it), then the target FOR SHARE, then the chunk's tasks by
    # id (FOR NO KEY UPDATE on ``sprint_id = :swept``, which READ COMMITTED
    # re-evaluates, so a task that moved out meanwhile is skipped; NO KEY
    # rather than the note's FOR UPDATE because no key changes, and it still
    # conflicts with every task writer's FOR UPDATE), then their
    # epics by id, and only then the change counter (record_change). A join
    # takes the target FOR SHARE first too, so the two never wait in a cycle.
    # Every transaction sets ``lock_timeout = 5s``. A deadlock or lock
    # timeout rolls back that one transaction and is a retry-safe 503: the
    # request is resumable.
    def close_sprint(self, slug: str, ident: str, carry_over_to=None,
                     expected_version: str | None = None, *,
                     max_chunks: int | None = None,
                     confirm_cross_milestone: bool = False) -> SC_.CloseResult:
        return self._sweep_sprint(slug, ident, SC_.CLOSE, carry_over_to,
                                  expected_version, max_chunks,
                                  confirm_cross_milestone)

    def cancel_sprint(self, slug: str, ident: str,
                      expected_version: str | None = None, *, carry_over_to=None,
                      max_chunks: int | None = None) -> SC_.CloseResult:
        return self._sweep_sprint(slug, ident, SC_.CANCEL, carry_over_to,
                                  expected_version, max_chunks)

    def _sweep_sprint(self, slug, ident, action, carry_over_to, expected_version,
                      max_chunks, confirm_cross_milestone=False) -> SC_.CloseResult:
        ref = SC_.parse_target(carry_over_to)
        try:
            ops = _PgSweep(self, slug, ident, action)
            return SC_.run(ops, action=action, ref=ref, expected_version=expected_version,
                           budget=SC_.Budget(max_chunks=max_chunks),
                           confirm_cross_milestone=confirm_cross_milestone)
        except OperationalError as exc:
            db.session.rollback()
            code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            if code in ("40P01", "40001", "55P03"):
                raise BackendUnavailable(
                    "The sprint close was blocked by concurrent writes; what was "
                    "carried so far is kept. Re-send the same request.") from None
            raise
        except Exception:
            db.session.rollback()
            raise

    # ----- rates (BILLING-2) ---------------------------------------------
    # Contract: the "rates (BILLING-2)" block in base.py; shared rules:
    # app/storage/rates.py. Insert-only; each insert writes its audit entry in
    # the same transaction (``_audit_add`` last, then commit).
    @staticmethod
    def _rate_dto(r: Rate) -> RateDTO:
        return RateDTO(
            public_id=str(r.public_id), scope_type=r.scope_type, scope_id=r.scope_id,
            rate_kind=r.rate_kind, amount_minor_per_hour=int(r.amount_minor_per_hour),
            currency=r.currency, effective_from=_utc(r.effective_from),
            created_by_sub=r.created_by_sub, created_at=_utc(r.created_at))

    def _rate_scope_client(self, slug: str, scope_type: str, scope_id: str):
        """``(project, client_row_id)`` for a project/epic/task scope: the
        scope's EFFECTIVE client (CLIENT-4), ``None`` when it has none."""
        T.require_slug(slug)
        project = self._project(slug)
        if scope_type == RT.SCOPE_PROJECT:
            if str(project.public_id) != scope_id:
                raise NotFound(RT.not_found_message(scope_type, slug))
            return project, project.client_id
        if scope_type == RT.SCOPE_EPIC:
            epic = db.session.execute(
                sa.select(Epic).where(Epic.project_id == project.id,
                                      Epic.public_id == scope_id)
            ).scalar_one_or_none()
            if epic is None:
                raise NotFound(RT.EPIC_NOT_FOUND)
            return project, CL.effective_client_id(epic.client_id, None,
                                                   project.client_id)
        task = db.session.execute(
            sa.select(Task).where(Task.project_id == project.id,
                                  Task.public_id == scope_id)
        ).scalar_one_or_none()
        if task is None:
            raise NotFound(RT.TASK_NOT_FOUND)
        return project, CL.effective_client_id(*_task_client_ids(task))

    def create_rate(self, data: dict, *, actor_sub: str,
                    slug: str | None = None, idempotency_key=None,
                    idempotency_slug: str | None = None,
                    serialize=None) -> IdempotentOutcome:
        try:
            clean = RT.validate_new(data)
            AU.require_actor(actor_sub)
            scope_type, scope_id = clean["scope_type"], clean["scope_id"]
            idem_pid = endpoint = None
            if idempotency_key:
                # BILLING-3: the record lives under ONE project (the URL's);
                # replay before any scope or currency read, so a retry after
                # a commit answers as the commit did.
                idem_slug = RT.idem_slug(scope_type, slug, idempotency_slug)
                T.require_slug(idem_slug)
                idem_pid = self._project(idem_slug).id
                endpoint = RT.create_idem_endpoint(actor_sub, scope_type, scope_id)
                existing = lookup_idempotent(idem_pid, endpoint, idempotency_key)
                if existing is not None:
                    db.session.rollback()
                    return _replay(existing)
            if scope_type == RT.SCOPE_CLIENT:
                if slug is not None:
                    raise InvalidInput("A client rate belongs to no project; "
                                       "send no project slug.")
                client = self._client_row(scope_id)
                owner = {"client_id": client.id}
                currency = client.currency
            else:
                if slug is None:
                    raise InvalidInput("A project, epic or task rate needs its "
                                       "project slug.")
                project, cid = self._rate_scope_client(slug, scope_type, scope_id)
                owner = {"project_id": project.id}
                currency = None
                if cid is not None:
                    currency = db.session.execute(
                        sa.select(Client.currency).where(Client.id == cid)
                    ).scalar_one_or_none()
            RT.check_currency(clean, currency)
            now = AU.now()
            row = Rate(public_id=str(_uuid.uuid4()), scope_type=scope_type,
                       scope_id=scope_id, rate_kind=clean["rate_kind"],
                       amount_minor_per_hour=clean["amount_minor_per_hour"],
                       currency=clean["currency"],
                       effective_from=clean["effective_from"] or now,
                       created_by_sub=actor_sub, created_at=now, **owner)
            db.session.add(row)
            dto = self._rate_dto(row)
            if idem_pid is not None and serialize is not None:
                # In THIS transaction, before the audit entry (BILLING-2's
                # obligation). Losing the uq_idempotency race rolls the whole
                # write back and replays the winner: a replay, never a 503.
                stored, won = store_idempotent(idem_pid, endpoint, idempotency_key,
                                               serialize(dto), 201)
                if not won:
                    return _replay(stored)
            entry = AU.new_entry(actor_sub=actor_sub, entity_type="rate",
                                 entity_id=dto.public_id, action="create",
                                 after=RT.snapshot(dto), at=now)
            self._audit_add(entry, **owner)  # LAST, then commit (ACCESS-2)
            db.session.commit()
            return IdempotentOutcome(result=dto)
        except IntegrityError as exc:
            db.session.rollback()
            # The project was deleted after it was read: its FK is gone.
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if (getattr(diag, "constraint_name", None) or "").endswith("project_id_fkey"):
                raise NotFound(RT.not_found_message(
                    RT.SCOPE_PROJECT, slug or idempotency_slug)) from None
            raise
        except Exception:
            db.session.rollback()
            raise

    def _rate_owner_filter(self, project, client_id):
        kind, ident = AU.parse_scope(project, client_id)
        if kind == AU.SCOPE_PROJECT:
            T.require_slug(ident)
            return Rate.project_id == self._project(ident).id
        return Rate.client_id == self._client_row(ident).id

    def list_rates(self, *, project=None, client_id=None, scope_type=None,
                   scope_id=None, rate_kind=None) -> list[RateDTO]:
        stmt = sa.select(Rate).where(self._rate_owner_filter(project, client_id))
        if scope_type is not None:
            stmt = stmt.where(Rate.scope_type == RT.require_scope_type(scope_type))
        if scope_id is not None:
            if scope_type is None:
                raise InvalidInput("scope_id needs scope_type.")
            if not RT.scope_id_ok(scope_id):
                return []
            stmt = stmt.where(Rate.scope_id == scope_id)
        if rate_kind is not None:
            stmt = stmt.where(Rate.rate_kind == RT.require_kind(rate_kind))
        rows = db.session.execute(stmt).scalars().all()
        return RT.sort_rows([self._rate_dto(r) for r in rows])

    def resolve_rate(self, slug: str, *, rate_kind: str, at, task_id=None,
                     epic_id=None, client_id=None) -> RateDTO | None:
        RT.require_kind(rate_kind)
        at = RT.require_at(at)
        task_id = RT.require_optional_id(task_id, "task_id")
        epic_id = RT.require_optional_id(epic_id, "epic_id")
        client_id = RT.require_optional_id(client_id, "client_id")
        T.require_slug(slug)
        project = self._project(slug)
        if client_id is not None and db.session.execute(
                sa.select(ProjectClient.client_id)
                .join(Client, Client.id == ProjectClient.client_id)
                .where(ProjectClient.project_id == project.id,
                       Client.public_id == client_id)).first() is None:
            raise InvalidInput(RT.RATE_CLIENT_NOT_ATTACHED)
        for scope_type, scope_id in RT.chain(task_id=task_id, epic_id=epic_id,
                                            project_id=str(project.public_id),
                                            client_id=client_id):
            if scope_type == RT.SCOPE_CLIENT:
                owner = Rate.client_id == sa.select(Client.id).where(
                    Client.public_id == scope_id).scalar_subquery()
            else:
                owner = Rate.project_id == project.id
            row = db.session.execute(
                sa.select(Rate).where(owner, Rate.scope_type == scope_type,
                                      Rate.scope_id == scope_id,
                                      Rate.rate_kind == rate_kind,
                                      Rate.effective_from <= at)
                .order_by(Rate.effective_from.desc(), Rate.created_at.desc(),
                          Rate.public_id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if row is not None:
                return self._rate_dto(row)
        return None

    # ----- change-log (UI-DELTA) ---------------------------------------
    def changes_head(self, slug: str) -> int:
        """Highest committed change ``seq`` for the project (0 when none). Cheap
        cursor read for the delta poll (max over the project's change rows — not
        the raw counter, which can lead the committed tail after a rolled-back
        allocation)."""
        project = self._project(slug)
        val = db.session.execute(
            sa.select(sa.func.coalesce(sa.func.max(Change.seq), 0))
            .where(Change.project_id == project.id)
        ).scalar_one()
        return int(val)

    def list_changes(self, slug: str, since: int, limit: int) -> list[ChangeDTO]:
        """Change entries with ``seq > since`` in ascending ``seq`` order (the delta
        feed; its HTTP endpoint lands in UI-DELTA-5)."""
        project = self._project(slug)
        rows = db.session.execute(
            sa.select(Change)
            .where(Change.project_id == project.id, Change.seq > since)
            .order_by(Change.seq)
            .limit(limit)
        ).scalars().all()
        return [_change_dto(c) for c in rows]

    def changes_heads_for(self, slugs: list[str]) -> dict[str, dict]:
        """Batched head map (UI-DELTA-10): ``{slug: {cursor, min_retained_seq}}`` for
        each EXISTING project in ``slugs`` (unknown slugs omitted). One grouped read:
        ``max(seq)`` is the head cursor (0 when the project has no changes) and
        ``min(seq) - 1`` the retained watermark (0 when empty / nothing pruned) — the
        SAME values ``changes_head`` and the delta-endpoint's ``_min_retained_seq``
        produce per project, computed here in a single query for the whole fan-out."""
        if not slugs:
            return {}
        rows = db.session.execute(
            sa.select(
                Project.slug,
                sa.func.coalesce(sa.func.max(Change.seq), 0),
                sa.func.min(Change.seq),
            )
            .select_from(Project)
            .outerjoin(Change, Change.project_id == Project.id)
            .where(Project.slug.in_(slugs))
            .group_by(Project.slug)
        ).all()
        return {
            slug: {
                "cursor": int(maxseq),
                "min_retained_seq": (int(minseq) - 1) if minseq is not None else 0,
            }
            for slug, maxseq, minseq in rows
        }

    # ----- chains ------------------------------------------------------
    def _chain_run(self, project_id: int, run_pubid: str) -> ChainRun:
        run = db.session.execute(
            sa.select(ChainRun).where(
                ChainRun.project_id == project_id, ChainRun.public_id == run_pubid
            )
        ).scalar_one_or_none()
        if run is None:
            raise NotFound(f"Chain run '{run_pubid}' not found.")
        return run

    def create_chain_run(self, slug: str, ident: str, started_by) -> ChainRunDTO:
        project = self._project(slug)
        task = self._task(project.id, ident)
        run = ChainRun(project_id=project.id, task_id=task.id,
                       started_by=started_by, status="running")
        db.session.add(run)
        db.session.flush()
        log_event(project.id, "chain_run", agent=started_by, task_id=task.id,
                  message=f"chain run started for {task.display_id}",
                  payload={"run": run.public_id})
        db.session.flush()
        dto = _chain_run_dto(run)
        db.session.commit()
        return dto

    def list_chain_runs(self, slug: str, task_ident=None, *, limit=200,
                        offset=0) -> list[ChainRunDTO]:
        project = self._project(slug)
        query = sa.select(ChainRun).where(ChainRun.project_id == project.id)
        if task_ident is not None:
            task = self._task(project.id, task_ident)
            query = query.where(ChainRun.task_id == task.id)
        query = (
            query.order_by(ChainRun.started_at.desc(), ChainRun.id.desc())
            .offset(offset).limit(limit)
        )
        rows = db.session.execute(query).scalars().all()
        return [_chain_run_dto(r) for r in rows]

    def get_chain_run(self, slug: str, run_pubid: str) -> ChainRunDTO:
        project = self._project(slug)
        return _chain_run_dto(self._chain_run(project.id, run_pubid))

    def update_chain_run(self, slug: str, run_pubid: str, status) -> ChainRunDTO:
        project = self._project(slug)
        run = self._chain_run(project.id, run_pubid)
        if status is not None:
            run.status = status
            if status in ("passed", "failed", "aborted"):
                run.finished_at = utcnow()
        db.session.flush()
        dto = _chain_run_dto(run)
        db.session.commit()
        return dto

    def upsert_chain_step(self, slug: str, run_pubid: str, step_name: str,
                          data: dict) -> ChainStepDTO:
        project = self._project(slug)
        run = self._chain_run(project.id, run_pubid)
        step = db.session.execute(
            sa.select(ChainStep).where(
                ChainStep.run_id == run.id, ChainStep.step_name == step_name
            )
        ).scalar_one_or_none()
        if step is None:
            step = ChainStep(run_id=run.id, step_name=step_name)
            db.session.add(step)
        step.step_order = data["step_order"]
        step.agent = data.get("agent")
        step.status = data["status"]
        step.skip_justification = data.get("skip_justification")
        step.output_ref = data.get("output_ref")
        db.session.flush()
        log_event(project.id, "chain_step", agent=data.get("agent"),
                  task_id=run.task_id,
                  message=f"chain step {step_name} -> {data['status']}",
                  payload={"run": run.public_id, "step": step_name,
                           "status": data["status"]})
        db.session.flush()
        dto = _chain_step_dto(step)
        db.session.commit()
        return dto

    # ----- ports -------------------------------------------------------
    def import_spec(self, slug: str, parsed) -> dict:
        self._project(slug)
        db.session.commit()
        prepared = SPP.prepare_spec(self, slug)   # SPRINT-15 placement
        try:
            project = self._project(slug)
            sprints = _PgImportSprints(self, project, prepared.plan)
            sprints.lock()
            counts = _import_spec_svc(project.id, parsed, sprints=sprints)
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return SPP.finish(counts, prepared, self, slug)

    def render_spec_text(self, slug: str) -> str:
        project = self._project(slug)
        epics = db.session.execute(
            sa.select(Epic).where(Epic.project_id == project.id)
        ).scalars().all()
        epic_key_by_id = {e.id: e.key for e in epics}
        tasks = db.session.execute(
            sa.select(Task).where(Task.project_id == project.id)
        ).scalars().all()
        render_tasks = [_RenderTask(t, epic_key_by_id.get(t.epic_id)) for t in tasks]
        return render_spec(project.name or project.slug, epics, render_tasks,
                           milestones=self.list_milestones(slug),
                           sprints=self.list_sprints(slug))

    # ----- agent runs (TELEM-2) ------------------------------------------- #
    def agent_run_scope(self, slug: str):
        # (slug, id): the slug only names the project in a 404 (45429d8a).
        return (slug, self._project(slug).id)

    def upsert_agent_run(self, scope, record: dict, *, agent_sub: str, now):
        """ONE ``INSERT ... ON CONFLICT DO UPDATE ... WHERE`` (agent-run v1).

        The SET list names only ``AR.MUTABLE``, so the fixed fields can never
        change; the WHERE is the four-way apply test (owner, higher seq, open or
        reaped). ``task_missing``/``parent_missing`` are computed by NOT EXISTS
        sub-selects inside the same statement, scoped to this project, and only
        take effect on the INSERT branch. Zero rows -> one re-read and
        ``AR.classify``. Every value is a bound parameter."""
        slug, pid = scope[0], int(scope[1])
        run_id = record["run_id"]
        t = AgentRun.__table__
        task = record.get("task_id")
        parent = record.get("parent_run_id")
        task_missing = (sa.literal(False) if task is None else ~sa.exists().where(
            Task.project_id == pid, Task.public_id == task))
        runs2 = AgentRun.__table__.alias("p")
        parent_missing = (sa.literal(False) if parent is None else ~sa.exists().where(
            runs2.c.project_id == pid, runs2.c.run_id == parent,
            runs2.c.agent_sub == agent_sub))
        def lit(col, v):
            # A typed SQL NULL for None: a bare None JSONB literal would store
            # the JSON value ``null``, which Postgres reads back differently.
            typ = t.c[col].type
            return sa.cast(sa.null(), typ) if v is None else sa.literal(v, typ)

        values = {
            "project_id": sa.literal(pid), "run_id": lit("run_id", run_id),
            "agent_sub": lit("agent_sub", agent_sub),
            "task_public_id": lit("task_public_id", task),
            "task_missing": task_missing,
            "parent_run_id": lit("parent_run_id", parent),
            "parent_missing": parent_missing,
            "chain_run_id": lit("chain_run_id", record.get("chain_run_id")),
        }
        for col in ("chain_step", "session_ref", "started_at", "prompt",
                    "first_received_at", *AR.MUTABLE):
            values[col] = lit(col, record.get(col))
        cols = list(values)
        ins = pg_insert(t).from_select(cols, sa.select(*[values[c] for c in cols]))
        ex = ins.excluded
        stmt = ins.on_conflict_do_update(
            index_elements=[t.c.project_id, t.c.run_id],
            set_={c: ex[c] for c in AR.MUTABLE},
            where=sa.and_(
                t.c.agent_sub == ex.agent_sub,
                t.c.seq < ex.seq,
                sa.or_(t.c.status.in_(AR.OPEN_STATUSES),
                       t.c.source == AR.SOURCE_REAPED),
            ),
        ).returning(sa.literal_column("(xmax = 0)").label("inserted"),
                    t.c.seq, t.c.status)
        for _ in range(AR.WRITE_ATTEMPTS):
            AR.check_deadline()
            try:
                row = db.session.execute(stmt).mappings().first()
                if row is not None:
                    db.session.commit()
                    return AR.WriteResult(run_id=run_id, seq=int(row["seq"]),
                                          status=row["status"], applied=True,
                                          created=bool(row["inserted"]))
                db.session.rollback()
                AR.check_deadline()
                cur = db.session.execute(
                    sa.select(t.c.agent_sub, t.c.seq, t.c.status, t.c.source)
                    .where(t.c.project_id == pid, t.c.run_id == run_id)
                ).mappings().first()
                db.session.rollback()
            except OperationalError as exc:
                db.session.rollback()
                # The type only: the driver text carries the bound parameters
                # (usage, producer_cost, agent_sub), and this message is logged.
                raise BackendUnavailable(
                    f"postgres: {type(getattr(exc, 'orig', exc)).__name__}") from None
            except IntegrityError as exc:
                db.session.rollback()
                # 45429d8a: the project was deleted after ``agent_run_scope``
                # read it (the insert's FK check waited on the delete's row
                # lock, then failed): the project's 404, as on DynamoDB, never
                # a 500. ``from None``: the driver text carries bound values.
                orig = getattr(exc, "orig", None)
                sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
                if sqlstate == "23503":
                    raise NotFound(f"Project '{slug}' not found.") from None
                # Any other constraint (a CHECK the schema already guards): a
                # 500 that carries no driver text (security P2-2).
                raise RuntimeError(f"agent run write failed: IntegrityError {sqlstate}") from None
            except Exception:
                db.session.rollback()
                raise
            if cur is None:
                continue  # deleted between the write and the re-read: write again
            res = AR.classify(run_id, dict(cur), agent_sub=agent_sub, seq=int(record["seq"]))
            if res is not None:
                return res
        raise BackendUnavailable("agent run write kept racing; retry")

    @staticmethod
    def _run_row_view(r) -> dict:
        """A ``get_agent_run`` dict off a row (an ORM ``AgentRun`` or a Core row
        with a subset of its columns; an absent column reads as None)."""
        # A Core row becomes a dict ONCE: a RowMapping miss (a column a
        # projection left out) builds an exception per lookup (performance gate).
        m = dict(r._mapping) if hasattr(r, "_mapping") else None

        def get(f):
            if m is not None:
                return m.get(f)
            return getattr(r, f)
        out = {"run_id": str(get("run_id")), "task_id": get("task_public_id")}
        for f in AR.READ_FIELDS:
            if f in ("run_id", "task_id"):
                continue
            out[f] = get(f)
        for f in ("task_id", "parent_run_id", "chain_run_id"):
            out[f] = None if out[f] is None else str(out[f])
        return AR.read_view(out)

    def get_agent_run(self, slug: str, run_id: str) -> dict | None:
        pid = self._project(slug).id
        r = db.session.execute(sa.select(AgentRun).where(
            AgentRun.project_id == pid, AgentRun.run_id == run_id)).scalar_one_or_none()
        if r is None:
            return None
        out = self._run_row_view(r)
        db.session.rollback()
        return out

    # ----- agent-run reads (CCPLUGIN-12/13) ------------------------------ #
    def iter_agent_runs(self, slug: str, *, task_id=None, start=None, end=None,
                        chunk: int = 100, omit=(), max_rows=None, skip: int = 0,
                        precount: bool = False):
        """Keyset pages over ``ix_agent_runs_task`` (with ``task_id``) or
        ``ix_agent_runs_started``, ``(started_at, run_id) DESC``; every value is a
        bound parameter. The project is resolved here, before the generator."""
        pid = self._project(slug).id
        db.session.rollback()
        t = AgentRun.__table__
        # Field names -> column names; the keyset columns are never left out.
        omit = {("task_public_id" if f == "task_id" else f) for f in (omit or ())} - {
            "run_id", "started_at"}
        cols = [c for c in t.c if c.name not in omit]
        chunk = max(1, min(int(chunk), 1000))
        skip = max(0, int(skip))
        if max_rows is not None:
            # A skip past the bound reads at most one entry beyond it: refused only
            # when that entry exists, as on DynamoDB (data-reviewer parity P1).
            skip = min(skip, max_rows)

        def scoped(q):
            q = q.where(t.c.project_id == pid)
            if task_id is not None:
                q = q.where(t.c.task_public_id == task_id)
            if start is not None:
                q = q.where(t.c.started_at >= start)
            if end is not None:
                q = q.where(t.c.started_at < end)
            return q

        def gen():
            if precount and max_rows is not None:
                # Index-only: count at most max_rows + 1 entries before reading any run.
                AR.check_deadline()
                n = db.session.execute(sa.select(sa.func.count()).select_from(
                    scoped(sa.select(t.c.run_id)).limit(max_rows + 1).subquery())).scalar_one()
                db.session.rollback()
                if n > max_rows:
                    raise AR.too_many_runs(max_rows)
            after, read, offset = None, skip, skip
            while True:
                AR.check_deadline()
                lim = chunk if max_rows is None else min(chunk, max_rows + 1 - read)
                q = scoped(sa.select(*cols))
                if after is not None:
                    q = q.where(sa.tuple_(t.c.started_at, t.c.run_id)
                                < sa.tuple_(sa.literal(after[0], t.c.started_at.type),
                                            sa.literal(after[1], t.c.run_id.type)))
                q = q.order_by(t.c.started_at.desc(), t.c.run_id.desc()).limit(lim)
                if offset:
                    q, offset = q.offset(offset), 0  # the first page only; then keyset
                rows = db.session.execute(q).all()
                db.session.rollback()
                if not rows:
                    return
                read += len(rows)
                over = max_rows is not None and read > max_rows
                keep = rows[:len(rows) - (read - max_rows)] if over else rows
                if keep:
                    yield [self._run_row_view(r) for r in keep]
                if over:
                    raise AR.too_many_runs(max_rows)
                if len(rows) < lim:
                    return
                last = rows[-1]._mapping
                after = (last["started_at"], last["run_id"])
        return gen()

    def agent_run_task_epics(self, slug: str, task_ids, *, check_project: bool = True) -> dict:
        if check_project:
            self._project(slug)
        ids = sorted({str(i) for i in task_ids if i})
        out: dict = {}
        for i in range(0, len(ids), 1000):
            AR.check_deadline()
            rows = db.session.execute(
                sa.select(Task.public_id, Epic.key)
                .select_from(Task).join(Project, Project.id == Task.project_id)
                .outerjoin(Epic, Epic.id == Task.epic_id)
                .where(Project.slug == slug, Task.public_id.in_(ids[i:i + 1000]))).all()
            out.update({str(r[0]): r[1] for r in rows})
        db.session.rollback()
        return out

    # ----- agent-run reaper (TELEM-3) ------------------------------------ #
    def reap_agent_runs(self, slug: str, *, cutoff, limit: int = 500) -> int:
        """ONE UPDATE over at most ``limit`` stale OPEN runs, locked SKIP LOCKED
        so a run a post holds right now is simply left for the next sweep. The
        row lock makes it conditional: a racing post that commits first changes
        last_received_at (and the WHERE no longer matches); one that commits
        after sees ``source='reaped'`` and reopens the run."""
        pid = self._project(slug).id
        t = AgentRun.__table__
        try:
            # Literal status values so the planner can always prove the
            # partial index predicate, even under a generic plan; candidates in
            # (last_received_at, run_id) order, the SAME order DynamoDB takes.
            is_open = t.c.status.in_(sa.bindparam("open_st", list(AR.OPEN_STATUSES),
                                                  expanding=True, literal_execute=True))
            stale = (sa.select(t.c.id)
                     .where(t.c.project_id == pid, is_open,
                            t.c.last_received_at < cutoff)
                     .order_by(t.c.last_received_at, t.c.run_id)
                     .limit(int(limit))
                     .with_for_update(skip_locked=True))
            res = db.session.execute(
                t.update()
                .where(t.c.id.in_(stale.scalar_subquery()),
                       t.c.status.in_(AR.OPEN_STATUSES))
                .values(status=AR.REAP_STATUS, source=AR.SOURCE_REAPED,
                        ended_at=sa.func.greatest(
                            t.c.started_at,
                            sa.func.coalesce(t.c.last_activity_at, t.c.last_received_at))))
            db.session.commit()
            return int(res.rowcount or 0)
        except OperationalError as exc:
            db.session.rollback()
            raise BackendUnavailable(
                f"postgres: {type(getattr(exc, 'orig', exc)).__name__}") from None
        except Exception:
            db.session.rollback()
            raise

    # ----- model prices (TELEM-3) ---------------------------------------- #
    @staticmethod
    def _price_dto(r: ModelPrice) -> ModelPriceDTO:
        return ModelPriceDTO(
            public_id=str(r.public_id), price_class=r.price_class, currency=r.currency,
            effective_from=_utc(r.effective_from), per_mtok_minor=dict(r.per_mtok_minor or {}),
            per_request_minor=dict(r.per_request_minor or {}), created_by=r.created_by,
            created_at=_utc(r.created_at))

    def create_model_price(self, data: dict, *, created_by: str) -> ModelPriceDTO:
        now = utcnow()
        row = MP.validate_new(data, now=now)
        by = MP.require_created_by(created_by)
        obj = ModelPrice(**row, created_by=by, created_at=now)
        try:
            db.session.add(obj)
            db.session.commit()
        except OperationalError as exc:
            db.session.rollback()
            raise BackendUnavailable(
                f"postgres: {type(getattr(exc, 'orig', exc)).__name__}") from None
        except Exception:
            db.session.rollback()
            raise
        return self._price_dto(obj)

    def create_model_prices(self, rows: list, *, actor_sub: str, slug: str,
                            idempotency_key=None, serialize=None) -> IdempotentOutcome:
        # 7e71f6fa: the audited batch. Validate every row first; one transaction.
        try:
            clean = MP.validate_batch(rows, now=utcnow())
            AU.require_actor(actor_sub)
            T.require_slug(slug)
            project = self._project(slug)
            endpoint = MP.create_idem_endpoint(actor_sub) if idempotency_key else None
            if endpoint is not None:
                existing = lookup_idempotent(project.id, endpoint, idempotency_key)
                if existing is not None:
                    db.session.rollback()
                    return _replay(existing)
            now = AU.now()
            objs = [ModelPrice(**row, created_by=actor_sub, created_at=now) for row in clean]
            db.session.add_all(objs)
            dtos = [self._price_dto(o) for o in objs]
            if endpoint is not None and serialize is not None:
                # In THIS transaction, before the audit entries (ACCESS-2). Losing
                # the uq_idempotency race rolls everything back and replays.
                stored, won = store_idempotent(project.id, endpoint, idempotency_key,
                                               serialize(dtos), 201)
                if not won:
                    return _replay(stored)
            for dto in dtos:  # LAST, then commit (ACCESS-2)
                self._audit_add(AU.new_entry(
                    actor_sub=actor_sub, entity_type=MP.AUDIT_ENTITY,
                    entity_id=dto.public_id, action="create",
                    after=MP.snapshot(dto), at=now), project_id=project.id)
            db.session.commit()
            return IdempotentOutcome(result=dtos)
        except IntegrityError as exc:
            db.session.rollback()
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if (getattr(diag, "constraint_name", None) or "").endswith("project_id_fkey"):
                raise NotFound(f"Project '{slug}' not found.") from None
            raise
        except OperationalError as exc:
            db.session.rollback()
            raise BackendUnavailable(
                f"postgres: {type(getattr(exc, 'orig', exc)).__name__}") from None
        except Exception:
            db.session.rollback()
            raise

    def list_model_prices(self, *, price_class: str | None = None) -> list:
        q = sa.select(ModelPrice)
        if price_class is not None:
            q = q.where(ModelPrice.price_class == price_class)
        rows = [self._price_dto(r) for r in db.session.execute(q).scalars()]
        db.session.rollback()
        return sorted(rows, key=MP.sort_key)

    def model_price_at(self, price_class: str, at):
        r = db.session.execute(
            sa.select(ModelPrice)
            .where(ModelPrice.price_class == price_class, ModelPrice.effective_from <= at)
            .order_by(ModelPrice.effective_from.desc(), ModelPrice.created_at.desc(),
                      ModelPrice.public_id.desc())
            .limit(1)).scalar_one_or_none()
        out = self._price_dto(r) if r is not None else None
        db.session.rollback()
        return out

    def export_doc(self, slug: str) -> dict:
        """Full-fidelity JSON export (PORT-8): EVERY task (keyed AND keyless) with
        all core fields + tags, plus the epics. Runtime state (owner/lease/version)
        is intentionally excluded — see ``ExportDocOut``."""
        project = self._project(slug)
        epics = db.session.execute(
            sa.select(Epic)
            .where(Epic.project_id == project.id)
            .order_by(Epic.position, Epic.id)
        ).scalars().all()
        epic_key_by_id = {e.id: e.key for e in epics}
        tasks = db.session.execute(
            sa.select(Task)
            .where(Task.project_id == project.id)
            .options(selectinload(Task.tags))
            .order_by(Task.position, Task.id)
        ).scalars().all()
        # SPRINT-15: milestones, sprints, settings and current assignments.
        plan = SPP.export_plan(self, slug)
        sprint_key_by_id = {r.id: r.key for r in db.session.execute(
            sa.select(Sprint).where(Sprint.project_id == project.id)).scalars()}
        epic_sprints: dict = {}
        for eid, sid in db.session.execute(
                sa.select(EpicSprint.epic_id, EpicSprint.sprint_id)
                .join(Epic, Epic.id == EpicSprint.epic_id)
                .where(Epic.project_id == project.id)).all():
            epic_sprints.setdefault(eid, []).append(sprint_key_by_id[sid])
        # CLIENT-6: the OVERRIDE at each level (never the effective client), as
        # a public id, from one id map; plus the project's attached clients.
        cmap = _client_pubids([project.client_id, *(e.client_id for e in epics),
                               *(t.client_id for t in tasks)])
        return {
            "format": _EXPORT_FORMAT,
            "project": {
                "slug": project.slug, "name": project.name,
                "description": project.description,
                "default_branch": project.default_branch,
                **SPP.project_settings(project),
                "client_id": cmap.get(project.client_id),
            },
            **plan,
            "clients": [{"public_id": c.public_id, "name": c.name,
                         "currency": c.currency}
                        for c in self.list_project_clients(slug)],
            "epics": [{
                "public_id": e.public_id, "key": e.key, "title": e.title,
                "description": e.description, "section": e.section,
                "position": e.position, "sprints": sorted(epic_sprints.get(e.id, [])),
                "client_id": cmap.get(e.client_id),
            } for e in epics],
            "tasks": [{
                "public_id": t.public_id, "key": t.key,
                "epic_key": epic_key_by_id.get(t.epic_id),
                "title": t.title, "description": t.description,
                "status": t.status.value,
                "priority": t.priority.value if t.priority else None,
                "component": t.component, "proof_cmd": t.proof_cmd,
                "status_note": t.status_note, "section": t.section,
                "position": t.position, "tags": [tag.key for tag in t.tags],
                "created_at": t.created_at, "updated_at": t.updated_at,
                "completed_at": t.completed_at, "client_id": cmap.get(t.client_id),
                "sprint": sprint_key_by_id.get(t.sprint_id),
            } for t in tasks],
        }

    def import_doc(self, slug: str, doc: dict, *, allowed_settings=None,
                   client_change_allowed: bool = True,
                   project_fields_allowed: bool = True) -> dict:
        """Idempotent full-fidelity JSON import (PORT-8): upsert each task by its
        stable ``public_id`` (create-with-public_id or update-existing) so KEYLESS
        tasks round-trip losslessly and re-import is a genuine no-op.

        SPRINT-15: settings, milestones and sprints first (``sprint_port``
        steps 1-3, their own transactions), then epics, tasks, assignments and
        epic memberships in ONE transaction.
        CLIENT-6: applies the ``project`` header (L9, ``CL.project_import_plan``)
        and the epic/task ``client_id`` overrides, all in the ONE import
        transaction; a client detached meanwhile trips the composite FK, which
        rolls the whole import back as the override 422."""
        self._project(slug)
        db.session.commit()
        prepared = SPP.prepare(self, slug, doc, allowed_settings)
        # CLIENT-6: a client detached after it was resolved trips the composite
        # FK, which rolls the whole import transaction back; ONE re-run resolves
        # afresh, so that client becomes a ``failed`` row as on DynamoDB (whose
        # attachment check fails only that write). A second trip is the override
        # 422 (retryable). SPRINT-15's steps 1-3 (``prepared``) are not re-run:
        # they committed in their own transactions and are idempotent.
        # Each attempt decides on a FRESH copy of the plan's counters (task
        # 7710bb3e): the rolled-back attempt's ``causes``/``unknown_epics`` must
        # not be counted again by the re-run; ``lock()`` also rebinds ``sprints``
        # on the copy, never on ``prepared``.
        for attempt in range(2):
            run = dataclasses.replace(prepared, plan=dataclasses.replace(
                prepared.plan, causes={}, unknown_epics=0, epic_unknown={}))
            try:
                counts = self._import_doc_once(
                    slug, doc, prepared=run,
                    client_change_allowed=client_change_allowed,
                    project_fields_allowed=project_fields_allowed)
                break
            except _ImportFkTrip:  # only the FK trip, raised after a rollback
                if attempt:
                    raise
        # 7710bb3e: the counts of the attempt that ran (``run``); SPRINT-13: the
        # held-back ``enforced`` switch is applied by ``finish`` (``self``, ``slug``).
        return SPP.finish(counts, run, self, slug)

    def _import_doc_once(self, slug: str, doc: dict, *, prepared,
                         client_change_allowed: bool,
                         project_fields_allowed: bool) -> dict:
        """One attempt of the import transaction: sprints locked FOR SHARE,
        epics, tasks (their sprints and client overrides), epic memberships,
        then the project header (tasks -> project row -> change-seq counter)."""
        try:
            project = self._project(slug)
            resolved: dict = {}

            def client_pk(value):
                key = value if isinstance(value, str) else repr(value)
                if key not in resolved:
                    try:
                        resolved[key] = (self._override_pk(project.id, value), None)
                    except InvalidInput as exc:
                        resolved[key] = (None, exc)
                pk, exc = resolved[key]
                if exc is not None:
                    raise exc
                return pk

            with self._override_write(fk_error=_ImportFkTrip):
                sprints = _PgImportSprints(self, project, prepared.plan)
                sprints.lock()
                counts = _import_doc_svc(project.id, doc, sprints=sprints,
                                         client_pk=client_pk,
                                         client_change_allowed=client_change_allowed)
                sprints.epic_memberships(doc)
                # AFTER the tasks (reliability P1): tasks -> project row -> change-seq
                # counter, the order every task writer (claim, complete, PATCH) and
                # delete_project (children first) take, so no cycle can form.
                head_failed = self._import_project_head(
                    project, doc.get("project") or {}, client_pk,
                    fields_allowed=project_fields_allowed,
                    client_allowed=client_change_allowed)
                db.session.flush()
                db.session.commit()
        except Exception:
            # SPRINT-15: any failure leaves no half-written import transaction
            # (``_override_write`` already rolled back its own two error kinds).
            db.session.rollback()
            raise
        counts["failed"] = head_failed + counts["failed"]
        counts["failed_other"] = counts.get("failed_other", 0) + len(head_failed)
        return counts

    def _import_sprint(self, slug: str, clean: dict) -> SprintDTO:
        """SPRINT-15: create an imported sprint in its document state (one
        transaction). The milestone is held FOR SHARE (a close of it waits); a
        planned/active/closing sprint needs it open. ON CONFLICT DO NOTHING
        covers the key AND the one-active partial index: zero rows back is a
        duplicate key or ``sprint_active_exists``."""
        try:
            project = self._project(T.require_slug(slug))
            m = db.session.execute(
                sa.select(Milestone).where(Milestone.project_id == project.id,
                                           Milestone.key == clean["milestone"])
                .with_for_update(read=True, of=Milestone)
                .execution_options(populate_existing=True)).scalar_one_or_none()
            if m is None:
                raise SP.milestone_not_found()
            if clean["state"] in SP.MILESTONE_BLOCKING_STATES and m.state != MS.STATE_OPEN:
                raise SP.milestone_closed()
            now = utcnow()
            closed_at = clean["closed_at"] or (now if clean["state"] == SP.CLOSED else None)
            row_id = db.session.execute(
                pg_insert(Sprint)
                .values(project_id=project.id, key=clean["key"], name=clean["name"],
                        goal=clean["goal"], start_date=clean["start_date"],
                        end_date=clean["end_date"], state=clean["state"],
                        kind=SP.KIND_ITERATION, milestone_id=m.id,
                        carry_over_to=clean["carry_over_to"], closed_at=closed_at,
                        version=1, created_at=now, updated_at=now)
                .on_conflict_do_nothing()
                .returning(Sprint.id)).scalar_one_or_none()
            if row_id is None:
                if db.session.execute(sa.select(Sprint.id).where(
                        Sprint.project_id == project.id,
                        Sprint.key == clean["key"])).first() is not None:
                    raise SP.duplicate(clean["key"])
                active = db.session.execute(
                    sa.select(Sprint.key).where(
                        Sprint.project_id == project.id, Sprint.kind == SP.KIND_ITERATION,
                        Sprint.state.in_(SP.ACTIVE_SLOT_STATES))).scalar_one_or_none()
                raise SP.active_exists(active)
            dto = self._sprint_dto(db.session.get(Sprint, row_id), m.key)
            self._record_sprint(project.id, dto)
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            raise InvalidInput("Sprint is invalid.") from exc
        except Exception:
            db.session.rollback()
            raise
        return dto

    def _import_project_head(self, project: Project, head: dict, client_pk, *,
                             fields_allowed: bool, client_allowed: bool) -> list:
        """CLIENT-6 / L9: apply the header's changed fields to the project row,
        read under ``FOR NO KEY UPDATE`` (as a gated PATCH reads it) so the
        change is judged on the row it writes. Records one ``project`` change
        when anything changed. Returns the header's ``failed`` rows. The row is
        locked only when the plan on the unlocked read would write something,
        so a round-trip re-import never serialises with a project PATCH."""
        if not any(k in head for k in (*CL.IMPORT_PROJECT_FIELDS, "client_id")):
            return []

        def _stored(r):
            out = {k: getattr(r, k) for k in CL.IMPORT_PROJECT_FIELDS}
            out["client_id"] = _client_pubids([r.client_id]).get(r.client_id)
            return out

        patch, failed = CL.project_import_plan(
            head, _stored(project), fields_allowed=fields_allowed,
            client_allowed=client_allowed)
        if not patch:
            return failed
        slug = project.slug  # before any rollback expires ``project`` (reliability P3)
        row = db.session.execute(
            sa.select(Project).where(Project.id == project.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if row is None:
            db.session.rollback()
            raise NotFound(f"Project '{slug}' not found.")
        patch, failed = CL.project_import_plan(
            head, _stored(row), fields_allowed=fields_allowed,
            client_allowed=client_allowed)
        if "client_id" in patch:
            try:
                patch["client_id"] = client_pk(patch["client_id"])
            except InvalidInput:
                del patch["client_id"]
                failed.append({"task_key_or_line": CL.IMPORT_PROJECT_ROW,
                               "error": CL.CLIENT_NOT_FOUND})
        if patch:
            for k, v in patch.items():
                setattr(row, k, v)
            self._flush_patch(row, f"Project '{slug}' not found.")
            record_change(row.id, "project", row.public_id, "upsert",
                          snapshot=project_snapshot(_project_dto(row)))
        return failed

    # ----- jira integration config (SLS-J3) ----------------------------
    @staticmethod
    def _jira_config_dto(c: JiraProjectConfig) -> JiraConfigDTO:
        return JiraConfigDTO(
            base_url=c.base_url, email=c.email,
            api_token_encrypted=c.api_token_encrypted,
            jira_project_key=c.jira_project_key, enabled=c.enabled,
            cached_transitions=c.cached_transitions, updated_at=c.updated_at,
        )

    def _jira_config_row(self, project_id: int) -> JiraProjectConfig | None:
        return db.session.execute(
            sa.select(JiraProjectConfig).where(
                JiraProjectConfig.project_id == project_id
            )
        ).scalar_one_or_none()

    def get_jira_config(self, slug: str) -> JiraConfigDTO | None:
        project = self._project(slug)
        config = self._jira_config_row(project.id)
        return None if config is None else self._jira_config_dto(config)

    def create_jira_config(self, slug: str, data: dict) -> JiraConfigDTO:
        project = self._project(slug)
        if self._jira_config_row(project.id) is not None:
            raise Conflict("Jira config already exists for this project.")
        config = JiraProjectConfig(
            project_id=project.id,
            base_url=data["base_url"],
            email=data["email"],
            api_token_encrypted=data.get("api_token_encrypted"),
            jira_project_key=data["jira_project_key"],
            enabled=data.get("enabled", False),
        )
        db.session.add(config)
        db.session.commit()
        return self._jira_config_dto(config)

    def update_jira_config(self, slug: str, data: dict) -> JiraConfigDTO:
        project = self._project(slug)
        config = self._jira_config_row(project.id)
        if config is None:
            raise NotFound("Jira config not found for this project.")
        for fld in ("base_url", "email", "api_token_encrypted",
                    "jira_project_key", "enabled"):
            if fld in data:
                setattr(config, fld, data[fld])
        db.session.commit()
        return self._jira_config_dto(config)

    def set_jira_transitions(self, slug: str, transitions: dict) -> None:
        project = self._project(slug)
        config = self._jira_config_row(project.id)
        if config is None:
            raise NotFound("Jira config not found for this project.")
        config.cached_transitions = transitions
        db.session.commit()

    def record_jira_sync(self, slug: str, task_ident: str, *,
                         issue_key: str | None = None,
                         error: str | None = None) -> None:
        """Best-effort write-back of a Jira sync result (SLS-J4).

        D2: updates ONLY ``jira_issue_key`` / ``jira_sync_error`` and does NOT
        bump ``task.version`` nor call ``record_change`` — so optimistic-locking
        and the UI delta feed are unperturbed by this background metadata. On
        error the existing ``jira_sync_error`` audit event is emitted (the /events
        path, NOT the change-log).

        1e573f68: a raw ``sa.text`` UPDATE of ONLY the two Jira columns, as in
        ``renew_task_lease``. ``sa.update(Task)`` or an ORM flush would fire
        ``Task.updated_at``'s ``onupdate=utcnow`` (Postgres only; the DynamoDB
        scoped UpdateItem never touches it), and writing back the value read
        would move a concurrent PATCH's newer ``updated_at`` backwards. Every
        value is bound; the SET list is chosen from fixed strings."""
        project = self._project(slug)
        task = self._task(project.id, task_ident)     # 404 on unknown task
        # ``error`` is the new value: a message on failure, None to clear on success.
        sets = ["jira_sync_error = :jse"]
        params = {"jse": error, "tid": task.id, "pid": project.id}
        if issue_key is not None:
            sets.insert(0, "jira_issue_key = :jik")
            params["jik"] = issue_key
        db.session.execute(sa.text(
            "UPDATE tasks SET " + ", ".join(sets)
            + " WHERE id = :tid AND project_id = :pid"), params)
        if error is not None:
            log_event(project.id, "jira_sync_error", task_id=task.id, message=error)
        db.session.commit()


class _PgImportSprints:
    """SPRINT-15: the Postgres import's sprint resolver (``sprint_port`` steps
    4-5), driven by ``services.import_doc``/``import_spec`` inside the import's
    one transaction. ``lock`` takes every sprint of the project FOR SHARE, in
    id order, BEFORE any task row lock (a join's lock order: a close waits for
    the import, and the import never waits on a task while holding a sprint a
    sweep needs)."""

    def __init__(self, be: "PostgresBackend", project: Project, plan):
        self.be, self.project, self.plan = be, project, plan
        self.by_key: dict = {}
        self.by_id: dict = {}
        self._locked = False

    def lock(self) -> None:
        """Idempotent: the adapter calls it FIRST, before the epic writes."""
        if self._locked:
            return
        self._locked = True
        base = sa.select(Sprint).where(Sprint.project_id == self.project.id).order_by(Sprint.id)
        targets = sorted(self.plan.targets)
        if targets:
            # Only the sprints the import may JOIN are held FOR SHARE (in id
            # order, before any other row lock): a close of one waits, and an
            # unrelated sprint's PATCH/start does not (reliability P2-2). A
            # no-op plan joins nothing and locks nothing (reviewer P3-7).
            db.session.execute(base.where(Sprint.key.in_(targets))
                               .with_for_update(read=True, of=Sprint)
                               .execution_options(populate_existing=True)).all()
        rows = db.session.execute(
            base.execution_options(populate_existing=True)).scalars().all()
        self.by_key = {r.key: r for r in rows}
        self.by_id = {r.id: r for r in rows}
        # Reliability P1-2: decide placement on the states read NOW (the
        # targets' under the lock), never on prepare's earlier read.
        # Only the keys prepare knew (reliability r2 P3-2): a sprint created
        # since is never joined, as it was never locked.
        self.plan.sprints = {k: r for k, r in self.by_key.items() if k in self.plan.sprints}

    def want(self, pubid, row, task, status):
        """The Sprint row the task should end in (or None)."""
        if task is not None and task.sprint_id is not None \
                and task.sprint_id not in self.by_id:
            # Joined a sprint created after ``lock`` (it is not FOR SHARE
            # here): leave the task where it is rather than guess.
            self.plan.forget(pubid)
            return db.session.get(Sprint, task.sprint_id)
        current = self.by_id[task.sprint_id].key if task is not None and \
            task.sprint_id is not None else None
        has_field = isinstance(row, dict) and "sprint" in row
        key = self.plan.task_target(pubid, has_field=has_field,
                                    wanted=row.get("sprint") if has_field else None,
                                    current=current, status=status)
        return self.by_key.get(key) if key is not None else None

    @staticmethod
    def differs(task, want) -> bool:
        return (task.sprint_id or None) != (want.id if want is not None else None)

    @staticmethod
    def joined(want, now) -> dict:
        return {} if want is None else {"sprint_id": want.id, "sprint_entered_at": now}

    def move(self, task, want) -> None:
        if self.differs(task, want):
            self.be._move_task_sprint(self.project, task, want,
                                      SM.left_reason_for(want.key if want else None),
                                      require_open=False)

    def forget(self, pubid) -> None:
        self.plan.forget(pubid)

    def epic_memberships(self, doc) -> None:
        """Each epic row's ``sprints`` (unknown -> backlog), added, never
        removed. No history row: nothing is left."""
        # Last row per key wins, as for the epic's fields (and on DynamoDB).
        last = {e["key"]: e for e in (doc or {}).get("epics") or ()
                if isinstance(e, dict) and e.get("key")}
        rows = [e for e in last.values() if e.get("sprints")]
        if not rows:
            return
        db.session.flush()
        epics = {e.key: e for e in db.session.execute(
            sa.select(Epic).where(Epic.project_id == self.project.id,
                                  Epic.key.in_([r["key"] for r in rows]))).scalars()}
        now = utcnow()
        for r in rows:
            epic = epics.get(r["key"])
            if epic is None:
                continue
            for k in self.plan.epic_targets(r["key"], r["sprints"]):
                sprint = self.by_key.get(k)
                if sprint is None:
                    continue
                added = db.session.execute(
                    pg_insert(EpicSprint).values(epic_id=epic.id, sprint_id=sprint.id,
                                                 joined_at=now).on_conflict_do_nothing()
                    .returning(EpicSprint.epic_id)).scalar_one_or_none()
                if added is not None and k == SP.BACKLOG_KEY:
                    self.plan.epic_backlog_added(r["key"])


class _RenderTask:
    """Lightweight view object the SPEC.md renderer understands."""

    def __init__(self, t: Task, epic_key):
        self.key = t.key
        self.title = t.title
        self.description = t.description
        self.status = t.status.value
        self.priority = t.priority.value if t.priority else None
        self.component = t.component
        self.proof_cmd = t.proof_cmd
        self.section = t.section
        self.position = t.position
        self.epic_key = epic_key
        self.tag_keys = [tag.key for tag in t.tags]


class _PgSweep:
    """SPRINT-9: the Postgres operations ``sprint_close.run`` drives (see the
    lock-order note above ``PostgresBackend.close_sprint``). Every method is
    its own short transaction; the sprint is pinned by row id once."""

    _OPEN = tuple(s for s in TaskStatus if s not in TERMINAL_STATUSES)

    def __init__(self, be: "PostgresBackend", slug: str, ident: str, action: str):
        self.be, self.slug, self.action = be, slug, action
        project = be._project(T.require_slug(slug))
        self.project_id = project.id
        self.sid = be._sprint_row(project.id, ident).id
        db.session.commit()

    def _project(self) -> Project:
        """The pinned project row (by id: a slug reused meanwhile is never
        followed; security P3-4)."""
        project = db.session.get(Project, self.project_id)
        if project is None:
            db.session.rollback()
            raise NotFound(f"Project '{self.slug}' not found.")
        return project

    def _dto(self, row: Sprint) -> SprintDTO:
        return self.be._sprint_dto(row, self.be._milestone_key_of(row.milestone_id))

    def _lock_swept(self) -> Sprint:
        """The swept sprint FOR NO KEY UPDATE: the FIRST lock of every sweep
        transaction, so it also sets the bounded lock wait (reliability P2-2)."""
        db.session.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
        stmt = (sa.select(Sprint).where(Sprint.id == self.sid)
                .with_for_update(key_share=True))
        row = db.session.execute(
            stmt.execution_options(populate_existing=True)).scalar_one_or_none()
        if row is None:  # the project was deleted meanwhile
            db.session.rollback()
            raise SP.not_found()
        return row

    def _lock_target(self, target) -> Sprint | None:
        """The target FOR SHARE, or None when it is gone or no longer open."""
        row = db.session.execute(
            sa.select(Sprint).where(Sprint.project_id == self.project_id,
                                    Sprint.public_id == target.public_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if row is None or not SC_.joinable(self._dto(row)):
            return None
        return row

    def _unfinished(self):
        return sa.exists().where(Task.sprint_id == self.sid, Task.status.in_(self._OPEN))

    # --- the ops ``sprint_close.run`` calls -------------------------------
    def read(self) -> SprintDTO:
        row = db.session.get(Sprint, self.sid, populate_existing=True)
        if row is None:
            db.session.rollback()
            raise SP.not_found()
        dto = self._dto(row)
        db.session.commit()
        return dto

    def resolve(self, ref) -> SprintDTO:
        if SM.wants_backlog(ref):
            self.be.ensure_backlog_sprint(self.slug)
        try:
            row = self.be._sprint_row(self.project_id, ref)
        except NotFound:
            db.session.rollback()
            raise SC_.unknown_target() from None
        dto = self._dto(row)
        db.session.commit()
        return dto

    def sprints(self) -> list[SprintDTO]:
        out = self.be.list_sprints(self.slug)
        db.session.commit()
        return out

    def has_unfinished(self, cur) -> bool:
        found = db.session.execute(sa.select(self._unfinished())).scalar()
        db.session.commit()
        return bool(found)

    def _transition(self, row: Sprint, **fields) -> SprintDTO:
        for k, v in fields.items():
            setattr(row, k, v)
        row.version += 1
        row.updated_at = utcnow()
        db.session.flush()
        dto = self._dto(row)
        self.be._record_sprint(self.project_id, dto)
        db.session.commit()
        return dto

    def begin(self, cur, expected_version, target) -> SprintDTO:
        row = self._lock_swept()
        start = SP.ACTIVE if self.action == SC_.CLOSE else SP.PLANNED
        if row.state != start:
            db.session.rollback()
            raise SC_.Restart()
        SP.check_version(row.version, expected_version)
        if target is None:
            # Atomic with the transition: a join waits on this row lock.
            if db.session.execute(sa.select(self._unfinished())).scalar():
                db.session.rollback()
                raise SC_.target_required()
        elif self._lock_target(target) is None:
            db.session.rollback()
            raise SC_.Restart()
        return self._transition(row, state=SC_.sweeping_state(self.action),
                                carry_over_to=target.key if target is not None else None)

    def retarget(self, cur, target) -> SprintDTO:
        row = self._lock_swept()
        if row.state != SC_.sweeping_state(self.action) or row.version != cur.version:
            db.session.rollback()
            raise SC_.Restart()
        if self._lock_target(target) is None:
            db.session.rollback()
            raise SC_.Restart()
        return self._transition(row, carry_over_to=target.key)

    def sweep(self, cur, target, budget) -> "SC_.SweepOutcome":
        out = SC_.SweepOutcome()
        while True:
            moved = self._chunk(cur, target, budget)
            if moved is SC_.NEEDS_TARGET:
                out.needs_target = True
                return out
            if moved is SC_.OUT_OF_BUDGET:
                out.out_of_budget = True
                return out
            if moved == 0:
                return out
            out.moved += moved

    def _chunk(self, cur, target, budget):
        """Move up to ``CHUNK`` unfinished tasks in ONE transaction. Returns the
        number moved, ``NEEDS_TARGET`` when there is work but no target, or
        ``OUT_OF_BUDGET`` when there is work but the budget is spent (checked
        only once work is known to remain, as DynamoDB does: data P1-1)."""
        swept = self._lock_swept()
        if swept.state != SC_.sweeping_state(self.action) or (
                target is not None and swept.carry_over_to != target.key):
            db.session.rollback()
            raise SC_.Restart()
        to = None
        if target is not None:
            to = self._lock_target(target)
            if to is None:
                db.session.rollback()
                raise SC_.Restart()
        tasks = db.session.execute(
            sa.select(Task)
            .where(Task.project_id == self.project_id, Task.sprint_id == self.sid,
                   Task.status.in_(self._OPEN))
            .order_by(Task.id).limit(SC_.CHUNK)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)).scalars().all()
        if not tasks:
            db.session.commit()
            return 0
        if to is None:
            db.session.rollback()
            return SC_.NEEDS_TARGET
        if not budget.take():
            db.session.rollback()
            return SC_.OUT_OF_BUDGET
        epic_ids = sorted({t.epic_id for t in tasks if t.epic_id is not None})
        epics = db.session.execute(
            sa.select(Epic).where(Epic.id.in_(epic_ids)).order_by(Epic.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)).scalars().all() if epic_ids else []
        project = self._project()
        reason = SC_.reason(self.action)
        for t in tasks:
            self.be._move_task_sprint(project, t, to, reason)
            t.version += 1
        joined = []
        now = utcnow()
        for e in epics:
            added = db.session.execute(
                pg_insert(EpicSprint).values(epic_id=e.id, sprint_id=to.id, joined_at=now)
                .on_conflict_do_nothing().returning(EpicSprint.epic_id)).scalar_one_or_none()
            if added is not None:
                joined.append(e)
        db.session.flush()
        for t in tasks:
            record_change(self.project_id, "task", t.public_id, "upsert",
                          version=t.version, snapshot=task_snapshot(_task_dto(t)))
        for e in joined:
            db.session.expire(e, ["sprints"])
            record_change(self.project_id, "epic", e.public_id, "upsert",
                          snapshot=epic_snapshot(_epic_dto(e)))
        db.session.commit()
        return len(tasks)

    def finish(self, cur) -> SprintDTO:
        row = self._lock_swept()
        if row.state != SP.CLOSING or row.version != cur.version:
            db.session.rollback()
            raise SC_.Restart()
        # Narrows, but cannot close, the reopen window: a reopen takes no lock
        # on the sprint, so one committing after this check lands in the
        # closed sprint, as on DynamoDB (reliability P3-1).
        if db.session.execute(sa.select(self._unfinished())).scalar():
            db.session.rollback()
            raise SC_.Restart()
        return self._transition(row, state=SP.CLOSED, closed_at=utcnow())

    def stayed(self, cur) -> tuple[int, int]:
        rows = db.session.execute(
            sa.select(Task.status, sa.func.count())
            .where(Task.sprint_id == self.sid).group_by(Task.status)).all()
        db.session.commit()
        return SC_.tally((s.value, n) for s, n in rows)
