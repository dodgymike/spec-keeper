"""Add status_intervals + the task status clock columns (STATUSLOG-1)

Revision ID: i2stint
Revises: i1folders
Create Date: 2026-11-15

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 2) for task 9171ed05-aa6f-4294-884e-6d016f2c9151 -- never
read-max-plus-one.

SCHEMA ONLY. Lands the ``status_intervals`` table (one CLOSED interval per status
transition: the task was in ``status`` from ``entered_at`` to ``left_at``) and two
nullable columns on ``tasks``: ``status_entered_at`` (the start of the OPEN
interval), ``status_entered_status`` (which status that clock is timing) and
``status_seconds`` (a ``{status: seconds}`` JSONB map of cumulative
closed time). Nothing writes or reads them until STATUSLOG-2/3. Design:
``BOARDS_DEEPDIVE.md`` §4 and §10.

The DynamoDB twin is an item ``PK=P#<slug>, SK=STINT#<left_at>#<task>#<ver>``
(deliberately OUTSIDE the ``TASK#`` range the task list reads) plus GSI1
``P#<slug>#STTASK#<task>`` for per-task history; the two indexes below are the
Postgres equivalents of those two reads. ``task_public_id`` (not only the
SET-NULL ``task_id``) is the task pointer so history outlives a deleted task, as
it does on DynamoDB. Timestamps are TIMESTAMPTZ so they round-trip as aware UTC.

``UNIQUE(task_id, task_version)`` (``task_version`` = the version BEFORE the
transition) is the duplicate-interval backstop; NULL ``task_id`` rows (kept
history of deleted tasks) never collide.

Additive and nullable: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS SCHEMA LEFT IN
PLACE. Do not run ``downgrade`` in production once STATUSLOG-2 has written data:
it permanently destroys all status history and the task clocks.
The ``task_status`` enum type already exists (baseline) and is reused, never
created or dropped here.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "i2stint"
down_revision = "i1folders"
branch_labels = None
depends_on = None

_SOURCES = (
    "create", "patch", "set_status", "claim", "reclaim", "complete",
    "release", "supersede", "import", "delete", "backfill_approx",
)
_task_status = postgresql.ENUM(name="task_status", create_type=False)


def upgrade():
    op.add_column("tasks", sa.Column("status_entered_at",
                                     sa.DateTime(timezone=True), nullable=True))
    op.add_column("tasks", sa.Column("status_entered_status", _task_status,
                                     nullable=True))
    op.add_column("tasks", sa.Column("status_seconds",
                                     postgresql.JSONB(), nullable=True))
    op.create_table(
        "status_intervals",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("task_public_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("epic_key", sa.Text(), nullable=True),
        sa.Column("status", _task_status, nullable=False),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("left_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("to_status", _task_status, nullable=True),
        sa.Column("actor_sub", sa.Text(), nullable=True),
        sa.Column("actor_label", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="SET NULL"),
        sa.CheckConstraint("left_at >= entered_at", name="ck_status_intervals_order"),
        sa.CheckConstraint(
            "source IN (" + ", ".join(f"'{s}'" for s in _SOURCES) + ")",
            name="ck_status_intervals_source",
        ),
        sa.CheckConstraint("task_version >= 1",
                           name="ck_status_intervals_task_version"),
        sa.UniqueConstraint("task_id", "task_version",
                            name="uq_status_intervals_task_version"),
    )
    op.create_index("ix_status_intervals_project_left", "status_intervals",
                    ["project_id", "left_at"])
    op.create_index("ix_status_intervals_task_entered", "status_intervals",
                    ["project_id", "task_public_id", "entered_at"])


def downgrade():
    op.drop_index("ix_status_intervals_task_entered", table_name="status_intervals")
    op.drop_index("ix_status_intervals_project_left", table_name="status_intervals")
    op.drop_table("status_intervals")
    op.drop_column("tasks", "status_seconds")
    op.drop_column("tasks", "status_entered_status")
    op.drop_column("tasks", "status_entered_at")
