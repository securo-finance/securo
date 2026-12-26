"""Parallel first opens of the chat create one assistant (ADR 0064, #2104).

Real PostgreSQL, one session per request, as when the chat opens in several
tabs at once: every request gets the same assistant and the table holds one
row for the workspace.
"""

import asyncio
import uuid

import bcrypt
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.agents.models.agent import Agent
from app.agents.services.managed_assistant import ensure_managed_assistant
from app.models.user import User
from app.models.workspace import Workspace

pytestmark = pytest.mark.asyncio

CALLERS = 8


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def test_parallel_first_use_creates_one_assistant(session, postgres_sessions):
    user = User(
        id=uuid.uuid4(),
        email="assistant-race@example.com",
        hashed_password=bcrypt.hashpw(b"somepass123", bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(id=uuid.uuid4(), name="Home", created_by_user_id=user.id)
    session.add(workspace)
    await session.commit()
    user_id, workspace_id = user.id, workspace.id

    async def first_use():
        async with postgres_sessions() as request_session:
            agent = await ensure_managed_assistant(request_session, workspace_id, user_id)
            return agent.id

    ids = await asyncio.gather(*(first_use() for _ in range(CALLERS)))

    assert len(set(ids)) == 1
    count = await session.scalar(
        select(func.count()).select_from(Agent).where(
            Agent.workspace_id == workspace_id, Agent.is_managed.is_(True)
        )
    )
    assert count == 1
