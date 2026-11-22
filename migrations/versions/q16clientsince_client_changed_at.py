"""Add client_changed_at to projects/epics/tasks (PORTAL-2, task 068ce08e)

Revision ID: q16clientsince
Revises: p14authorlabel
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 16) for task 068ce08e-79e4-479c-9c81-deec8cd26763. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. Human decision 2a1e9051: a client sees a task's status history only
from the moment the task became theirs. ``client_changed_at`` records when a
project's / epic's ``client_id``, or a task's ``client_id`` or ``epic_id``, last
changed (``app/storage/clients.py::client_since`` combines them). Nullable
``timestamptz`` columns with NO default and no backfill IN the migration: rows
written before it stay NULL = "unknown", and a client-scoped read of such a task
fails closed (no intervals, no notes) until a write moves the marker or
``scripts/backfill_client_markers.py`` stamps it (human decision 2026-11-21:
existing data's hand-over time is the backfill time; run it once the new image
is fully live, before onboarding clients). Catalog-only,
no table rewrite, no validation scan. ``upgrade()`` skips a column that already
exists, so a roll-forward after a rollback that forgot to re-stamp cannot
crash-loop the entrypoint.

The DynamoDB twin needs no DDL: the ``client_changed_at`` attribute, absent on
older items (same meaning as NULL; the same backfill script stamps them).

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THE COLUMNS LEFT IN PLACE. Old
code never names them (its writes leave them NULL or untouched). Before rolling
the Postgres server back run ``alembic stamp p14authorlabel`` FROM THE NEW IMAGE,
before the swap (from the old image use ``alembic stamp --purge p14authorlabel``),
and before rolling forward again ``alembic stamp q16clientsince``.
``downgrade()`` drops the columns and loses every marker.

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

revision = "q16clientsince"
down_revision = "p14authorlabel"
branch_labels = None
depends_on = None

_TABLES = ("projects", "epics", "tasks")
_COLUMN = "client_changed_at"


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table in _TABLES:
        if _COLUMN in {c["name"] for c in inspector.get_columns(table)}:
            continue  # idempotent: already added (a missed re-stamp)
        op.add_column(table, sa.Column(_COLUMN, sa.DateTime(timezone=True), nullable=True))


def downgrade():
    for table in _TABLES:
        op.drop_column(table, _COLUMN)
