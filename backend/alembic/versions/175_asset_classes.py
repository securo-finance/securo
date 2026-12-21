"""asset classes and target allocation

Revision ID: 175
Revises: 174
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "175"
down_revision = "174"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_classes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("icon", sa.String(length=50), nullable=False, server_default="layers"),
        sa.Column("color", sa.String(length=7), nullable=False, server_default="#0EA5E9"),
        sa.Column("target_percentage", sa.Numeric(5, 2), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source", sa.String(length=128), nullable=False, server_default="manual"),
        sa.Column("external_key", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "workspace_id", "name", name="uq_asset_classes_workspace_name"
        ),
    )
    op.create_index(
        "ix_asset_classes_workspace_id",
        "asset_classes",
        ["workspace_id"],
        unique=False,
    )
    op.add_column(
        "assets",
        sa.Column("asset_class_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "assets",
        sa.Column("asset_class_source", sa.String(length=128), nullable=True),
    )
    op.create_foreign_key(
        "fk_assets_asset_class_id",
        "assets",
        "asset_classes",
        ["asset_class_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_assets_asset_class_id", "assets", ["asset_class_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_assets_asset_class_id", table_name="assets")
    op.drop_constraint("fk_assets_asset_class_id", "assets", type_="foreignkey")
    op.drop_column("assets", "asset_class_source")
    op.drop_column("assets", "asset_class_id")
    op.drop_index("ix_asset_classes_workspace_id", table_name="asset_classes")
    op.drop_table("asset_classes")
