"""Add agent_runs (TELEM-2 98603ad7: agent-run v1 telemetry ingestion)

Revision ID: o13agentruns
Revises: n9deletedtasks
Create Date: 2026-11-21

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 13) for task 98603ad7-ea73-4340-a357-e26f5b39bb06. The
number came from the server, not from reading the max and adding one. Values
10-12 belong to other in-flight lanes, whose revisions also descend from
``n9deletedtasks``. Whichever lane lands second re-points its ``down_revision``
(or adds a merge revision) when it merges ``main`` in -- the implementer's job,
never the integrator's.

SCHEMA ONLY. Lands ``agent_runs``: one row per ``(project, run_id)``, replaced by
every applied post (``models.AgentRun``; contract in DECISIONS.md, TELEM-1). The
prompt-blob table of the deep-dive is NOT here: it is CCPLUGIN-11's.

The DynamoDB twin needs no DDL: ``PK=P#<slug>, SK=RUN#<run_id>`` plus its
``RUNIDX#<run_id>`` pointer on the existing GSI1/GSI2/GSI4.

Additive: ROLLBACK IS THE PREVIOUS IMAGE WITH THIS TABLE LEFT IN PLACE. Old code
never names it. Before rolling the Postgres server back run ``alembic stamp
n9deletedtasks`` (the table stays), and before rolling forward again run
``alembic stamp o13agentruns``. The DynamoDB deployment has no alembic.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID

revision = "o13agentruns"
down_revision = "n9deletedtasks"
branch_labels = None
depends_on = None


def upgrade():
    ts = sa.DateTime(timezone=True)
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer,
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", PGUUID(as_uuid=False), nullable=False),
        sa.Column("agent_sub", sa.Text, nullable=False),
        sa.Column("task_public_id", PGUUID(as_uuid=False)),
        sa.Column("task_missing", sa.Boolean, nullable=False),
        sa.Column("parent_run_id", PGUUID(as_uuid=False)),
        sa.Column("parent_missing", sa.Boolean, nullable=False),
        sa.Column("chain_run_id", PGUUID(as_uuid=False)),
        sa.Column("chain_step", sa.Text),
        sa.Column("session_ref", sa.Text),
        sa.Column("started_at", ts, nullable=False),
        sa.Column("prompt", JSONB),
        sa.Column("first_received_at", ts, nullable=False),
        sa.Column("seq", sa.BigInteger, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("agent_label", sa.Text),
        sa.Column("binding_source", sa.Text),
        sa.Column("producer", JSONB),
        sa.Column("events", JSONB),
        sa.Column("ended_at", ts),
        sa.Column("last_activity_at", ts),
        sa.Column("wall_seconds", sa.BigInteger),
        sa.Column("active_seconds", sa.BigInteger),
        sa.Column("human_wait_seconds", sa.BigInteger),
        sa.Column("usage", JSONB),
        sa.Column("human", JSONB),
        sa.Column("errors", JSONB),
        sa.Column("producer_cost", JSONB),
        sa.Column("shared_prompts", sa.Boolean),
        sa.Column("last_received_at", ts, nullable=False),
        sa.UniqueConstraint("project_id", "run_id", name="uq_agent_runs_project_run"),
        sa.CheckConstraint(
            "status IN ('running', 'blocked', 'completed', 'released', 'aborted')",
            name="ck_agent_runs_status"),
        sa.CheckConstraint("source IN ('producer', 'reaped')", name="ck_agent_runs_source"),
        sa.CheckConstraint(
            "source <> 'reaped' OR status IN ('completed', 'released', 'aborted')",
            name="ck_agent_runs_reaped_closed"),
        sa.CheckConstraint("seq >= 0", name="ck_agent_runs_seq"),
    )
    op.create_index("ix_agent_runs_task", "agent_runs",
                    ["project_id", "task_public_id", "started_at", "run_id"])
    op.create_index("ix_agent_runs_started", "agent_runs",
                    ["project_id", "started_at", "run_id"])
    # Room on each page for HOT updates: a steady-state post rewrites the row
    # but no indexed column (performance-reviewer).
    op.execute("ALTER TABLE agent_runs SET (fillfactor = 80)")
    op.create_index("ix_agent_runs_open", "agent_runs", ["project_id", "started_at"],
                    postgresql_where=sa.text("status IN ('running', 'blocked')"))


def downgrade():
    op.drop_table("agent_runs")
