"""Room for the notifications a plugin raises (ADR 0098).

A plugin's notification kind is `plugin:<plugin id>:<key>`: up to 176
characters, so the kind of a notification and of a preference grows from 32
to 180. Its dedup key, `plugin:<event|condition>:<connection id>:<kind
key>:<key>`, is up to 219 characters, so it grows from 160 to 240.

Revision ID: 172
Revises: 171
"""

import sqlalchemy as sa

from alembic import op

revision = "172"
down_revision = "171"
branch_labels = None
depends_on = None

_WIDENED = (
    ("notifications", "kind", 32, 180),
    ("notifications", "dedup_key", 160, 240),
    ("notification_preferences", "kind", 32, 180),
)


def upgrade() -> None:
    for table, column, before, after in _WIDENED:
        op.alter_column(table, column, existing_type=sa.String(before), type_=sa.String(after))


def downgrade() -> None:
    # Only plugins' rows hold the longer values. Notifications are derived and
    # left out of backups (ADR 0041), so they go, and the preferences with them.
    op.execute("DELETE FROM notifications WHERE kind LIKE 'plugin:%'")
    op.execute("DELETE FROM notification_preferences WHERE kind LIKE 'plugin:%'")
    for table, column, before, after in _WIDENED:
        op.alter_column(table, column, existing_type=sa.String(after), type_=sa.String(before))
