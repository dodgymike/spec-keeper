"""Add milestones (SPRINT-2, task 2ab8d730: milestone entity storage)

Revision ID: o11milestones
Revises: o15modelprices
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 11) for task 2ab8d730-9ece-4ec5-96db-8601d02c212d. The
number came from the server, not from reading the max and adding one.

RE-CHAINED onto ``o15modelprices``: this revision was first written against
``n9deletedtasks``, then TELEM-2 (``o13agentruns``) and TELEM-3
(``o15modelprices``) landed on ``main`` revising that same parent, so
``down_revision`` now points at ``main``'s single head ``o15modelprices``
(one linear head, not a merge revision; ``tests/test_migrations_single_head.py``
fails otherwise). That re-parents a reserved number; it does not change it.
``p12sprints`` still revises this one. Value 10, ``o10notevisibility`` on the
unmerged ``agent/access-7-client-redaction``, still revises ``n9deletedtasks``:
whichever of the two lines lands on ``main`` second must re-point its lowest
revision at the other's head.

SCHEMA ONLY. Lands ``milestones``: one row per per-project milestone
(``models.Milestone``, ``SPRINTS_DEEPDIVE.md`` §4.1). UNIQUE(project_id, key);
CHECKs on the key shape, the state and the version are backstops for the
storage-layer validation. Removed with the project (CASCADE).

The DynamoDB twin needs no DDL: ``PK=P#<slug>, SK=MILESTONE#<key>``, no GSI
attribute.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. The previous image's entrypoint runs ``alembic upgrade head``
and cannot find ``o11milestones``, so before rolling the Postgres server back
run ``alembic stamp o15modelprices`` (the table stays), and before rolling
forward again run ``alembic stamp o11milestones``. The DynamoDB deployment has
no alembic and needs neither.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID

revision = "o11milestones"
down_revision = "o15modelprices"
branch_labels = None
depends_on = None

_KEY_RE = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


def upgrade():
    op.create_table(
        "milestones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", PGUUID(as_uuid=False), nullable=False, unique=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("state", sa.Text(), nullable=False, server_default="open"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_sub", sa.Text(), nullable=True),
        sa.Column("created_by_label", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("project_id", "key", name="uq_milestones_project_key"),
        sa.CheckConstraint(f"key ~ '{_KEY_RE}'", name="ck_milestones_key"),
        sa.CheckConstraint("state IN ('open', 'closed')", name="ck_milestones_state"),
        sa.CheckConstraint("version >= 1", name="ck_milestones_version"),
    )


def downgrade():
    op.drop_table("milestones")
