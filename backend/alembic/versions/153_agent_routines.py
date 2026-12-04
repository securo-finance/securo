"""routines: work an agent does on its own, on a schedule (ADR 0070)

Revision ID: 153
Revises: 152
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "153"
down_revision = "152"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_routines",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_id", UUID(as_uuid=True), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("schedule", sa.JSON(), nullable=False),
        sa.Column("notify", sa.String(10), nullable=False, server_default="new"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("paused_reason", sa.String(40), nullable=True),
        sa.Column("failures_in_row", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_agent_routines_workspace_id", "agent_routines", ["workspace_id"])
    op.create_index("ix_agent_routines_agent_id", "agent_routines", ["agent_id"])
    op.create_index("ix_agent_routines_next_run_at", "agent_routines", ["next_run_at"])
    op.create_table(
        "agent_routine_runs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("routine_id", UUID(as_uuid=True), sa.ForeignKey("agent_routines.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger", sa.String(10), nullable=False, server_default="schedule"),
        sa.Column("status", sa.String(10), nullable=False, server_default="queued"),
        sa.Column("conversation_id", UUID(as_uuid=True), sa.ForeignKey("agent_conversations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("report_title", sa.String(200), nullable=True),
        sa.Column("report", sa.Text(), nullable=True),
        sa.Column("error", sa.String(300), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("routine_id", "scheduled_for", name="uq_agent_routine_runs_slot"),
    )
    op.create_index("ix_agent_routine_runs_workspace_id", "agent_routine_runs", ["workspace_id"])
    op.create_index("ix_agent_routine_runs_routine_created", "agent_routine_runs", ["routine_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_agent_routine_runs_routine_created", table_name="agent_routine_runs")
    op.drop_index("ix_agent_routine_runs_workspace_id", table_name="agent_routine_runs")
    op.drop_table("agent_routine_runs")
    op.drop_index("ix_agent_routines_next_run_at", table_name="agent_routines")
    op.drop_index("ix_agent_routines_agent_id", table_name="agent_routines")
    op.drop_index("ix_agent_routines_workspace_id", table_name="agent_routines")
    op.drop_table("agent_routines")
