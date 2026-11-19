"""Add audit_log, append-only (ACCESS-2)

Revision ID: l6auditlog
Revises: k5timeentries
Create Date: 2026-11-19

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 6) for task 5bd891e2-b7c9-4839-99b3-604541c31059
(ACCESS-2). The number came from the server, not from reading the max and
adding one.

SCHEMA ONLY. Lands ``audit_log``: one entry per audited change (decision H6:
every rate change is audited), written by the adapters INSIDE the transaction
of the change it records (``app/storage/audit.py``). With

* exactly one scope, a project (``project_id`` ON DELETE CASCADE) or a client
  (``client_id`` ON DELETE RESTRICT; clients are never hard-deleted);
* CHECKs on the entity type and action vocabularies, on which snapshots each
  action carries, on the snapshots being JSON objects, on ``actor_sub``, and on
  ``entity_id`` being a canonical uuid;
* the by-entity indexes, in the order the DynamoDB SK gives
  (``AUDIT#<entity_type>#<entity_id>#<at>#<public_id>``);
* the ``trg_audit_log_append_only`` trigger: a row UPDATE, or a DELETE not
  cascaded from deleting the entry's project (depth > 1 AND the parent row
  already gone), raises.

Nothing writes the table until BILLING-2 (rates). The DynamoDB twin needs no
DDL: items under ``P#<slug>`` or ``CLIENT#<id>`` with no GSI attribute.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. The previous image's entrypoint runs ``alembic upgrade head``
and cannot find ``l6auditlog``, so before rolling the Postgres server back run
``alembic stamp k5timeentries`` (the table stays), and before rolling forward
again run ``alembic stamp l6auditlog``; re-running this upgrade would fail on
the existing table. The DynamoDB deployment has no alembic and needs neither.
Do not run ``downgrade`` in production once anything has written an entry: it
permanently destroys the audit history.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "l6auditlog"
down_revision = "k5timeentries"
branch_labels = None
depends_on = None

# Frozen copies (a migration must not change when the models do).
_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1
       AND OLD.project_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM public.projects WHERE id = OLD.project_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_log is append-only'
        USING ERRCODE = 'check_violation';
END;
$$
"""
_TRIGGER_SQL = (
    "CREATE TRIGGER trg_audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log "
    "FOR EACH ROW EXECUTE FUNCTION audit_log_append_only()"
)


def upgrade():
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("public_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("client_id", sa.Integer(), nullable=True),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("actor_sub", sa.Text(), nullable=False),
        sa.Column("before", postgresql.JSONB(), nullable=True),
        sa.Column("after", postgresql.JSONB(), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("public_id", name="audit_log_public_id_key"),
        sa.CheckConstraint("num_nonnulls(project_id, client_id) = 1",
                           name="ck_audit_log_one_scope"),
        sa.CheckConstraint("entity_type IN ('rate', 'time_entry')",
                           name="ck_audit_log_entity_type"),
        sa.CheckConstraint("action IN ('create', 'update', 'delete')",
                           name="ck_audit_log_action"),
        sa.CheckConstraint("(before IS NULL) = (action = 'create') "
                           "AND (after IS NULL) = (action = 'delete')",
                           name="ck_audit_log_snapshots"),
        sa.CheckConstraint("(before IS NULL OR jsonb_typeof(before) = 'object') "
                           "AND (after IS NULL OR jsonb_typeof(after) = 'object')",
                           name="ck_audit_log_snapshot_objects"),
        sa.CheckConstraint("actor_sub <> '' AND strpos(actor_sub, '#') = 0 "
                           "AND char_length(actor_sub) <= 256",
                           name="ck_audit_log_actor"),
        sa.CheckConstraint("entity_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                           "[0-9a-f]{4}-[0-9a-f]{12}$'",
                           name="ck_audit_log_entity_id"),
    )
    op.create_index("ix_audit_log_project_entity", "audit_log",
                    ["project_id", "entity_type", "entity_id", "at"])
    op.create_index("ix_audit_log_client_entity", "audit_log",
                    ["client_id", "entity_type", "entity_id", "at"])
    op.execute(_FUNCTION_SQL)
    op.execute(_TRIGGER_SQL)


def downgrade():
    # Dropping the table drops its indexes, constraints and trigger with it.
    op.drop_table("audit_log")
    op.execute("DROP FUNCTION IF EXISTS audit_log_append_only()")
