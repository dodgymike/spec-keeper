"""Add project_members.billing (explicit per-project billing grant; ACCESS-4)

Revision ID: j3memberbilling
Revises: i2stint
Create Date: 2026-11-15

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 3) for task 7e6dad84-697c-497b-b76f-21a62503f3de (ACCESS-4).
The number came from the server, not from reading the max and adding one.

Adds a NOT NULL boolean ``billing`` column (server default ``false``) to
``project_members``. It is the EXPLICIT per-project grant of the ``billing``
permission. A member holds billing iff ``role = 'manager'`` or ``billing`` is
true. A global ``spec-admins`` group never implies it (decision H1, DECISIONS.md
2026-11-15). The new roles ``staff`` and ``manager`` need no DDL, because
``role`` is free TEXT validated at the schema layer.

The DynamoDB member item (PK=P#<slug>, SK=MEMBER#<sub>) carries the same value
as a ``billing`` BOOL attribute. Items written before it existed read as
``false``, which matches this column's server default, so the two backends agree
with no backfill.

Additive and backwards compatible. Every existing row gets ``false``, so no
existing principal gains or loses access.

WARNING: ``downgrade()`` permanently drops every explicit ``billing`` grant. The
roles themselves (``role`` TEXT) are untouched.
"""
from alembic import op
import sqlalchemy as sa

revision = "j3memberbilling"
down_revision = "i2stint"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "project_members",
        sa.Column("billing", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_column("project_members", "billing")
