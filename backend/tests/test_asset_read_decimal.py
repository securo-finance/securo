"""Asset responses carry money and quantities as Decimal (ADR 0008, issue #688).

A float field rounded what the columns hold: the valuation ceiling
9999999999999.999999 went out as 10000000000000.0, past the column, and a
six-decimal quantity lost its last digits. As Decimal they go out as JSON
strings with every digit, the way transaction amounts already do.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.schemas.asset import (
    AssetRead,
    AssetTransactionRead,
    AssetValueRead,
    PortfolioInvestedPoint,
)
from app.schemas.asset_group import AssetGroupRead

CEILING = "9999999999999.999999"


def test_a_valuation_at_the_ceiling_keeps_its_digits():
    read = AssetValueRead(
        id=uuid.uuid4(),
        asset_id=uuid.uuid4(),
        amount=Decimal(CEILING),
        date=date(2026, 1, 15),
        source="manual",
    )

    assert read.model_dump(mode="json")["amount"] == CEILING


def test_a_holding_keeps_six_decimal_units_and_values():
    read = AssetRead(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="Fund",
        type="fund",
        currency="BRL",
        units=Decimal("1234567.123457"),
        valuation_method="market_price",
        is_archived=False,
        position=0,
        current_value=Decimal(CEILING),
        last_price=Decimal("8100.000001"),
    )

    body = read.model_dump(mode="json")
    assert body["units"] == "1234567.123457"
    assert body["current_value"] == CEILING
    assert body["last_price"] == "8100.000001"


@pytest.mark.parametrize("field", ["quantity", "price", "fee"])
def test_a_trade_keeps_its_six_decimals(field):
    values = {"quantity": Decimal("1"), "price": Decimal("1"), "fee": Decimal("0")}
    values[field] = Decimal("123456789.123457")
    read = AssetTransactionRead(
        id=uuid.uuid4(),
        asset_id=uuid.uuid4(),
        kind="buy",
        date=date(2026, 1, 15),
        source="manual",
        **values,
    )

    assert read.model_dump(mode="json")[field] == "123456789.123457"


def test_wallet_totals_and_invested_points_are_decimal():
    group = AssetGroupRead(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="Wallet",
        current_value=Decimal("9999999999999.99"),
        current_value_primary=Decimal("0.07"),
    )
    point = PortfolioInvestedPoint(date=date(2026, 1, 15), amount=Decimal("9999999999999.99"))

    assert group.model_dump(mode="json")["current_value"] == "9999999999999.99"
    assert group.model_dump(mode="json")["current_value_primary"] == "0.07"
    assert point.model_dump(mode="json")["amount"] == "9999999999999.99"
