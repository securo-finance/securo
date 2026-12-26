from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.custom_benchmark import CustomBenchmark, CustomBenchmarkComponent
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.asset import (
    CustomBenchmarkComponentInput,
    CustomBenchmarkCreate,
    CustomBenchmarkRead,
    CustomBenchmarkUpdate,
)
from app.services import backup_service
from app.services.custom_benchmark_service import (
    MAX_CUSTOM_BENCHMARKS_PER_WORKSPACE,
    create_custom_benchmark,
    delete_custom_benchmark,
    get_custom_benchmarks_by_ids,
    list_custom_benchmarks,
    update_custom_benchmark,
)


def _component(
    provider: str = "yahoo",
    symbol: str = "IWDA.AS",
    name: str = "MSCI World",
    weight: Decimal | str | float = Decimal("50.00"),
    exchange: str | None = "AMS",
) -> dict:
    return {
        "provider": provider,
        "symbol": symbol,
        "name": name,
        "exchange": exchange,
        "weight": weight,
    }


def _payload(
    name: str = "80/20 Global",
    components: list[dict] | None = None,
) -> CustomBenchmarkCreate:
    if components is None:
        components = [
            _component(symbol="IWDA.AS", name="MSCI World", weight=Decimal("80.00")),
            _component(symbol="AGGH.AS", name="Global Agg Bond", weight=Decimal("20.00")),
        ]
    return CustomBenchmarkCreate(name=name, components=components)


def test_schema_normalizes_and_validates_valid_payload():
    payload = CustomBenchmarkCreate(
        name="  Global Blend  ",
        components=[
            _component(
                provider=" YAHOO ",
                symbol=" iwda.as ",
                name="  MSCI World  ",
                exchange="   ",
                weight=Decimal("80"),
            ),
            _component(
                provider="B3",
                symbol=" ibov ",
                name="Ibovespa",
                exchange=" B3 ",
                weight="20.000",
            ),
        ],
    )
    assert payload.name == "Global Blend"
    assert payload.components[0].provider == "yahoo"
    assert payload.components[0].symbol == "IWDA.AS"
    assert payload.components[0].name == "MSCI World"
    assert payload.components[0].exchange is None
    assert payload.components[0].weight == Decimal("80.00")
    assert payload.components[1].provider == "b3"
    assert payload.components[1].symbol == "IBOV"
    assert payload.components[1].exchange == "B3"
    assert payload.components[1].weight == Decimal("20.00")


@pytest.mark.parametrize(
    "weights",
    [
        [Decimal("50.00"), Decimal("49.99")],
        [Decimal("50.00"), Decimal("50.01")],
        [Decimal("33.33"), Decimal("33.33"), Decimal("33.33")],
    ],
)
def test_schema_rejects_weights_not_summing_to_100(weights: list[Decimal]):
    components = [
        _component(symbol=f"SYM{i}", name=f"Index {i}", weight=weight)
        for i, weight in enumerate(weights)
    ]
    with pytest.raises(ValidationError):
        CustomBenchmarkCreate(name="Bad Sum", components=components)


def test_schema_rejects_fewer_than_two_or_more_than_six_components():
    with pytest.raises(ValidationError):
        CustomBenchmarkCreate(name="Zero", components=[])
    with pytest.raises(ValidationError):
        CustomBenchmarkCreate(
            name="One",
            components=[_component(symbol="ONLY", weight=Decimal("99.00"))],
        )
    seven = [
        _component(symbol=f"S{i}", weight=Decimal("10.00"))
        for i in range(6)
    ] + [_component(symbol="S6", weight=Decimal("40.00"))]
    with pytest.raises(ValidationError):
        CustomBenchmarkCreate(name="Seven", components=seven)


def test_schema_rejects_duplicate_provider_symbol_after_normalization():
    with pytest.raises(ValidationError):
        CustomBenchmarkCreate(
            name="Dupes",
            components=[
                _component(provider="yahoo", symbol="iwda.as", weight=Decimal("50.00")),
                _component(provider="YAHOO", symbol=" IWDA.AS ", weight=Decimal("50.00")),
            ],
        )


def test_schema_allows_same_symbol_on_different_providers():
    payload = CustomBenchmarkCreate(
        name="Cross Provider",
        components=[
            _component(provider="yahoo", symbol="TEST", weight=Decimal("50.00")),
            _component(provider="b3", symbol="TEST", weight=Decimal("50.00")),
        ],
    )
    assert len(payload.components) == 2


@pytest.mark.parametrize(
    "bad_weight",
    [
        Decimal("0"),
        Decimal("-10"),
        Decimal("100"),
        Decimal("105"),
        Decimal("33.333"),
        "33.333",
        Decimal("NaN"),
        Decimal("Infinity"),
    ],
)
def test_schema_rejects_invalid_component_weight(bad_weight):
    with pytest.raises(ValidationError):
        CustomBenchmarkComponentInput(**_component(weight=bad_weight))


@pytest.mark.parametrize("bad_provider", ["nasdaq", "custom", "", "   "])
def test_schema_rejects_invalid_provider(bad_provider: str):
    with pytest.raises(ValidationError):
        CustomBenchmarkComponentInput(**_component(provider=bad_provider))


def test_schema_rejects_blank_name_or_symbol():
    with pytest.raises(ValidationError):
        CustomBenchmarkCreate(
            name="   ",
            components=[
                _component(symbol="A", weight=Decimal("50.00")),
                _component(symbol="B", weight=Decimal("50.00")),
            ],
        )
    with pytest.raises(ValidationError):
        CustomBenchmarkComponentInput(**_component(symbol="   "))


@pytest.mark.asyncio
async def test_crud_custom_benchmark_lifecycle(
    session: AsyncSession,
    test_workspace: Workspace,
):
    created = await create_custom_benchmark(
        session,
        test_workspace.id,
        _payload(
            name="80/20 Global",
            components=[
                _component(symbol="IWDA.AS", name="MSCI World", weight=Decimal("80.00")),
                _component(symbol="AGGH.AS", name="Global Agg", weight=Decimal("20.00")),
            ],
        ),
    )
    assert created.workspace_id == test_workspace.id
    assert created.name == "80/20 Global"
    assert [c.symbol for c in created.components] == ["IWDA.AS", "AGGH.AS"]
    assert [c.position for c in created.components] == [0, 1]
    assert all(c.workspace_id == test_workspace.id for c in created.components)

    read_model = CustomBenchmarkRead.model_validate(created)
    assert read_model.id == created.id
    assert read_model.components[0].weight == Decimal("80.00")

    listed = await list_custom_benchmarks(session, test_workspace.id)
    assert [b.id for b in listed] == [created.id]

    by_ids = await get_custom_benchmarks_by_ids(
        session, test_workspace.id, [created.id, uuid.uuid4()]
    )
    assert list(by_ids.keys()) == [created.id]
    assert await get_custom_benchmarks_by_ids(session, test_workspace.id, []) == {}

    # Update reusing an existing (provider, symbol) pair and changing order/weights.
    updated = await update_custom_benchmark(
        session,
        test_workspace.id,
        created.id,
        CustomBenchmarkUpdate(
            name="60/30/10 Blend",
            components=[
                _component(symbol="AGGH.AS", name="Global Agg", weight=Decimal("30.00")),
                _component(symbol="IWDA.AS", name="MSCI World", weight=Decimal("60.00")),
                _component(provider="b3", symbol="IBOV", name="Ibovespa", weight=Decimal("10.00")),
            ],
        ),
    )
    assert updated is not None
    assert updated.name == "60/30/10 Blend"
    assert [(c.provider, c.symbol, c.weight, c.position) for c in updated.components] == [
        ("yahoo", "AGGH.AS", Decimal("30.00"), 0),
        ("yahoo", "IWDA.AS", Decimal("60.00"), 1),
        ("b3", "IBOV", Decimal("10.00"), 2),
    ]

    assert await delete_custom_benchmark(session, test_workspace.id, created.id) is True
    assert await list_custom_benchmarks(session, test_workspace.id) == []
    remaining_components = (
        await session.scalars(
            select(CustomBenchmarkComponent).where(
                CustomBenchmarkComponent.benchmark_id == created.id
            )
        )
    ).all()
    assert remaining_components == []
    assert await delete_custom_benchmark(session, test_workspace.id, created.id) is False


@pytest.mark.asyncio
async def test_workspace_cap_of_20_custom_benchmarks(
    session: AsyncSession,
    test_workspace: Workspace,
    test_user: User,
):
    for i in range(MAX_CUSTOM_BENCHMARKS_PER_WORKSPACE):
        await create_custom_benchmark(session, test_workspace.id, _payload(name=f"Blend {i}"))

    with pytest.raises(ValueError, match="at most 20"):
        await create_custom_benchmark(session, test_workspace.id, _payload(name="Blend 20"))

    other_workspace = Workspace(
        id=uuid.uuid4(),
        name="Other Workspace",
        kind="personal",
        default_currency="USD",
        created_by_user_id=test_user.id,
    )
    session.add(other_workspace)
    await session.commit()

    other_created = await create_custom_benchmark(
        session, other_workspace.id, _payload(name="Other Blend")
    )
    assert other_created.workspace_id == other_workspace.id


@pytest.mark.asyncio
async def test_workspace_isolation_for_custom_benchmarks(
    session: AsyncSession,
    test_workspace: Workspace,
    test_user: User,
):
    workspace_b = Workspace(
        id=uuid.uuid4(),
        name="Workspace B",
        kind="personal",
        default_currency="EUR",
        created_by_user_id=test_user.id,
    )
    session.add(workspace_b)
    await session.commit()

    benchmark_a = await create_custom_benchmark(
        session, test_workspace.id, _payload(name="Workspace A Blend")
    )

    assert await list_custom_benchmarks(session, workspace_b.id) == []
    assert await get_custom_benchmarks_by_ids(session, workspace_b.id, [benchmark_a.id]) == {}

    update_attempt = await update_custom_benchmark(
        session,
        workspace_b.id,
        benchmark_a.id,
        CustomBenchmarkUpdate(
            name="Hijacked",
            components=[
                _component(symbol="SPY", weight=Decimal("50.00")),
                _component(symbol="AGG", weight=Decimal("50.00")),
            ],
        ),
    )
    assert update_attempt is None

    assert await delete_custom_benchmark(session, workspace_b.id, benchmark_a.id) is False

    still_there = await session.get(CustomBenchmark, benchmark_a.id)
    assert still_there is not None
    assert still_there.name == "Workspace A Blend"


@pytest.mark.asyncio
async def test_custom_benchmark_backup_restore_round_trip_remaps_benchmark_id(
    session: AsyncSession,
    test_workspace: Workspace,
    test_user: User,
):
    created = await create_custom_benchmark(
        session,
        test_workspace.id,
        _payload(
            name="Backup Blend",
            components=[
                _component(
                    provider="yahoo",
                    symbol="IWDA.AS",
                    name="MSCI World",
                    exchange="AMS",
                    weight=Decimal("75.00"),
                ),
                _component(
                    provider="b3",
                    symbol="IBOV",
                    name="Ibovespa",
                    exchange="B3",
                    weight=Decimal("25.00"),
                ),
            ],
        ),
    )
    orig_id = created.id
    orig_component_ids = {c.id for c in created.components}
    await session.commit()

    backup_zip = await backup_service.build_backup_zip(
        session,
        test_workspace,
        content=backup_service.BackupContent.both,
    )
    result = await backup_service.restore_backup_bytes(
        session,
        data=backup_zip,
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.both,
        mode=backup_service.BackupRestoreMode.new_workspace,
    )

    assert result.workspace_id != test_workspace.id
    assert result.restored_counts["custom_benchmarks"] == 1
    assert result.restored_counts["custom_benchmark_components"] == 2

    restored_benchmarks = await list_custom_benchmarks(session, result.workspace_id)
    assert len(restored_benchmarks) == 1
    restored = restored_benchmarks[0]
    assert restored.id != orig_id
    assert restored.workspace_id == result.workspace_id
    assert restored.name == "Backup Blend"
    assert len(restored.components) == 2

    for comp in restored.components:
        assert comp.id not in orig_component_ids
        assert comp.workspace_id == result.workspace_id
        assert comp.benchmark_id == restored.id

    assert [
        (c.provider, c.symbol, c.name, c.exchange, c.weight, c.position)
        for c in restored.components
    ] == [
        ("yahoo", "IWDA.AS", "MSCI World", "AMS", Decimal("75.00"), 0),
        ("b3", "IBOV", "Ibovespa", "B3", Decimal("25.00"), 1),
    ]

    # Source workspace benchmark remains untouched.
    source_benchmarks = await list_custom_benchmarks(session, test_workspace.id)
    assert [b.id for b in source_benchmarks] == [orig_id]


@pytest.mark.asyncio
async def test_update_custom_benchmark_locks_parent_row_and_replaces_components(
    session: AsyncSession, test_workspace
):
    created = await create_custom_benchmark(
        session,
        test_workspace.id,
        CustomBenchmarkCreate(
            name="Initial",
            components=[
                _component(symbol="SPY", name="S&P 500", weight="60.00"),
                _component(symbol="AGG", name="US Aggregate", weight="40.00"),
            ],
        ),
    )

    executed: list[object] = []
    original_execute = session.execute

    async def spy_execute(statement, *args, **kwargs):
        executed.append(statement)
        return await original_execute(statement, *args, **kwargs)

    session.execute = spy_execute  # type: ignore[method-assign]
    try:
        updated = await update_custom_benchmark(
            session,
            test_workspace.id,
            created.id,
            CustomBenchmarkUpdate(
                name="Disjoint Replacement",
                components=[
                    _component(symbol="IWDA.AS", name="MSCI World", weight="80.00"),
                    _component(symbol="AGGH.AS", name="Global Bond", weight="20.00"),
                ],
            ),
        )
    finally:
        session.execute = original_execute  # type: ignore[method-assign]

    assert updated is not None
    assert updated.name == "Disjoint Replacement"
    assert [(c.symbol, c.weight) for c in updated.components] == [
        ("IWDA.AS", Decimal("80.00")),
        ("AGGH.AS", Decimal("20.00")),
    ]
    assert sum(c.weight for c in updated.components) == Decimal("100.00")
    # First statement locks the parent custom_benchmarks row FOR UPDATE; second
    # deletes all existing components in SQL rather than relying on stale ORM state.
    assert getattr(executed[0], "_for_update_arg", None) is not None
    assert "DELETE FROM custom_benchmark_components" in str(executed[1])


@pytest.mark.asyncio
async def test_create_custom_benchmark_locks_workspace_row_before_cap_check(
    session: AsyncSession, test_workspace
):
    executed: list[object] = []
    original_execute = session.execute

    async def spy_execute(statement, *args, **kwargs):
        executed.append(statement)
        return await original_execute(statement, *args, **kwargs)

    session.execute = spy_execute  # type: ignore[method-assign]
    try:
        created = await create_custom_benchmark(
            session,
            test_workspace.id,
            CustomBenchmarkCreate(
                name="Locked Create",
                components=[
                    _component(symbol="SPY", name="S&P 500", weight="70.00"),
                    _component(symbol="AGG", name="US Aggregate", weight="30.00"),
                ],
            ),
        )
    finally:
        session.execute = original_execute  # type: ignore[method-assign]

    assert created.name == "Locked Create"
    assert getattr(executed[0], "_for_update_arg", None) is not None
    assert "FROM workspaces" in str(executed[0])
