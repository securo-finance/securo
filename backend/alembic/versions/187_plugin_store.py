"""plugin_store: what a plugin keeps in a workspace, by key (issue #2581, ADR 0118)

Revision ID: 187
Revises: 186
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "187"
down_revision = "186"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plugin_store",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id", UUID(as_uuid=True), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("plugin_id", sa.String(120), nullable=False),
        sa.Column("key", sa.String(200), nullable=False),
        sa.Column("value", sa.JSON(), nullable=True),
        sa.Column("sealed", sa.Text(), nullable=True),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("workspace_id", "plugin_id", "key", name="uq_plugin_store_key"),
    )
    op.create_index("ix_plugin_store_workspace_id", "plugin_store", ["workspace_id"])


def downgrade() -> None:
    # What plugins kept goes with it: export it first ("Export my data") to keep a copy.
    op.drop_index("ix_plugin_store_workspace_id", table_name="plugin_store")
    op.drop_table("plugin_store")
