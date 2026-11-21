"""Add deleted_tasks (task faffc225: attribute time on deleted tasks)

Revision ID: n9deletedtasks
Revises: n8rates
Create Date: 2026-11-20

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 9) for task faffc225-1914-4076-8749-902573a4f599. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. Lands ``deleted_tasks``: one row per deleted task, written by
``delete_task`` in its transaction, carrying the task's epic key and raw client
override at the delete, so reports attribute the time entries and status
intervals that outlive the task to the right client (``models.DeletedTask``).
Tasks deleted before this migration have no row and keep the old fallback (the
project's client) until a one-off backfill rebuilds their rows from the last
change-log upsert snapshot before each delete tombstone (follow-up task).

The DynamoDB twin needs no DDL: ``PK=P#<slug>, SK=TGONE#<task_pubid>``, no GSI
attribute.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. The previous image's entrypoint runs ``alembic upgrade head``
and cannot find ``n9deletedtasks``, so before rolling the Postgres server back
run ``alembic stamp n8rates`` (the table stays), and before rolling
forward again run ``alembic stamp n9deletedtasks``. The DynamoDB deployment has
no alembic and needs neither.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID

revision = "n9deletedtasks"
down_revision = "n8rates"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "deleted_tasks",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("task_public_id", PGUUID(as_uuid=False), nullable=False),
        sa.Column("epic_key", sa.Text(), nullable=True),
        sa.Column("client_id", sa.Integer(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("project_id", "task_public_id",
                            name="uq_deleted_tasks_project_task"),
    )


def downgrade():
    op.drop_table("deleted_tasks")
