"""Add hybrid org network columns and tables.

Revision ID: 0007_org_network
Revises: 0006_task_audio
Create Date: 2026-12-10
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0007_org_network"
down_revision = "0006_task_audio"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("node_type", sa.Text(), nullable=False, server_default="human_bs"))
    op.add_column("agents", sa.Column("capability_weights", postgresql.JSONB(), nullable=True))
    op.add_column("agents", sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "org_runs",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("org_id", sa.Text(), nullable=False, server_default="default"),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("caller_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("dag_plan", postgresql.JSONB(), nullable=True),
        sa.Column("memory_hits", postgresql.JSONB(), nullable=True),
        sa.Column("final_output", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("org_runs_status_idx", "org_runs", ["status"])
    op.create_index("org_runs_org_idx", "org_runs", ["org_id"])

    op.create_table(
        "org_subtasks",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("run_id", sa.Text(), sa.ForeignKey("org_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.Text(), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("assigned_node_id", sa.Text(), sa.ForeignKey("agents.id"), nullable=True),
        sa.Column("node_type", sa.Text(), nullable=False),
        sa.Column("skill", sa.Text(), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False, server_default=""),
        sa.Column("stage_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("depends_on", postgresql.JSONB(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False, unique=True),
        sa.Column("sla_deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reroute_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("org_subtasks_run_idx", "org_subtasks", ["run_id"])
    op.create_index("org_subtasks_node_idx", "org_subtasks", ["assigned_node_id"])

    op.create_table(
        "org_memories",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("org_id", sa.Text(), nullable=False, server_default="default"),
        sa.Column("memory_type", sa.Text(), nullable=False, server_default="semantic"),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", postgresql.JSONB(), nullable=True),
        sa.Column("provenance", postgresql.JSONB(), nullable=True),
        sa.Column("importance", sa.Float(), nullable=False, server_default="0.7"),
        sa.Column("access_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("org_memories_scope_idx", "org_memories", ["scope"])
    op.create_index("org_memories_org_idx", "org_memories", ["org_id"])


def downgrade() -> None:
    op.drop_index("org_memories_org_idx", table_name="org_memories")
    op.drop_index("org_memories_scope_idx", table_name="org_memories")
    op.drop_table("org_memories")
    op.drop_index("org_subtasks_node_idx", table_name="org_subtasks")
    op.drop_index("org_subtasks_run_idx", table_name="org_subtasks")
    op.drop_table("org_subtasks")
    op.drop_index("org_runs_org_idx", table_name="org_runs")
    op.drop_index("org_runs_status_idx", table_name="org_runs")
    op.drop_table("org_runs")
    op.drop_column("agents", "last_heartbeat_at")
    op.drop_column("agents", "capability_weights")
    op.drop_column("agents", "node_type")
