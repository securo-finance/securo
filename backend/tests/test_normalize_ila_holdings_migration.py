import runpy
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue


@pytest.mark.parametrize(
    ("currency", "growth_type", "expected_growth"),
    [("ILA", "absolute", Decimal("0.25")), ("ILA", "percentage", 25), ("ILS", "absolute", 25)],
)
async def test_upgrade_scales_only_agorot_once(
    session, test_workspace, test_user, currency, growth_type, expected_growth
):
    asset = Asset(
        user_id=test_user.id, workspace_id=test_workspace.id, type="stock", name="TEVA",
        ticker="TEVA.TA", valuation_method="market_price", units=10, currency=currency,
        last_price=6540, purchase_price=60050, sell_price=62000, average_price=6005,
        realized_gain=-125, purchase_price_primary=60050, growth_type=growth_type, growth_rate=25,
    )
    session.add(asset)
    await session.flush()
    first = AssetValue(
        asset_id=asset.id, workspace_id=test_workspace.id, date=date(2026, 11, 23),
        amount=60000, price=6000, gross_amount=None,
    )
    second = AssetValue(
        asset_id=asset.id, workspace_id=test_workspace.id, date=date(2026, 11, 24),
        amount=65400, price=6540, gross_amount=65500,
    )
    buy = AssetTransaction(
        asset_id=asset.id, workspace_id=test_workspace.id, date=first.date,
        kind="buy", quantity=10, price=6000, fee=50,
        source_currency="USD", source_price=Decimal("19.25"),
    )
    plain = AssetTransaction(
        asset_id=asset.id, workspace_id=test_workspace.id, date=second.date,
        kind="buy", quantity=5, price=6540, fee=0,
    )
    session.add_all([first, second, buy, plain])
    await session.flush()

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    (path,) = versions.glob("*_normalize_ila_holdings.py")
    upgrade = runpy.run_path(str(path))["upgrade"]

    def migrate(conn):
        with Operations.context(MigrationContext.configure(conn)) as ops:
            # The suite creates today's schema. Start at the previous revision.
            ops.drop_column("assets", "legacy_agorot_imports")
            upgrade()
            upgrade()

    connection = await session.connection()
    await connection.run_sync(migrate)
    for row in (asset, first, second, buy, plain):
        await session.refresh(row)

    scale = Decimal("0.01") if currency == "ILA" else Decimal(1)
    assert asset.currency == "ILS"
    assert asset.legacy_agorot_imports is (currency == "ILA")
    assert asset.units == buy.quantity == 10
    assert asset.last_price == 6540 * scale
    assert asset.purchase_price == 60050 * scale
    assert asset.sell_price == 62000 * scale
    assert asset.average_price == 6005 * scale
    assert asset.realized_gain == -125 * scale
    assert asset.growth_rate == expected_growth
    assert asset.purchase_price_primary == (None if currency == "ILA" else 60050)
    assert (first.amount, first.price, first.gross_amount) == (60000 * scale, 6000 * scale, None)
    assert (second.amount, second.price, second.gross_amount) == (
        65400 * scale, 6540 * scale, 65500 * scale,
    )
    assert (buy.price, buy.fee) == (6000 * scale, 50 * scale)
    assert (buy.source_currency, buy.source_price) == ("USD", Decimal("19.25"))
    assert plain.price == 6540 * scale
    # The agorot the file stated stay the import fingerprint of a plain row.
    assert (plain.source_currency, plain.source_price) == (
        ("ILA", Decimal(6540)) if currency == "ILA" else (None, None)
    )
