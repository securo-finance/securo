import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.custom_benchmark import CustomBenchmark, CustomBenchmarkComponent
from app.models.workspace import Workspace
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
    *,
    benchmark_id: Optional[uuid.UUID] = None,
) -> list[CustomBenchmarkComponent]:
    rows: list[CustomBenchmarkComponent] = []
    for position, component in enumerate(components):
        row = CustomBenchmarkComponent(
            workspace_id=workspace_id,
            provider=component.provider,
            symbol=component.symbol,
            name=component.name,
            exchange=component.exchange,
            weight=component.weight,
            position=position,
        )
        if benchmark_id is not None:
            row.benchmark_id = benchmark_id
        rows.append(row)
    return rows


async def _get_custom_benchmark(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    *,
    populate_existing: bool = False,
) -> Optional[CustomBenchmark]:
    stmt = (
        select(CustomBenchmark)
        .where(
            CustomBenchmark.id == benchmark_id,
            CustomBenchmark.workspace_id == workspace_id,
        )
        .options(selectinload(CustomBenchmark.components))
    )
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    result = await session.execute(stmt)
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
    """Create a custom benchmark if the workspace is below the 20-benchmark cap.

    Locks the workspace row first so concurrent creates serialize around the
    cap check under PostgreSQL's default READ COMMITTED isolation.
    """
    await session.execute(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
    )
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
    """Atomically replace a custom benchmark's name and components.

    Locks the parent row before deleting existing components so concurrent
    updates serialize and can never leave interleaved component sets whose
    weights exceed 100%.
    """
    result = await session.execute(
        select(CustomBenchmark)
        .where(
            CustomBenchmark.id == benchmark_id,
            CustomBenchmark.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    benchmark = result.scalar_one_or_none()
    if benchmark is None:
        return None

    benchmark.name = payload.name
    benchmark.updated_at = datetime.now(timezone.utc)
    await session.execute(
        delete(CustomBenchmarkComponent).where(
            CustomBenchmarkComponent.benchmark_id == benchmark.id,
            CustomBenchmarkComponent.workspace_id == workspace_id,
        )
    )
    session.add_all(_build_components(workspace_id, payload.components, benchmark_id=benchmark.id))
    await session.commit()
    return await _get_custom_benchmark(
        session, workspace_id, benchmark_id, populate_existing=True
    )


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
