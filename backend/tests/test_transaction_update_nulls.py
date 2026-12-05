"""An explicit null on a NOT NULL transaction field is a 422 on PATCH.

These columns cannot hold null, so a null that got past the schema failed
later, at commit or in the service, as a 500. Leaving a key out still
changes nothing.
"""
import pytest
from httpx import AsyncClient

from app.models.transaction import Transaction

NOT_NULL_FIELDS = [
    "description",
    "date",
    "type",
    "account_id",
    "is_ignored",
    "exclude_from_pnl",
    "status",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", NOT_NULL_FIELDS)
async def test_an_explicit_null_is_a_validation_error_and_leaves_the_row_alone(
    field: str,
    client: AsyncClient,
    auth_headers,
    test_transactions: list[Transaction],
):
    tx = test_transactions[0]
    before = await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)
    assert before.status_code == 200

    response = await client.patch(
        f"/api/transactions/{tx.id}", json={field: None}, headers=auth_headers
    )

    assert response.status_code == 422
    assert any(error["loc"][-1] == field for error in response.json()["detail"])
    after = await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)
    assert after.json()[field] == before.json()[field]


@pytest.mark.asyncio
async def test_leaving_the_fields_out_still_updates_the_rest(
    client: AsyncClient, auth_headers, test_transactions: list[Transaction]
):
    tx = test_transactions[0]
    before = (
        await client.get(f"/api/transactions/{tx.id}", headers=auth_headers)
    ).json()

    response = await client.patch(
        f"/api/transactions/{tx.id}", json={"notes": "checked"}, headers=auth_headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["notes"] == "checked"
    for field in NOT_NULL_FIELDS:
        assert body[field] == before[field]
