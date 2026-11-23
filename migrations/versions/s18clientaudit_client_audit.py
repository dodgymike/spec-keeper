"""Allow the ``client`` audit entity type (PORTAL-3, task c63761a0)

Revision ID: s18clientaudit
Revises: r17clientapprovals
Create Date: 2026-11-22

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 18) for task c63761a0-deb1-4d9c-9b44-bd4a9fb95881. The
number came from the server, not from reading the max and adding one.

CHECK ONLY. ``set_client_portal_settings`` (the H3 opt-in setter) writes one
``audit_log`` entry per change with ``entity_type = 'client'``, scoped to the
project the change was made under. This replaces ``ck_audit_log_entity_type``
with the list in ``app.models.AUDIT_ENTITY_TYPES`` (``rate``, ``time_entry``,
``client``): drop + create, so it is re-runnable. Adding the constraint
validates the existing rows (none can be ``client`` yet), a brief scan of
``audit_log`` under ACCESS EXCLUSIVE; the table is small.

The DynamoDB twin needs no DDL: ``AUDIT#client#<id>#...`` items in the project
partition (``keys.audit_sk`` accepts any ``AUDIT_ENTITY_TYPES`` member).

ROLLBACK. Old code never writes ``client`` entries, and an old image reading a
``client`` row is harmless (it never filters by that type), so the safe rollback
is the previous image with the wider CHECK left in place. Before rolling the
Postgres server back run ``alembic stamp r17clientapprovals`` FROM THE NEW
IMAGE, before the swap (from the old image use ``alembic stamp --purge
r17clientapprovals``), and before rolling forward again ``alembic stamp
s18clientaudit``. ``downgrade()`` narrows the CHECK again and REFUSES (raises)
while any ``client`` audit row exists: the log is append-only and deleting
history is not a rollback step. Delete nothing; leave the wider CHECK and use
the stamp procedure above instead.
"""
from alembic import op

revision = "s18clientaudit"
down_revision = "r17clientapprovals"
branch_labels = None
depends_on = None

_NEW = ("rate", "time_entry", "client")
_OLD = ("rate", "time_entry")


def _swap(types):
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT IF EXISTS ck_audit_log_entity_type")
    op.create_check_constraint(
        "ck_audit_log_entity_type", "audit_log",
        "entity_type IN (" + ", ".join(f"'{s}'" for s in types) + ")")


def upgrade():
    _swap(_NEW)


def downgrade():
    n = op.get_bind().exec_driver_sql(
        "SELECT count(*) FROM audit_log WHERE entity_type = 'client'").scalar()
    if n:
        raise RuntimeError(
            f"{n} 'client' audit rows exist; audit_log is append-only, so the "
            "CHECK is not narrowed. Leave it wider and use the stamp rollback "
            "in this migration's docstring.")
    _swap(_OLD)
