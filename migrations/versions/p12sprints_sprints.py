"""Add sprints (SPRINT-3, task 7a83b52d: sprint entity storage)

Revision ID: p12sprints
Revises: o11milestones
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 12) for task 7a83b52d-b017-4e12-82f8-865e9e1046e8. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. Lands ``sprints`` (``models.Sprint``, ``SPRINTS_DEEPDIVE.md``
§4.2/§4.3/§4.6). The two partial unique indexes ARE the guarantees: at most one
active-or-closing iteration per project, at most one backlog sprint. CHECKs are
backstops for the storage-layer validation. Removed with the project (CASCADE).
The DynamoDB twin needs no DDL (``SPRINT#<key>`` and ``SPACTIVE`` items).

Additive: rollback is the previous image with this table left in place; run
``alembic stamp o11milestones`` before rolling the Postgres server back.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID

revision = "p12sprints"
down_revision = "o11milestones"
branch_labels = None
depends_on = None

_KEY_RE = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


def upgrade():
    op.create_table(
        "sprints",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", PGUUID(as_uuid=False), nullable=False, unique=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("goal", sa.Text(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("state", sa.Text(), nullable=False, server_default="planned"),
        sa.Column("kind", sa.Text(), nullable=False, server_default="iteration"),
        sa.Column("milestone_id", sa.Integer(), nullable=True),
        sa.Column("carry_over_to", sa.Text(), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_sub", sa.Text(), nullable=True),
        sa.Column("created_by_label", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["milestone_id"], ["milestones.id"]),
        sa.UniqueConstraint("project_id", "key", name="uq_sprints_project_key"),
        sa.CheckConstraint(f"key ~ '{_KEY_RE}'", name="ck_sprints_key"),
        sa.CheckConstraint("state IN ('planned', 'active', 'closing', 'closed', 'cancelled')",
                           name="ck_sprints_state"),
        sa.CheckConstraint("kind IN ('iteration', 'backlog')", name="ck_sprints_kind"),
        sa.CheckConstraint("(kind = 'backlog') = (key = 'backlog')",
                           name="ck_sprints_backlog_key"),
        sa.CheckConstraint(
            "kind = 'backlog' OR (milestone_id IS NOT NULL AND start_date IS NOT NULL "
            "AND end_date IS NOT NULL AND end_date >= start_date)",
            name="ck_sprints_iteration_fields"),
        sa.CheckConstraint(
            "kind = 'iteration' OR (milestone_id IS NULL AND start_date IS NULL "
            "AND end_date IS NULL AND state = 'active')",
            name="ck_sprints_backlog_fields"),
        sa.CheckConstraint("version >= 1", name="ck_sprints_version"),
    )
    op.create_index("uq_sprints_one_active", "sprints", ["project_id"], unique=True,
                    postgresql_where=sa.text(
                        "kind = 'iteration' AND state IN ('active', 'closing')"))
    op.create_index("uq_sprints_one_backlog", "sprints", ["project_id"], unique=True,
                    postgresql_where=sa.text("kind = 'backlog'"))
    op.create_index("ix_sprints_milestone", "sprints", ["milestone_id"])


def downgrade():
    op.drop_table("sprints")
