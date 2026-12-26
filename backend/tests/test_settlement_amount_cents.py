"""A settle-up amount holds cents at most, and a settlement already stored as
0.00 by older versions no longer breaks the group's list (#1210)."""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.models.group_settlement import GroupSettlement

pytestmark = pytest.mark.asyncio


async def _group_with_members(client: AsyncClient, auth_headers: dict):
    resp = await client.post(
        "/api/groups",
        headers=auth_headers,
        json={"name": "Cents", "kind": "social", "default_currency": "USD"},
    )
    assert resp.status_code == 201, resp.text
    group = resp.json()
    members = []
    for name in ("A", "B"):
        resp = await client.post(
            f"/api/groups/{group['id']}/members", headers=auth_headers, json={"name": name}
        )
        assert resp.status_code == 201, resp.text
        members.append(resp.json())
    return group, members[0], members[1]


def _payload(a: dict, b: dict, amount: str) -> dict:
    return {
        "from_member_id": a["id"],
        "to_member_id": b["id"],
        "amount": amount,
        "currency": "USD",
        "date": "2026-12-20",
    }


async def test_create_refuses_more_than_two_decimal_places(client, auth_headers, test_user):
    group, a, b = await _group_with_members(client, auth_headers)

    resp = await client.post(
        f"/api/groups/{group['id']}/settlements",
        headers=auth_headers,
        json=_payload(a, b, "0.001"),
    )
    assert resp.status_code == 422, resp.text

    resp = await client.get(f"/api/groups/{group['id']}/settlements", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == []


async def test_update_refuses_more_than_two_decimal_places(client, auth_headers, test_user):
    group, a, b = await _group_with_members(client, auth_headers)
    resp = await client.post(
        f"/api/groups/{group['id']}/settlements",
        headers=auth_headers,
        json=_payload(a, b, "12.34"),
    )
    assert resp.status_code == 201, resp.text
    settlement = resp.json()

    resp = await client.patch(
        f"/api/groups/{group['id']}/settlements/{settlement['id']}",
        headers=auth_headers,
        json={"amount": "0.001"},
    )
    assert resp.status_code == 422, resp.text

    resp = await client.get(f"/api/groups/{group['id']}/settlements", headers=auth_headers)
    assert [Decimal(s["amount"]) for s in resp.json()] == [Decimal("12.34")]


async def test_list_still_reads_a_stored_zero_amount(
    client, auth_headers, test_user, test_workspace, session
):
    group, a, b = await _group_with_members(client, auth_headers)
    session.add(
        GroupSettlement(
            id=uuid.uuid4(),
            group_id=uuid.UUID(group["id"]),
            workspace_id=test_workspace.id,
            from_member_id=uuid.UUID(a["id"]),
            to_member_id=uuid.UUID(b["id"]),
            amount=Decimal("0.00"),
            currency="USD",
            date=date(2026, 12, 20),
        )
    )
    await session.commit()

    resp = await client.get(f"/api/groups/{group['id']}/settlements", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert [Decimal(s["amount"]) for s in resp.json()] == [Decimal("0")]
