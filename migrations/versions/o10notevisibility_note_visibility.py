"""Add visibility to task_notes and epic_notes (ACCESS-7, task 79d91fd4)

Revision ID: o10notevisibility
Revises: p12sprints
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 10) for task 79d91fd4-f6b6-4c63-a64c-e698784f8a6a. The
number came from the server, not from reading the max and adding one.

Re-chained (portal API lane, 2026-11-22) from ``n9deletedtasks`` onto
``p12sprints``, the single head after TELEM (o13, o15) and the SPRINT stack
(o11, p12) landed after n9, so the chain stays linear: n9 -> o13 -> o15 -> o11
-> p12 -> o10 -> p14 -> q16 -> r17. Schema unchanged; only the parent moved.

SCHEMA ONLY. Each note gains ``visibility``: ``internal`` (staff and agents
only) or ``client`` (also shown to a client who can see the task or epic). NOT
NULL with server default ``internal``, so every existing note becomes internal
in the same statement (no separate backfill), plus a CHECK on the two values.
On Postgres 11+ adding a column with a constant default is a catalog-only
change (no table rewrite). The CHECK is validated with one scan of each table
while holding its ACCESS EXCLUSIVE lock until the migration commits, which
blocks note reads and writes for that scan; Postgres is the dev/mirror backend
and these tables are small, so that is accepted (data-reviewer P3).

The DynamoDB twin needs no DDL and no backfill: the note item's ``visibility``
attribute, where an ABSENT attribute reads as internal.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THE COLUMNS LEFT IN PLACE. Old
code never names them, and the server default fills them for notes the old code
writes (internal). The previous image's entrypoint runs ``alembic upgrade
head`` and cannot find ``o10notevisibility``, so before rolling the Postgres
server back run ``alembic stamp p12sprints`` FROM THE NEW IMAGE, before the
swap (the old image cannot resolve ``o10notevisibility``; from it use ``alembic
stamp --purge p12sprints``). The columns stay. Before rolling forward again
run ``alembic stamp o10notevisibility`` (``add_column`` is not idempotent).

``downgrade()`` drops the columns, which LOSES which notes were client-visible:
a later upgrade makes every note internal again (fail closed, unrecoverable).
The rollback above keeps the columns and avoids that.
"""
from alembic import op
import sqlalchemy as sa

revision = "o10notevisibility"
down_revision = "p12sprints"
branch_labels = None
depends_on = None

_TABLES = ("task_notes", "epic_notes")


def upgrade():
    for table in _TABLES:
        op.add_column(table, sa.Column("visibility", sa.Text(), nullable=False,
                                       server_default="internal"))
        op.create_check_constraint(f"ck_{table}_visibility", table,
                                   "visibility IN ('internal', 'client')")


def downgrade():
    for table in _TABLES:
        op.drop_constraint(f"ck_{table}_visibility", table, type_="check")
        op.drop_column(table, "visibility")
