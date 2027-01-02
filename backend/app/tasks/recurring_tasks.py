import asyncio
import logging
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.core import row_security
from app.core.app_clock import get_timezone, use_resolved_timezone, use_timezone
from app.worker import celery_app
from app.core.config import get_settings
from app.core.row_security import bound_to, workspace_makers
from app.models.recurring_transaction import RecurringTransaction
from app.services import recurring_transaction_service

logger = logging.getLogger(__name__)


def _make_session_maker():
    """Create a fresh engine+session for the Celery worker event loop."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _generate_all() -> int:
    """Generate pending recurring transactions for every workspace.

    Each workspace is visited once, through one session, and only the people
    who have a schedule there are asked to generate: going over every user of
    the instance in every workspace opened users x workspaces sessions an hour
    with row security on, nearly all of them to find nothing.
    """
    engine, session_maker = _make_session_maker()
    try:
        total = 0

        async with session_maker() as session:
            operation_timezone = await get_timezone(session, fresh=True)
        makers = await workspace_makers(session_maker)

        with use_resolved_timezone(operation_timezone):
            for maker in makers:
                async with maker() as session:
                    total += await _generate_in(session)

    finally:
        await engine.dispose()
    return total


async def _generate_in(session: AsyncSession) -> int:
    """Generate for the people with an active schedule in what this session
    sees: one workspace with row security on, all of them with it off.

    Manual schedules count too: `generate_pending` does not write them, but it
    links a charge that already paid one of their due occurrences."""
    workspace_id = bound_to(session)
    user_ids = (
        await session.scalars(
            select(RecurringTransaction.user_id)
            .where(
                RecurringTransaction.is_active == True,  # noqa: E712
            )
            .distinct()
        )
    ).all()
    total = 0
    for user_id in user_ids:
        try:
            count = await recurring_transaction_service.generate_pending(
                session, user_id, workspace_id=workspace_id
            )
        except Exception:
            await session.rollback()
            logger.exception("Failed to generate recurring transactions for user %s", user_id)
            continue
        if count:
            logger.info("Generated %d recurring transactions for user %s", count, user_id)
            total += count
    return total


async def _detect(
    workspace_id: str, account_ids: list[str], trigger: str, import_log_id: Optional[str]
) -> dict:
    from app.services import recurring_detection_service

    engine, session_maker = _make_session_maker()
    workspace = uuid.UUID(workspace_id)
    outcome: dict = {"ran": False, "skipped": "not_run", "created": 0}
    look_agent: Optional[uuid.UUID] = None
    try:
        maker = row_security.scoped_maker(session_maker, workspace) if row_security.enabled() else session_maker
        async with maker() as session, use_timezone(session, workspace, fresh=True):
            run = await recurring_detection_service.detect_and_create_recurring(
                session,
                workspace,
                [uuid.UUID(value) for value in account_ids],
                trigger,
                uuid.UUID(import_log_id) if import_log_id else None,
            )
            outcome = {"ran": run.ran, "skipped": run.skipped, "created": len(run.created_ids)}
            look_agent = await _first_look_agent(session, workspace, trigger)
    finally:
        await engine.dispose()
    if look_agent is not None:
        from app.agents.services import first_look_service

        first_look_service.queue(workspace, look_agent, trigger)
    return outcome


async def _first_look_agent(session: AsyncSession, workspace_id: uuid.UUID, trigger: str) -> Optional[uuid.UUID]:
    """After the first data lands, the assistant whose first look is due
    (ADR 0078): asked from here so the look reads the recurring records this
    run created. Never fails the run."""
    from app.core.feature_flags import feature_flag

    if not feature_flag("AGENTS_ENABLED"):
        return None
    try:
        from app.agents.services import first_look_service

        if trigger not in first_look_service.TRIGGERS:
            return None
        return await first_look_service.pending_agent(session, workspace_id)
    except Exception:
        logger.exception("first look check failed for workspace %s", workspace_id)
        return None


@celery_app.task(name="app.tasks.recurring_tasks.detect_recurring_on_new_transactions")
def detect_recurring_on_new_transactions(
    workspace_id: str,
    account_ids: list[str],
    trigger: str,
    import_log_id: Optional[str] = None,
) -> dict:
    """Celery task: create recurring records from patterns in the transactions
    that just landed (ADR 0077). Queued after a sync or an import commits."""
    return asyncio.run(_detect(workspace_id, account_ids, trigger, import_log_id))


async def _queue_deferred() -> int:
    """Queue a `deferred` run for every workspace whose debounced syncs left
    accounts waiting and whose window has passed (ADR 0077)."""
    from datetime import datetime, timezone

    from app.models.recurring_detection import RecurringDetectionState
    from app.services import recurring_detection_service

    engine, session_maker = _make_session_maker()
    cutoff = datetime.now(timezone.utc) - recurring_detection_service.DEBOUNCE_WINDOW
    queued = 0
    try:
        for maker in await workspace_makers(session_maker):
            async with maker() as session:
                workspace_ids = (
                    await session.scalars(
                        select(RecurringDetectionState.workspace_id).where(
                            row_security.in_session_workspace(
                                session, RecurringDetectionState.workspace_id
                            ),
                            RecurringDetectionState.pending_account_ids.is_not(None),
                            RecurringDetectionState.last_run_at <= cutoff,
                        )
                    )
                ).all()
            for workspace_id in workspace_ids:
                if recurring_detection_service.queue_detection(workspace_id, [], "deferred"):
                    queued += 1
    finally:
        await engine.dispose()
    return queued


@celery_app.task(name="app.tasks.recurring_tasks.run_deferred_recurring_detection")
def run_deferred_recurring_detection() -> int:
    """Celery task: read the accounts debounced syncs left waiting, once their
    workspace's window has passed. Hourly; a workspace with none costs a read."""
    return asyncio.run(_queue_deferred())


@celery_app.task(name="app.tasks.recurring_tasks.generate_all_recurring")
def generate_all_recurring() -> dict:
    """Celery task: generate pending recurring transactions for all users."""
    total = asyncio.run(_generate_all())
    logger.info("Recurring generation complete: %d transactions created", total)
    return {"generated": total}
