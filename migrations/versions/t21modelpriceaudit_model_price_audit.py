"""Allow the ``model_price`` audit entity type (TELEM, task 7e71f6fa)

Revision ID: t21modelpriceaudit
Revises: v24portalpp
Create Date: 2026-11-22

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 21) for task 7e71f6fa-4ab2-4a88-a4ed-82a6c26b41aa. The
number came from the server, not from reading the max and adding one.

CHAIN. Written on ``p12sprints``; re-chained onto ``v24portalpp`` (task
18b3aaaf, itself on ``u23sprintpolicy``) so the chain is linear. The revision
letters are not an order; ``down_revision`` is. ``s18clientaudit`` (earlier on
this chain) also rewrites ``ck_audit_log_entity_type``: ``_OLD`` is its list
(``rate``, ``time_entry``, ``client``) and ``_NEW`` that plus ``model_price``,
so neither migration drops the other's type.

CHECK ONLY. ``POST /projects/{slug}/model-prices`` writes one ``audit_log``
entry per added price with ``entity_type = 'model_price'``, scoped to the URL's
project. This replaces ``ck_audit_log_entity_type`` with the list in
``app.models.AUDIT_ENTITY_TYPES``: drop + create, so it is re-runnable. Adding
the constraint validates the existing rows (none can be ``model_price`` yet), a
brief scan of ``audit_log`` under ACCESS EXCLUSIVE; the table is small.

``_NEW`` is a literal snapshot, never read from ``app.models`` at run time (a
migration must mean the same thing whenever it runs). Any later migration that
rewrites this CHECK must carry ``model_price`` forward, or it silently forbids
new price writes (the write would fail the CHECK and 500, never corrupt).

The DynamoDB twin needs no DDL: ``AUDIT#model_price#<id>#...`` items in the
project partition (``keys.audit_sk`` accepts any ``AUDIT_ENTITY_TYPES`` member).

ROLLBACK. Old code never writes ``model_price`` entries, and an old image
reading one is harmless (it never filters by that type), so the safe rollback is
the previous image with the wider CHECK left in place. Before rolling the
Postgres server back run ``alembic stamp v24portalpp`` FROM THE NEW IMAGE, before
the swap (from the old image use ``alembic stamp --purge v24portalpp``), and
before rolling forward again ``alembic stamp t21modelpriceaudit``.
``downgrade()`` narrows the CHECK again and REFUSES (raises) while any
``model_price`` audit row exists: the log is append-only and deleting history is
not a rollback step.
"""
from alembic import op

revision = "t21modelpriceaudit"
down_revision = "v24portalpp"
branch_labels = None
depends_on = None

_NEW = ("rate", "time_entry", "client", "model_price")
_OLD = ("rate", "time_entry", "client")


def _swap(types):
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT IF EXISTS ck_audit_log_entity_type")
    op.create_check_constraint(
        "ck_audit_log_entity_type", "audit_log",
        "entity_type IN (" + ", ".join(f"'{s}'" for s in types) + ")")


def upgrade():
    _swap(_NEW)


def downgrade():
    n = op.get_bind().exec_driver_sql(
        "SELECT count(*) FROM audit_log WHERE entity_type = 'model_price'").scalar()
    if n:
        raise RuntimeError(
            f"{n} 'model_price' audit rows exist; audit_log is append-only, so the "
            "CHECK is not narrowed. Leave it wider and use the stamp rollback "
            "in this migration's docstring.")
    _swap(_OLD)
