"""The operator opens an account under the restricted role (#1965, ADR 0043).

Several workspaces in one transaction: each one's rows have to land while the
session is bound to it, and a refusal has to take all of them back.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import get_async_session
from app.main import app
from app.models.account import Account
from app.models.category import Category
from app.models.user import User
from app.models.workspace import Workspace
from app.services import operator_account_service
from tests.test_row_security_postgres import stack  # noqa: F401  (fixture)

TOKEN = "operator-secret-token"
URL = "/api/operator/accounts"


def _body(email: str, reference: str, workspaces: list[dict]) -> dict:
    # Email is off in tests; the first access is covered in test_first_access_link.py.
    return {
        "email": email, "external_reference": reference, "language": "pt-BR", "workspaces": workspaces,
        "first_access": "response",
    }


PERSONAL = {"name": "Casa", "kind": "personal", "default_currency": "BRL"}
BUSINESS = {
    "name": "Ana Design", "kind": "business", "default_currency": "BRL", "legal_name": "Ana Design Ltda",
    "tax_jurisdiction": "BR", "tax_ids": [{"kind": "cnpj", "value": "11.222.333/0001-81"}],
}


async def test_the_operator_opens_an_account_under_row_security(stack, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "operator_token", SecretStr(TOKEN))

    async def sessions():
        async with stack.app() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, sessions)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        made = await client.post(
            "/api/operator/accounts", headers=headers,
            json=_body("ana@example.com", "crm-1", [PERSONAL, BUSINESS]) | {"quotas": {"max_business_workspaces": 1}},
        )
        assert made.status_code == 201, made.text
        again = await client.post(
            "/api/operator/accounts", headers=headers, json=_body("ana@example.com", "crm-1", [PERSONAL]),
        )
        assert again.status_code == 200 and again.json()["workspaces"] == made.json()["workspaces"]
        over = await client.post(
            "/api/operator/accounts", headers=headers,
            json=_body("bia@example.com", "crm-2", [PERSONAL, BUSINESS, BUSINESS])
            | {"quotas": {"max_business_workspaces": 1}},
        )
        assert over.status_code == 403 and over.json()["detail"]["code"] == "quota_exceeded"

    async with stack.owner() as session:
        for workspace in made.json()["workspaces"]:
            wallets = await session.scalar(
                select(func.count()).select_from(Account).where(Account.workspace_id == workspace["id"])
            )
            categories = await session.scalar(
                select(func.count()).select_from(Category).where(Category.workspace_id == workspace["id"])
            )
            assert (wallets, categories > 0) == (1, True), workspace
        assert await session.scalar(select(User).where(User.email == "bia@example.com")) is None
        assert await session.scalar(select(func.count()).select_from(Workspace)) == 2


@asynccontextmanager
async def _operator(stack, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "operator_token", SecretStr(TOKEN))

    async def sessions():
        async with stack.app() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, sessions)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {TOKEN}"}
    ) as client:
        yield client


async def test_a_retry_between_the_two_lookups_answers_the_account(stack, monkeypatch):  # noqa: F811
    """The reference misses before the winner commits; the address finds it after."""
    async with _operator(stack, monkeypatch) as client:
        made = await client.post(URL, json=_body("ana@example.com", "crm-1", [PERSONAL]))
        assert made.status_code == 201, made.text

        real = operator_account_service._by_reference
        calls = 0

        async def by_reference(*args, **kwargs):
            nonlocal calls
            calls += 1
            return None if calls == 1 else await real(*args, **kwargs)

        with patch.object(operator_account_service, "_by_reference", by_reference):
            again = await client.post(URL, json=_body("ana@example.com", "crm-1", [PERSONAL]))
            taken = await client.post(URL, json=_body("ana@example.com", "crm-2", [PERSONAL]))
        assert again.status_code == 200, again.text
        assert again.json()["created"] is False and again.json()["user_id"] == made.json()["user_id"]
        assert taken.status_code == 409 and taken.json()["detail"]["code"] == "email_taken"

        other = await client.post(URL, json=_body("bia@example.com", "crm-1", [PERSONAL]))
        assert other.status_code == 409 and other.json()["detail"]["code"] == "external_reference_taken"


async def test_concurrent_retries_of_one_opening_are_never_refused(stack, monkeypatch):  # noqa: F811
    async with _operator(stack, monkeypatch) as client:
        for round_ in range(3):
            body = _body(f"ana{round_}@example.com", f"crm-race-{round_}", [PERSONAL])
            answers = await asyncio.gather(*(client.post(URL, json=body) for _ in range(30)))
            codes = sorted(a.status_code for a in answers)
            assert codes == [200] * 29 + [201], [a.text for a in answers if a.status_code >= 400]

    async with stack.owner() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 3
        assert await session.scalar(select(func.count()).select_from(Workspace)) == 3
