"""local plugins: where a workspace's installed copy came from, whether it's on,
the public version under a local copy, and the name of an integration only the
other copy has (issue #2702)

Every plugin installed until now came from the catalog and is on.

Revision ID: 186
Revises: 185
"""

import sqlalchemy as sa

from alembic import op

revision = "186"
down_revision = "185"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workspace_plugins", sa.Column("source", sa.String(16), nullable=False, server_default="catalog")
    )
    op.add_column(
        "workspace_plugins", sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true())
    )
    op.add_column("workspace_plugins", sa.Column("public_version", sa.String(32), nullable=True))
    op.add_column("workspace_plugins", sa.Column("public_commit", sa.String(40), nullable=True))
    op.add_column("workspace_plugins", sa.Column("public_manifest", sa.JSON(), nullable=True))
    op.add_column("plugin_connections", sa.Column("integration_name", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("plugin_connections", "integration_name")
    op.drop_column("workspace_plugins", "public_manifest")
    op.drop_column("workspace_plugins", "public_commit")
    op.drop_column("workspace_plugins", "public_version")
    op.drop_column("workspace_plugins", "enabled")
    op.drop_column("workspace_plugins", "source")
