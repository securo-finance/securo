"""The hourly job that generates recurring transactions (generate_all_recurring)."""
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.user import User
from app.schemas.recurring_transaction import RecurringTransactionCreate
from app.services import recurring_transaction_service
from app.services.recurring_transaction_service import create_recurring_transaction
from app.tasks import recurring_tasks


def _bill(account_id) -> RecurringTransactionCreate:
    return RecurringTransactionCreate(
        description="Rent",
        amount=10,
        type="debit",
        frequency="monthly",
        start_date=date(2020, 1, 1),
        end_date=date(2020, 1, 31),
        account_id=account_id,
        auto_generate=True,
    )


async def _run(session, generate):
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    with (
        patch.object(
            recurring_tasks, "_make_session_maker", return_value=(SimpleNamespace(dispose=AsyncMock()), maker)
        ),
        patch.object(recurring_transaction_service, "generate_pending", generate),
    ):
        return await recurring_tasks._generate_all()


@pytest.mark.asyncio
async def test_only_people_with_a_schedule_are_asked(session, test_user, test_workspace, test_account):
    for n in range(5):
        session.add(User(id=uuid.uuid4(), email=f"idle{n}@example.com", hashed_password="x", is_active=True))
    await create_recurring_transaction(session, test_workspace.id, test_user.id, _bill(test_account.id))
    await session.commit()

    asked = []
    real = recurring_transaction_service.generate_pending

    async def generate(db, user_id, **kwargs):
        asked.append((user_id, kwargs.get("workspace_id")))
        return await real(db, user_id, **kwargs)

    assert await _run(session, generate) == 1
    # Row security off: one pass over everything, the user's whole calendar.
    assert asked == [(test_user.id, None)]


@pytest.mark.asyncio
async def test_one_failing_person_does_not_stop_the_others(session, test_user, test_workspace, test_account):
    other = User(id=uuid.uuid4(), email="other@example.com", hashed_password="x", is_active=True)
    session.add(other)
    await create_recurring_transaction(session, test_workspace.id, test_user.id, _bill(test_account.id))
    await create_recurring_transaction(session, test_workspace.id, other.id, _bill(test_account.id))
    await session.commit()

    real = recurring_transaction_service.generate_pending
    asked = []

    async def generate(db, user_id, **kwargs):
        asked.append(user_id)
        if len(asked) == 1:
            raise RuntimeError("boom")
        return await real(db, user_id, **kwargs)

    assert await _run(session, generate) == 1
    assert sorted(asked) == sorted([test_user.id, other.id])
