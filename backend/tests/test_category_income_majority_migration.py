"""Migration 170: a category whose credits outweigh its debits is income."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

(_MIGRATION_PATH,) = (
    Path(__file__).resolve().parent.parent / "alembic" / "versions"
).glob("*_category_income_credit_majority.py")
_SPEC = importlib.util.spec_from_file_location("category_income_majority_migration", _MIGRATION_PATH)
assert _SPEC is not None and _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)

# Category id: whether it already has the flag, and its (type, amount) rows.
_CATEGORIES = {
    # A salary the person made, with one fee charged to it: the case of #1034.
    "salary": (False, [("credit", "5000")] * 80 + [("debit", "55.37")]),
    # Many small fees and one large payment: the amount decides, not the count.
    "freelance": (False, [("credit", "900")] + [("debit", "3")] * 5),
    # Spending with refunds stays money back.
    "groceries": (False, [("debit", "100"), ("debit", "80"), ("credit", "30")]),
    # A refund as large as its purchase is not income either.
    "trip": (False, [("debit", "400"), ("credit", "400")]),
    "rent": (False, [("debit", "1200")]),
    "empty": (False, []),
    # Already marked: the upgrade leaves it as it is.
    "bonus": (True, [("debit", "10")]),
}


def _marked() -> set[str]:
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            for ddl in (
                "CREATE TABLE categories (id VARCHAR PRIMARY KEY, is_income BOOLEAN NOT NULL)",
                "CREATE TABLE transactions (id INTEGER PRIMARY KEY, category_id VARCHAR, "
                "type VARCHAR, amount NUMERIC(15, 2), has_category_lines BOOLEAN NOT NULL DEFAULT 0)",
                "CREATE TABLE transaction_category_lines "
                "(transaction_id INTEGER, category_id VARCHAR, amount NUMERIC(15, 2))",
                # Uncategorised rows of both types must not decide anything.
                "INSERT INTO transactions (category_id, type, amount) "
                "VALUES (NULL, 'debit', 999), (NULL, 'credit', 999)",
                "INSERT INTO categories VALUES ('line-income', 0), ('line-spending', 0)",
                # A split row counts for its lines' categories by each line's
                # amount, never by the whole row's.
                "INSERT INTO transactions (id, type, amount, has_category_lines) "
                "VALUES (100, 'credit', 1000, 1), (101, 'debit', 300, 1)",
                "INSERT INTO transaction_category_lines VALUES "
                "(100, 'line-income', 700), (100, 'line-spending', 300), "
                "(101, 'line-income', 300), (101, 'line-spending', 0)",
                "INSERT INTO transactions (category_id, type, amount) "
                "VALUES ('line-spending', 'debit', 500)",
            ):
                conn.execute(sa.text(ddl))
            for id_, (flag, rows) in _CATEGORIES.items():
                conn.execute(
                    sa.text("INSERT INTO categories VALUES (:id, :flag)"), {"id": id_, "flag": flag}
                )
                for type_, amount in rows:
                    conn.execute(
                        sa.text(
                            "INSERT INTO transactions (category_id, type, amount) "
                            "VALUES (:id, :type, :amount)"
                        ),
                        {"id": id_, "type": type_, "amount": amount},
                    )
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            return set(conn.scalars(sa.text("SELECT id FROM categories WHERE is_income")))
    finally:
        engine.dispose()


def test_upgrade_marks_the_categories_whose_credits_outweigh_their_debits():
    assert _marked() == {"salary", "freelance", "bonus", "line-income"}


def test_the_migration_follows_169():
    assert (migration.revision, migration.down_revision) == ("170", "169")
