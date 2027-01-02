"""The tags in use, for the phone's "Tags" filter.

The counts follow the rule of the list's `tags` filter, so picking a tag
shows as many rows as the filter sheet announced.
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.workspace import Workspace

URL = "/api/transactions/tags"


def _tx(
    account: Account, workspace_id: uuid.UUID, notes: str | None, source: str = "manual"
) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        user_id=account.user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        description="Row",
        amount=Decimal("10.00"),
        currency="BRL",
        date=date(2026, 1, 10),
        type="debit",
        source=source,
        notes=notes,
        created_at=datetime.now(timezone.utc),
    )


async def test_counts_each_tag_as_the_list_filter_finds_it(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_account: Account,
    test_workspace: Workspace,
):
    session.add_all([
        _tx(test_account, test_workspace.id, notes)
        for notes in [
            "lunch\n#home",
            "#Home #home twice",
            "#home\r\nmore",
            "x\t#work",
            "#work",
            "#a_b",
            # Not the tag `#a_b`, though `_` is a wildcard to LIKE.
            "#axb",
            # Glued to punctuation: neither listed nor found.
            "#work, #done.",
            # Two spellings to ILIKE: the final sigma is a letter of its own.
            "#ΟΣ",
            "#ος",
            "no tag",
            None,
        ]
    ])
    # The list leaves opening balances out.
    session.add(_tx(test_account, test_workspace.id, "#opening", source="opening_balance"))
    await session.commit()

    resp = await client.get(URL, headers=auth_headers)

    assert resp.status_code == 200
    # Most used first, then by name; one row counts once, whatever the case.
    assert resp.json() == [
        {"tag": "#home", "count": 3},
        {"tag": "#work", "count": 2},
        {"tag": "#a_b", "count": 1},
        {"tag": "#axb", "count": 1},
        {"tag": "#ος", "count": 1},
        {"tag": "#ΟΣ", "count": 1},
    ]
    for entry in resp.json():
        listed = await client.get(
            "/api/transactions", params={"tags": entry["tag"]}, headers=auth_headers
        )
        assert listed.json()["total"] == entry["count"], entry["tag"]


async def test_counts_the_dotted_capital_i_as_an_i(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_account: Account,
    test_workspace: Workspace,
):
    """As PostgreSQL's ILIKE does; SQLite's only knows ASCII, so the filter is not asked."""
    session.add_all([_tx(test_account, test_workspace.id, notes) for notes in ["#is", "#İs"]])
    await session.commit()

    resp = await client.get(URL, headers=auth_headers)

    assert resp.json() == [{"tag": "#is", "count": 2}]


async def test_leaves_out_other_workspaces(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_account: Account,
    test_user,
):
    other = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal",
        created_by_user_id=test_user.id, default_currency="BRL",
    )
    session.add(other)
    await session.flush()
    session.add(_tx(test_account, other.id, "#elsewhere"))
    await session.commit()

    resp = await client.get(URL, headers=auth_headers)

    assert resp.json() == []
