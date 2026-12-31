"""scripts plugins ship for their widgets, kept per commit as logos are (issue #2745, ADR 0113)

Revision ID: 185
Revises: 184
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "185"
down_revision = "184"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plugin_scripts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("plugin_id", sa.String(120), nullable=False),
        sa.Column("commit", sa.String(40), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("plugin_id", "commit", "key", name="uq_plugin_scripts_plugin_commit_key"),
    )
    op.create_index("ix_plugin_scripts_sha256", "plugin_scripts", ["sha256"])


def downgrade() -> None:
    op.drop_index("ix_plugin_scripts_sha256", table_name="plugin_scripts")
    op.drop_table("plugin_scripts")
