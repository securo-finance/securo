"""Migration 169: which existing categories the upgrade marks as income."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

(_MIGRATION_PATH,) = (
    Path(__file__).resolve().parent.parent / "alembic" / "versions"
).glob("*_category_is_income.py")
_SPEC = importlib.util.spec_from_file_location("category_is_income_migration", _MIGRATION_PATH)
assert _SPEC is not None and _SPEC.loader is not None
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)

# Category id: name, group, and the types of its transactions.
_CATEGORIES = {
    "salary": ("Salary & Income", None, []),
    "grouped": ("Bonus", "income", ["credit", "debit"]),
    "freelance": ("Freelance", "work", ["credit", "credit"]),
    "mixed": ("Groceries", "home", ["credit", "debit"]),
    "spending": ("Rent", "home", ["debit"]),
    "empty": ("Unused", None, []),
    "line-credit": ("Rent received", None, []),
    "line-mixed": ("Trips", None, ["credit"]),
}


def test_upgrade_marks_default_and_credit_only_categories():
    """A category the person made for income keeps counting as income. One
    that mixes credits and debits is left for them to mark. A split row
    counts for the categories of its lines."""
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            for ddl in (
                "CREATE TABLE category_groups (id VARCHAR PRIMARY KEY, name VARCHAR)",
                "CREATE TABLE categories (id VARCHAR PRIMARY KEY, name VARCHAR, group_id VARCHAR)",
                "CREATE TABLE transactions (id INTEGER PRIMARY KEY, category_id VARCHAR, "
                "type VARCHAR, has_category_lines BOOLEAN NOT NULL DEFAULT 0)",
                "CREATE TABLE transaction_category_lines (transaction_id INTEGER, category_id VARCHAR)",
                "INSERT INTO category_groups VALUES ('income', 'Income'), ('work', 'Work'), ('home', 'Home')",
                # Uncategorized rows of both types must not decide anything.
                "INSERT INTO transactions (category_id, type) VALUES (NULL, 'debit'), (NULL, 'credit')",
                "INSERT INTO transactions (id, type, has_category_lines) VALUES (100, 'credit', 1), (101, 'debit', 1)",
                "INSERT INTO transaction_category_lines VALUES "
                "(100, 'line-credit'), (101, 'line-mixed'), (101, 'spending')",
            ):
                conn.execute(sa.text(ddl))
            for id_, (name, group, types) in _CATEGORIES.items():
                conn.execute(
                    sa.text("INSERT INTO categories VALUES (:id, :name, :group)"),
                    {"id": id_, "name": name, "group": group},
                )
                for type_ in types:
                    conn.execute(
                        sa.text("INSERT INTO transactions (category_id, type) VALUES (:id, :type)"),
                        {"id": id_, "type": type_},
                    )
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            marked = set(conn.scalars(sa.text("SELECT id FROM categories WHERE is_income")))
    finally:
        engine.dispose()
    assert marked == {"salary", "grouped", "freelance", "line-credit"}
