"""Migration 169: which existing categories the upgrade marks as income."""
import importlib.util
import random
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


def _old_selection(conn: sa.Connection) -> set[str]:
    """The credit-only categories as 169 first chose them, with a NOT IN over
    every debit row (#2472): the rewrite must pick exactly the same set."""
    return set(conn.scalars(sa.text(
        """
        SELECT id FROM categories
        WHERE id IN (
            SELECT category_id FROM transactions
            WHERE type = 'credit' AND category_id IS NOT NULL AND NOT has_category_lines
            UNION ALL
            SELECT l.category_id FROM transaction_category_lines l
            JOIN transactions t ON t.id = l.transaction_id WHERE t.type = 'credit'
        )
        AND id NOT IN (
            SELECT category_id FROM transactions
            WHERE type = 'debit' AND category_id IS NOT NULL AND NOT has_category_lines
            UNION ALL
            SELECT l.category_id FROM transaction_category_lines l
            JOIN transactions t ON t.id = l.transaction_id WHERE t.type = 'debit'
        )
        """
    )))


def test_upgrade_picks_the_same_credit_only_categories_as_the_not_in_form():
    """Random rows, plain and split, over categories without a default name
    or group: the grouped query marks exactly what the NOT IN one did, so a
    database that already ran 169 has nothing to redo."""
    rng = random.Random(2472)
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            for ddl in (
                "CREATE TABLE category_groups (id VARCHAR PRIMARY KEY, name VARCHAR)",
                "CREATE TABLE categories (id VARCHAR PRIMARY KEY, name VARCHAR, group_id VARCHAR)",
                "CREATE TABLE transactions (id INTEGER PRIMARY KEY, category_id VARCHAR, "
                "type VARCHAR, has_category_lines BOOLEAN NOT NULL DEFAULT 0)",
                "CREATE TABLE transaction_category_lines (transaction_id INTEGER, category_id VARCHAR)",
            ):
                conn.execute(sa.text(ddl))
            ids = [f"c{i}" for i in range(60)]
            conn.execute(
                sa.text("INSERT INTO categories VALUES (:id, :id, NULL)"),
                [{"id": id_} for id_ in ids],
            )
            for tx_id in range(1, 400):
                type_ = rng.choice(("credit", "credit", "debit"))
                if rng.random() < 0.2:
                    conn.execute(
                        sa.text("INSERT INTO transactions VALUES (:tx, NULL, :type, 1)"),
                        {"tx": tx_id, "type": type_},
                    )
                    conn.execute(
                        sa.text("INSERT INTO transaction_category_lines VALUES (:tx, :cat)"),
                        [{"tx": tx_id, "cat": c} for c in rng.sample(ids, rng.randint(2, 3))],
                    )
                else:
                    category = rng.choice([*ids, None])
                    conn.execute(
                        sa.text("INSERT INTO transactions VALUES (:tx, :cat, :type, 0)"),
                        {"tx": tx_id, "cat": category, "type": type_},
                    )
            expected = _old_selection(conn)
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            marked = set(conn.scalars(sa.text("SELECT id FROM categories WHERE is_income")))
    finally:
        engine.dispose()
    assert expected, "the data should leave some category with credits only"
    assert expected != set(ids), "and some with a debit"
    assert marked == expected
