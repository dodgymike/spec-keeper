"""Add resource_locks (advisory resource leases; LOCK-3)

Revision ID: h1locks
Revises: g1changes
Create Date: 2026-07-26

Lands the ``resource_locks`` table backing advisory mutual exclusion over a NAMED
resource that lives OUTSIDE the server (a deploy wave, a preview environment, a
git worktree, a shared file). This is the FOURTH concurrency guarantee, and it is
orthogonal to the existing three: ``claim-next`` hands an agent WORK, the
``counters``/``reservations`` pair hands it a NAME, and this hands it PERMISSION.

Schema Option A1 (``AGENT_MUTEX_DEEPDIVE.md`` §4.8): ONE row per
``(project_id, resource)``, mutated in place by a single
``INSERT ... ON CONFLICT DO UPDATE ... WHERE ... RETURNING`` — zero rows returned
means held-and-live, which the app maps to 409. That shape is isomorphic to the
DynamoDB twin (one item ``PK=P#<slug>, SK=LOCK#<resource>``, one conditional
``PutItem``), which is what keeps the two backends at parity. Option A2 (append
history rows + a partial unique index like ``uq_one_active_lease``) was rejected
because its steal-on-expiry path needs two statements where DynamoDB needs one.

``fence`` is a monotonic fencing token allocated by the atomic ``counters`` upsert
under namespace ``lock-fence`` (the ``_next_change_seq`` pattern) — never
``reserve_number()``, which would write an audit row + event per acquire, and
never read-max-plus-one.

Timestamps are TIMESTAMPTZ so Postgres round-trips them as aware UTC, matching the
offset-carrying ISO-8601 strings the DynamoDB item stores; otherwise the same
instant would serialise differently per backend.

Additive and inert — no FK dependents, and nothing routes to it until LOCK-4.
"""
from alembic import op
import sqlalchemy as sa

revision = "h1locks"
down_revision = "g1changes"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "resource_locks",
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("holder", sa.Text(), nullable=False),
        sa.Column("fence", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ttl_seconds", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        # The composite PK IS the exclusivity backstop: one row per resource, so a
        # second live holder is physically unstorable.
        sa.PrimaryKeyConstraint("project_id", "resource"),
        sa.CheckConstraint(
            "state IN ('active', 'released', 'expired', 'broken')",
            name="ck_resource_lock_state",
        ),
        sa.CheckConstraint("ttl_seconds > 0", name="ck_resource_lock_ttl_positive"),
    )
    # Serves the default "list the live leases for this project" query.
    op.create_index(
        "ix_resource_locks_project_state", "resource_locks",
        ["project_id", "state"],
    )


def downgrade():
    op.drop_index("ix_resource_locks_project_state", table_name="resource_locks")
    op.drop_table("resource_locks")
