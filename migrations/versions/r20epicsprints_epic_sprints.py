"""Add epic_sprints, an epic's current set of sprints (SPRINT-6, task 85de9ea6)

Revision ID: r20epicsprints
Revises: q19tasksprints
Create Date: 2026-11-22

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 20) for task 85de9ea6-9501-404f-9596-a2ed567ba116. The
number came from the server, not from reading the max and adding one.

Lands ``epic_sprints`` (``models.EpicSprint``, ``SPRINTS_DEEPDIVE.md`` §4.4, L1):
one row per (epic, sprint) the epic is in now, PK(epic_id, sprint_id), both FKs
CASCADE. History reuses ``sprint_memberships`` (``entity_type='epic'``). The
DynamoDB twin needs no DDL (``sprint_keys`` set + ``SPITEM#...#E#`` pointers).

Additive: rollback is the previous image with this table left in place; run
``alembic stamp q19tasksprints`` before rolling the Postgres server back. Rolling
forward again needs no stamp: ``upgrade()`` skips a table that already exists.
"""
from alembic import op
import sqlalchemy as sa

revision = "r20epicsprints"
down_revision = "q19tasksprints"
branch_labels = None
depends_on = None


def upgrade():
    if "epic_sprints" in sa.inspect(op.get_bind()).get_table_names():
        op.create_index("ix_epic_sprints_sprint", "epic_sprints", ["sprint_id"],
                        if_not_exists=True)
        return
    op.create_table(
        "epic_sprints",
        sa.Column("epic_id", sa.Integer(), nullable=False),
        sa.Column("sprint_id", sa.Integer(), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["epic_id"], ["epics.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["sprint_id"], ["sprints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("epic_id", "sprint_id"),
    )
    op.create_index("ix_epic_sprints_sprint", "epic_sprints", ["sprint_id"])


def downgrade():
    op.drop_table("epic_sprints")
