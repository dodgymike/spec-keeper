"""Add model_prices (TELEM-3 22b3d6ce: effective-dated model price table)

Revision ID: o15modelprices
Revises: o13agentruns
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 15) for task 22b3d6ce-45a8-43d3-9b7d-79c56208d559. The
number came from the server, not from reading the max and adding one. Value 14
belongs to another lane.

SCHEMA ONLY. Lands ``model_prices``: insert-only, effective-dated price rows,
one per price class (``models.ModelPrice``; contract in DECISIONS.md, TELEM-1
"Pricing"). Global: no project column. The DynamoDB twin needs no DDL:
``PK=PRICES, SK=MPRICE#...`` on the base table.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Before
rolling the Postgres server back run ``alembic stamp o13agentruns``; before
rolling forward again run ``alembic stamp o15modelprices``.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID

revision = "o15modelprices"
down_revision = "o13agentruns"
branch_labels = None
depends_on = None


def upgrade():
    ts = sa.DateTime(timezone=True)
    op.create_table(
        "model_prices",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("public_id", PGUUID(as_uuid=False), nullable=False, unique=True),
        sa.Column("price_class", sa.Text, nullable=False),
        sa.Column("currency", sa.Text, nullable=False),
        sa.Column("effective_from", ts, nullable=False),
        sa.Column("per_mtok_minor", JSONB, nullable=False),
        sa.Column("per_request_minor", JSONB, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", ts, nullable=False),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_model_prices_currency"),
    )
    op.create_index("ix_model_prices_class_from", "model_prices",
                    ["price_class", "effective_from", "created_at", "public_id"])


def downgrade():
    op.drop_table("model_prices")
