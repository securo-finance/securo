"""Convert agorot-denominated holdings and their history to shekels.

Revision ID: 163
Revises: 162
"""

from alembic import op

revision = "163"
down_revision = "162"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The parent's original currency identifies the affected history and ledger.
    # Update the parent last so applying the conversion again finds no ILA rows.
    op.execute("""
        UPDATE asset_values
        SET amount = amount * 0.01,
            price = price * 0.01,
            gross_amount = gross_amount * 0.01
        WHERE asset_id IN (SELECT id FROM assets WHERE currency = 'ILA')
    """)
    # A row imported without a conversion keeps the file's agorot price as its
    # source, so uploading the same file again still finds it.
    op.execute("""
        UPDATE asset_transactions
        SET source_currency = COALESCE(source_currency, 'ILA'),
            source_price = CASE WHEN source_currency IS NULL THEN price
                                ELSE source_price END,
            price = price * 0.01,
            fee = fee * 0.01
        WHERE asset_id IN (SELECT id FROM assets WHERE currency = 'ILA')
    """)
    op.execute("""
        UPDATE assets
        SET currency = 'ILS',
            last_price = last_price * 0.01,
            purchase_price = purchase_price * 0.01,
            sell_price = sell_price * 0.01,
            average_price = average_price * 0.01,
            realized_gain = realized_gain * 0.01,
            growth_rate = CASE WHEN growth_type = 'absolute' THEN growth_rate * 0.01
                               ELSE growth_rate END,
            purchase_price_primary = NULL
        WHERE currency = 'ILA'
    """)


def downgrade() -> None:
    # Existing ILS holdings cannot be distinguished from converted ones.
    pass
