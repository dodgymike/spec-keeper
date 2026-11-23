"""Add projects.sprint_policy and projects.sprint_enforce_after (SPRINT-12, task 92f5075f)

Revision ID: u23sprintpolicy
Revises: t22claimsprint
Create Date: 2026-11-23

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 23) for task 92f5075f-1b2a-414b-8d48-9738927ad08d. The
number came from the server, not from reading the max and adding one.

SCHEMA ONLY. ``SPRINTS_DEEPDIVE.md`` §7.4 (human decision H-S6 = A): a
per-project ``sprint_policy`` of ``off``, ``advisory`` or ``enforced``, plus an
informational ``sprint_enforce_after`` date. Both nullable with NO default and no
backfill: NULL policy means "never set", which follows the server default
``SPRINT_POLICY_DEFAULT`` (``off`` unless configured), so every existing project
keeps today's behaviour. A CHECK pins the three values. Catalog-only: nullable
columns with no default need no table rewrite; the CHECK is added NOT VALID and
then validated (a scan of ``projects``, a few hundred rows at most, under SHARE
UPDATE EXCLUSIVE, which does not block reads or writes). ``upgrade()`` skips what
already exists, so a roll-forward after a rollback that forgot to re-stamp cannot
crash-loop the entrypoint.

The DynamoDB twin needs no DDL: the two attributes on the project META item,
absent on older items (same meaning as NULL).

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THE COLUMNS LEFT IN PLACE. Old code
never names them, so while it runs no project is checked (as if every policy were
``off``); stored values survive the round trip. Before rolling the Postgres
server back run ``alembic stamp t22claimsprint`` FROM THE NEW IMAGE, and before
rolling forward again ``alembic stamp u23sprintpolicy``. ``downgrade()`` drops
the columns and loses every project's policy.
"""
from alembic import op
import sqlalchemy as sa

revision = "u23sprintpolicy"
down_revision = "t22claimsprint"
branch_labels = None
depends_on = None

_TABLE = "projects"
_CHECK = "ck_projects_sprint_policy"


def upgrade():
    inspector = sa.inspect(op.get_bind())
    cols = {c["name"] for c in inspector.get_columns(_TABLE)}
    if "sprint_policy" not in cols:
        op.add_column(_TABLE, sa.Column("sprint_policy", sa.Text(), nullable=True))
    if "sprint_enforce_after" not in cols:
        op.add_column(_TABLE, sa.Column("sprint_enforce_after", sa.Date(), nullable=True))
    checks = {c["name"] for c in inspector.get_check_constraints(_TABLE)}
    if _CHECK not in checks:
        op.execute(
            f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CHECK} CHECK "
            "(sprint_policy IS NULL OR sprint_policy IN ('off', 'advisory', 'enforced')) "
            "NOT VALID")
        op.execute(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_CHECK}")


def downgrade():
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "sprint_enforce_after")
    op.drop_column(_TABLE, "sprint_policy")
