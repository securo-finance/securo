"""the operator can suspend an account across the workspaces it created (#1970)

`users.suspended_at` says the account is suspended; `workspaces.account_suspended_at`
marks each workspace it created, apart from the administrator's `status`.

Revision ID: 142
Revises: 141
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "142"
down_revision: Union[str, None] = "141"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("workspaces", sa.Column("account_suspended_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("workspaces", "account_suspended_at")
    op.drop_column("users", "suspended_at")
