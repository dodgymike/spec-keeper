"""Add clients, project_clients and the client_id overrides (CLIENT-1)

Revision ID: j4clients
Revises: j3memberbilling
Create Date: 2026-11-15

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 4) for task 95807377-26c8-490a-9cb4-9dcc93ab0acd (CLIENT-1).
The number came from the server, not from reading the max and adding one.

SCHEMA ONLY. Lands:

* ``clients`` -- the first-class Client entity (``public_id``, ``name``,
  ``currency`` as one ISO 4217 code, ``portal_settings`` JSONB where NULL means
  "show nothing", ``archived_at``). Clients are archived, never hard-deleted.
* ``project_clients(project_id, client_id)`` -- a client attached to a project.
  ``ON DELETE CASCADE`` from the project, ``ON DELETE RESTRICT`` from the client.
* a nullable ``client_id`` override on ``projects``, ``epics`` and ``tasks``
  (NULL = inherit), each with a composite FK ``(project_id, client_id)`` to
  ``project_clients``. A client must be attached before anything can name it,
  and it cannot be detached while anything still names it (``ON DELETE
  RESTRICT``). Deleting a project still works: its attachments and the rows
  that reference them are removed in the same statement.

The effective client (``task ?? epic ?? project``) is computed on read and never
stored (CLIENT-4). Nothing reads or writes any of this until CLIENT-2. Design:
``BOARDS_DEEPDIVE.md`` §5 and §10.

The DynamoDB twin needs no DDL: ``CLIENT#<id>/META`` (GSI5 ``CLIENTS``),
``P#<slug>/PCLIENT#<id>`` (reverse GSI5 ``CLIENT#<id>#PROJECTS``) and a
``client_id`` attribute on the project META, ``EPIC#`` and ``TASK#`` items.

Additive and nullable: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS SCHEMA LEFT IN
PLACE. Old code works against it (it never names the new columns, and its
updates leave them untouched). But the previous image's entrypoint runs
``alembic upgrade head`` and cannot find ``j4clients``, so it will not boot.
Before rolling back the Postgres server, run ``alembic stamp j3memberbilling`` (the
tables and columns stay). Before rolling forward again, run ``alembic stamp
j4clients``; re-running this upgrade would fail on the existing tables. The
DynamoDB deployment has no alembic and needs neither step.
Do not run ``downgrade`` in production once CLIENT-2 has written data: it
permanently destroys every client, every attachment and every override.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "j4clients"
down_revision = "j3memberbilling"
branch_labels = None
depends_on = None

_OVERRIDES = (
    # (table, FK name, the table's own project-id column)
    ("projects", "fk_projects_client_attached", "id"),
    ("epics", "fk_epics_client_attached", "project_id"),
    ("tasks", "fk_tasks_client_attached", "project_id"),
)


def upgrade():
    op.create_table(
        "clients",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("portal_settings", postgresql.JSONB(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("public_id", name="clients_public_id_key"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_clients_currency"),
        sa.CheckConstraint(
            "portal_settings IS NULL OR jsonb_typeof(portal_settings) = 'object'",
            name="ck_clients_portal_settings_object",
        ),
    )
    op.create_table(
        "project_clients",
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("project_id", "client_id"),
    )
    op.create_index("ix_project_clients_client", "project_clients", ["client_id"])

    for table, fk, project_col in _OVERRIDES:
        op.add_column(table, sa.Column("client_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            fk, table, "project_clients",
            [project_col, "client_id"], ["project_id", "client_id"],
            ondelete="RESTRICT",
        )
    for table in ("epics", "tasks"):
        op.create_index(f"ix_{table}_client", table, ["project_id", "client_id"],
                        postgresql_where=sa.text("client_id IS NOT NULL"))


def downgrade():
    for table in ("tasks", "epics"):
        op.drop_index(f"ix_{table}_client", table_name=table)
    for table, fk, _ in reversed(_OVERRIDES):
        op.drop_constraint(fk, table, type_="foreignkey")
        op.drop_column(table, "client_id")
    op.drop_index("ix_project_clients_client", table_name="project_clients")
    op.drop_table("project_clients")
    op.drop_table("clients")
