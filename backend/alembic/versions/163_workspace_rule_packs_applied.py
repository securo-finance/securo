"""workspaces.rule_packs_applied: the built-in rule pack versions a workspace has

Revision ID: 163
Revises: 162

Per pack id, the version and checksum last brought into the workspace, by
installing the pack or by the startup refresh (ADR 0079). Null for every
existing workspace: the refresh reads that as the last release before
refreshes existed.
"""
import sqlalchemy as sa

from alembic import op

revision = "163"
down_revision = "162"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspaces", sa.Column("rule_packs_applied", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("workspaces", "rule_packs_applied")
