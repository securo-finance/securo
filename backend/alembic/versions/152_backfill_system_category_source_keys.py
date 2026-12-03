"""backfill canonical source_key on existing default system categories and groups (#466)

Default categories and groups used to identify themselves only by display name,
so renaming a seeded category (e.g. "Alimentação" -> "Fast Food") caused later
rule-pack or plugin installs to recreate the original system category as a
duplicate. Stamping the canonical key from `default_categories.json` into
`source_key` (keeping `source IS NULL` so defaults stay distinct from plugin
rows) preserves identity across renames.

Idempotent: skips rows that already carry a `source` or `source_key`, skips
non-system rows, and claims at most one row per `(workspace_id, key)` (visible
rows first, lowest id first) so pre-existing duplicates are never double-stamped.
Rows already renamed to a non-default name prior to revision 152 carry no
immutable identifier at revision 151 (name, icon, color and group are all
user-editable) and are deliberately left with `source_key IS NULL` rather than
guessed ambiguously.

Revision ID: 152
Revises: 151
"""

from collections.abc import Callable
from typing import Optional

import sqlalchemy as sa
from sqlalchemy import Connection

from alembic import op
from app.services.category_defaults import (
    default_category_key_for_name,
    default_group_key_for_name,
)

revision = "152"
down_revision = "151"
branch_labels = None
depends_on = None


def _table(name: str) -> sa.TableClause:
    return sa.table(
        name,
        sa.column("id"),
        sa.column("workspace_id"),
        sa.column("name", sa.String),
        sa.column("is_system", sa.Boolean),
        sa.column("is_hidden", sa.Boolean),
        sa.column("source", sa.String),
        sa.column("source_key", sa.String),
    )


def _backfill_table(
    bind: Connection,
    table_name: str,
    key_for_name: Callable[[str], Optional[str]],
) -> int:
    tbl = _table(table_name)
    claimed = {
        (str(row.workspace_id), row.source_key)
        for row in bind.execute(
            sa.select(tbl.c.workspace_id, tbl.c.source_key).where(
                tbl.c.source.is_(None),
                tbl.c.source_key.is_not(None),
            )
        ).fetchall()
    }
    candidates = bind.execute(
        sa.select(tbl.c.id, tbl.c.workspace_id, tbl.c.name)
        .where(
            tbl.c.is_system.is_(True),
            tbl.c.source.is_(None),
            tbl.c.source_key.is_(None),
        )
        .order_by(tbl.c.is_hidden.asc(), tbl.c.id.asc())
    ).fetchall()
    updated = 0
    for row in candidates:
        key = key_for_name(row.name)
        if key is None:
            continue
        slot = (str(row.workspace_id), key)
        if slot in claimed:
            continue
        bind.execute(
            sa.update(tbl)
            .where(
                tbl.c.id == row.id,
                tbl.c.is_system.is_(True),
                tbl.c.source.is_(None),
                tbl.c.source_key.is_(None),
            )
            .values(source_key=key)
        )
        claimed.add(slot)
        updated += 1
    return updated


def backfill_system_source_keys(bind: Connection) -> tuple[int, int]:
    """Stamp `source_key` on existing system categories and category groups.

    Returns `(categories_updated, groups_updated)`.
    """
    categories_updated = _backfill_table(bind, "categories", default_category_key_for_name)
    groups_updated = _backfill_table(bind, "category_groups", default_group_key_for_name)
    return categories_updated, groups_updated


def clear_system_source_keys(bind: Connection) -> None:
    """Remove `source_key` from system defaults (`source IS NULL`), leaving plugins untouched."""
    for table_name in ("categories", "category_groups"):
        tbl = _table(table_name)
        bind.execute(
            sa.update(tbl)
            .where(
                tbl.c.is_system.is_(True),
                tbl.c.source.is_(None),
                tbl.c.source_key.is_not(None),
            )
            .values(source_key=None)
        )


def upgrade() -> None:
    backfill_system_source_keys(op.get_bind())


def downgrade() -> None:
    clear_system_source_keys(op.get_bind())
