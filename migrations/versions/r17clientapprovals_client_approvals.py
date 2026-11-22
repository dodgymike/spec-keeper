"""Add client_approvals and task_notes.client_id (PORTAL-2, task 068ce08e)

Revision ID: r17clientapprovals
Revises: q16clientsince
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 17) for task 068ce08e-79e4-479c-9c81-deec8cd26763. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. (1) ``client_approvals``: a client's sign-off on a task as its own
entity (written by ``record_client_approval`` inside a client-scoped
transaction, never through the generic events endpoint). ``task_public_id`` has
no FK (approvals survive a task delete); ``project_id`` cascades;
``client_id`` is ``ON DELETE RESTRICT`` (clients are archived, never deleted).
Index ``(project_id, task_public_id, client_id, created_at DESC)`` serves the
newest-first read. (2) ``task_notes.client_id``: nullable, the client a portal
comment was made AS (NULL for every existing and every staff note, so no
backfill). Both are new / nullable-without-default: catalog-only, no rewrite.
``upgrade()`` skips what already exists, so a roll-forward after a rollback that
forgot to re-stamp cannot crash-loop the entrypoint.

The DynamoDB twin needs no DDL: ``APPROVAL#...`` items in the project partition
(``app/storage/keys.py::approval_sk``) and a ``client_id`` attribute on a task
note item, absent on older notes (same meaning as NULL).

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THE TABLE AND COLUMN LEFT IN
PLACE. Old code never names them. Before rolling the Postgres server back run
``alembic stamp q16clientsince`` FROM THE NEW IMAGE, before the swap (from the
old image use ``alembic stamp --purge q16clientsince``), and before rolling
forward again ``alembic stamp r17clientapprovals``. ``downgrade()`` drops the
table and the column and loses every approval and every note's client stamp.

AFTER ANY ROLLBACK, RE-STAMP THE MARKERS (reliability F2): an image older than
q16 leaves the markers where they were but does not MOVE them, so any client,
epic or task change made while it ran has no marker move, and a client would
see history from before that change after roll-forward. On roll-forward after
ANY rollback, re-stamp every marker to the roll-forward time, FORWARD ONLY:
``scripts/backfill_client_markers.py`` with its all mode (dry run first, then
apply; see ``scripts/README-backfill-client-markers.md``). It never moves a
marker backwards (Postgres ``WHERE client_changed_at IS NULL OR
client_changed_at < :t``; DynamoDB a conditional ``UpdateItem``
``attribute_not_exists(m) OR m < :t`` on project META, ``EPIC#`` and ``TASK#``
items only), so a hand-over the new image commits while the re-stamp runs keeps
its later marker. Never a plain ``SET client_changed_at = now()``: that can move
a newer marker back. Run it only once the new image is serving and at least the
Lambda timeout has passed since the swap, so no old-image request is still
running (one could otherwise change a client after the re-stamp without moving
its marker). This only hides MORE history (conservative).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "r17clientapprovals"
down_revision = "q16clientsince"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "client_approvals" not in inspector.get_table_names():
        op.create_table(
            "client_approvals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("public_id", postgresql.UUID(as_uuid=False), nullable=False),
            sa.Column("project_id", sa.Integer(),
                      sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("task_public_id", postgresql.UUID(as_uuid=False), nullable=False),
            sa.Column("client_id", sa.Integer(),
                      sa.ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("decision", sa.Text(), nullable=False),
            sa.Column("comment", sa.Text(), nullable=True),
            sa.Column("agent_sub", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("public_id", name="client_approvals_public_id_key"),
            sa.CheckConstraint("decision IN ('approve', 'request_changes')",
                               name="ck_client_approvals_decision"),
        )
        op.create_index("ix_client_approvals_task_client", "client_approvals",
                        ["project_id", "task_public_id", "client_id",
                         sa.text("created_at DESC")])
    if "client_id" not in {c["name"] for c in inspector.get_columns("task_notes")}:
        op.add_column("task_notes", sa.Column(
            "client_id", sa.Integer(),
            sa.ForeignKey("clients.id", ondelete="RESTRICT"), nullable=True))


def downgrade():
    op.drop_column("task_notes", "client_id")
    op.drop_index("ix_client_approvals_task_client", table_name="client_approvals")
    op.drop_table("client_approvals")
