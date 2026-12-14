"""custom benchmarks: workspace-owned blended performance benchmarks

Revision ID: 157
Revises: 156
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "157"
down_revision: Union[str, None] = "156"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "custom_benchmarks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_custom_benchmarks_workspace_id", "custom_benchmarks", ["workspace_id"])

    op.create_table(
        "custom_benchmark_components",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "benchmark_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("custom_benchmarks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("exchange", sa.String(64), nullable=True),
        sa.Column("weight", sa.Numeric(precision=6, scale=2), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "benchmark_id",
            "provider",
            "symbol",
            name="uq_custom_benchmark_component_symbol",
        ),
    )
    op.create_index(
        "ix_custom_benchmark_components_workspace_id",
        "custom_benchmark_components",
        ["workspace_id"],
    )
    op.create_index(
        "ix_custom_benchmark_components_benchmark_id",
        "custom_benchmark_components",
        ["benchmark_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_custom_benchmark_components_benchmark_id", table_name="custom_benchmark_components")
    op.drop_index("ix_custom_benchmark_components_workspace_id", table_name="custom_benchmark_components")
    op.drop_table("custom_benchmark_components")
    op.drop_index("ix_custom_benchmarks_workspace_id", table_name="custom_benchmarks")
    op.drop_table("custom_benchmarks")
