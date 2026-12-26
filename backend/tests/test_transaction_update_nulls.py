"""An explicit null on a NOT NULL transaction field is a 422, not a 500 at commit."""
import pytest
from httpx import AsyncClient

from app.models.transaction import Transaction

NOT_NULL_FIELDS = [
    "type",
    "description",
    "date",
    "account_id",
    "is_ignored",
    "exclude_from_pnl",
    "status",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", NOT_NULL_FIELDS)
async def test_an_explicit_null_is_refused_and_leaves_the_row_alone(
    client: AsyncClient, auth_headers, test_transactions: list[Transaction], field: str
):
    tx = test_transactions[0]
    before = (await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)).json()

    response = await client.patch(
        f"/api/transactions/{tx.id}",
        json={field: None, "notes": "should not be saved"},
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert f"{field} cannot be null" in response.text

    after = (await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)).json()
    assert after[field] == before[field]
    assert after["notes"] == before["notes"]


@pytest.mark.asyncio
async def test_leaving_the_fields_out_changes_nothing(
    client: AsyncClient, auth_headers, test_transactions: list[Transaction]
):
    tx = test_transactions[0]
    before = (await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)).json()

    response = await client.patch(
        f"/api/transactions/{tx.id}", json={"notes": "kept"}, headers=auth_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["notes"] == "kept"
    for field in NOT_NULL_FIELDS:
        assert body[field] == before[field]


@pytest.mark.asyncio
async def test_nullable_fields_still_clear_with_null(
    client: AsyncClient,
    auth_headers,
    test_transactions: list[Transaction],
    test_categories,
):
    tx = test_transactions[0]
    await client.patch(
        f"/api/transactions/{tx.id}",
        json={"notes": "to clear", "category_id": str(test_categories[0].id)},
        headers=auth_headers,
    )

    response = await client.patch(
        f"/api/transactions/{tx.id}",
        json={"notes": None, "category_id": None},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json()["notes"] is None
    assert response.json()["category_id"] is None
