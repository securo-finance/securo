"""A write that really fails on PostgreSQL still gets the fixed message (task 645).

`test_db_error_detail_hidden.py` raises the database error from a patched
call, so the session never fails. Here the commit itself is refused by
PostgreSQL (a value longer than its column), which rolls the session back
and expires every row it had loaded. The error handlers must not read those
rows again, or they raise a second error and the client gets a bare 500
(goals) or a stream that stops without an error event (chat).
"""

import json
import logging
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError

from app.agents.api.chat import CHAT_FAILED
from app.api.goals import GOAL_SAVE_FAILED
from app.core.database import get_async_session
from app.main import app
from app.models.goal import Goal


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    # An agent run opens a session of its own (ADR 0068): on this schema too.
    monkeypatch.setattr("app.agents.runtime.runs._session_factory", postgres_sessions)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _assert_hidden(text: str) -> None:
    assert "SQL" not in text
    assert "INSERT" not in text
    assert "parameters" not in text
    assert "character varying" not in text


def _assert_logged(caplog: pytest.LogCaptureFixture) -> None:
    logged = [
        r.exc_info[1]
        for r in caplog.records
        if r.levelno >= logging.ERROR and isinstance(r.exc_info, tuple)
    ]
    assert any(isinstance(exc, DBAPIError) for exc in logged), "the error was not logged"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"color": "#12345678"},
        {"name": "n" * 256},
        {"target_amount": "99999999999999.00"},
        {"currency": "BRLX"},
    ],
    ids=["color", "name", "amount", "currency"],
)
async def test_goal_create_with_a_failed_commit_gets_the_fixed_message(
    client: AsyncClient, auth_headers, caplog, overrides
):
    caplog.set_level(logging.ERROR)
    body = {"name": "Trip", "target_amount": "100.00", **overrides}

    resp = await client.post("/api/goals", json=body, headers=auth_headers)

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": GOAL_SAVE_FAILED}
    _assert_hidden(resp.text)
    _assert_logged(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"color": "#12345678"},
        {"name": "n" * 300},
        {"target_amount": "99999999999999.00"},
        {"currency": "BRLX"},
    ],
    ids=["color", "name", "amount", "currency"],
)
async def test_goal_update_with_a_failed_commit_gets_the_fixed_message(
    client: AsyncClient, auth_headers, caplog, overrides
):
    created = await client.post(
        "/api/goals", json={"name": "Trip", "target_amount": "100.00"}, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    caplog.set_level(logging.ERROR)

    resp = await client.patch(
        f"/api/goals/{created.json()['id']}", json=overrides, headers=auth_headers
    )

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": GOAL_SAVE_FAILED}
    _assert_hidden(resp.text)
    _assert_logged(caplog)


@pytest.mark.asyncio
async def test_chat_stream_with_a_failed_commit_sends_the_error_event(
    client: AsyncClient, auth_headers, session, test_user, test_workspace, caplog
):
    from app.agents.models.agent import Agent

    caplog.set_level(logging.ERROR)
    agent = Agent(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A"
    )
    session.add(agent)
    await session.commit()

    async def _run_with_failed_write(*args, **kwargs):
        # A write the executor makes mid-reply, refused by the database: the
        # commit rolls the request's session back and expires the conversation.
        db = kwargs["session"]
        db.add(Goal(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Trip",
            target_amount="100.00",
            currency="BRLX",
        ))
        await db.commit()
        yield  # an async generator, as the executor's run is

    with patch(
        "app.agents.api.chat.uses_instance_connection", AsyncMock(return_value=False)
    ), patch(
        "app.agents.api.chat.quota_service.check_assistant_message", AsyncMock()
    ), patch(
        "app.agents.runtime.runs.AgentExecutor.run", _run_with_failed_write
    ):
        resp = await client.post(
            f"/api/agents/{agent.id}/chat",
            json={"content": "hello"},
            headers=auth_headers,
        )

    assert resp.status_code == 200
    error_lines = [
        line for line in resp.text.split("\n\n") if "event: error" in line
    ]
    assert len(error_lines) == 1, resp.text
    payload = json.loads(error_lines[0].split("data: ", 1)[1])
    assert payload == {"error_code": "unknown", "error_message": CHAT_FAILED}
    _assert_hidden(resp.text)
    _assert_logged(caplog)
