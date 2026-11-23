"""Add projects.claim_prefers_active_sprint (SPRINT-11, task f272cf13)

Revision ID: t22claimsprint
Revises: r20epicsprints
Create Date: 2026-11-23

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 22) for task f272cf13-1291-407d-8ab1-0ccdd52aec07. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. ``SPRINTS_DEEPDIVE.md`` §5.5 (human decision H-S9 = A): when a
project opts in, ``claim-next`` without a ``sprint`` filter tries the project's
active sprint first and falls back to the unfiltered claim. The setting is OFF by
default, so a project that never sets it claims exactly as before.

``NOT NULL DEFAULT false``: on PostgreSQL 11+ adding a column with a constant
default is catalog-only (no table rewrite, no validation scan), and every
existing row reads ``false``. ``upgrade()`` skips the column if it already
exists, so a roll-forward after a rollback that forgot to re-stamp cannot
crash-loop the entrypoint.

The DynamoDB twin needs no DDL: the ``claim_prefers_active_sprint`` attribute on
the project META item, absent on older items (same meaning as ``false``).

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THE COLUMN LEFT IN PLACE. Old code
never names it (its inserts get the server default). Before rolling the Postgres
server back run ``alembic stamp r20epicsprints`` FROM THE NEW IMAGE, and before
rolling forward again ``alembic stamp t22claimsprint``. While the old image runs
the preference is simply not applied (claims are unfiltered, today's behaviour);
the stored value survives the round trip. ``downgrade()`` drops the column and
loses every project's preference.
"""
from alembic import op
import sqlalchemy as sa

revision = "t22claimsprint"
down_revision = "r20epicsprints"
branch_labels = None
depends_on = None

_TABLE = "projects"
_COLUMN = "claim_prefers_active_sprint"


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if _COLUMN in {c["name"] for c in inspector.get_columns(_TABLE)}:
        return  # idempotent: already added (a missed re-stamp)
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Boolean(), nullable=False,
                                    server_default=sa.false()))


def downgrade():
    op.drop_column(_TABLE, _COLUMN)
