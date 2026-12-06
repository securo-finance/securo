import asyncio
import logging
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.core.app_clock import get_timezone, use_resolved_timezone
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


@celery_app.task(name="app.tasks.recurring_tasks.generate_all_recurring")
def generate_all_recurring() -> dict:
    """Celery task: generate pending recurring transactions for all users."""
    total = asyncio.run(_generate_all())
    logger.info("Recurring generation complete: %d transactions created", total)
    return {"generated": total}
