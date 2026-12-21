"""The name a person gave an account replaces the bank's wherever it is shown.

`Account.name` is the provider's and comes back on every sync; `display_name`
is the person's. Reports, search, the transaction list's sort and the CSV
export show `display_name` when there is one (an empty one counts as none).
"""

import csv
import io
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.transaction import Transaction
from tests.test_data_plugins import catalog  # noqa: F401  (fixture)
from tests.test_report_plugins import _report, installed  # noqa: F401  (fixture)


async def _account(session: AsyncSession, user, workspace, name: str, display_name: str | None) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=name, display_name=display_name,
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.commit()
    return account


async def _debit(session: AsyncSession, user, workspace, account: Account, description: str) -> None:
    session.add(Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=account.id,
        description=description, amount=Decimal("10.00"), currency="BRL", date=app_today() - timedelta(days=1),
        type="debit", source="manual",
    ))
    await session.commit()


def test_an_empty_display_name_falls_back_to_the_banks_name():
    assert Account(name="ITAU UNIBANCO 1234", display_name="Casa").shown_name == "Casa"
    assert Account(name="ITAU UNIBANCO 1234", display_name="").shown_name == "ITAU UNIBANCO 1234"
    assert Account(name="ITAU UNIBANCO 1234", display_name=None).shown_name == "ITAU UNIBANCO 1234"


@pytest.mark.asyncio
async def test_a_report_by_account_is_labelled_with_the_display_name(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, installed  # noqa: F811
):
    installed["account"].display_name = "Joint account"
    installed["card"].display_name = ""
    await session.commit()

    body = (await _report(client, auth_headers, "accounts", installed["last_month"], installed["today"])).json()

    assert [(r["label"], r["value"]) for r in body["rows"]] == [("Joint account", 140.0), ("Card", 60.0)]


@pytest.mark.asyncio
async def test_search_finds_and_labels_an_account_by_its_display_name(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user, test_workspace
):
    await _account(session, test_user, test_workspace, "ITAU UNIBANCO 1234", "Household")
    await _account(session, test_user, test_workspace, "NU PAGAMENTOS", "Household savings")
    await _account(session, test_user, test_workspace, "BANCO INTER", "")

    by_nickname = (await client.get("/api/search", headers=auth_headers, params={"q": "household"})).json()
    by_bank = (await client.get("/api/search", headers=auth_headers, params={"q": "itau"})).json()
    blank = (await client.get("/api/search", headers=auth_headers, params={"q": "inter"})).json()

    accounts = [hit["label"] for hit in by_nickname["results"] if hit["type"] == "account"]
    assert accounts == ["Household", "Household savings"]
    assert [hit["label"] for hit in by_bank["results"] if hit["type"] == "account"] == ["Household"]
    assert [hit["label"] for hit in blank["results"] if hit["type"] == "account"] == ["BANCO INTER"]


@pytest.mark.asyncio
async def test_the_csv_export_writes_the_display_name(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user, test_workspace
):
    named = await _account(session, test_user, test_workspace, "ITAU UNIBANCO 1234", "Household")
    blank = await _account(session, test_user, test_workspace, "BANCO INTER", "")
    await _debit(session, test_user, test_workspace, named, "Groceries")
    await _debit(session, test_user, test_workspace, blank, "Bakery")

    response = await client.get("/api/transactions/export", headers=auth_headers)

    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.text.lstrip("﻿"))))
    assert {row["description"]: row["account"] for row in rows} == {"Groceries": "Household", "Bakery": "BANCO INTER"}


@pytest.mark.asyncio
async def test_transactions_sorted_by_account_follow_the_display_name(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user, test_workspace
):
    # By the bank's names the order would be AAA, ZZZ; by what the person sees it is Alpha, Zulu.
    zulu = await _account(session, test_user, test_workspace, "AAA BANK", "Zulu")
    alpha = await _account(session, test_user, test_workspace, "ZZZ BANK", "Alpha")
    await _debit(session, test_user, test_workspace, zulu, "In Zulu")
    await _debit(session, test_user, test_workspace, alpha, "In Alpha")

    response = await client.get(
        "/api/transactions", headers=auth_headers, params={"sort_by": "account", "sort_dir": "asc"}
    )

    assert response.status_code == 200, response.text
    assert [item["description"] for item in response.json()["items"]] == ["In Alpha", "In Zulu"]



def test_transfer_matching_reads_the_banks_name_not_the_display_name():
    """Descriptions name an account as the bank does ("To FORTUNEO ACCOUNT").

    A display name that happens to be another bank's would make the
    destination-name rule pick the wrong debit, so matching keeps the bank's
    name; only labels show the person's."""
    from app.services import card_mirror_service, transfer_detection_service

    account = Account(id=uuid.uuid4(), name="FORTUNEO ACCOUNT", display_name="Trade Republic", type="checking")
    tx = Transaction(
        id=uuid.uuid4(), account_id=account.id, description="Transfer from BNP", amount=Decimal("10.00"),
        currency="EUR", date=app_today(), type="credit", source="manual",
    )
    for service in (transfer_detection_service, card_mirror_service):
        assert service._as_movement(tx, account).account_name == "FORTUNEO ACCOUNT"
        assert service._as_expectation(tx, account).account_name == "FORTUNEO ACCOUNT"

# Where code may still read the bank's name, `Account.name`, and why: the
# file and the exact line. Every other place shows an account to the person
# and goes through `account_shown_name()` (or `Account.shown_name` on a row).
RAW_NAME_ALLOWED = {
    ("app/models/account.py", 'return func.coalesce(func.nullif(Account.display_name, ""), Account.name)'):
        "defines account_shown_name()",
    ("app/services/search_service.py", 'Account.name.ilike(pattern, escape="\\\\"),'):
        "search finds an account by the bank's name as well as the person's",
    ("app/services/settlement_service.py", "Account.name,"):
        "a stable order to pick the receiver's first account, never shown",
}
APP = Path(__file__).resolve().parents[1] / "app"
RAW_NAME = re.compile(r"\bAccount\.name\b")


def test_code_shows_the_display_name_not_the_banks_name():
    """New code that labels or sorts by `Account.name` shows the bank's name.

    Use `account_shown_name()` from `app.models.account` instead. When the raw
    name is really meant (matching what the bank sent), add the line above
    with the reason.
    """
    found = set()
    for path in sorted(APP.rglob("*.py")):
        relative = path.relative_to(APP.parent).as_posix()
        for line in path.read_text(encoding="utf-8").splitlines():
            if RAW_NAME.search(line):
                found.add((relative, line.strip()))
    assert sorted(found - RAW_NAME_ALLOWED.keys()) == []
    # An entry nothing matches any more is stale: drop it.
    assert sorted(RAW_NAME_ALLOWED.keys() - found) == []
