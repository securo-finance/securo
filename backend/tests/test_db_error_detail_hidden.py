"""Routes that catch any exception answer with a fixed message (task 645).

A database error's text carries the statement and its bound values
("[SQL: INSERT ...] [parameters: (...)]"). These routes used to put
`str(e)` in the response, so a failed write showed the client the SQL and
the values of other columns. Each test raises a real `DataError` where the
route's service would, and checks the response keeps its status code, says
nothing of the SQL and the full error still reaches the server log.

SQLite does not enforce column lengths, so the error is raised by a patched
service call instead of by an oversized value.
"""

import json
import logging
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import DataError

from app.agents.api.chat import CHAT_FAILED
from app.api.connections import PROVIDER_FAILED, SYNC_FAILED
from app.api.goals import GOAL_SAVE_FAILED
from app.models.account import Account
from app.models.user import User
from app.models.workspace import Workspace

SECRET_VALUE = "leaked-parameter-value"


def _data_error() -> DataError:
    return DataError(
        "INSERT INTO goals (name, workspace_id) VALUES ($1::VARCHAR, $2::UUID)",
        (SECRET_VALUE, "00000000-0000-0000-0000-000000000000"),
        Exception("value too long for type character varying(100)"),
    )


def _assert_hidden(text: str) -> None:
    assert "SQL" not in text
    assert "INSERT" not in text
    assert "parameters" not in text
    assert SECRET_VALUE not in text
    assert "character varying" not in text


def _assert_logged(caplog: pytest.LogCaptureFixture) -> None:
    logged = [
        r.exc_info[1]
        for r in caplog.records
        if r.levelno >= logging.ERROR and isinstance(r.exc_info, tuple)
    ]
    assert any(isinstance(exc, DataError) for exc in logged), "the error was not logged"


@pytest.mark.asyncio
async def test_goal_create_hides_the_database_error(
    client: AsyncClient, auth_headers, caplog
):
    caplog.set_level(logging.ERROR)
    with patch(
        "app.api.goals.goal_service.create_goal",
        AsyncMock(side_effect=_data_error()),
    ):
        resp = await client.post(
            "/api/goals",
            json={"name": SECRET_VALUE, "target_amount": "100.00"},
            headers=auth_headers,
        )

    assert resp.status_code == 400
    assert resp.json() == {"detail": GOAL_SAVE_FAILED}
    _assert_hidden(resp.text)
    _assert_logged(caplog)


@pytest.mark.asyncio
async def test_goal_create_keeps_the_service_refusal(client: AsyncClient, auth_headers):
    resp = await client.post(
        "/api/goals",
        json={
            "name": "Trip",
            "target_amount": "100.00",
            "tracking_type": "account",
            "account_id": str(uuid.uuid4()),
        },
        headers=auth_headers,
    )

    assert resp.status_code == 400
    assert resp.json() == {"detail": "Linked account not found"}


async def _create_goal(client: AsyncClient, headers) -> str:
    resp = await client.post(
        "/api/goals", json={"name": "Trip", "target_amount": "100.00"}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.mark.asyncio
async def test_goal_update_hides_the_database_error(
    client: AsyncClient, auth_headers, caplog
):
    goal_id = await _create_goal(client, auth_headers)
    caplog.set_level(logging.ERROR)
    with patch(
        "app.api.goals.goal_service.update_goal",
        AsyncMock(side_effect=_data_error()),
    ):
        resp = await client.patch(
            f"/api/goals/{goal_id}", json={"name": SECRET_VALUE}, headers=auth_headers
        )

    assert resp.status_code == 400
    assert resp.json() == {"detail": GOAL_SAVE_FAILED}
    _assert_hidden(resp.text)
    _assert_logged(caplog)


@pytest.mark.asyncio
async def test_goal_update_keeps_the_service_refusal(client: AsyncClient, auth_headers):
    goal_id = await _create_goal(client, auth_headers)

    resp = await client.patch(
        f"/api/goals/{goal_id}",
        json={"tracking_type": "account", "account_id": str(uuid.uuid4())},
        headers=auth_headers,
    )

    assert resp.status_code == 400
    assert resp.json() == {"detail": "Linked account not found"}


@pytest.mark.asyncio
async def test_goal_update_refuses_an_account_of_another_workspace(
    client: AsyncClient, auth_headers, session
):
    goal_id = await _create_goal(client, auth_headers)
    other_user = User(
        id=uuid.uuid4(), email="other@example.com", hashed_password="x",
        is_active=True, is_superuser=False, is_verified=True,
    )
    other_ws = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal",
        created_by_user_id=other_user.id, default_currency="BRL",
    )
    other_account = Account(
        id=uuid.uuid4(), user_id=other_user.id, workspace_id=other_ws.id,
        name="Other checking", type="checking", balance=Decimal("10.00"), currency="BRL",
    )
    session.add(other_user)
    await session.flush()
    session.add(other_ws)
    await session.flush()
    session.add(other_account)
    await session.commit()

    resp = await client.patch(
        f"/api/goals/{goal_id}",
        json={"tracking_type": "account", "account_id": str(other_account.id)},
        headers=auth_headers,
    )

    assert resp.status_code == 400
    assert resp.json() == {"detail": "Linked account not found"}


# Fixed, not uuid4(): the id lands in the parametrized test ids, and
# pytest-xdist refuses to run when its workers collect different ids.
_ID = uuid.UUID("5a1e7c3e-0000-4000-8000-000000000645")


def _reconnectable_connection() -> MagicMock:
    connection = MagicMock()
    connection.provider = "pluggy"
    connection.credentials = {"item_id": "item-1"}
    return connection


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body", "service_call", "status_code", "detail"),
    [
        ("post", "/api/connections/connect-token", {"provider": "pluggy"},
         "create_connect_token", 500, PROVIDER_FAILED),
        ("get", "/api/connections/pluggy/institutions", None,
         "list_provider_institutions", 502, PROVIDER_FAILED),
        ("post", "/api/connections/oauth/callback", {"code": "c", "provider": "pluggy"},
         "handle_oauth_callback", 400, PROVIDER_FAILED),
        ("post", f"/api/connections/{_ID}/oauth/reauth-url", None,
         "get_reauth_url", 500, PROVIDER_FAILED),
        ("post", f"/api/connections/{_ID}/sync", None,
         "sync_connection", 500, SYNC_FAILED),
        ("post", f"/api/connections/{_ID}/reconnect-token", None,
         "create_connect_token", 500, PROVIDER_FAILED),
    ],
)
async def test_connection_routes_hide_the_database_error(
    client: AsyncClient, auth_headers, caplog,
    method, path, body, service_call, status_code, detail,
):
    caplog.set_level(logging.ERROR)
    with patch(
        f"app.api.connections.connection_service.{service_call}",
        AsyncMock(side_effect=_data_error()),
    ), patch(
        "app.api.connections.connection_service.get_connection",
        AsyncMock(return_value=_reconnectable_connection()),
    ):
        kwargs = {"headers": auth_headers}
        if body is not None:
            kwargs["json"] = body
        resp = await getattr(client, method)(path, **kwargs)

    assert resp.status_code == status_code
    assert resp.json() == {"detail": detail}
    _assert_hidden(resp.text)
    _assert_logged(caplog)


@pytest.mark.asyncio
async def test_chat_stream_hides_the_database_error(
    client: AsyncClient, auth_headers, caplog
):
    caplog.set_level(logging.ERROR)
    agent = MagicMock()
    agent.is_managed = False

    async def _failing_run(*args, **kwargs):
        raise _data_error()
        yield  # an async generator, as the executor's run is

    with patch(
        "app.agents.api.chat.agent_service.get_agent", AsyncMock(return_value=agent)
    ), patch(
        "app.agents.api.chat.managed_assistant.refuse_other_agents_on_managed_instance"
    ), patch(
        "app.agents.api.chat.uses_instance_connection", AsyncMock(return_value=False)
    ), patch(
        "app.agents.api.chat.quota_service.check_assistant_message", AsyncMock()
    ), patch(
        "app.agents.api.chat.conversation_service.create_conversation",
        AsyncMock(return_value=MagicMock(id=uuid.uuid4())),
    ), patch(
        "app.agents.runtime.runs.AgentExecutor.run", _failing_run
    ):
        resp = await client.post(
            f"/api/agents/{uuid.uuid4()}/chat",
            json={"content": "hello"},
            headers=auth_headers,
        )

    assert resp.status_code == 200
    error_lines = [
        line for line in resp.text.split("\n\n") if "event: error" in line
    ]
    assert len(error_lines) == 1
    payload = json.loads(error_lines[0].split("data: ", 1)[1])
    assert payload == {"error_code": "unknown", "error_message": CHAT_FAILED}
    _assert_hidden(resp.text)
    _assert_logged(caplog)
