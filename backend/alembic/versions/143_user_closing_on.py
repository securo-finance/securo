"""the date a managed instance's operator closes an account on

Set when the operator schedules the closing (#1974, ADR 0059) and cleared
when it is undone. While set, the account reads and exports and writes
nothing; on or after it, the operator may delete the account as ADR 0047
says. Null for every account today.

Revision ID: 143
Revises: 142
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "143"
down_revision: Union[str, None] = "142"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("closing_on", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "closing_on")
