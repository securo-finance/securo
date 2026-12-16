"""account_fingerprint and account_connection_links (#1341)

Adds ``accounts.account_fingerprint`` and creates ``account_connection_links``
for cross-connection joint account feeds (backfilling existing connected
accounts).

Revision ID: 168
Revises: 167
"""

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "168"
down_revision = "167"
branch_labels = None
depends_on = None


# Older releases could leave two accounts on one connection with the same
# external id (a reauthorization that created the account again, for one).
# Only one of them can be the connection's active feed for that id, so the
# backfill ranks them: an open account before a closed one, then the one with
# more transactions, then the lowest id. The others get a "rejected" link, which
# keeps them out of sync matching and out of the unique index, and keeps the
# upgrade from stopping on data the person cannot fix while the app is down.
_RANKED_ACCOUNTS_SQL = """
SELECT
    bc.workspace_id AS workspace_id,
    a.id AS account_id,
    a.connection_id AS connection_id,
    COALESCE(a.external_id, CAST(a.id AS TEXT)) AS external_id,
    a.stable_external_id AS stable_external_id,
    bc.last_sync_at AS last_sync_at,
    ROW_NUMBER() OVER (
        PARTITION BY a.connection_id, COALESCE(a.external_id, CAST(a.id AS TEXT))
        ORDER BY
            CASE WHEN a.is_closed THEN 1 ELSE 0 END,
            (SELECT COUNT(*) FROM transactions t WHERE t.account_id = a.id) DESC,
            CAST(a.id AS TEXT)
    ) AS feed_rank
FROM accounts a
JOIN bank_connections bc
  ON bc.id = a.connection_id
 AND a.workspace_id = bc.workspace_id
WHERE a.connection_id IS NOT NULL
"""

_PG_BACKFILL_SQL = (
    """
WITH ranked AS ("""
    + _RANKED_ACCOUNTS_SQL
    + """)
INSERT INTO account_connection_links (
    id, workspace_id, account_id, connection_id,
    external_id, stable_external_id, account_fingerprint,
    is_primary_feed, status, last_synced_at, created_at
)
SELECT
    gen_random_uuid(),
    r.workspace_id,
    r.account_id,
    r.connection_id,
    r.external_id,
    r.stable_external_id,
    NULL,
    r.feed_rank = 1,
    CASE WHEN r.feed_rank = 1 THEN 'active' ELSE 'rejected' END,
    r.last_sync_at,
    now()
FROM ranked r
ON CONFLICT (account_id, connection_id) DO NOTHING
"""
)


def _backfill_account_connection_links() -> None:
    ctx = op.get_context()
    if ctx.dialect.name == "postgresql":
        # Pure SQL, so offline script generation (`alembic upgrade 167:168
        # --sql`) works without calling `fetchall()` on a mock bind.
        op.execute(sa.text(_PG_BACKFILL_SQL))
        return

    if ctx.as_sql:
        return

    bind = op.get_bind()
    rows = bind.execute(sa.text(_RANKED_ACCOUNTS_SQL)).fetchall()
    now_iso = datetime.now(timezone.utc).isoformat()
    for ws_id, acc_id, conn_id, ext_id, stable_id, last_sync, rank in rows:
        keeps_feed = rank == 1
        bind.execute(
            sa.text(
                """
                INSERT INTO account_connection_links (
                    id, workspace_id, account_id, connection_id,
                    external_id, stable_external_id, account_fingerprint,
                    is_primary_feed, status, last_synced_at, created_at
                ) VALUES (
                    :id, :ws_id, :acc_id, :conn_id,
                    :ext_id, :stable_id, NULL,
                    :primary, :status, :last_sync, :created_at
                )
                ON CONFLICT (account_id, connection_id) DO NOTHING
                """
            ),
            {
                "id": uuid.uuid4().hex,
                "ws_id": ws_id,
                "acc_id": acc_id,
                "conn_id": conn_id,
                "ext_id": ext_id,
                "stable_id": stable_id,
                "primary": 1 if keeps_feed else 0,
                "status": "active" if keeps_feed else "rejected",
                "last_sync": last_sync,
                "created_at": now_iso,
            },
        )


_PG_TX_BACKFILL_SQL = """
UPDATE transactions AS t
SET source_connection_id = a.connection_id
FROM accounts AS a
JOIN bank_connections AS bc
  ON bc.id = a.connection_id
 AND a.workspace_id = bc.workspace_id
WHERE t.account_id = a.id
  AND t.source = 'sync'
  AND t.source_connection_id IS NULL
  AND a.connection_id IS NOT NULL
"""


def _backfill_transaction_source_connections() -> None:
    ctx = op.get_context()
    if ctx.dialect.name == "postgresql":
        op.execute(sa.text(_PG_TX_BACKFILL_SQL))
        return
    if ctx.as_sql:
        return
    op.execute(
        sa.text(
            """
            UPDATE transactions
            SET source_connection_id = (
                SELECT a.connection_id
                FROM accounts a
                JOIN bank_connections bc
                  ON bc.id = a.connection_id
                 AND a.workspace_id = bc.workspace_id
                WHERE a.id = transactions.account_id
            )
            WHERE source = 'sync'
              AND source_connection_id IS NULL
            """
        )
    )


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("account_fingerprint", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "transactions",
        sa.Column("source_connection_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index(
        "ix_accounts_account_fingerprint",
        "accounts",
        ["account_fingerprint"],
        unique=False,
    )

    op.create_table(
        "account_connection_links",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("connection_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=False),
        sa.Column("stable_external_id", sa.String(length=255), nullable=True),
        sa.Column("account_fingerprint", sa.String(length=64), nullable=True),
        sa.Column(
            "is_primary_feed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="active",
        ),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["bank_connections.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "account_id",
            "connection_id",
            name="uq_account_connection_links_account_conn",
        ),
    )
    op.create_index(
        "ix_account_connection_links_workspace_id",
        "account_connection_links",
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        "ix_account_connection_links_account_id",
        "account_connection_links",
        ["account_id"],
        unique=False,
    )
    op.create_index(
        "ix_account_connection_links_connection_id",
        "account_connection_links",
        ["connection_id"],
        unique=False,
    )
    op.create_index(
        "ix_account_connection_links_account_fingerprint",
        "account_connection_links",
        ["account_fingerprint"],
        unique=False,
    )
    op.create_index(
        "uq_account_connection_links_conn_ext_active",
        "account_connection_links",
        ["connection_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("status != 'rejected'"),
        sqlite_where=sa.text("status != 'rejected'"),
    )
    op.create_index(
        "uq_account_connection_links_one_active_primary",
        "account_connection_links",
        ["account_id"],
        unique=True,
        postgresql_where=sa.text("is_primary_feed IS TRUE AND status = 'active'"),
        sqlite_where=sa.text("is_primary_feed IS TRUE AND status = 'active'"),
    )

    _backfill_account_connection_links()
    _backfill_transaction_source_connections()


def downgrade() -> None:
    op.drop_index(
        "uq_account_connection_links_one_active_primary",
        table_name="account_connection_links",
    )
    op.drop_index(
        "uq_account_connection_links_conn_ext_active",
        table_name="account_connection_links",
    )
    op.drop_index(
        "ix_account_connection_links_account_fingerprint",
        table_name="account_connection_links",
    )
    op.drop_index(
        "ix_account_connection_links_connection_id",
        table_name="account_connection_links",
    )
    op.drop_index(
        "ix_account_connection_links_account_id",
        table_name="account_connection_links",
    )
    op.drop_index(
        "ix_account_connection_links_workspace_id",
        table_name="account_connection_links",
    )
    op.drop_table("account_connection_links")

    op.drop_index("ix_accounts_account_fingerprint", table_name="accounts")
    op.drop_column("transactions", "source_connection_id")
    op.drop_column("accounts", "account_fingerprint")
