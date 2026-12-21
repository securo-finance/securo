"""MCP access to the existing portfolio performance engine."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401
from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.providers.benchmark import BenchmarkHistoryPoint
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY
from mcp_server.tool_modules import TOOL_MODULES

class FakeHistoryProvider:
    async def history(self, provider_name, symbol, start_date, end_date):
        assert (provider_name, symbol) == ("yahoo", "^TEST")
        return [
            BenchmarkHistoryPoint(date(2026, 4, 1), 100.0),
            BenchmarkHistoryPoint(date(2026, 6, 30), 105.0),
        ]


@pytest_asyncio.fixture
async def ctx(test_user) -> CallContext:
    return CallContext(user_id=test_user.id, conversation_id=uuid.uuid4())


@pytest_asyncio.fixture
async def performance_asset(
    session: AsyncSession, test_user, test_workspace
) -> Asset:
    start = date(2026, 4, 1)
    end = date(2026, 6, 30)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Performance fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()
    return asset


def test_registry_exposes_read_only_portfolio_performance():
    spec = REGISTRY["get_portfolio_performance"]
    assert not spec.is_proposal
    assert spec.tags == ["read", "assets"]
    assert TOOL_MODULES["get_portfolio_performance"].value == "assets"
    assert spec.parameters["properties"]["period"]["enum"] == [
        "1m",
        "3m",
        "6m",
        "ytd",
        "1y",
        "3y",
        "5y",
        "all",
    ]
    assert set(spec.parameters["properties"]) == {
        "period",
        "method",
        "asset_group_ids",
        "asset_ids",
        "benchmark_provider",
        "benchmark_symbol",
        "end_date",
        "include_series",
    }


@pytest.mark.asyncio
async def test_portfolio_performance_returns_aligned_summary(
    session: AsyncSession,
    ctx: CallContext,
    performance_asset: Asset,
    monkeypatch,
):
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider",
        lambda: FakeHistoryProvider(),
    )

    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session,
        ctx=ctx,
        period="3m",
        benchmark_provider="yahoo",
        benchmark_symbol="^TEST",
        end_date="2026-06-30",
    )

    assert result["period"] == "3m"
    assert result["end_date"] == "2026-06-30"
    assert result["portfolio_return"] == pytest.approx(10.0)
    assert result["benchmark_return"] == pytest.approx(5.0)
    assert result["excess_return"] == pytest.approx(5.0)
    assert result["benchmarks"][0]["key"] == "yahoo:^TEST"
    assert "points" not in result
    assert "money_weighted" not in result


@pytest.mark.asyncio
async def test_portfolio_performance_can_include_the_chart_series(
    session: AsyncSession,
    ctx: CallContext,
    performance_asset: Asset,
):
    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session,
        ctx=ctx,
        period="3m",
        end_date="2026-06-30",
        include_series=True,
    )

    assert [point["date"] for point in result["points"]] == [
        "2026-04-01",
        "2026-06-30",
    ]
    assert result["points"][-1]["portfolio"] == pytest.approx(10.0)


@pytest.mark.parametrize("period", ["1m", "all"])
@pytest.mark.asyncio
async def test_portfolio_performance_accepts_the_new_ui_periods(
    session: AsyncSession,
    ctx: CallContext,
    performance_asset: Asset,
    period: str,
):
    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session,
        ctx=ctx,
        period=period,
        end_date="2026-06-30",
    )

    assert result["period"] == period
    assert result["end_date"] == "2026-06-30"


@pytest.mark.asyncio
async def test_portfolio_performance_summary_omits_mwr_series(
    session: AsyncSession,
    ctx: CallContext,
    performance_asset: Asset,
):
    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session,
        ctx=ctx,
        period="3m",
        method="mwr",
        end_date="2026-06-30",
    )

    assert result["method"] == "mwr"
    assert result["portfolio_return"] == pytest.approx(10.0)
    assert "points" not in result
    assert "money_weighted" not in result


@pytest.mark.asyncio
async def test_portfolio_performance_can_include_mwr_series(
    session: AsyncSession,
    ctx: CallContext,
    performance_asset: Asset,
):
    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session,
        ctx=ctx,
        period="3m",
        method="mwr",
        end_date="2026-06-30",
        include_series=True,
    )

    assert [point["date"] for point in result["points"]] == [
        "2026-04-01",
        "2026-06-30",
    ]
    assert result["money_weighted"]["values"]
    assert result["money_weighted"]["flows"]


@pytest.mark.asyncio
async def test_portfolio_performance_ignores_valuations_after_the_end_date(
    session: AsyncSession,
    ctx: CallContext,
    test_user,
    test_workspace,
):
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Future valuation",
        type="fund",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=date(2026, 7, 1),
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=date(2026, 8, 1),
                source="manual",
            ),
        ]
    )
    await session.commit()

    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session,
        ctx=ctx,
        period="3m",
        end_date="2026-06-30",
        include_series=True,
    )

    assert result["points"] == []
    assert result["start_date"] <= result["end_date"]


@pytest.mark.asyncio
async def test_portfolio_performance_takes_the_all_period(
    session: AsyncSession,
    ctx: CallContext,
    performance_asset: Asset,
):
    result = await REGISTRY["get_portfolio_performance"].handler(
        session=session, ctx=ctx, period="all", end_date="2026-06-30"
    )

    assert result["period"] == "all"
    assert result["portfolio_return"] == pytest.approx(10.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"benchmark_provider": "yahoo"},
        {"benchmark_symbol": "^TEST"},
        {"benchmark_provider": "custom", "benchmark_symbol": "not-a-uuid"},
        {"period": "forever"},
        {"method": "irr"},
    ],
)
@pytest.mark.asyncio
async def test_portfolio_performance_refuses_incomplete_arguments(
    session: AsyncSession,
    ctx: CallContext,
    kwargs: dict,
):
    with pytest.raises(ValueError):
        await REGISTRY["get_portfolio_performance"].handler(
            session=session,
            ctx=ctx,
            **kwargs,
        )
