"""Add user_project_folders (per-user project folders)

Revision ID: i1folders
Revises: h1locks
Create Date: 2026-11-15

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 1) for task 19a9e0cd-eb35-42cf-a9a1-b360fb7db7ff — never
read-max-plus-one.

Lands the ``user_project_folders`` table backing ``GET/PUT /api/v1/me/project-folders``:
ONE row per server-verified principal (``principal_sub``), holding that user's
whole folder layout as a JSONB document plus an optimistic-lock ``version``. The
row is replaced whole by a single guarded statement — ``INSERT ... ON CONFLICT DO
NOTHING RETURNING`` for the first write (version 0 -> 1) and ``UPDATE ... WHERE
version = :expected RETURNING`` afterwards — so zero rows returned means the
caller's ``If-Match`` was stale (412). That is isomorphic to the DynamoDB twin
(one item ``PK=PRINCIPAL#<sub>, SK=PROJECT_FOLDERS``, one conditional ``PutItem``).

Deliberately NO foreign key to ``projects``: the layout is per-user preference
data that names projects by slug and is filtered against the caller's CURRENT
visible-project set at read time. ``updated_at`` is TIMESTAMPTZ so it round-trips
as aware UTC, matching the offset-carrying ISO string the DynamoDB item stores.

Additive and inert: a new table with no dependents.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "i1folders"
down_revision = "h1locks"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "user_project_folders",
        sa.Column("principal_sub", sa.Text(), nullable=False),
        sa.Column("layout", postgresql.JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("principal_sub"),
        sa.CheckConstraint("version >= 1", name="ck_user_project_folders_version"),
    )


def downgrade():
    op.drop_table("user_project_folders")
