"""Add time_entries and the one-running-timer index (TIME-2)

Revision ID: k5timeentries
Revises: j4clients
Create Date: 2026-11-16

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 5) for task 8100583e-bff9-45e2-bc74-2d0ca9474cde (TIME-2).
The number came from the server, not from reading the max and adding one.

SCHEMA ONLY. Lands ``time_entries``: one span of a person's time on a task,
``ended_at`` NULL while the timer runs, with

* ``uq_one_running_timer`` -- a partial UNIQUE index on ``principal_sub`` WHERE
  ``ended_at IS NULL``: at most one running timer per person across the whole
  deployment (decision H9);
* ``CHECK (ended_at >= started_at)``, a ``source`` vocabulary CHECK, a
  non-empty, ``#``-free, at most 256-character ``principal_sub`` CHECK, and ``invoiced_at`` (decision
  Q2: an invoiced entry is locked) which only a finished entry may carry;
* ``project_id`` ON DELETE CASCADE, ``task_id`` ON DELETE SET NULL (the stable
  ``task_public_id`` keeps the history), and the by-task, by-person and by-date
  indexes.

Nothing reads or writes the table until TIME-3. Design: ``BOARDS_DEEPDIVE.md``
§7.1-§7.2. The DynamoDB twin needs no DDL (GSI1, GSI2 and GSI4 project ALL):
``P#<slug>/TE#<id>`` with GSI1 ``#TTASK#``, GSI2 ``#TUSER#`` and GSI4
``#FEED#TE``; the sentinel ``PRINCIPAL#<sub>/TIMER``; and the per-task running
index ``P#<slug>/TRUN#<task>`` (see ``app/storage/keys.py``).

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. The previous image's entrypoint runs ``alembic upgrade head``
and cannot find ``k5timeentries``, so before rolling the Postgres server back
run ``alembic stamp j4clients`` (the table stays), and before rolling forward
again run ``alembic stamp k5timeentries``; re-running this upgrade would fail on
the existing table. The DynamoDB deployment has no alembic and needs neither.
Do not run ``downgrade`` in production once TIME-3 has written data: it
permanently destroys every time entry, which is billable history.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "k5timeentries"
down_revision = "j4clients"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "time_entries",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("public_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=True),
        sa.Column("task_public_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("principal_sub", sa.Text(), nullable=False),
        sa.Column("principal_label", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("invoiced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("public_id", name="time_entries_public_id_key"),
        sa.CheckConstraint("ended_at >= started_at", name="ck_time_entries_order"),
        sa.CheckConstraint("source IN ('manual', 'auto', 'edit', 'cap')",
                           name="ck_time_entries_source"),
        sa.CheckConstraint("invoiced_at IS NULL OR ended_at IS NOT NULL",
                           name="ck_time_entries_invoiced_closed"),
        sa.CheckConstraint("principal_sub <> '' AND strpos(principal_sub, '#') = 0 "
                           "AND char_length(principal_sub) <= 256",
                           name="ck_time_entries_principal"),
        sa.CheckConstraint("version >= 1", name="ck_time_entries_version"),
    )
    op.create_index("uq_one_running_timer", "time_entries", ["principal_sub"],
                    unique=True, postgresql_where=sa.text("ended_at IS NULL"))
    op.create_index("ix_time_entries_task_started", "time_entries",
                    ["task_id", "started_at"])
    op.create_index("ix_time_entries_task_pubid_started", "time_entries",
                    ["project_id", "task_public_id", "started_at"])
    op.create_index("ix_time_entries_principal_started", "time_entries",
                    ["principal_sub", "started_at"])
    op.create_index("ix_time_entries_project_started", "time_entries",
                    ["project_id", "started_at"])


def downgrade():
    # Dropping the table drops its indexes and constraints with it.
    op.drop_table("time_entries")
