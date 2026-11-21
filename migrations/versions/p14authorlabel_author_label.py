"""Add author_label to task_notes/epic_notes and agent_sub to events (ACCESS-7 L8, task 79d91fd4)

Revision ID: p14authorlabel
Revises: o10notevisibility
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 14) for task 79d91fd4-f6b6-4c63-a64c-e698784f8a6a. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. L8 (human decision b139a8f3, option (a)), ``app/storage/authorship.py``:
under Cognito a note's ``author`` becomes the VERIFIED caller and the value the
request asserted is kept in the new nullable ``author_label``; an event keeps its
asserted ``agent`` and gains the verified caller's sub in the new nullable
``agent_sub``. Rows written before this migration get NULL, which every reader
treats as "no label" / "no verified actor", so no backfill is needed. Nullable
columns with no default: catalog-only, no table rewrite, no validation scan.
``upgrade()`` skips a column that already exists, so a roll-forward after a
rollback that forgot to re-stamp cannot crash-loop the entrypoint.

The DynamoDB twin needs no DDL and no backfill: the ``author_label`` /
``agent_sub`` attributes, absent on older items (same meaning as NULL).

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THE COLUMNS LEFT IN PLACE. Old
code never names them (its writes leave them NULL). Before rolling the Postgres
server back run ``alembic stamp o10notevisibility`` FROM THE NEW IMAGE, before
the swap (from the old image use ``alembic stamp --purge o10notevisibility``),
and before rolling forward again ``alembic stamp p14authorlabel``.
``downgrade()`` drops the columns and loses every label and verified event sub
(a note's verified ``author`` stays).
"""
from alembic import op
import sqlalchemy as sa

revision = "p14authorlabel"
down_revision = "o10notevisibility"
branch_labels = None
depends_on = None

_COLUMNS = (("task_notes", "author_label"), ("epic_notes", "author_label"),
            ("events", "agent_sub"))


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table, column in _COLUMNS:
        if column in {c["name"] for c in inspector.get_columns(table)}:
            continue  # idempotent: already added (a missed re-stamp)
        op.add_column(table, sa.Column(column, sa.Text(), nullable=True))


def downgrade():
    for table, column in _COLUMNS:
        op.drop_column(table, column)
