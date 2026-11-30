"""SQLAlchemy models for the Spec Server (MVP).

Isolation model (per product decision): a single shared backlog per project.
Each task carries an ``owner`` (the agent slug currently assigned/holding the
lease) so an agent can keep its specs separate simply by filtering on owner.
Workspaces/lanes, event log, decisions and chain-tracking are deferred to the
project's own SPEC.md backlog (phase 2+).
"""
from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, timezone

import sqlalchemy as sa
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .extensions import db

Base = db.Model  # Flask-SQLAlchemy bound declarative base


def _uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #
class TaskStatus(str, enum.Enum):
    todo = "todo"            # checkbox [ ]
    in_progress = "in_progress"  # checkbox [~]
    blocked = "blocked"     # checkbox [ ] (+ note)
    deferred = "deferred"   # checkbox [ ] (+ note)
    done = "done"           # checkbox [x]
    superseded = "superseded"  # checkbox [-]
    cancelled = "cancelled"    # checkbox [-]


class Priority(str, enum.Enum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


class RelationKind(str, enum.Enum):
    blocks = "blocks"
    supersedes = "supersedes"
    relates = "relates"
    follow_up = "follow_up"


class LeaseState(str, enum.Enum):
    active = "active"
    released = "released"
    expired = "expired"
    completed = "completed"


# Open statuses that are eligible to be claimed by claim-next.
CLAIMABLE_STATUSES = (TaskStatus.todo,)

#: Statuses after which a task is FINISHED, so its lease must not be extendable
#: (LOCK-10). ``complete`` clears ``owner``/``lease_expires_at`` outright, but
#: ``POST /tasks/{id}/status`` does NOT — it only moves ``status`` — so without
#: this set a task set ``done`` that way would keep a live, indefinitely
#: heartbeat-able lease and go on showing up as in-flight work. ``blocked`` and
#: ``deferred`` are deliberately NOT terminal: an agent can still hold, and keep
#: beating on, a task it has parked.
TERMINAL_STATUSES = (TaskStatus.done, TaskStatus.superseded, TaskStatus.cancelled)


# --------------------------------------------------------------------------- #
# Core tables
# --------------------------------------------------------------------------- #
class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        # CLIENT-1: a project's own client override must be attached to it
        # (see ``ProjectClient``). ``use_alter`` because projects <->
        # project_clients is a reference cycle. ON DELETE RESTRICT (as designed
        # in BOARDS_DEEPDIVE.md §5): detaching a referenced client is refused.
        # Deleting the project still works: Postgres runs the cascaded delete of
        # its attachments without firing their RI triggers immediately, so the
        # RESTRICT check runs after the referencing rows are gone too.
        ForeignKeyConstraint(
            ["id", "client_id"],
            ["project_clients.project_id", "project_clients.client_id"],
            name="fk_projects_client_attached", use_alter=True,
            ondelete="RESTRICT",
        ),
        # SPRINT-12 (u23sprintpolicy): NULL = never set = SPRINT_POLICY_DEFAULT.
        CheckConstraint(
            "sprint_policy IS NULL OR sprint_policy IN ('off', 'advisory', 'enforced')",
            name="ck_projects_sprint_policy"),
    )

    # ``autoincrement=True`` must be explicit: ``id`` is part of the composite
    # FK above, and SQLAlchemy stops treating a FK member as SERIAL otherwise.
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    slug: Mapped[str] = mapped_column(sa.Text, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    default_branch: Mapped[str] = mapped_column(sa.Text, default="main", nullable=False)
    # CLIENT-1 override (NULL = no client). Never read or written until CLIENT-4.
    client_id: Mapped[int | None] = mapped_column(sa.Integer)
    # PORTAL-2: when the stored ``client_id`` last changed (see ``_stamp_client_changed``);
    # NULL on rows written before q16clientsince = unknown (client history fails closed).
    client_changed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    # SPRINT-11 (H-S9): claim-next with no ``sprint`` tries the active sprint
    # first, then the unfiltered claim. Off by default (t22claimsprint).
    claim_prefers_active_sprint: Mapped[bool] = mapped_column(
        sa.Boolean, default=False, server_default=sa.false(), nullable=False)
    # SPRINT-12 (H-S6): off | advisory | enforced; NULL follows the server
    # default ``SPRINT_POLICY_DEFAULT``. ``sprint_enforce_after`` is
    # informational only: nothing flips on it (u23sprintpolicy).
    sprint_policy: Mapped[str | None] = mapped_column(sa.Text)
    sprint_enforce_after: Mapped[date | None] = mapped_column(sa.Date)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        default=utcnow, onupdate=utcnow, nullable=False
    )

    epics: Mapped[list["Epic"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    tasks: Mapped[list["Task"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )


class Agent(Base):
    """Per-project registry of actors (agents/humans). Scoped to a project so
    each project has its own roster (two projects can both have a `spec-keeper`).
    Ownership of a task is still by slug string, so ad-hoc agents work without
    pre-registration; this table is metadata + the project association."""

    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("project_id", "slug", name="uq_agent_project_slug"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(sa.Text)
    kind: Mapped[str] = mapped_column(sa.Text, default="agent", nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)

    project: Mapped["Project"] = relationship()


class ProjectMember(Base):
    """A membership of a principal (immutable Cognito ``sub``) in a project
    (ISO-1). DORMANT: this table only records who *would* have what role; no
    request path reads it and nothing enforces authorization from it yet.

    ``principal_sub`` is the server-verified identity key (uniqueness is per
    ``(project, principal_sub)``); ``principal_name`` is an informational display
    label only. ``role`` is validated at the schema layer against
    ``schemas.MEMBER_ROLE_VALUES`` (reader/writer/admin/staff/manager).

    ``billing`` (ACCESS-4) is an EXPLICIT per-project grant of the ``billing``
    permission, independent of ``role``. A member has billing iff
    ``role == "manager"`` or ``billing`` is true; a global ``spec-admins`` group
    NEVER implies it (decision H1, DECISIONS.md 2026-11-15)."""

    __tablename__ = "project_members"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "principal_sub", name="uq_member_project_principal"
        ),
        Index("ix_member_principal", "principal_sub"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    principal_sub: Mapped[str] = mapped_column(sa.Text, nullable=False)
    principal_name: Mapped[str | None] = mapped_column(sa.Text)
    role: Mapped[str] = mapped_column(sa.Text, nullable=False)
    billing: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)

    project: Mapped["Project"] = relationship()


class Epic(Base):
    __tablename__ = "epics"
    __table_args__ = (
        UniqueConstraint("project_id", "key", name="uq_epic_project_key"),
        # CLIENT-1: an epic's client override must be attached to its project.
        ForeignKeyConstraint(
            ["project_id", "client_id"],
            ["project_clients.project_id", "project_clients.client_id"],
            name="fk_epics_client_attached", ondelete="RESTRICT",
        ),
        Index("ix_epics_client", "project_id", "client_id",
              postgresql_where=sa.text("client_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    key: Mapped[str] = mapped_column(sa.Text, nullable=False)  # e.g. RULEPERF, P0
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    section: Mapped[str] = mapped_column(sa.Text, default="backlog", nullable=False)
    position: Mapped[float] = mapped_column(sa.Float, default=1000.0, nullable=False)
    # CLIENT-1 override (NULL = inherit the project's). Unused until CLIENT-4.
    client_id: Mapped[int | None] = mapped_column(sa.Integer)
    # PORTAL-2: when ``client_id`` last changed; NULL = unknown (see Project).
    client_changed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        default=utcnow, onupdate=utcnow, nullable=False
    )

    project: Mapped[Project] = relationship(back_populates="epics")
    tasks: Mapped[list["Task"]] = relationship(back_populates="epic")
    notes: Mapped[list["EpicNote"]] = relationship(
        back_populates="epic", cascade="all, delete-orphan",
        order_by="EpicNote.created_at",
    )
    # SPRINT-6: the epic's CURRENT sprints (a set, H-S3; ``epic_sprints``).
    # Read-only here: membership changes only through the storage add/remove
    # calls, never by assigning this list.
    sprints: Mapped[list["Sprint"]] = relationship(
        "Sprint", secondary="epic_sprints", viewonly=True, order_by="Sprint.key")


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        # Human key (e.g. "RULEPERF-9c") is unique per project when present.
        Index(
            "uq_task_project_key",
            "project_id",
            "key",
            unique=True,
            postgresql_where=sa.text("key IS NOT NULL"),
        ),
        Index(
            "ix_tasks_claim",
            "project_id",
            "status",
            "priority",
            "position",
        ),
        Index("ix_tasks_owner", "project_id", "owner"),
        # SPRINT-5: "items in sprint S" (SPRINT-8) and the FK's own lookups.
        Index("ix_tasks_sprint", "sprint_id"),
        # SPRINT-5 (data-reviewer P2): the open interval is all-or-nothing.
        CheckConstraint("(sprint_id IS NULL) = (sprint_entered_at IS NULL)",
                        name="ck_tasks_sprint_pair"),
        # CLIENT-1: a task's client override must be attached to its project.
        ForeignKeyConstraint(
            ["project_id", "client_id"],
            ["project_clients.project_id", "project_clients.client_id"],
            name="fk_tasks_client_attached", ondelete="RESTRICT",
        ),
        Index("ix_tasks_client", "project_id", "client_id",
              postgresql_where=sa.text("client_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    epic_id: Mapped[int | None] = mapped_column(
        ForeignKey("epics.id", ondelete="SET NULL")
    )
    key: Mapped[str | None] = mapped_column(sa.Text)  # full human id, e.g. P0-1
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[TaskStatus] = mapped_column(
        sa.Enum(TaskStatus, name="task_status"),
        default=TaskStatus.todo,
        nullable=False,
    )
    priority: Mapped[Priority | None] = mapped_column(
        sa.Enum(Priority, name="priority")
    )
    component: Mapped[str | None] = mapped_column(sa.Text)  # FE/BE/ML/AWS/...
    proof_cmd: Mapped[str | None] = mapped_column(sa.Text)
    status_note: Mapped[str | None] = mapped_column(sa.Text)  # blocked/deferred reason
    section: Mapped[str] = mapped_column(sa.Text, default="backlog", nullable=False)

    owner: Mapped[str | None] = mapped_column(sa.Text)  # agent slug holding it
    lease_expires_at: Mapped[datetime | None] = mapped_column()

    position: Mapped[float] = mapped_column(sa.Float, default=1000.0, nullable=False)
    version: Mapped[int] = mapped_column(default=1, nullable=False)  # optimistic lock

    superseded_by_task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    created_by: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        default=utcnow, onupdate=utcnow, nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column()

    # Status clock (STATUSLOG-1; written from STATUSLOG-2 on). ``status_entered_at``
    # marks the start of the task's OPEN status interval (the closed ones live in
    # ``status_intervals``); ``status_seconds`` is a small ``{status: seconds}`` map
    # of cumulative CLOSED time per status. Both are updated in the same write as
    # the status change. NULL on both = "no history recorded" (a task that predates
    # STATUSLOG-2), mirroring an ABSENT attribute on the DynamoDB task item.
    # ``status_entered_status`` records WHICH status the open clock is timing: a
    # writer closes an interval only when it equals ``status`` and otherwise just
    # resets the clock, so a path that changed ``status`` without maintaining the
    # clock (an older Lambda after a rollback, a non-transactional import) can
    # never misattribute time to the wrong status.
    # TIMESTAMPTZ (unlike the older naive task timestamps) so it round-trips as
    # aware UTC, matching the offset-carrying ISO string DynamoDB stores.
    status_entered_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    status_entered_status: Mapped[TaskStatus | None] = mapped_column(
        sa.Enum(TaskStatus, name="task_status")
    )
    status_seconds: Mapped[dict | None] = mapped_column(JSONB)

    # CLIENT-1 override (NULL = inherit the epic's, then the project's).
    # Unused until CLIENT-4. See ``ProjectClient`` for the cascade.
    client_id: Mapped[int | None] = mapped_column(sa.Integer)
    # PORTAL-2: when ``client_id`` or ``epic_id`` last changed; NULL = unknown.
    client_changed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    # SPRINT-5 (``SPRINTS_DEEPDIVE.md`` §4.4): the task's CURRENT sprint (at most
    # one, H-S3) and when it joined it (the open membership interval; closed
    # ones live in ``sprint_memberships``). No ON DELETE: sprints are never
    # deleted except with their project, and ``delete_project`` removes tasks
    # before the project row. DynamoDB twin: ``sprint_key``/``sprint_entered_at``
    # attributes plus a ``SPITEM#`` pointer item.
    sprint_id: Mapped[int | None] = mapped_column(ForeignKey("sprints.id"))
    sprint_entered_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True))

    # Jira integration (JIRA-7): nullable columns for bi-directional sync
    jira_issue_key: Mapped[str | None] = mapped_column(sa.Text)  # e.g. "PROJ-123"
    jira_sync_error: Mapped[str | None] = mapped_column(sa.Text)  # last sync error message

    project: Mapped[Project] = relationship(back_populates="tasks")
    epic: Mapped[Epic | None] = relationship(back_populates="tasks")
    sprint: Mapped["Sprint | None"] = relationship("Sprint")
    # d0aacd6f: tags read back SORTED by key, the order every writer stores
    # (DynamoDB keeps its list as written), so both backends return one order.
    tags: Mapped[list["Tag"]] = relationship(
        secondary="task_tags", back_populates="tasks", order_by="Tag.key"
    )
    commits: Mapped[list["CommitRef"]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )
    notes: Mapped[list["TaskNote"]] = relationship(
        back_populates="task", cascade="all, delete-orphan",
        order_by="TaskNote.created_at",
    )
    outgoing_relations: Mapped[list["TaskRelation"]] = relationship(
        foreign_keys="TaskRelation.src_task_id",
        back_populates="src_task", cascade="all, delete-orphan",
        order_by="TaskRelation.created_at",
    )
    incoming_relations: Mapped[list["TaskRelation"]] = relationship(
        foreign_keys="TaskRelation.dst_task_id",
        back_populates="dst_task", cascade="all, delete-orphan",
        order_by="TaskRelation.created_at",
    )
    chain_runs: Mapped[list["ChainRun"]] = relationship(
        back_populates="task", cascade="all, delete-orphan",
        order_by="ChainRun.started_at",
    )

    @property
    def display_id(self) -> str:
        return self.key or self.public_id


class Tag(Base):
    __tablename__ = "tags"
    __table_args__ = (
        UniqueConstraint("project_id", "key", name="uq_tag_project_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(sa.Text, nullable=False)

    tasks: Mapped[list[Task]] = relationship(
        secondary="task_tags", back_populates="tags"
    )


class TaskTag(Base):
    __tablename__ = "task_tags"

    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[int] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )


class TaskRelation(Base):
    __tablename__ = "task_relations"
    __table_args__ = (
        UniqueConstraint("src_task_id", "dst_task_id", "kind", name="uq_relation"),
        CheckConstraint("src_task_id <> dst_task_id", name="ck_relation_self"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    src_task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dst_task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[RelationKind] = mapped_column(
        sa.Enum(RelationKind, name="relation_kind"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)

    src_task: Mapped["Task"] = relationship(
        foreign_keys=[src_task_id], back_populates="outgoing_relations"
    )
    dst_task: Mapped["Task"] = relationship(
        foreign_keys=[dst_task_id], back_populates="incoming_relations"
    )


class CommitRef(Base):
    __tablename__ = "commit_refs"
    __table_args__ = (
        UniqueConstraint("task_id", "sha", name="uq_commit_task_sha"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sha: Mapped[str] = mapped_column(sa.Text, nullable=False)
    repo: Mapped[str | None] = mapped_column(sa.Text)
    test_summary: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)

    task: Mapped[Task] = relationship(back_populates="commits")


class TaskNote(Base):
    """A timestamped free-text note (comment) on a task. Append-only history."""

    __tablename__ = "task_notes"
    __table_args__ = (
        CheckConstraint("visibility IN ('internal', 'client')",
                        name="ck_task_notes_visibility"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author: Mapped[str | None] = mapped_column(sa.Text)  # agent slug
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    # ACCESS-7: 'internal' (staff and agents only) or 'client' (also shown to
    # a client who can see the parent). Migration o10notevisibility.
    visibility: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="internal", server_default="internal")
    # L8 (ACCESS-7): the ASSERTED author, unverified; ``author`` is the
    # verified caller under Cognito (storage.authorship). Migration p14.
    author_label: Mapped[str | None] = mapped_column(sa.Text)
    # PORTAL-2: the client this note was made AS (a portal comment); NULL for
    # staff notes. A client reader never sees a note stamped with ANOTHER
    # client. Migration r17clientapprovals. Never on a schema.
    client_id: Mapped[int | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT"), nullable=True)

    task: Mapped[Task] = relationship(back_populates="notes")


class EpicNote(Base):
    """A timestamped free-text note on an epic (epic-level journal/reporting)."""

    __tablename__ = "epic_notes"
    __table_args__ = (
        CheckConstraint("visibility IN ('internal', 'client')",
                        name="ck_epic_notes_visibility"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    epic_id: Mapped[int] = mapped_column(
        ForeignKey("epics.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author: Mapped[str | None] = mapped_column(sa.Text)  # agent slug
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    # ACCESS-7: 'internal' (staff and agents only) or 'client' (also shown to
    # a client who can see the parent). Migration o10notevisibility.
    visibility: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="internal", server_default="internal")
    # L8 (ACCESS-7): the ASSERTED author, unverified; ``author`` is the
    # verified caller under Cognito (storage.authorship). Migration p14.
    author_label: Mapped[str | None] = mapped_column(sa.Text)

    epic: Mapped[Epic] = relationship(back_populates="notes")


# --------------------------------------------------------------------------- #
# Atomic number reservation (collision-proof migration/table/queue numbers)
# --------------------------------------------------------------------------- #
class Counter(Base):
    """Per-(project, namespace) monotonic counter. The composite PK serialises
    concurrent ``INSERT ... ON CONFLICT DO UPDATE`` upserts at the row level so
    two agents can never be handed the same number."""

    __tablename__ = "counters"

    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    namespace: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    current_value: Mapped[int] = mapped_column(default=0, nullable=False)


# Name of the value-collision backstop, exported so callers that need to
# recognise an ``IntegrityError`` raised by IT specifically (``app/services.py``
# retries on this constraint alone) never have to reach into
# ``Reservation.__table_args__`` by position — an ordering that a future
# ``Index``/``CheckConstraint`` inserted ahead of it would silently break.
RESERVATION_VALUE_UQ = "uq_reservation_value"


class Reservation(Base):
    """Audit record of an allocated number. The UNIQUE constraint is a
    belt-and-braces backstop: a duplicate value is physically unstorable."""

    __tablename__ = "reservations"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "namespace", "value", name=RESERVATION_VALUE_UQ
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    namespace: Mapped[str] = mapped_column(sa.Text, nullable=False)
    value: Mapped[int] = mapped_column(nullable=False)
    reserved_by: Mapped[str | None] = mapped_column(sa.Text)
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    note: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)


# --------------------------------------------------------------------------- #
# Lease history (backs atomic claim-next; one active lease per task)
# --------------------------------------------------------------------------- #
class Lease(Base):
    __tablename__ = "leases"
    __table_args__ = (
        Index(
            "uq_one_active_lease",
            "task_id",
            unique=True,
            postgresql_where=sa.text("state = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[LeaseState] = mapped_column(
        sa.Enum(LeaseState, name="lease_state"),
        default=LeaseState.active,
        nullable=False,
    )
    acquired_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    released_at: Mapped[datetime | None] = mapped_column()


# --------------------------------------------------------------------------- #
# Advisory resource leases (LOCK-3) — mutual exclusion over a NAMED resource
# that lives OUTSIDE the server (a deploy wave, a preview env, a worktree, a
# shared file). Orthogonal to ``Lease`` above, which keys on a task the server
# owns; this keys on an arbitrary caller-supplied string.
# --------------------------------------------------------------------------- #
# State vocabulary. Deliberately plain TEXT + a CHECK constraint rather than a
# Postgres ENUM: the stored value is then byte-identical to the string carried on
# the DynamoDB item (parity — same value, same JSON, no enum<->str conversion to
# get wrong), and adding a state later is a data migration, not a type migration.
LOCK_ACTIVE = "active"
LOCK_RELEASED = "released"
LOCK_EXPIRED = "expired"
LOCK_BROKEN = "broken"
LOCK_STATES = (LOCK_ACTIVE, LOCK_RELEASED, LOCK_EXPIRED, LOCK_BROKEN)


class ResourceLock(Base):
    """One advisory lease per ``(project, resource)``, MUTATED IN PLACE.

    Schema Option A1 (``AGENT_MUTEX_DEEPDIVE.md`` §4.8). One row per resource is
    *isomorphic to the DynamoDB single-item conditional write* — one row <-> one
    item, one conditional statement <-> one conditional API call — which is what
    makes backend parity nearly free. Option A2 (append history rows + a partial
    unique index, mirroring ``uq_one_active_lease``) was rejected because its
    steal-on-expiry path needs TWO statements where DynamoDB needs one, and that
    asymmetry is exactly how parity bugs are born. ``pg_advisory_lock`` (Option B)
    was rejected outright: session-scoped (dies with the request under the pooled
    Lambda deployment), no TTL/holder/fence/force-break, and no DynamoDB analogue.

    History is NOT kept here — it belongs in the ``events`` stream (LOCK-7).

    ``expires_at`` is enforced INLINE by the conditional write on every acquire
    (steal-on-expiry), never by a reaper: a wedged holder cannot park a resource,
    and correctness never depends on a sweep having run. ``state`` is therefore
    only ever *hygiene* — readers derive the EFFECTIVE state from
    ``storage.locks.effective_state`` so an un-reaped row and a reaped one look
    identical to callers (and to the other backend).

    **NEVER filter on ``state`` alone** — a long-dead lease sits at ``'active'``
    until something sweeps it, which may be never. Always compare ``expires_at``
    too, or go through ``effective_state``. A partial index or query predicated on
    ``state = 'active'`` (idiomatic elsewhere in this file — see
    ``uq_one_active_lease``) would silently treat expired leases as held. An
    operator reading this table directly sees ``'active'`` on a dead lease until
    something sweeps it — still an open follow-up, not fixed here.
    ``release_lock``'s predicate is NOT one of these `state = 'active'` sites: it
    allows ``state IN ('active', 'expired')`` precisely so a release arriving
    AFTER a sweep has flipped the row still records ``released`` + a real
    ``released_at``, the same outcome as if the sweep had never run (fixed —
    previously the predicate required ``state = 'active'`` and a late release
    against an already-swept row silently became a no-op, losing the release).

    Timestamps are ``TIMESTAMPTZ`` so Postgres round-trips them as *aware* UTC
    datetimes, matching the offset-carrying ISO strings the DynamoDB adapter
    stores. Without this the two backends would serialise the same instant with
    and without an offset — an observable parity divergence.
    """

    __tablename__ = "resource_locks"
    __table_args__ = (
        CheckConstraint(
            "state IN ('active', 'released', 'expired', 'broken')",
            name="ck_resource_lock_state",
        ),
        CheckConstraint("ttl_seconds > 0", name="ck_resource_lock_ttl_positive"),
        Index("ix_resource_locks_project_state", "project_id", "state"),
    )

    # Composite PK == the DynamoDB item key (PK=P#<slug>, SK=LOCK#<resource>).
    # It is what serialises concurrent acquires: ON CONFLICT DO UPDATE re-reads
    # the latest committed row version before evaluating its WHERE, so exactly
    # one of N racing callers can satisfy "free, expired, or mine".
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    resource: Mapped[str] = mapped_column(sa.Text, primary_key=True)

    # Server-derived identity of the holder. NEVER read from a request body —
    # the blueprint (LOCK-4) must supply current_identity(); a client-supplied
    # holder would let any writer renew or release anybody else's lease.
    holder: Mapped[str] = mapped_column(sa.Text, nullable=False)
    # Monotonic fencing token from the atomic counter (namespace ``lock-fence``).
    fence: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(
        sa.Text, default=LOCK_ACTIVE, nullable=False
    )
    acquired_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    released_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    ttl_seconds: Mapped[int] = mapped_column(nullable=False)
    note: Mapped[str | None] = mapped_column(sa.Text)


class UserProjectFolders(Base):
    """One per-principal project-folder layout (``/me/project-folders``).

    Per-USER preference data, not project data: keyed on the server-verified
    caller ``principal_sub`` (the same identity key ``project_members`` uses), with
    NO foreign key to ``projects`` -- the layout names projects by ``slug`` inside
    ``layout`` and is filtered against the caller's CURRENT visible-project set at
    read time, so a deleted project or a revoked membership simply stops appearing
    (nothing here can reveal a project the caller can no longer see).

    One row per principal, replaced whole: ``layout`` is the full JSON folder list
    and ``version`` the optimistic-lock counter (``If-Match: "v<n>"``). The
    DynamoDB twin is ONE item ``PK=PRINCIPAL#<sub>, SK=PROJECT_FOLDERS`` written by
    one conditional ``PutItem`` -- one row <-> one item, so there is no multi-item
    write to keep atomic. A principal with no row is version 0."""

    __tablename__ = "user_project_folders"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_user_project_folders_version"),
    )

    principal_sub: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    layout: Mapped[list] = mapped_column(JSONB, nullable=False)
    version: Mapped[int] = mapped_column(nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, default=utcnow
    )


# --------------------------------------------------------------------------- #
# Append-only log (replaces AGENT_LOG.md) and decision records (DECISIONS.md)
# --------------------------------------------------------------------------- #
class Event(Base):
    """Append-only event stream. The API never exposes update/delete; history is
    immutable. Auto-emitted on claim/complete/reserve, plus free-form notes."""

    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_project_time", "project_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    agent: Mapped[str | None] = mapped_column(sa.Text)
    # L8 (ACCESS-7): the VERIFIED caller's Cognito sub; ``agent`` stays the
    # asserted value (storage.authorship). Migration p14.
    agent_sub: Mapped[str | None] = mapped_column(sa.Text)
    event_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    message: Mapped[str | None] = mapped_column(sa.Text)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)

    # Uni-directional link used only to derive the task's stable ``public_id``
    # for the event DTO (the cross-backend task pointer). ``task_id`` may be
    # NULL (ON DELETE SET NULL) or reference no task at all.
    task: Mapped["Task | None"] = relationship(foreign_keys=[task_id])


class Change(Base):
    """Append-only per-project change-log (UI-DELTA). Every UI-relevant mutation
    emits one entry inside the SAME transaction as the mutation, so the entity
    write and its change entry are all-or-nothing (no silent feed gap).

    ``seq`` is a per-project monotonic cursor allocated by the atomic ``counters``
    upsert under namespace ``changelog`` (never read-max-plus-one), so the two
    storage backends share identical integer cursor semantics. ``snapshot`` carries
    the entity's current (lean) DTO for ``op=upsert`` and is NULL for ``op=delete``
    (a tombstone the UI uses to evict). The entity pointer is the stable, cross-
    backend ``public_id``."""

    __tablename__ = "changes"
    __table_args__ = (
        UniqueConstraint("project_id", "seq", name="uq_change_project_seq"),
        Index("ix_changes_project_seq", "project_id", "seq"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    entity_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    entity_pubid: Mapped[str] = mapped_column(sa.Text, nullable=False)
    op: Mapped[str] = mapped_column(sa.Text, nullable=False)  # upsert | delete
    version: Mapped[int | None] = mapped_column(sa.Integer)
    occurred_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    snapshot: Mapped[dict | None] = mapped_column(JSONB)


#: Every path that can close a status interval (STATUSLOG; BOARDS_DEEPDIVE.md §4).
#: ``backfill_approx`` is reserved for an optional later rebuild from the change
#: log. The Postgres CHECK below and the DynamoDB writer both validate against
#: this one tuple, so the two backends accept exactly the same values. ADDING A
#: SOURCE NEEDS A NEW MIGRATION: the migration carries its own copy of this tuple
#: (migrations must not import models) and the deployed CHECK only changes there.
STATUS_INTERVAL_SOURCES = (
    "create", "patch", "set_status", "claim", "reclaim", "complete",
    "release", "supersede", "import", "delete", "backfill_approx",
)


class StatusInterval(Base):
    """One CLOSED status interval of a task (STATUSLOG-1): the task was in
    ``status`` from ``entered_at`` until ``left_at``, when it moved to
    ``to_status`` (NULL when the interval was closed by deleting the task).

    Append-only, and written in the SAME transaction as the status change from
    STATUSLOG-2 on; this task lands only the schema. The OPEN interval is not a
    row: it is ``tasks.status_entered_at`` + ``tasks.status``.

    The task pointer is the stable cross-backend ``task_public_id``, so history
    survives the task's deletion (``task_id`` is then SET NULL). ``epic_key`` is
    recorded AS OF the transition (no FK), the same value the DynamoDB item
    carries. ``actor_sub`` is the server-verified caller (or NULL);
    ``actor_label`` is a display label only, never an identity.

    ``task_version`` is the task's version BEFORE the transition (the
    ``If-Match`` the change was guarded by), so it is unique per transition --
    including a delete, which does not bump the version. ``UNIQUE(task_id,
    task_version)`` is the duplicate-interval backstop; NULLs are distinct in
    Postgres, so the kept history of a deleted (or deleted-then-re-imported) task
    never collides. DynamoDB has NO equivalent backstop: claim/reclaim are
    version-pinned (BOARDS-PRE-2) and ``delete_task`` is version-conditioned
    (STATUSLOG-7), but import stays a last-write-wins batch by decision (it
    resets the status clock instead of writing an interval; DECISIONS.md
    STATUSLOG-7). So STATUSLOG-2 MUST condition every
    interval-bearing DynamoDB task write on ``#v = :pre`` (``:pre`` = the
    version recorded on the interval) in the same TransactWriteItems -- not a
    per-(pubid, version) guard item, which would wrongly block a delete +
    re-import that Postgres allows. And the Postgres supersede path MUST bump
    the destination's version under ``FOR UPDATE`` (DynamoDB already does), or
    the superseded task's next transition hits this UNIQUE as a 500.
    DynamoDB twin: ``PK=P#<slug>, SK=STINT#<left_at>#<task_pubid>#<ver>`` (a
    date-range report is one bounded SK range read), plus GSI1
    ``P#<slug>#STTASK#<task_pubid>`` / ``<entered_at>#<ver>`` for per-task history.
    The two indexes below are the Postgres equivalents of those two reads."""

    __tablename__ = "status_intervals"
    __table_args__ = (
        Index("ix_status_intervals_project_left", "project_id", "left_at"),
        Index("ix_status_intervals_task_entered",
              "project_id", "task_public_id", "entered_at"),
        # Duplicate-interval backstop; leading ``task_id`` also backs the
        # ON DELETE SET NULL from ``tasks`` (no seq scan per delete).
        UniqueConstraint("task_id", "task_version",
                         name="uq_status_intervals_task_version"),
        CheckConstraint("left_at >= entered_at",
                        name="ck_status_intervals_order"),
        CheckConstraint(
            "source IN (" + ", ".join(f"'{s}'" for s in STATUS_INTERVAL_SOURCES) + ")",
            name="ck_status_intervals_source",
        ),
        CheckConstraint("task_version >= 1",
                        name="ck_status_intervals_task_version"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    task_public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), nullable=False
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    epic_key: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[TaskStatus] = mapped_column(
        sa.Enum(TaskStatus, name="task_status"), nullable=False
    )
    entered_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    left_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    to_status: Mapped[TaskStatus | None] = mapped_column(
        sa.Enum(TaskStatus, name="task_status")
    )
    actor_sub: Mapped[str | None] = mapped_column(sa.Text)
    actor_label: Mapped[str | None] = mapped_column(sa.Text)
    source: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_version: Mapped[int] = mapped_column(nullable=False)


class DeletedTask(Base):
    """What a DELETED task was attributed to when it died (task faffc225).

    Time entries and status intervals outlive their task (both are keyed on
    the stable ``task_public_id``), but the task's own client override, and
    for tracked time its epic, went with the row. So ``delete_task`` writes
    this one row in its transaction: the task's ``epic_key`` (pinned to its
    own project, as the live read pins it) and RAW client override as they
    stood at the delete, i.e. exactly what a report read one instant earlier
    would have used. Reports (``report_tuples`` step 6) read it for a task
    that has no live row, so a deleted task's time keeps the cascade
    ``task ?? epic ?? project`` instead of falling back to the project.

    ``client_id`` references ``clients`` (never hard-deleted) and NOT
    ``project_clients``: this is history, not an override, so it neither
    blocks ``detach_client`` nor is cleared by it. Consumers resolve it against
    the live attachments, as they must every raw override
    (``ReportTupleDTO``). One row per ``(project, task_public_id)``: a task
    re-imported under its old id and deleted again overwrites it; a live task
    always wins over it. No snapshot of the epic's client: the report reads
    the epic's CURRENT override, as it does for a live task. Removed with the
    project (CASCADE). DynamoDB twin: ``PK=P#<slug>, SK=TGONE#<task_pubid>``
    (``keys.task_gone_sk``), written in the delete's TransactWriteItems."""

    __tablename__ = "deleted_tasks"
    __table_args__ = (
        UniqueConstraint("project_id", "task_public_id",
                         name="uq_deleted_tasks_project_task"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    task_public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), nullable=False
    )
    epic_key: Mapped[str | None] = mapped_column(sa.Text)
    client_id: Mapped[int | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT")
    )
    deleted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )


MILESTONE_STATES = ("open", "closed")
#: The milestone/sprint key shape (``app/storage/milestones.py:KEY_RE``).
MILESTONE_KEY_RE = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


class Milestone(Base):
    """A per-project milestone (SPRINT-2; ``SPRINTS_DEEPDIVE.md`` §4.1): the
    target a sprint (SPRINT-3) aims at, e.g. "Client X brand refresh v1".

    ``key`` is unique per project and immutable; ``version`` is the ETag (every
    update bumps it, ``If-Match`` mismatch is 412). No delete: a milestone is
    closed instead; the project's delete takes it (CASCADE). Shared rules live
    in ``app/storage/milestones.py``; the CHECKs below are backstops only (the
    storage layer validates on BOTH backends, and DynamoDB has no CHECK).
    DynamoDB twin: ``PK=P#<slug>, SK=MILESTONE#<key>`` (``keys.milestone_sk``)."""

    __tablename__ = "milestones"
    __table_args__ = (
        UniqueConstraint("project_id", "key", name="uq_milestones_project_key"),
        CheckConstraint(f"key ~ '{MILESTONE_KEY_RE}'", name="ck_milestones_key"),
        CheckConstraint("state IN ('open', 'closed')", name="ck_milestones_state"),
        CheckConstraint("version >= 1", name="ck_milestones_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    due_date: Mapped[date | None] = mapped_column(sa.Date)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False, default="open",
                                       server_default="open")
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1,
                                         server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    created_by_sub: Mapped[str | None] = mapped_column(sa.Text)
    created_by_label: Mapped[str | None] = mapped_column(sa.Text)


SPRINT_STATES = ("planned", "active", "closing", "closed", "cancelled")
SPRINT_KINDS = ("iteration", "backlog")


class Sprint(Base):
    """A per-project iteration (SPRINT-3; ``SPRINTS_DEEPDIVE.md`` §4.2/§4.3/§4.6).

    ``kind='iteration'`` targets exactly ONE milestone and has dates;
    ``kind='backlog'`` is the single lazily created ``key='backlog'`` sprint of
    the project (no milestone, no dates, state ``active``, never closed). Shared
    rules: ``app/storage/sprints.py``. The partial unique indexes are the
    guarantees: at most one ``active``/``closing`` iteration per project (H-S4)
    and at most one backlog. ``milestone_id`` has no ON DELETE: milestones are
    never deleted except with their project, which CASCADEs both. DynamoDB twin:
    ``PK=P#<slug>, SK=SPRINT#<key>`` plus the ``SPACTIVE`` guard item."""

    __tablename__ = "sprints"
    __table_args__ = (
        UniqueConstraint("project_id", "key", name="uq_sprints_project_key"),
        CheckConstraint(f"key ~ '{MILESTONE_KEY_RE}'", name="ck_sprints_key"),
        CheckConstraint("state IN ('planned', 'active', 'closing', 'closed', 'cancelled')",
                        name="ck_sprints_state"),
        CheckConstraint("kind IN ('iteration', 'backlog')", name="ck_sprints_kind"),
        CheckConstraint("(kind = 'backlog') = (key = 'backlog')", name="ck_sprints_backlog_key"),
        CheckConstraint(
            "kind = 'backlog' OR (milestone_id IS NOT NULL AND start_date IS NOT NULL "
            "AND end_date IS NOT NULL AND end_date >= start_date)",
            name="ck_sprints_iteration_fields"),
        CheckConstraint(
            "kind = 'iteration' OR (milestone_id IS NULL AND start_date IS NULL "
            "AND end_date IS NULL AND state = 'active')",
            name="ck_sprints_backlog_fields"),
        CheckConstraint("version >= 1", name="ck_sprints_version"),
        Index("uq_sprints_one_active", "project_id", unique=True,
              postgresql_where=sa.text("kind = 'iteration' AND state IN ('active', 'closing')")),
        Index("uq_sprints_one_backlog", "project_id", unique=True,
              postgresql_where=sa.text("kind = 'backlog'")),
        Index("ix_sprints_milestone", "milestone_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    goal: Mapped[str | None] = mapped_column(sa.Text)
    start_date: Mapped[date | None] = mapped_column(sa.Date)
    end_date: Mapped[date | None] = mapped_column(sa.Date)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False, default="planned",
                                       server_default="planned")
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False, default="iteration",
                                      server_default="iteration")
    milestone_id: Mapped[int | None] = mapped_column(ForeignKey("milestones.id"))
    carry_over_to: Mapped[str | None] = mapped_column(sa.Text)
    closed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1,
                                         server_default="1")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    created_by_sub: Mapped[str | None] = mapped_column(sa.Text)
    created_by_label: Mapped[str | None] = mapped_column(sa.Text)


SPRINT_MEMBERSHIP_ENTITY_TYPES = ("task", "epic")
SPRINT_LEFT_REASONS = ("moved", "carried_over", "sprint_cancelled", "removed",
                       "deleted", "backfill")


class SprintMembership(Base):
    """One CLOSED sprint-membership interval (SPRINT-5; ``SPRINTS_DEEPDIVE.md``
    §4.4): a task or epic was in ``sprint_key`` from ``joined_at`` until
    ``left_at``. Append-only: written in the SAME transaction as the move that
    closes it; nothing updates or deletes a row except the project's delete
    (CASCADE). The open interval is not a row (``tasks.sprint_id`` +
    ``sprint_entered_at``). ``entity_pubid`` is the stable pointer and has no FK,
    so history outlives a deleted task or epic; ``sprint_id`` CASCADEs with the
    sprint (sprints are only deleted with their project). Shared rules:
    ``app/storage/sprint_membership.py``. ``entity_version`` (tasks only) is the
    version BEFORE the move. There is deliberately no (pubid, version) UNIQUE:
    a deleted task can be re-imported under the same public_id with its version
    restarted, and the version-guarded move is what makes each interval single
    (as on DynamoDB, whose ``SPHIST#`` SK carries a random uid)."""

    __tablename__ = "sprint_memberships"
    __table_args__ = (
        Index("ix_sprint_memberships_entity",
              "project_id", "entity_type", "entity_pubid", "joined_at"),
        Index("ix_sprint_memberships_sprint_left", "sprint_id", "left_at"),
        CheckConstraint("entity_type IN ('task', 'epic')",
                        name="ck_sprint_memberships_entity_type"),
        CheckConstraint(
            "left_reason IN (" + ", ".join(f"'{r}'" for r in SPRINT_LEFT_REASONS) + ")",
            name="ck_sprint_memberships_left_reason"),
        CheckConstraint("left_at >= joined_at", name="ck_sprint_memberships_order"),
        CheckConstraint("(entity_type = 'task') = (entity_version IS NOT NULL)",
                        name="ck_sprint_memberships_version"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    entity_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    entity_pubid: Mapped[str] = mapped_column(PGUUID(as_uuid=False), nullable=False)
    entity_key: Mapped[str | None] = mapped_column(sa.Text)
    sprint_id: Mapped[int] = mapped_column(
        ForeignKey("sprints.id", ondelete="CASCADE"), nullable=False)
    sprint_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    joined_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    left_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    left_reason: Mapped[str] = mapped_column(sa.Text, nullable=False)
    to_sprint_key: Mapped[str | None] = mapped_column(sa.Text)
    actor_sub: Mapped[str | None] = mapped_column(sa.Text)
    actor_label: Mapped[str | None] = mapped_column(sa.Text)
    entity_version: Mapped[int | None] = mapped_column(sa.Integer)


class EpicSprint(Base):
    """One CURRENT sprint of an epic (SPRINT-6; ``SPRINTS_DEEPDIVE.md`` §4.4,
    L1): an epic is in a SET of sprints. Rows are inserted and deleted only by
    the idempotent add/remove calls (epics carry no version, so a PATCHed list
    would lose updates); leaving writes a closed ``sprint_memberships`` row in
    the same transaction. Both FKs CASCADE (the epic's ORM delete in
    ``delete_project``, and the project's). DynamoDB twin: the ``sprint_keys``
    string set on the epic item plus a ``SPITEM#<sprint>#E#<epic_pubid>``
    pointer."""

    __tablename__ = "epic_sprints"
    __table_args__ = (
        Index("ix_epic_sprints_sprint", "sprint_id"),
    )

    epic_id: Mapped[int] = mapped_column(
        ForeignKey("epics.id", ondelete="CASCADE"), primary_key=True)
    sprint_id: Mapped[int] = mapped_column(
        ForeignKey("sprints.id", ondelete="CASCADE"), primary_key=True)
    joined_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class Client(Base):
    """A client of the studio (CLIENT-1; ``BOARDS_DEEPDIVE.md`` §5 and §10).

    A first-class entity rather than free text, so rates have a stable key,
    client users can be linked to it (``client_members``, ACCESS-5) and a rename
    never breaks a reference. Clients span projects, so this table has no
    ``project_id``; a project uses a client through ``ProjectClient``.

    ``currency`` is the client's single ISO 4217 code (H6): every rate and
    amount for the client is in it. ``portal_settings`` is LEGACY (task
    18b3aaaf): what the client may see is now per (client, project) pair, on
    ``ProjectClient.portal_settings``. Migration ``v24portalpp`` copied this value
    onto every attachment; since then nothing reads or writes it here (the
    DynamoDB twin still reads it, frozen, for an attachment item written before
    the change). Kept for the rollback image, which reads it. ``archived_at`` set = archived. Clients
    are archived, never hard-deleted: ``project_clients.client_id`` is
    ``ON DELETE RESTRICT``.

    Schema only: nothing reads or writes this table until CLIENT-2. The DynamoDB
    twin is ``PK=CLIENT#<public_id>, SK=META`` with ``GSI5PK=CLIENTS`` (see
    ``app/storage/keys.py``)."""

    __tablename__ = "clients"
    __table_args__ = (
        # Backstops only: the storage layer validates both on BOTH backends
        # (DynamoDB has no CHECK), so these should never fire.
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_clients_currency"),
        CheckConstraint(
            "portal_settings IS NULL OR jsonb_typeof(portal_settings) = 'object'",
            name="ck_clients_portal_settings_object",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    currency: Mapped[str] = mapped_column(sa.Text, nullable=False)
    portal_settings: Mapped[dict | None] = mapped_column(JSONB)
    archived_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class ProjectClient(Base):
    """A client attached to a project (CLIENT-1). Only attached clients can be
    set as an override on the project or on its epics and tasks; the composite
    FKs ``(project_id, client_id)`` on ``projects``/``epics``/``tasks`` enforce it.

    THE CASCADE. ``client_id`` on a project, epic or task is a nullable override,
    NULL meaning inherit. The effective client of a task is
    ``task.client_id ?? epic.client_id ?? project.client_id``, computed on read
    and never stored (CLIENT-4). Because every override must be attached, a task
    whose effective client is X is always in a project X is attached to. That is
    what bounds "all work for client X" to X's attached projects. It also relies
    on a task's epic being in the task's own project. ``tasks.epic_id`` is a plain
    FK, so the schema does not enforce that: every write path resolves the epic by
    ``(project_id, key)``, and CLIENT-4 must compute the epic hop with an explicit
    ``epic.project_id = task.project_id``.

    Detaching a client that the project, or any of its epics or tasks, still
    references fails on the FKs (ON DELETE RESTRICT). Deleting the project
    cascades its attachments together with the referencing rows, and is not
    blocked (``test_postgres_project_delete_cascades_through_referenced_attachment``).

    DynamoDB twin: ``PK=P#<slug>, SK=PCLIENT#<client_public_id>`` (the item also
    stores the project's ``public_id``, see ``keys.gsi5_client_projects_pk``), plus
    the reverse key ``GSI5PK=CLIENT#<client_public_id>#PROJECTS``, ``GSI5SK=<slug>``.
    ``ix_project_clients_client`` is the Postgres equivalent of that reverse read."""

    __tablename__ = "project_clients"
    __table_args__ = (
        Index("ix_project_clients_client", "client_id"),
        # Backstop only: the storage layer validates (DynamoDB has no CHECK).
        CheckConstraint(
            "portal_settings IS NULL OR jsonb_typeof(portal_settings) = 'object'",
            name="ck_project_clients_portal_settings_object",
        ),
    )

    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, nullable=False
    )
    #: What the client may see of THIS project (H3, task 18b3aaaf): per (client,
    #: project) pair. NULL means the defaults, which show NOTHING of time or
    #: money, so a new attachment starts hidden. Readers must fail closed PER
    #: KEY too: a missing key, or a value that is not exactly ``true``, means
    #: hidden. Written only by ``set_client_portal_settings``, audited on this
    #: project. DynamoDB twin: the ``portal_settings`` map on the ``PCLIENT#``
    #: item (``clients.PCLIENT_SETTINGS_ATTR``).
    portal_settings: Mapped[dict | None] = mapped_column(JSONB)


class ClientMember(Base):
    """A client USER linked to a Client (ACCESS-5; ``BOARDS_DEEPDIVE.md`` §6.2, §10).

    ``principal_sub`` is the verified Cognito ``sub`` of a principal in the
    ``spec-clients`` group (``AUTH_GROUP_CLIENT``). It is the primary key, so a
    principal belongs to AT MOST ONE client. A client principal's project
    visibility comes only from this link plus ``project_clients``, never from a
    project membership (``helpers.client_can_see_project``), and only while the
    client is not archived.

    ``client_id`` is ON DELETE RESTRICT: clients are archived, never hard-deleted.
    DynamoDB twin: ``PK=PRINCIPAL#<sub>, SK=CLIENTOF`` (the authoritative lookup)
    plus ``PK=CLIENT#<id>, SK=CMEMBER#<sub>`` (the per-client listing), written
    together in one ``TransactWriteItems``."""

    __tablename__ = "client_members"
    __table_args__ = (
        Index("ix_client_members_client", "client_id"),
        CheckConstraint("principal_sub <> '' AND strpos(principal_sub, '#') = 0 "
                        "AND char_length(principal_sub) <= 256",
                        name="ck_client_members_principal"),
    )

    principal_sub: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, nullable=False
    )


#: How an entry's current bounds were set (TIME-2; ``BOARDS_DEEPDIVE.md`` §7.1):
#: ``manual`` = started by the person, ``auto`` = started by a status change
#: (H10), ``edit`` = created or edited by hand, ``cap`` = closed by the
#: forgotten-timer cap (``TIMER_MAX_HOURS``, H10).
TIME_ENTRY_SOURCES = ("manual", "auto", "edit", "cap")


class TimeEntry(Base):
    """One span of a person's time on a task (TIME-2; ``BOARDS_DEEPDIVE.md`` §7).

    ``ended_at`` NULL means the timer is RUNNING. ``uq_one_running_timer`` lets
    each principal have at most ONE running entry across the whole deployment
    (H9: not per project, so nobody bills two tasks at once). That index IS the
    Postgres lock: the entry row and the "running" fact are the same row, so
    they cannot disagree. DynamoDB has no partial unique index; there the same
    rule is a sentinel item, ``PK=PRINCIPAL#<sub>, SK=TIMER``, written in the
    same TransactWriteItems as the entry (see ``app/storage/keys.py``).

    ``principal_sub`` is the server-verified Cognito ``sub`` (a request-body
    principal only when auth is off), never an agent's ``owner`` slug: agents
    never start timers (H10). ``principal_label`` is a display label only.

    The task pointer is the stable ``task_public_id``, so reports outlive a
    deleted task (``task_id`` is then SET NULL). Deleting the PROJECT removes its
    entries, including a running one, which frees the principal's slot.

    ``invoiced_at`` set means the entry is LOCKED (decision Q2): every edit and
    delete of it is refused. A running entry cannot be invoiced. Nothing sets it
    until the invoicing work exists. ``version`` is the If-Match ETag.

    Times are TIMESTAMPTZ and come from the server clock only. Per-person time is
    money-adjacent (H1, ACCESS-11): it is served only behind
    ``require_project_billing`` / ``caller_has_project_billing``.

    Schema only: nothing reads or writes this table until TIME-3."""

    __tablename__ = "time_entries"
    __table_args__ = (
        # H9: at most one running timer per principal, deployment-wide (the
        # same pattern as ``uq_one_active_lease``).
        Index("uq_one_running_timer", "principal_sub", unique=True,
              postgresql_where=sa.text("ended_at IS NULL")),
        # Backs the ON DELETE SET NULL from ``tasks`` and "running timers on
        # task X" (the DynamoDB ``TRUN#`` item's twin) inside a status change.
        Index("ix_time_entries_task_started", "task_id", "started_at"),
        # Entries by task, by the stable pubid (GSI1 ``#TTASK#``); survives
        # the task's deletion, like ``ix_status_intervals_task_entered``.
        Index("ix_time_entries_task_pubid_started",
              "project_id", "task_public_id", "started_at"),
        # Entries by person: across projects ("My time"), and per project
        # (GSI2 ``#TUSER#``) with a ``project_id`` filter. Then by date (GSI4
        # ``#FEED#TE``).
        Index("ix_time_entries_principal_started", "principal_sub", "started_at"),
        Index("ix_time_entries_project_started", "project_id", "started_at"),
        CheckConstraint("ended_at >= started_at", name="ck_time_entries_order"),
        CheckConstraint(
            "source IN (" + ", ".join(f"'{s}'" for s in TIME_ENTRY_SOURCES) + ")",
            name="ck_time_entries_source",
        ),
        # Q2: only a finished entry can be invoiced (and so locked).
        CheckConstraint("invoiced_at IS NULL OR ended_at IS NOT NULL",
                        name="ck_time_entries_invoiced_closed"),
        # The same rule as ``keys.require_principal_sub`` on DynamoDB: a
        # principal is non-empty and has no ``#``, so it can never forge a
        # neighbouring key segment there.
        CheckConstraint("principal_sub <> '' AND strpos(principal_sub, '#') = 0 "
                        "AND char_length(principal_sub) <= 256",
                        name="ck_time_entries_principal"),
        CheckConstraint("version >= 1", name="ck_time_entries_version"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    task_public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), nullable=False
    )
    principal_sub: Mapped[str] = mapped_column(sa.Text, nullable=False)
    principal_label: Mapped[str | None] = mapped_column(sa.Text)
    started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    source: Mapped[str] = mapped_column(sa.Text, nullable=False)
    note: Mapped[str | None] = mapped_column(sa.Text)
    invoiced_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    version: Mapped[int] = mapped_column(default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


#: What an audit entry can be about (ACCESS-2). BILLING-2 writes ``rate``;
#: time-entry edits write ``time_entry``; PORTAL-3 (migration 18) adds ``client``:
#: a change of a client's portal settings (the H3 opt-in), project-scoped; TELEM
#: (migration 21, task 7e71f6fa) adds ``model_price``: a global model price added
#: through a project. Extend this tuple (and the CHECK, by a
#: migration) for a new audited entity.
AUDIT_ENTITY_TYPES = ("rate", "time_entry", "client", "model_price")
#: What happened to the entity. ``create`` carries only ``after``, ``delete``
#: only ``before``, ``update`` both (``ck_audit_log_snapshots``).
AUDIT_ACTIONS = ("create", "update", "delete")
#: A canonical lowercase uuid: the only accepted ``audit_log.entity_id``.
AUDIT_ENTITY_ID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

#: Postgres backstop for "append-only" (ACCESS-2). A row-level UPDATE or DELETE
#: on ``audit_log`` raises, EXCEPT the ``ON DELETE CASCADE`` from deleting the
#: entry's PROJECT: a DELETE fired by another trigger (the RI trigger runs it at
#: depth 2) whose parent project row is already gone (the cascade runs after the
#: parent delete, so the row is invisible to it). Both are required, so a future
#: trigger that deletes audit rows of a LIVE project, or any client-scope row,
#: is still refused. ``projects`` is schema-qualified and ``search_path`` pinned
#: (``pg_temp`` last), so a session's temporary ``projects`` table cannot shadow
#: it and fake "parent gone" (security re-verify P3). TRUNCATE fires no row trigger (the test suite's per-test
#: wipe relies on that). This guards against an application bug, not against a
#: database owner, who can disable triggers.
AUDIT_APPEND_ONLY_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1
       AND OLD.project_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM public.projects WHERE id = OLD.project_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_log is append-only'
        USING ERRCODE = 'check_violation';
END;
$$
"""
AUDIT_APPEND_ONLY_TRIGGER_SQL = (
    "CREATE TRIGGER trg_audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log "
    "FOR EACH ROW EXECUTE FUNCTION audit_log_append_only()"
)


class AuditLog(Base):
    """One append-only audit entry (ACCESS-2; ``BOARDS_DEEPDIVE.md`` §8.1, §10;
    decision H6: every rate change is audited).

    Written ONLY inside the transaction of the change it records (the adapter
    helpers ``_audit_add``/``_audit_put``; the rules are
    ``app/storage/audit.py``), so a change and its entry commit or roll back
    together. Nothing updates or deletes a row: there is no such method, and the
    ``trg_audit_log_append_only`` trigger refuses a row UPDATE or a direct
    DELETE. Deleting the PROJECT removes its entries (CASCADE), as DynamoDB's
    ``delete_project`` removes the partition; a client is never hard-deleted,
    so ``client_id`` is RESTRICT.

    An entry belongs to exactly one scope: a project (``project_id``) or, for
    client-scope rates, a client (``client_id``). ``actor_sub`` is the VERIFIED
    Cognito ``sub`` (never a display name or a body field); ``before``/``after``
    are JSON-object snapshots of allow-listed fields, never floats, never a
    credential or an email address. ``at`` is the server clock.

    Read by entity only, and only behind the billing guard
    (``require_project_billing``): audit rows are money data (H1, ACCESS-11).

    DynamoDB twin: ``PK=P#<slug>`` (or ``CLIENT#<id>``),
    ``SK=AUDIT#<entity_type>#<entity_id>#<at>#<public_id>`` -- one entity's
    history is one ``begins_with`` range read on the base partition, in the same
    ``(at, public_id)`` order the two indexes below give Postgres."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_project_entity", "project_id", "entity_type",
              "entity_id", "at"),
        Index("ix_audit_log_client_entity", "client_id", "entity_type",
              "entity_id", "at"),
        CheckConstraint("num_nonnulls(project_id, client_id) = 1",
                        name="ck_audit_log_one_scope"),
        CheckConstraint(
            "entity_type IN (" + ", ".join(f"'{s}'" for s in AUDIT_ENTITY_TYPES) + ")",
            name="ck_audit_log_entity_type",
        ),
        CheckConstraint(
            "action IN (" + ", ".join(f"'{s}'" for s in AUDIT_ACTIONS) + ")",
            name="ck_audit_log_action",
        ),
        CheckConstraint(
            "(before IS NULL) = (action = 'create') "
            "AND (after IS NULL) = (action = 'delete')",
            name="ck_audit_log_snapshots",
        ),
        CheckConstraint(
            "(before IS NULL OR jsonb_typeof(before) = 'object') "
            "AND (after IS NULL OR jsonb_typeof(after) = 'object')",
            name="ck_audit_log_snapshot_objects",
        ),
        CheckConstraint("actor_sub <> '' AND strpos(actor_sub, '#') = 0 "
                        "AND char_length(actor_sub) <= 256",
                        name="ck_audit_log_actor"),
        # The DynamoDB key layer requires a canonical uuid; so does this.
        CheckConstraint(f"entity_id ~ '{AUDIT_ENTITY_ID_RE}'",
                        name="ck_audit_log_entity_id"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE")
    )
    client_id: Mapped[int | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT")
    )
    entity_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    action: Mapped[str] = mapped_column(sa.Text, nullable=False)
    actor_sub: Mapped[str] = mapped_column(sa.Text, nullable=False)
    before: Mapped[dict | None] = mapped_column(JSONB)
    after: Mapped[dict | None] = mapped_column(JSONB)
    at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


sa.event.listen(AuditLog.__table__, "after_create",
                sa.DDL(AUDIT_APPEND_ONLY_FUNCTION_SQL).execute_if(dialect="postgresql"))
sa.event.listen(AuditLog.__table__, "after_create",
                sa.DDL(AUDIT_APPEND_ONLY_TRIGGER_SQL).execute_if(dialect="postgresql"))


#: BILLING-2: what a rate can be set on (H7 cascade, least to most specific).
RATE_SCOPE_TYPES = ("client", "project", "epic", "task")
#: BILLING-2 (H7, H8): the rate kinds. ``status:<s>`` prices time in status
#: ``s``; ``agent`` prices agent run time. Both are off (0) unless a rate is set.
RATE_KINDS = ("tracked", "agent", *(f"status:{s.value}" for s in TaskStatus))

#: Postgres backstop for "rates are insert-only" (BILLING-2), the same rule as
#: ``audit_log``'s: a row UPDATE, or a DELETE other than the ``ON DELETE
#: CASCADE`` from deleting the rate's PROJECT, raises. Client-scope rows are
#: never deleted (clients are never hard-deleted, ``client_id`` RESTRICT).
RATES_APPEND_ONLY_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION rates_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1
       AND OLD.project_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM public.projects WHERE id = OLD.project_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'rates are append-only'
        USING ERRCODE = 'check_violation';
END;
$$
"""
RATES_APPEND_ONLY_TRIGGER_SQL = (
    "CREATE TRIGGER trg_rates_append_only BEFORE UPDATE OR DELETE ON rates "
    "FOR EACH ROW EXECUTE FUNCTION rates_append_only()"
)


class Rate(Base):
    """One effective-dated billing rate (BILLING-2; ``BOARDS_DEEPDIVE.md`` §8.1;
    decisions H6, H7, H8). INSERT-ONLY: a change is a new row, so the history
    is kept, and every row has exactly one ``audit_log`` entry (entity
    ``rate``, entity id = the rate's ``public_id``, action ``create``) written
    in the same transaction. Shared rules: ``app/storage/rates.py``.

    ``scope_type``/``scope_id`` name what the rate is set on: a client (its
    ``public_id``; the row has ``client_id`` and no ``project_id``), or the
    project, an epic or a task (their ``public_id``; the row has
    ``project_id``). ``scope_id`` is a plain uuid, not an FK: a rate outlives a
    deleted epic or task exactly as on DynamoDB, and a rate of a deleted
    project goes with it (CASCADE, like the DynamoDB partition). The rate in
    force for a scope and kind at time T is the row with the newest
    ``effective_from <= T``, ties broken by the newest ``(created_at,
    public_id)``; the most specific scope that has one wins (task -> epic ->
    project -> client). No row means 0 (H7/H8: ``status:<s>`` and ``agent``
    are off by default).

    Money (H1, ACCESS-11): read only behind the billing guard. ``currency`` is
    the scope's effective client's currency at WRITE time; a later override or
    currency change does not rewrite it, so pricing must re-check it.

    DynamoDB twin: ``PK=P#<slug>`` (or ``CLIENT#<id>``), ``SK=RATE#<scope_type>
    #<scope_id>#<rate_kind>#<effective_from>#<created_at>#<public_id>``."""

    __tablename__ = "rates"
    __table_args__ = (
        Index("ix_rates_project_scope", "project_id", "scope_type", "scope_id",
              "rate_kind", "effective_from"),
        Index("ix_rates_client_scope", "client_id", "scope_type", "scope_id",
              "rate_kind", "effective_from"),
        # Backstops only: the storage layer validates all of these on BOTH
        # backends (DynamoDB has no CHECK), so they should never fire.
        CheckConstraint("num_nonnulls(project_id, client_id) = 1",
                        name="ck_rates_one_owner"),
        CheckConstraint("(scope_type = 'client') = (client_id IS NOT NULL)",
                        name="ck_rates_client_scope"),
        CheckConstraint(
            "scope_type IN (" + ", ".join(f"'{s}'" for s in RATE_SCOPE_TYPES) + ")",
            name="ck_rates_scope_type",
        ),
        CheckConstraint(f"scope_id ~ '{AUDIT_ENTITY_ID_RE}'", name="ck_rates_scope_id"),
        CheckConstraint(
            "rate_kind IN (" + ", ".join(f"'{s}'" for s in RATE_KINDS) + ")",
            name="ck_rates_kind",
        ),
        CheckConstraint("amount_minor_per_hour >= 0", name="ck_rates_amount"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_rates_currency"),
        CheckConstraint(f"created_by_sub ~ '{AUDIT_ENTITY_ID_RE}'",
                        name="ck_rates_created_by"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE")
    )
    client_id: Mapped[int | None] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT")
    )
    scope_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    scope_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    rate_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    amount_minor_per_hour: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(sa.Text, nullable=False)
    effective_from: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True),
                                                     nullable=False)
    created_by_sub: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True),
                                                 nullable=False)


sa.event.listen(Rate.__table__, "after_create",
                sa.DDL(RATES_APPEND_ONLY_FUNCTION_SQL).execute_if(dialect="postgresql"))
sa.event.listen(Rate.__table__, "after_create",
                sa.DDL(RATES_APPEND_ONLY_TRIGGER_SQL).execute_if(dialect="postgresql"))


class Decision(Base):
    """ADR-style decision record (replaces DECISIONS.md)."""

    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    key: Mapped[str | None] = mapped_column(sa.Text)  # e.g. DEC-1
    agent: Mapped[str | None] = mapped_column(sa.Text)
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    context: Mapped[str | None] = mapped_column(sa.Text)
    decision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    consequences: Mapped[str | None] = mapped_column(sa.Text)
    supersedes_id: Mapped[int | None] = mapped_column(
        ForeignKey("decisions.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)


# --------------------------------------------------------------------------- #
# Chain runs and steps (LOG-3): track a task's mandated agent chain execution.
# --------------------------------------------------------------------------- #
class ChainRun(Base):
    """A single execution of the mandated agent chain for one task."""

    __tablename__ = "chain_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid, unique=True, nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    started_by: Mapped[str | None] = mapped_column(sa.Text)
    # values: running / passed / failed / aborted
    status: Mapped[str] = mapped_column(sa.Text, default="running", nullable=False)
    started_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column()

    steps: Mapped[list["ChainStep"]] = relationship(
        cascade="all, delete-orphan",
        order_by="ChainStep.step_order",
    )
    task: Mapped["Task"] = relationship(back_populates="chain_runs")


class ChainStep(Base):
    """One step (agent) within a chain run."""

    __tablename__ = "chain_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "step_name", name="uq_chainstep_run_name"),
        CheckConstraint(
            "status <> 'skipped' OR skip_justification IS NOT NULL",
            name="ck_chainstep_skip_justified",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("chain_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    step_order: Mapped[int] = mapped_column(default=0, nullable=False)
    agent: Mapped[str | None] = mapped_column(sa.Text)
    # values: pending / running / passed / failed / skipped
    status: Mapped[str] = mapped_column(sa.Text, default="pending", nullable=False)
    skip_justification: Mapped[str | None] = mapped_column(sa.Text)
    output_ref: Mapped[str | None] = mapped_column(sa.Text)


# --------------------------------------------------------------------------- #
# Jira integration configuration (per-project)
# --------------------------------------------------------------------------- #
class JiraProjectConfig(Base):
    """Per-project Jira integration settings. The api_token_encrypted column
    stores an encrypted token (encryption logic added by JIRA-2)."""

    __tablename__ = "jira_project_config"
    __table_args__ = (
        UniqueConstraint("project_id", name="uq_jira_config_project"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    base_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    email: Mapped[str] = mapped_column(sa.Text, nullable=False)
    api_token_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    jira_project_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(sa.Boolean, default=False, nullable=False)
    cached_transitions: Mapped[dict | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        default=utcnow, onupdate=utcnow, nullable=False
    )

    project: Mapped[Project] = relationship()


# --------------------------------------------------------------------------- #
# TELEM-2: agent-run telemetry (contract "agent-run v1", DECISIONS.md TELEM-1)
# --------------------------------------------------------------------------- #
#: The statuses of an agent run. ``running``/``blocked`` are OPEN; the rest are
#: terminal (``app/storage/agent_runs.py``).
AGENT_RUN_STATUSES = ("running", "blocked", "completed", "released", "aborted")


class AgentRun(Base):
    """One agent run's cumulative summary: one row per ``(project, run_id)``,
    REPLACED (never added to) by every applied post with a higher ``seq``.

    A record with no TTL; it carries no priced value (cost is computed at read
    time), so it is deleted with its project without a billing gate (45429d8a).
    It is the Postgres twin of the DynamoDB item
    ``PK=P#<slug>, SK=RUN#<run_id>``; the upsert is ONE
    ``INSERT ... ON CONFLICT (project_id, run_id) DO UPDATE ... WHERE`` whose SET
    list names only the replaceable fields, so the fields fixed at the first
    write (``storage.agent_runs.IMMUTABLE``) can never change.

    ``task_public_id`` and ``parent_run_id`` carry NO foreign key: a run may name
    a task that is missing or later deleted (``task_missing``), and it outlives
    a deleted task. The project FK cascades: a project delete erases its runs,
    as the DynamoDB partition sweep does.
    """

    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint("project_id", "run_id", name="uq_agent_runs_project_run"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in AGENT_RUN_STATUSES) + ")",
            name="ck_agent_runs_status",
        ),
        CheckConstraint("source IN ('producer', 'reaped')", name="ck_agent_runs_source"),
        # A reaped run is always closed: the DynamoDB conditions rely on it, so
        # the TELEM-3 reaper can never write an open reaped run.
        CheckConstraint("source <> 'reaped' OR status IN ('completed', 'released', 'aborted')",
                        name="ck_agent_runs_reaped_closed"),
        CheckConstraint("seq >= 0", name="ck_agent_runs_seq"),
        Index("ix_agent_runs_task", "project_id", "task_public_id", "started_at", "run_id"),
        Index("ix_agent_runs_started", "project_id", "started_at", "run_id"),
        # Keyed on fixed columns only, so a steady-state post (which changes
        # last_received_at and the JSON fields, never status) is a HOT update
        # with no index writes; the reaper filters last_received_at over this
        # small open set.
        Index("ix_agent_runs_open", "project_id", "started_at",
              postgresql_where=sa.text("status IN ('running', 'blocked')")),
        # fillfactor 80 is set by migration o13 only (room for HOT updates); a
        # ``create_all`` test database lacks it, which changes speed, not behaviour.
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[str] = mapped_column(PGUUID(as_uuid=False), nullable=False)
    # Fixed at the first write.
    agent_sub: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_public_id: Mapped[str | None] = mapped_column(PGUUID(as_uuid=False))
    task_missing: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    parent_run_id: Mapped[str | None] = mapped_column(PGUUID(as_uuid=False))
    parent_missing: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    chain_run_id: Mapped[str | None] = mapped_column(PGUUID(as_uuid=False))
    chain_step: Mapped[str | None] = mapped_column(sa.Text)
    session_ref: Mapped[str | None] = mapped_column(sa.Text)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    prompt: Mapped[dict | None] = mapped_column(JSONB)
    first_received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False)
    # Replaced by every applied post.
    seq: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source: Mapped[str] = mapped_column(sa.Text, nullable=False, default="producer")
    agent_label: Mapped[str | None] = mapped_column(sa.Text)
    binding_source: Mapped[str | None] = mapped_column(sa.Text)
    producer: Mapped[dict | None] = mapped_column(JSONB)
    events: Mapped[list | None] = mapped_column(JSONB)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_activity_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    wall_seconds: Mapped[int | None] = mapped_column(sa.BigInteger)
    active_seconds: Mapped[int | None] = mapped_column(sa.BigInteger)
    human_wait_seconds: Mapped[int | None] = mapped_column(sa.BigInteger)
    usage: Mapped[dict | None] = mapped_column(JSONB)
    human: Mapped[dict | None] = mapped_column(JSONB)
    errors: Mapped[dict | None] = mapped_column(JSONB)
    producer_cost: Mapped[dict | None] = mapped_column(JSONB)
    shared_prompts: Mapped[bool | None] = mapped_column(sa.Boolean)
    last_received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False)


# --------------------------------------------------------------------------- #
# TELEM-3: effective-dated model prices (H-P4 a; app/storage/model_prices.py)
# --------------------------------------------------------------------------- #
class ModelPrice(Base):
    """One price row for one PRICE CLASS (``<model>|<speed>|<tier>|<context>``),
    INSERT-ONLY and effective-dated, like ``Rate``. GLOBAL (no project): vendor
    list prices, written only by the operator CLI. Amounts are integer minor
    units of ``currency`` -- per million tokens (``per_mtok_minor``) and per
    request (``per_request_minor``). The DynamoDB twin is ``PK=PRICES,
    SK=MPRICE#<class>#<effective_from>#<created_at>#<public_id>``."""

    __tablename__ = "model_prices"
    __table_args__ = (
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_model_prices_currency"),
        Index("ix_model_prices_class_from", "price_class", "effective_from",
              "created_at", "public_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(PGUUID(as_uuid=False), unique=True, nullable=False)
    price_class: Mapped[str] = mapped_column(sa.Text, nullable=False)
    currency: Mapped[str] = mapped_column(sa.Text, nullable=False)
    effective_from: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    per_mtok_minor: Mapped[dict] = mapped_column(JSONB, nullable=False)
    per_request_minor: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


# --------------------------------------------------------------------------- #
# PORTAL-2: client_changed_at markers (human decision 2a1e9051).
# --------------------------------------------------------------------------- #
# A client sees a task's status history only from the moment the task became its
# own. ``client_changed_at`` records when the value that decides that last
# changed: ``client_id`` on a project/epic/task, plus ``epic_id`` on a task. The
# stamp is set by a mapper event in the SAME flush (same UPDATE statement, same
# transaction) as the change, so every ORM write path (create/update, import)
# is covered and none can forget it. A same-value write has no attribute history
# and does not move it. ``app/storage/clients.py::client_since`` reads them.
def _stamp_client_changed(attrs):
    def before_insert(_mapper, _conn, target):
        if target.client_changed_at is None:
            # A task's marker is its status clock's start (DynamoDB parity: one
            # ``now`` for both), so its first interval is not clipped by the
            # microseconds between the two reads of the clock.
            target.client_changed_at = (getattr(target, "status_entered_at", None)
                                        or utcnow())

    def before_update(_mapper, _conn, target):
        state = sa.inspect(target)
        if any(state.attrs[a].history.has_changes() for a in attrs):
            target.client_changed_at = utcnow()

    return before_insert, before_update


for _model, _attrs in ((Project, ("client_id",)), (Epic, ("client_id",)),
                       (Task, ("client_id", "epic_id"))):
    _bi, _bu = _stamp_client_changed(_attrs)
    sa.event.listen(_model, "before_insert", _bi)
    sa.event.listen(_model, "before_update", _bu)


class ClientApproval(Base):
    """PORTAL-2: one client sign-off on a task (H11: it changes no task field).

    Its own entity, written only by ``record_client_approval`` (a client-scoped
    write that re-checks the task's effective client in the same transaction),
    so it cannot be forged through the generic events endpoint; the same
    transaction also writes a ``client_approval`` Event for the staff feed.
    ``task_public_id`` has no FK, so approvals SURVIVE a task delete (the
    DynamoDB twin keeps them too); a project delete cascades them. ``client_id``
    is the client it was made AS (``RESTRICT``: clients are archived, never
    deleted). ``agent_sub`` is the verified caller's sub (L8), never a request
    value. DynamoDB twin: ``PK=P#<slug>, SK=APPROVAL#<task>#<client>#<ts>#<id>``
    (``keys.approval_sk``). Migration r17clientapprovals."""

    __tablename__ = "client_approvals"
    __table_args__ = (
        CheckConstraint("decision IN ('approve', 'request_changes')",
                        name="ck_client_approvals_decision"),
        Index("ix_client_approvals_task_client",
              "project_id", "task_public_id", "client_id", sa.text("created_at DESC")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(
        PGUUID(as_uuid=False), default=_uuid,
        unique=True, nullable=False)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    task_public_id: Mapped[str] = mapped_column(PGUUID(as_uuid=False), nullable=False)
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False)
    decision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    comment: Mapped[str | None] = mapped_column(sa.Text)
    agent_sub: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=utcnow, nullable=False)
