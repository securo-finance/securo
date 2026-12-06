"""PostgreSQL hands closed_at back with its zone, so the snapshot day is right there."""

import os
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core.app_clock import use_resolved_timezone
from app.models.account import Account
from app.models.user import User
from app.models.workspace import Workspace
from app.services import account_service
from app.services.dashboard_service import _open_on

pytestmark = pytest.mark.asyncio


class _JustAfterMidnightUtc(datetime):
    """00:30 UTC on May 19 is still 21:30 on May 18 in São Paulo."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 5, 19, 0, 30, tzinfo=timezone.utc).astimezone(tz)


@pytest.fixture
def sao_paulo_process_zone():
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "America/Sao_Paulo"
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


async def test_closed_at_comes_back_aware_and_counts_on_the_local_day(
    postgres_sessions, sao_paulo_process_zone
):
    async with postgres_sessions() as session:
        user = User(
            id=uuid.uuid4(), email="closed-at@example.com", hashed_password="x", preferences={},
        )
        session.add(user)
        await session.flush()
        workspace = Workspace(id=uuid.uuid4(), name="home", created_by_user_id=user.id)
        session.add(workspace)
        await session.flush()
        account = Account(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="R2286 Checking",
            type="checking", balance=Decimal("5000"), currency="BRL",
        )
        session.add(account)
        await session.commit()

        with patch("app.services.account_service.datetime", _JustAfterMidnightUtc):
            await account_service.close_account(session, account.id, workspace.id)

    async with postgres_sessions() as session:
        stored = await session.scalar(select(Account).where(Account.id == account.id))
        assert stored is not None
        assert stored.closed_at is not None
        assert stored.closed_at.tzinfo is not None
        assert stored.closed_at == datetime(2026, 5, 19, 0, 30, tzinfo=timezone.utc)
        with use_resolved_timezone(ZoneInfo("America/Sao_Paulo")):
            assert _open_on(stored, date(2026, 5, 18)) is False
            assert _open_on(stored, date(2026, 5, 17)) is True
