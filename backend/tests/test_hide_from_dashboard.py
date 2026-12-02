"""A row hidden from the dashboard leaves its list and nothing else (#2056)."""

import pytest
from httpx import AsyncClient


def _ids(response) -> set[str]:
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["items"]}


@pytest.mark.asyncio
async def test_hidden_row_leaves_only_the_dashboard_list(
    client: AsyncClient, auth_headers, test_transactions
):
    pix = test_transactions[3]  # PIX RECEBIDO, a credit
    month = {"month": pix.date.replace(day=1).isoformat()}
    before = (await client.get("/api/dashboard/summary", headers=auth_headers, params=month)).json()

    updated = await client.patch(
        f"/api/transactions/{pix.id}", json={"hide_from_dashboard": True}, headers=auth_headers
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["hide_from_dashboard"] is True

    listed = _ids(await client.get(
        "/api/transactions", headers=auth_headers,
        params={"exclude_hidden_from_dashboard": True},
    ))
    assert str(pix.id) not in listed
    assert len(listed) == len(test_transactions) - 1
    # The transactions page does not ask for the filter and still lists it.
    assert str(pix.id) in _ids(await client.get("/api/transactions", headers=auth_headers))

    after = (await client.get("/api/dashboard/summary", headers=auth_headers, params=month)).json()
    assert after["monthly_income"] == before["monthly_income"]
    assert after["monthly_expenses"] == before["monthly_expenses"]

    shown = await client.patch(
        f"/api/transactions/{pix.id}", json={"hide_from_dashboard": False}, headers=auth_headers
    )
    assert shown.json()["hide_from_dashboard"] is False


@pytest.mark.asyncio
async def test_explicit_null_is_rejected(client: AsyncClient, auth_headers, test_transactions):
    response = await client.patch(
        f"/api/transactions/{test_transactions[0].id}",
        json={"hide_from_dashboard": None},
        headers=auth_headers,
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_rule_hides_matching_rows_and_keeps_them_counted(
    client: AsyncClient, auth_headers, test_transactions
):
    body = {
        "conditions_op": "and",
        "conditions": [{"field": "description", "op": "equals", "value": "PIX RECEBIDO"}],
        # The rule editor sends no value for this action.
        "actions": [{"op": "hide_from_dashboard", "value": ""}],
    }
    preview = (await client.post("/api/rules/preview", json=body, headers=auth_headers)).json()
    assert preview["matched"] == 1
    assert preview["will_change"] == 1

    created = await client.post(
        "/api/rules",
        json={**body, "name": "Daily yield", "apply_to_existing": True},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text

    pix = test_transactions[3]
    saved = (await client.get(f"/api/transactions/{pix.id}", headers=auth_headers)).json()
    assert saved["hide_from_dashboard"] is True
    assert saved["is_ignored"] is False

    # A new row the rule matches arrives hidden.
    new = await client.post(
        "/api/transactions",
        json={
            "account_id": str(pix.account_id),
            "description": "PIX RECEBIDO",
            "amount": "1.23",
            "date": pix.date.isoformat(),
            "type": "credit",
        },
        headers=auth_headers,
    )
    assert new.status_code == 201, new.text
    assert new.json()["hide_from_dashboard"] is True
