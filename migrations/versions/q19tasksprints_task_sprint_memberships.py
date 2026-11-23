"""Add task sprint assignment and sprint membership history (SPRINT-5, task c6cd407d)

Revision ID: q19tasksprints
Revises: s18clientaudit
Create Date: 2026-11-22

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 19) for task c6cd407d-0097-4075-a506-83929c20a3fc. The
number came from the server, not from reading the max and adding one.

Lands ``tasks.sprint_id`` (FK -> ``sprints``, no ON DELETE: sprints are only
deleted with their project, after its tasks) + ``tasks.sprint_entered_at`` and
the append-only ``sprint_memberships`` history (``models.SprintMembership``,
``SPRINTS_DEEPDIVE.md`` §4.4). History FKs CASCADE (project, sprint); the entity
pointer is a bare ``entity_pubid`` so history outlives the task or epic. The
DynamoDB twin needs no DDL (``SPITEM#``/``SPHIST#`` items, existing GSI1).

Additive and nullable: rollback is the previous image with these left in
place; run ``alembic stamp s18clientaudit`` before rolling the Postgres server back.
Rolling forward again needs no stamp: ``upgrade()`` skips what already exists
(inspector guards), so ``alembic upgrade head`` at boot succeeds after that
rollback.
Chained onto ``s18clientaudit``, the single head once the portal stack
(``p12sprints`` -> o10 -> p14 -> q16 -> r17 -> s18) lands on ``main`` first
(coordinator, 2026-11-22); it was ``p12sprints`` before that re-chain.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID

revision = "q19tasksprints"
down_revision = "s18clientaudit"
branch_labels = None
depends_on = None

_LEFT_REASONS = ("moved", "carried_over", "sprint_cancelled", "removed", "deleted",
                 "backfill")


def upgrade():
    insp = sa.inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns("tasks")}
    if "sprint_id" not in cols:
        op.add_column("tasks", sa.Column("sprint_id", sa.Integer(), nullable=True))
    if "sprint_entered_at" not in cols:
        op.add_column("tasks", sa.Column("sprint_entered_at", sa.DateTime(timezone=True),
                                         nullable=True))
    if "tasks_sprint_id_fkey" not in {f["name"] for f in insp.get_foreign_keys("tasks")}:
        op.create_foreign_key("tasks_sprint_id_fkey", "tasks", "sprints",
                              ["sprint_id"], ["id"])
    if "ix_tasks_sprint" not in {i["name"] for i in insp.get_indexes("tasks")}:
        op.create_index("ix_tasks_sprint", "tasks", ["sprint_id"])
    if "ck_tasks_sprint_pair" not in {c["name"] for c in insp.get_check_constraints("tasks")}:
        op.create_check_constraint("ck_tasks_sprint_pair", "tasks",
                                   "(sprint_id IS NULL) = (sprint_entered_at IS NULL)")
    if "sprint_memberships" in insp.get_table_names():
        return
    op.create_table(
        "sprint_memberships",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_pubid", PGUUID(as_uuid=False), nullable=False),
        sa.Column("entity_key", sa.Text(), nullable=True),
        sa.Column("sprint_id", sa.Integer(), nullable=False),
        sa.Column("sprint_key", sa.Text(), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("left_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("left_reason", sa.Text(), nullable=False),
        sa.Column("to_sprint_key", sa.Text(), nullable=True),
        sa.Column("actor_sub", sa.Text(), nullable=True),
        sa.Column("actor_label", sa.Text(), nullable=True),
        sa.Column("entity_version", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["sprint_id"], ["sprints.id"], ondelete="CASCADE"),
        sa.CheckConstraint("entity_type IN ('task', 'epic')",
                           name="ck_sprint_memberships_entity_type"),
        sa.CheckConstraint(
            "left_reason IN (" + ", ".join(f"'{r}'" for r in _LEFT_REASONS) + ")",
            name="ck_sprint_memberships_left_reason"),
        sa.CheckConstraint("left_at >= joined_at", name="ck_sprint_memberships_order"),
        sa.CheckConstraint("(entity_type = 'task') = (entity_version IS NOT NULL)",
                           name="ck_sprint_memberships_version"),
    )
    op.create_index("ix_sprint_memberships_entity", "sprint_memberships",
                    ["project_id", "entity_type", "entity_pubid", "joined_at"])
    op.create_index("ix_sprint_memberships_sprint_left", "sprint_memberships",
                    ["sprint_id", "left_at"])


def downgrade():
    op.drop_table("sprint_memberships")
    op.drop_constraint("ck_tasks_sprint_pair", "tasks", type_="check")
    op.drop_index("ix_tasks_sprint", table_name="tasks")
    op.drop_constraint("tasks_sprint_id_fkey", "tasks", type_="foreignkey")
    op.drop_column("tasks", "sprint_entered_at")
    op.drop_column("tasks", "sprint_id")
