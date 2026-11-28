import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.custom_benchmark import CustomBenchmark, CustomBenchmarkComponent
from app.schemas.asset import (
    CustomBenchmarkComponentInput,
    CustomBenchmarkCreate,
    CustomBenchmarkUpdate,
)

MAX_CUSTOM_BENCHMARKS_PER_WORKSPACE = 20
MIN_COMPONENTS = 2
MAX_COMPONENTS = 6


def _build_components(
    workspace_id: uuid.UUID,
    components: Sequence[CustomBenchmarkComponentInput],
) -> list[CustomBenchmarkComponent]:
    return [
        CustomBenchmarkComponent(
            workspace_id=workspace_id,
            provider=component.provider,
            symbol=component.symbol,
            name=component.name,
            exchange=component.exchange,
            weight=component.weight,
            position=position,
        )
        for position, component in enumerate(components)
    ]


async def _get_custom_benchmark(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    benchmark_id: uuid.UUID,
) -> Optional[CustomBenchmark]:
    result = await session.execute(
        select(CustomBenchmark)
        .where(
            CustomBenchmark.id == benchmark_id,
            CustomBenchmark.workspace_id == workspace_id,
        )
        .options(selectinload(CustomBenchmark.components))
    )
    return result.scalar_one_or_none()


async def list_custom_benchmarks(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[CustomBenchmark]:
    """Return every custom benchmark in the workspace, oldest first."""
    result = await session.execute(
        select(CustomBenchmark)
        .where(CustomBenchmark.workspace_id == workspace_id)
        .options(selectinload(CustomBenchmark.components))
        .order_by(CustomBenchmark.created_at.asc(), CustomBenchmark.name.asc())
    )
    return list(result.scalars().all())


async def get_custom_benchmarks_by_ids(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    benchmark_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, CustomBenchmark]:
    """Load requested custom benchmarks scoped to ``workspace_id`` keyed by id."""
    unique_ids = set(benchmark_ids)
    if not unique_ids:
        return {}
    result = await session.execute(
        select(CustomBenchmark)
        .where(
            CustomBenchmark.workspace_id == workspace_id,
            CustomBenchmark.id.in_(unique_ids),
        )
        .options(selectinload(CustomBenchmark.components))
    )
    return {benchmark.id: benchmark for benchmark in result.scalars().all()}


async def create_custom_benchmark(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    payload: CustomBenchmarkCreate,
) -> CustomBenchmark:
    """Create a custom benchmark if the workspace is below the 20-benchmark cap."""
    existing_count = await session.scalar(
        select(func.count(CustomBenchmark.id)).where(CustomBenchmark.workspace_id == workspace_id)
    )
    if (existing_count or 0) >= MAX_CUSTOM_BENCHMARKS_PER_WORKSPACE:
        raise ValueError(
            f"A workspace can have at most {MAX_CUSTOM_BENCHMARKS_PER_WORKSPACE} custom benchmarks"
        )

    benchmark = CustomBenchmark(
        workspace_id=workspace_id,
        name=payload.name,
        components=_build_components(workspace_id, payload.components),
    )
    session.add(benchmark)
    await session.commit()
    loaded = await _get_custom_benchmark(session, workspace_id, benchmark.id)
    assert loaded is not None
    return loaded


async def update_custom_benchmark(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    payload: CustomBenchmarkUpdate,
) -> Optional[CustomBenchmark]:
    """Atomically replace a custom benchmark's name and components."""
    benchmark = await _get_custom_benchmark(session, workspace_id, benchmark_id)
    if benchmark is None:
        return None

    benchmark.name = payload.name
    benchmark.updated_at = datetime.now(timezone.utc)
    # Flush deletions before inserting replacements so re-used (provider, symbol)
    # pairs never collide with uq_custom_benchmark_component_symbol.
    benchmark.components.clear()
    await session.flush()
    benchmark.components.extend(_build_components(workspace_id, payload.components))
    await session.commit()
    return await _get_custom_benchmark(session, workspace_id, benchmark_id)


async def delete_custom_benchmark(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    benchmark_id: uuid.UUID,
) -> bool:
    """Delete a custom benchmark owned by ``workspace_id``."""
    benchmark = await _get_custom_benchmark(session, workspace_id, benchmark_id)
    if benchmark is None:
        return False

    await session.delete(benchmark)
    await session.commit()
    return True
