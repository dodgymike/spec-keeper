"""Add rates, insert-only and effective-dated (BILLING-2)

Revision ID: n8rates
Revises: m7clientmembers
Create Date: 2026-11-20

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 8) for task 17cad3b9-fb94-40c0-9bac-8e307222272d
(BILLING-2). The number came from the server, not from reading the max and
adding one.

Lands ``rates``: one row per rate change (decisions H6, H7, H8;
``BOARDS_DEEPDIVE.md`` §8.1). Rows are written by the adapters together with
their ``audit_log`` entry in ONE transaction (``app/storage/rates.py``). With

* exactly one owner, a project (``project_id`` ON DELETE CASCADE) or, for a
  client-scope rate, a client (``client_id`` ON DELETE RESTRICT);
* CHECKs on the scope and kind vocabularies, the uuid ``scope_id`` and
  ``created_by_sub``, a non-negative integer amount and a 3-letter currency;
* the by-scope indexes, in the order the DynamoDB SK gives;
* the ``trg_rates_append_only`` trigger: a row UPDATE, or a DELETE not
  cascaded from deleting the rate's project, raises.

The DynamoDB twin needs no DDL: ``RATE#`` items under ``P#<slug>`` or
``CLIENT#<id>``, no GSI attribute.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. The previous image's entrypoint runs ``alembic upgrade head``
and cannot find ``n8rates``, so before rolling the Postgres server back run
``alembic stamp m7clientmembers`` (the table stays), and before rolling forward
again run ``alembic stamp n8rates``. The DynamoDB deployment has no alembic and
needs neither. Do not run ``downgrade`` in production once a rate exists: it
destroys the rate history the audit entries describe.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "n8rates"
down_revision = "m7clientmembers"
branch_labels = None
depends_on = None

# Frozen copies (a migration must not change when the models do).
_UUID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_KINDS = ("'tracked', 'agent', 'status:todo', 'status:in_progress', "
          "'status:blocked', 'status:deferred', 'status:done', "
          "'status:superseded', 'status:cancelled'")
_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION rates_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1
       AND OLD.project_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM public.projects WHERE id = OLD.project_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'rates are append-only'
        USING ERRCODE = 'check_violation';
END;
$$
"""
_TRIGGER_SQL = (
    "CREATE TRIGGER trg_rates_append_only BEFORE UPDATE OR DELETE ON rates "
    "FOR EACH ROW EXECUTE FUNCTION rates_append_only()"
)


def upgrade():
    op.create_table(
        "rates",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("public_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("client_id", sa.Integer(), nullable=True),
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.Column("rate_kind", sa.Text(), nullable=False),
        sa.Column("amount_minor_per_hour", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_sub", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("public_id", name="rates_public_id_key"),
        sa.CheckConstraint("num_nonnulls(project_id, client_id) = 1",
                           name="ck_rates_one_owner"),
        sa.CheckConstraint("(scope_type = 'client') = (client_id IS NOT NULL)",
                           name="ck_rates_client_scope"),
        sa.CheckConstraint("scope_type IN ('client', 'project', 'epic', 'task')",
                           name="ck_rates_scope_type"),
        sa.CheckConstraint(f"scope_id ~ '{_UUID_RE}'", name="ck_rates_scope_id"),
        sa.CheckConstraint(f"rate_kind IN ({_KINDS})", name="ck_rates_kind"),
        sa.CheckConstraint("amount_minor_per_hour >= 0", name="ck_rates_amount"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_rates_currency"),
        sa.CheckConstraint(f"created_by_sub ~ '{_UUID_RE}'",
                           name="ck_rates_created_by"),
    )
    op.create_index("ix_rates_project_scope", "rates",
                    ["project_id", "scope_type", "scope_id", "rate_kind",
                     "effective_from"])
    op.create_index("ix_rates_client_scope", "rates",
                    ["client_id", "scope_type", "scope_id", "rate_kind",
                     "effective_from"])
    op.execute(_FUNCTION_SQL)
    op.execute(_TRIGGER_SQL)


def downgrade():
    # Dropping the table drops its indexes, constraints and trigger with it.
    op.drop_table("rates")
    op.execute("DROP FUNCTION IF EXISTS rates_append_only()")
