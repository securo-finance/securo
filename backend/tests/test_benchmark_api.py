from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.benchmark import (
    BenchmarkHistoryPoint,
    BenchmarkProviderError,
    BenchmarkRateLimitedError,
)
from app.schemas.asset import BenchmarkMatch, CustomBenchmarkCreate
from app.services.custom_benchmark_service import create_custom_benchmark

# The endpoint ends its window at app_today() in the workspace timezone; the
# fixtures seed their latest valuation on the same pinned day.
TODAY = date(2026, 3, 16)


@pytest.fixture(autouse=True)
def _pinned_today(monkeypatch):
    monkeypatch.setattr("app.services.portfolio_performance_service.app_today", lambda: TODAY)
    # The endpoint resolves an omitted end date in its own module.
    monkeypatch.setattr("app.api.assets.app_today", lambda: TODAY)


class FakeBenchmarkProvider:
    def __init__(self, *, history_error: Exception | None = None, empty: bool = False) -> None:
        self.history_error = history_error
        self.empty = empty
        self.search_calls = 0
        self.history_calls = 0

    async def search(self, query: str, limit: int = 15):
        self.search_calls += 1
        return [BenchmarkMatch(symbol="^TEST", name="Test Index", exchange="SNP", provider="yahoo")]

    async def history(self, provider_name, symbol, start_date, end_date):
        self.history_calls += 1
        if self.history_error:
            raise self.history_error
        if self.empty:
            return []
        return [
            BenchmarkHistoryPoint(start_date, 100.0),
            BenchmarkHistoryPoint(end_date, 110.0),
        ]


async def _seed_performance_asset(session: AsyncSession, user: User, workspace) -> uuid.UUID:
    end = TODAY
    start = end - timedelta(days=30)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="API Fund",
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
                workspace_id=workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()
    return asset.id


@pytest.mark.asyncio
async def test_benchmark_search_is_authenticated_and_dynamic(
    client: AsyncClient, auth_headers: dict, monkeypatch
):
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr("app.api.assets.get_benchmark_provider", lambda: fake)
    assert (
        await client.get("/api/assets/benchmarks/search", params={"q": "test"})
    ).status_code == 401
    response = await client.get(
        "/api/assets/benchmarks/search", params={"q": "test"}, headers=auth_headers
    )
    assert response.status_code == 200
    assert response.json() == [
        {"symbol": "^TEST", "name": "Test Index", "exchange": "SNP", "provider": "yahoo"}
    ]
    assert fake.search_calls == 1


@pytest.mark.asyncio
async def test_performance_endpoint_returns_aligned_metrics(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
):
    await _seed_performance_asset(session, test_user, test_workspace)
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: fake
    )
    response = await client.get(
        "/api/assets/performance",
        params={
            "provider": "yahoo",
            "benchmark": "^TEST",
            "period": "3m",
            "include_holdings": "true",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["portfolio_return"] == pytest.approx(10.0)
    assert data["benchmark_return"] == pytest.approx(10.0)
    assert data["excess_return"] == pytest.approx(0.0)
    assert data["valuation_start_date"] == data["start_date"]
    assert data["holdings"] == [
        {
            "asset_id": data["holdings"][0]["asset_id"],
            "name": "API Fund",
            "ticker": None,
            "currency": "BRL",
            "start_date": data["start_date"],
            "end_date": data["end_date"],
            "coverage_reason": "period_start",
            "period_return_pct": pytest.approx(10.0),
            "contribution_pct": pytest.approx(10.0),
            "weight_start_pct": pytest.approx(100.0),
            "weight_end_pct": pytest.approx(100.0),
        }
    ]
    expected_risk = {
        "start_date": (TODAY - timedelta(days=30)).isoformat(),
        "observations": 1,
        "annualized_return": None,
        "annualized_volatility": None,
        "max_drawdown": pytest.approx(0.0),
        "current_drawdown": pytest.approx(0.0),
        "sharpe": None,
        "sortino": None,
        "calmar": None,
    }
    assert data["risk"] == expected_risk
    assert data["benchmarks"] == [
        {
            "key": "yahoo:^TEST",
            "symbol": "^TEST",
            "provider": "yahoo",
            "benchmark_return": pytest.approx(10.0),
            "excess_return": pytest.approx(0.0),
            "source_error": None,
            "start_date": data["start_date"],
            "risk": expected_risk,
        }
    ]
    assert data["points"][-1]["benchmarks"]["yahoo:^TEST"] == pytest.approx(10.0)
    assert len(data["points"]) >= 2


@pytest.mark.asyncio
async def test_performance_endpoint_rejects_reversed_dates(
    client: AsyncClient,
    auth_headers: dict,
):
    response = await client.get(
        "/api/assets/performance",
        params={"start_date": "2026-03-01", "end_date": "2026-02-01"},
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "start_date must not be after end_date"


@pytest.mark.asyncio
async def test_performance_endpoint_rejects_start_after_implied_end(
    client: AsyncClient,
    auth_headers: dict,
):
    """An omitted end date resolves to the workspace's today, so a start
    after it is reversed just like an explicit end before the start."""
    response = await client.get(
        "/api/assets/performance",
        params={"start_date": "2026-03-17"},
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "start_date must not be after end_date"


@pytest.mark.asyncio
async def test_performance_endpoint_rejects_early_end_date_with_period(
    client: AsyncClient,
    auth_headers: dict,
):
    """The default `1y` lookback cannot go below the first representable
    date, so an end date at the epoch is a bad request, not a ValueError."""
    response = await client.get(
        "/api/assets/performance",
        params={"end_date": "0001-01-01"},
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "end_date is before the earliest supported start date"


@pytest.mark.asyncio
async def test_performance_endpoint_renders_portfolio_without_benchmark(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
):
    await _seed_performance_asset(session, test_user, test_workspace)

    def fail_if_called():
        raise AssertionError("portfolio-only performance must not load a benchmark provider")

    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider",
        fail_if_called,
    )
    response = await client.get(
        "/api/assets/performance",
        params={"period": "3m"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["portfolio_return"] == pytest.approx(10.0)
    assert data["benchmark_symbol"] is None
    assert data["benchmark_provider"] is None
    assert data["benchmark_return"] is None
    assert data["excess_return"] is None
    assert data["benchmarks"] == []
    assert data["points"][-1]["benchmarks"] == {}


@pytest.mark.asyncio
async def test_performance_endpoint_accepts_multiple_benchmarks(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
):
    await _seed_performance_asset(session, test_user, test_workspace)
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: fake
    )
    response = await client.get(
        "/api/assets/performance",
        params=[
            ("provider", "yahoo"),
            ("provider", "b3"),
            ("benchmark", "^TEST"),
            ("benchmark", "B3:DI"),
            ("period", "3m"),
        ],
        headers=auth_headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert fake.history_calls == 2
    assert [item["key"] for item in data["benchmarks"]] == [
        "yahoo:^TEST",
        "b3:B3:DI",
    ]
    assert set(data["points"][-1]["benchmarks"]) == {
        "yahoo:^TEST",
        "b3:B3:DI",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "expected_error"),
    [
        (FakeBenchmarkProvider(empty=True), "no_data"),
        (FakeBenchmarkProvider(history_error=BenchmarkRateLimitedError("slow")), "rate_limited"),
        (FakeBenchmarkProvider(history_error=BenchmarkProviderError("down")), "unavailable"),
    ],
)
async def test_performance_preserves_portfolio_and_reports_source_failures(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
    provider,
    expected_error,
):
    await _seed_performance_asset(session, test_user, test_workspace)
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider",
        lambda: provider,
    )
    response = await client.get(
        "/api/assets/performance",
        params={"provider": "yahoo", "benchmark": "^TEST"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["portfolio_return"] == pytest.approx(10.0)
    assert data["benchmarks"][0]["source_error"] == expected_error
    assert data["benchmark_return"] is None
    assert data["excess_return"] is None
    assert len(data["points"]) >= 2
    assert all(point["benchmarks"] == {} for point in data["points"])
    without_benchmark = await client.get("/api/assets/performance", headers=auth_headers)
    assert data["points"] == without_benchmark.json()["points"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_symbol", ["^FIRST", "^SECOND"])
async def test_performance_keeps_healthy_benchmarks_when_another_source_fails(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
    failed_symbol,
):
    await _seed_performance_asset(session, test_user, test_workspace)

    class MixedProvider(FakeBenchmarkProvider):
        async def history(self, provider_name, symbol, start_date, end_date):
            if symbol == failed_symbol:
                raise BenchmarkProviderError("source failed")
            return await super().history(provider_name, symbol, start_date, end_date)

    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: MixedProvider()
    )
    response = await client.get(
        "/api/assets/performance",
        params=[
            ("provider", "yahoo"),
            ("provider", "yahoo"),
            ("benchmark", "^FIRST"),
            ("benchmark", "^SECOND"),
        ],
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["portfolio_return"] == pytest.approx(10.0)
    failed = next(item for item in data["benchmarks"] if item["symbol"] == failed_symbol)
    healthy = next(item for item in data["benchmarks"] if item["symbol"] != failed_symbol)
    assert failed["source_error"] == "unavailable"
    assert failed["benchmark_return"] is None
    assert failed["excess_return"] is None
    assert healthy["source_error"] is None
    assert healthy["benchmark_return"] is not None
    assert healthy["excess_return"] is not None
    assert set(data["points"][-1]["benchmarks"]) == {healthy["key"]}
    if failed_symbol == "^FIRST":
        assert data["benchmark_return"] is None
        assert all(point["benchmark"] is None for point in data["points"])


@pytest.mark.asyncio
async def test_regular_asset_list_does_not_touch_benchmark_provider(
    client: AsyncClient, auth_headers: dict, monkeypatch
):
    def fail_if_called():
        raise AssertionError("benchmark provider must stay lazy")

    monkeypatch.setattr("app.api.assets.get_benchmark_provider", fail_if_called)
    response = await client.get("/api/assets", headers=auth_headers)
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_performance_authentication_and_parameter_validation(
    client: AsyncClient, auth_headers: dict
):
    endpoint = "/api/assets/performance"
    valid = {"provider": "yahoo", "benchmark": "^TEST"}
    assert (await client.get(endpoint, params=valid)).status_code == 401
    assert (
        await client.get(
            endpoint,
            params={**valid, "provider": "unknown"},
            headers=auth_headers,
        )
    ).status_code == 422
    assert (
        await client.get(
            endpoint,
            params=[
                ("provider", "yahoo"),
                ("provider", "b3"),
                ("benchmark", "^TEST"),
            ],
            headers=auth_headers,
        )
    ).status_code == 422
    too_many: list[tuple[str, str | int | float | None]] = []
    for index in range(6):
        too_many.extend([("provider", "yahoo"), ("benchmark", f"^TEST{index}")])
    assert (await client.get(endpoint, params=too_many, headers=auth_headers)).status_code == 422
    assert (
        await client.get(
            endpoint,
            params={**valid, "period": "10y"},
            headers=auth_headers,
        )
    ).status_code == 422
    assert (
        await client.get(
            endpoint,
            params={**valid, "asset_group_ids": "not-a-uuid"},
            headers=auth_headers,
        )
    ).status_code == 422
    assert (
        await client.get(
            "/api/assets/benchmarks/search",
            params={"q": "x"},
            headers=auth_headers,
        )
    ).status_code == 422


@pytest.mark.asyncio
async def test_insufficient_portfolio_does_not_fetch_benchmark(
    client: AsyncClient, auth_headers: dict, monkeypatch
):
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider",
        lambda: fake,
    )
    response = await client.get(
        "/api/assets/performance",
        params={"provider": "yahoo", "benchmark": "^TEST"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json()["points"] == []
    assert response.json()["portfolio_return"] is None
    assert fake.history_calls == 0


@pytest.mark.asyncio
async def test_performance_endpoint_filters_to_individual_assets(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
):
    selected_id = await _seed_performance_asset(session, test_user, test_workspace)
    end = TODAY
    start = end - timedelta(days=30)
    excluded = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Excluded API fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add(excluded)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=excluded.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=excluded.id,
                workspace_id=test_workspace.id,
                amount=Decimal("200"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: fake
    )

    response = await client.get(
        "/api/assets/performance",
        params={
            "provider": "yahoo",
            "benchmark": "^TEST",
            "period": "3m",
            "asset_ids": str(selected_id),
        },
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["portfolio_return"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_performance_answers_404_for_a_holding_of_another_workspace_or_none(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
):
    own_id = await _seed_performance_asset(session, test_user, test_workspace)
    other_workspace = Workspace(
        id=uuid.uuid4(),
        name="Someone else's",
        kind="personal",
        created_by_user_id=test_user.id,
        default_currency="BRL",
    )
    session.add(other_workspace)
    await session.flush()
    foreign_id = await _seed_performance_asset(session, test_user, other_workspace)
    archived = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Archived fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        is_archived=True,
    )
    session.add(archived)
    await session.commit()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider",
        lambda: FakeBenchmarkProvider(),
    )

    responses = {
        name: await client.get(
            "/api/assets/performance",
            params={"period": "3m", "asset_ids": [str(own_id), str(asset_id)]},
            headers=auth_headers,
        )
        for name, asset_id in (("foreign", foreign_id), ("missing", uuid.uuid4()))
    }

    # Another workspace's holding reads exactly like one that does not exist.
    assert responses["foreign"].status_code == 404
    assert responses["foreign"].json() == responses["missing"].json()
    assert responses["missing"].status_code == 404
    # An archived holding of this workspace is still a holding: saved views
    # may name it, and it is left out of the series as before.
    kept = await client.get(
        "/api/assets/performance",
        params={"period": "3m", "asset_ids": [str(own_id), str(archived.id)]},
        headers=auth_headers,
    )
    assert kept.status_code == 200
    assert kept.json()["portfolio_return"] == pytest.approx(10.0)


def _benchmarks_disabled(monkeypatch) -> FakeBenchmarkProvider:
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr("app.api.assets.get_benchmark_provider", lambda: fake)
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: fake
    )
    monkeypatch.setattr(
        "app.api.assets.get_settings",
        lambda: SimpleNamespace(performance_benchmarks_enabled=False),
    )
    return fake


@pytest.mark.asyncio
async def test_disabled_benchmarks_never_reach_an_external_source(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    monkeypatch,
):
    await _seed_performance_asset(session, test_user, test_workspace)
    fake = _benchmarks_disabled(monkeypatch)

    search = await client.get(
        "/api/assets/benchmarks/search", params={"q": "test"}, headers=auth_headers
    )
    assert search.status_code == 404

    response = await client.get(
        "/api/assets/performance",
        params={"provider": "yahoo", "benchmark": "^TEST", "period": "3m"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["portfolio_return"] == pytest.approx(10.0)
    assert data["benchmarks"] == []
    assert fake.search_calls == fake.history_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("env", "expected"), [(None, True), ("false", False)])
async def test_info_reports_whether_benchmarks_are_enabled(
    client: AsyncClient, monkeypatch, env, expected
):
    if env is None:
        monkeypatch.delenv("PERFORMANCE_BENCHMARKS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("PERFORMANCE_BENCHMARKS_ENABLED", env)
    get_settings.cache_clear()  # read the environment again
    try:
        response = await client.get("/api/info")
    finally:
        get_settings.cache_clear()
    assert response.json()["features"]["performance_benchmarks"] is expected


@pytest.mark.asyncio
async def test_info_and_routes_agree_when_only_settings_turn_benchmarks_off(
    client: AsyncClient, auth_headers: dict, monkeypatch
):
    """Turned off in backend/.env, which never reaches os.environ."""
    monkeypatch.setenv("PERFORMANCE_BENCHMARKS_ENABLED", "true")
    monkeypatch.setattr(get_settings(), "performance_benchmarks_enabled", False)

    info = await client.get("/api/info")
    search = await client.get(
        "/api/assets/benchmarks/search", params={"q": "test"}, headers=auth_headers
    )

    assert info.json()["features"]["performance_benchmarks"] is False
    assert search.status_code == 404


def _custom_payload(
    name: str = "80/20 Global",
    components: list[dict] | None = None,
) -> dict:
    return {
        "name": name,
        "components": components
        or [
            {
                "provider": "yahoo",
                "symbol": "iwda.as",
                "name": "MSCI World",
                "exchange": "AMS",
                "weight": "80.00",
            },
            {
                "provider": "yahoo",
                "symbol": "aggh.as",
                "name": "Global Agg Bond",
                "exchange": "AMS",
                "weight": "20.00",
            },
        ],
    }


@pytest.mark.asyncio
async def test_custom_benchmark_crud_lifecycle_and_workspace_isolation(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch,
):
    assert (await client.get("/api/assets/benchmarks/custom")).status_code == 401
    initial = await client.get("/api/assets/benchmarks/custom", headers=auth_headers)
    assert initial.status_code == 200
    assert initial.json() == []

    # Invalid payloads -> 422
    assert (
        await client.post(
            "/api/assets/benchmarks/custom",
            headers=auth_headers,
            json=_custom_payload(
                components=[
                    {"provider": "yahoo", "symbol": "SPY", "name": "SPY", "weight": "99.00"}
                ]
            ),
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/assets/benchmarks/custom",
            headers=auth_headers,
            json=_custom_payload(
                components=[
                    {"provider": "yahoo", "symbol": "SPY", "name": "SPY", "weight": "60.00"},
                    {"provider": "yahoo", "symbol": "AGG", "name": "AGG", "weight": "30.00"},
                ]
            ),
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/assets/benchmarks/custom",
            headers=auth_headers,
            json=_custom_payload(
                components=[
                    {"provider": "yahoo", "symbol": "SPY", "name": "SPY", "weight": "50.00"},
                    {"provider": "yahoo", "symbol": "spy", "name": "SPY", "weight": "50.00"},
                ]
            ),
        )
    ).status_code == 422

    created = await client.post(
        "/api/assets/benchmarks/custom",
        headers=auth_headers,
        json=_custom_payload(),
    )
    assert created.status_code == 201
    cb = created.json()
    assert cb["name"] == "80/20 Global"
    assert [c["symbol"] for c in cb["components"]] == ["IWDA.AS", "AGGH.AS"]
    assert [c["weight"] for c in cb["components"]] == ["80.00", "20.00"]

    listed = await client.get("/api/assets/benchmarks/custom", headers=auth_headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [cb["id"]]

    updated = await client.patch(
        f"/api/assets/benchmarks/custom/{cb['id']}",
        headers=auth_headers,
        json=_custom_payload(
            name="60/40 Blend",
            components=[
                {"provider": "yahoo", "symbol": "IWDA.AS", "name": "MSCI World", "weight": "60.00"},
                {"provider": "b3", "symbol": "B3:DI", "name": "DI", "weight": "40.00"},
            ],
        ),
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "60/40 Blend"
    assert [(c["provider"], c["symbol"], c["weight"]) for c in updated.json()["components"]] == [
        ("yahoo", "IWDA.AS", "60.00"),
        ("b3", "B3:DI", "40.00"),
    ]

    # Missing id -> 404
    missing_id = uuid.uuid4()
    assert (
        await client.patch(
            f"/api/assets/benchmarks/custom/{missing_id}",
            headers=auth_headers,
            json=_custom_payload(),
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/assets/benchmarks/custom/{missing_id}", headers=auth_headers)
    ).status_code == 404

    # Foreign workspace benchmark -> 404 on CRUD and no_data on /performance
    other_ws = Workspace(
        id=uuid.uuid4(),
        name="Other WS",
        kind="personal",
        default_currency="BRL",
        created_by_user_id=test_user.id,
    )
    session.add(other_ws)
    await session.commit()
    foreign_cb = await create_custom_benchmark(
        session,
        other_ws.id,
        CustomBenchmarkCreate(**_custom_payload(name="Foreign Blend")),
    )
    assert (
        await client.patch(
            f"/api/assets/benchmarks/custom/{foreign_cb.id}",
            headers=auth_headers,
            json=_custom_payload(),
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/assets/benchmarks/custom/{foreign_cb.id}", headers=auth_headers)
    ).status_code == 404

    await _seed_performance_asset(session, test_user, test_workspace)
    fake = FakeBenchmarkProvider()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: fake
    )
    perf_foreign = await client.get(
        "/api/assets/performance",
        params={"provider": "custom", "benchmark": str(foreign_cb.id), "period": "3m"},
        headers=auth_headers,
    )
    assert perf_foreign.status_code == 200
    assert perf_foreign.json()["benchmarks"][0]["source_error"] == "no_data"
    assert fake.history_calls == 0

    # Delete own benchmark -> 204
    deleted = await client.delete(
        f"/api/assets/benchmarks/custom/{cb['id']}", headers=auth_headers
    )
    assert deleted.status_code == 204
    assert (await client.get("/api/assets/benchmarks/custom", headers=auth_headers)).json() == []
    assert (
        await client.delete(f"/api/assets/benchmarks/custom/{cb['id']}", headers=auth_headers)
    ).status_code == 404

    # Cap of 20 per workspace -> 422 on 21st
    for idx in range(20):
        resp = await client.post(
            "/api/assets/benchmarks/custom",
            headers=auth_headers,
            json=_custom_payload(name=f"Blend {idx}"),
        )
        assert resp.status_code == 201
    over_cap = await client.post(
        "/api/assets/benchmarks/custom",
        headers=auth_headers,
        json=_custom_payload(name="Blend 20"),
    )
    assert over_cap.status_code == 422


@pytest.mark.asyncio
async def test_custom_benchmark_viewer_permissions(
    client: AsyncClient,
    auth_headers: dict,
    viewer_auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch,
):
    await _seed_performance_asset(session, test_user, test_workspace)
    created = await client.post(
        "/api/assets/benchmarks/custom",
        headers=auth_headers,
        json=_custom_payload(),
    )
    assert created.status_code == 201
    cb_id = created.json()["id"]

    # Viewer can list and compare in performance
    listed = await client.get("/api/assets/benchmarks/custom", headers=viewer_auth_headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [cb_id]

    fake = FakeBenchmarkProvider()
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.get_benchmark_provider", lambda: fake
    )
    perf = await client.get(
        "/api/assets/performance",
        params={"provider": "custom", "benchmark": cb_id, "period": "3m"},
        headers=viewer_auth_headers,
    )
    assert perf.status_code == 200
    assert perf.json()["benchmarks"][0]["source_error"] is None
    assert perf.json()["benchmarks"][0]["benchmark_return"] == pytest.approx(10.0)

    # Viewer cannot create, update, or delete
    assert (
        await client.post(
            "/api/assets/benchmarks/custom",
            headers=viewer_auth_headers,
            json=_custom_payload(name="Viewer Attempt"),
        )
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/assets/benchmarks/custom/{cb_id}",
            headers=viewer_auth_headers,
            json=_custom_payload(name="Viewer Edit"),
        )
    ).status_code == 403
    assert (
        await client.delete(
            f"/api/assets/benchmarks/custom/{cb_id}", headers=viewer_auth_headers
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_disabled_benchmarks_block_custom_crud_and_skip_custom_performance(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch,
):
    await _seed_performance_asset(session, test_user, test_workspace)
    cb = await create_custom_benchmark(
        session, test_workspace.id, CustomBenchmarkCreate(**_custom_payload())
    )
    fake = _benchmarks_disabled(monkeypatch)

    assert (
        await client.get("/api/assets/benchmarks/custom", headers=auth_headers)
    ).status_code == 404
    assert (
        await client.post(
            "/api/assets/benchmarks/custom", headers=auth_headers, json=_custom_payload()
        )
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/assets/benchmarks/custom/{cb.id}",
            headers=auth_headers,
            json=_custom_payload(),
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/assets/benchmarks/custom/{cb.id}", headers=auth_headers)
    ).status_code == 404

    perf = await client.get(
        "/api/assets/performance",
        params={"provider": "custom", "benchmark": str(cb.id), "period": "3m"},
        headers=auth_headers,
    )
    assert perf.status_code == 200
    assert perf.json()["benchmarks"] == []
    assert fake.history_calls == 0


@pytest.mark.asyncio
async def test_performance_rejects_non_uuid_custom_benchmark(
    client: AsyncClient, auth_headers: dict
):
    response = await client.get(
        "/api/assets/performance",
        params={"provider": "custom", "benchmark": "not-a-uuid", "period": "3m"},
        headers=auth_headers,
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_portfolio_performance_accepts_the_max_period(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
):
    await _seed_performance_asset(session, test_user, test_workspace)

    response = await client.get(
        "/api/assets/performance", params={"period": "max"}, headers=auth_headers
    )

    assert response.status_code == 200
    data = response.json()
    assert data["period"] == "max"
    # No trades: Max opens at the first valuation.
    assert data["start_date"] == (TODAY - timedelta(days=30)).isoformat()
    assert data["portfolio_return"] == pytest.approx(10.0)
