"""Add client_members (ACCESS-5)

Revision ID: m7clientmembers
Revises: l6auditlog
Create Date: 2026-11-20

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 7) for task 486d0dc1-afc0-4557-942f-21dd2cc3f6bb
(ACCESS-5). The number came from the server, not from reading the max and
adding one.

SCHEMA ONLY. Lands ``client_members``: a client USER (a verified Cognito
``sub`` in the ``spec-clients`` group) linked to exactly one client. The
primary key on ``principal_sub`` is what makes "one client per principal" a
constraint rather than a convention. ``client_id`` is ON DELETE RESTRICT
(clients are archived, never hard-deleted). The principal CHECK is the same
rule as ``keys.require_principal_sub`` on DynamoDB.

The DynamoDB twin needs no DDL: ``PRINCIPAL#<sub>`` / ``CLIENTOF`` plus
``CLIENT#<id>`` / ``CMEMBER#<sub>``, no GSI attribute.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. The previous image's entrypoint runs ``alembic upgrade head``
and cannot find ``m7clientmembers``, so before rolling the Postgres server back
run ``alembic stamp l6auditlog`` (the table stays), and before rolling forward
again run ``alembic stamp m7clientmembers``. The DynamoDB deployment has no
alembic and needs neither.
"""
from alembic import op
import sqlalchemy as sa

revision = "m7clientmembers"
down_revision = "l6auditlog"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "client_members",
        sa.Column("principal_sub", sa.Text(), primary_key=True),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("principal_sub <> '' AND strpos(principal_sub, '#') = 0 "
                           "AND char_length(principal_sub) <= 256",
                           name="ck_client_members_principal"),
    )
    op.create_index("ix_client_members_client", "client_members", ["client_id"])


def downgrade():
    op.drop_table("client_members")
