"""Putting holdings in the order someone chose (PUT /api/assets/order)."""

import uuid
from typing import Optional

import pytest
from httpx import AsyncClient

from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.services.ordering import place_in_order


async def _wallet(client: AsyncClient, headers: dict, name: str) -> str:
    response = await client.post("/api/asset-groups", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _holding(client: AsyncClient, headers: dict, name: str, group_id: Optional[str]) -> str:
    response = await client.post(
        "/api/assets",
        headers=headers,
        json={"name": name, "type": "investment", "currency": "USD", "current_value": 100, "group_id": group_id},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _names(client: AsyncClient, headers: dict, group_id: Optional[str], include_archived: bool = False):
    response = await client.get(
        "/api/assets", headers=headers, params={"include_archived": include_archived}
    )
    return [a["name"] for a in response.json() if a["group_id"] == group_id]


async def _reorder(client: AsyncClient, headers: dict, ids: list[str]):
    return await client.put("/api/assets/order", headers=headers, json={"asset_ids": ids})


@pytest.mark.asyncio
async def test_holdings_list_in_the_saved_order(client: AsyncClient, auth_headers: dict):
    wallet = await _wallet(client, auth_headers, "Brokerage")
    alpha = await _holding(client, auth_headers, "Alpha", wallet)
    beta = await _holding(client, auth_headers, "Beta", wallet)
    gamma = await _holding(client, auth_headers, "Gamma", wallet)

    response = await _reorder(client, auth_headers, [gamma, alpha, beta])

    assert response.status_code == 204, response.text
    assert await _names(client, auth_headers, wallet) == ["Gamma", "Alpha", "Beta"]


@pytest.mark.asyncio
async def test_ungrouped_holdings_can_be_ordered(client: AsyncClient, auth_headers: dict):
    first = await _holding(client, auth_headers, "First", None)
    second = await _holding(client, auth_headers, "Second", None)

    assert (await _reorder(client, auth_headers, [second, first])).status_code == 204

    assert await _names(client, auth_headers, None) == ["Second", "First"]


@pytest.mark.asyncio
async def test_a_hidden_holding_keeps_its_place(client: AsyncClient, auth_headers: dict):
    wallet = await _wallet(client, auth_headers, "Brokerage")
    alpha = await _holding(client, auth_headers, "Alpha", wallet)
    beta = await _holding(client, auth_headers, "Beta", wallet)
    gamma = await _holding(client, auth_headers, "Gamma", wallet)
    archived = await client.patch(f"/api/assets/{beta}", headers=auth_headers, json={"is_archived": True})
    assert archived.status_code == 200

    # The page sends only what it shows: Beta is archived and not on screen.
    assert (await _reorder(client, auth_headers, [gamma, alpha])).status_code == 204

    assert await _names(client, auth_headers, wallet, include_archived=True) == ["Gamma", "Beta", "Alpha"]


@pytest.mark.asyncio
async def test_new_and_moved_holdings_go_after_the_placed_ones(client: AsyncClient, auth_headers: dict):
    wallet = await _wallet(client, auth_headers, "Brokerage")
    other = await _wallet(client, auth_headers, "Pension")
    beta = await _holding(client, auth_headers, "Beta", wallet)
    gamma = await _holding(client, auth_headers, "Gamma", wallet)
    assert (await _reorder(client, auth_headers, [gamma, beta])).status_code == 204

    await _holding(client, auth_headers, "Aardvark", wallet)
    moving = await _holding(client, auth_headers, "Able", other)
    # Placed first in its old wallet: that place must not come along.
    assert (await _reorder(client, auth_headers, [moving])).status_code == 204
    moved = await client.patch(f"/api/assets/{moving}", headers=auth_headers, json={"group_id": wallet})
    assert moved.status_code == 200

    # Named first alphabetically, yet both land after the order that was set.
    assert await _names(client, auth_headers, wallet) == ["Gamma", "Beta", "Aardvark", "Able"]


@pytest.mark.asyncio
async def test_saving_a_holding_in_its_own_wallet_keeps_its_place(client: AsyncClient, auth_headers: dict):
    wallet = await _wallet(client, auth_headers, "Brokerage")
    alpha = await _holding(client, auth_headers, "Alpha", wallet)
    beta = await _holding(client, auth_headers, "Beta", wallet)
    assert (await _reorder(client, auth_headers, [beta, alpha])).status_code == 204

    # The edit form always sends the wallet, changed or not.
    edited = await client.patch(
        f"/api/assets/{beta}", headers=auth_headers, json={"name": "Beta fund", "group_id": wallet}
    )

    assert edited.status_code == 200
    assert await _names(client, auth_headers, wallet) == ["Beta fund", "Alpha"]


@pytest.mark.asyncio
async def test_rejects_holdings_from_two_wallets(client: AsyncClient, auth_headers: dict):
    first = await _holding(client, auth_headers, "First", await _wallet(client, auth_headers, "A"))
    second = await _holding(client, auth_headers, "Second", await _wallet(client, auth_headers, "B"))

    response = await _reorder(client, auth_headers, [first, second])

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_rejects_unknown_and_repeated_ids(client: AsyncClient, auth_headers: dict):
    holding = await _holding(client, auth_headers, "Only", None)

    assert (await _reorder(client, auth_headers, [holding, str(uuid.uuid4())])).status_code == 404
    assert (await _reorder(client, auth_headers, [holding, holding])).status_code == 422
    assert (await _reorder(client, auth_headers, [])).status_code == 422


@pytest.mark.asyncio
async def test_a_viewer_cannot_reorder(client: AsyncClient, viewer_auth_headers: dict):
    response = await _reorder(client, viewer_auth_headers, [str(uuid.uuid4())])

    assert response.status_code == 403


def test_place_in_order_trades_only_the_named_slots():
    rows = [Asset(id=uuid.uuid4(), name=name) for name in ("a", "b", "c", "d")]
    a, b, c, d = rows

    assert place_in_order(rows, [d.id, a.id]) == [d, b, c, a]
    assert place_in_order(rows, [uuid.uuid4()]) is None


# A place in the list counts from 1 (0 = not placed yet) in an integer column.
# A negative one jumped ahead of every holding, and a huge one overflowed the
# column, so the route answered 500 on Postgres (board #667).
_INT32_MAX = 2_147_483_647


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [-5, _INT32_MAX + 1, 2**40])
async def test_patch_refuses_a_position_out_of_range(client: AsyncClient, auth_headers: dict, position: int):
    holding = await _holding(client, auth_headers, "Only", None)

    response = await client.patch(f"/api/assets/{holding}", headers=auth_headers, json={"position": position})

    assert response.status_code == 422, response.text
    stored = (await client.get(f"/api/assets/{holding}", headers=auth_headers)).json()
    assert stored["position"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [-1, _INT32_MAX + 1])
async def test_create_refuses_a_position_out_of_range(client: AsyncClient, auth_headers: dict, position: int):
    response = await client.post(
        "/api/assets",
        headers=auth_headers,
        json={"name": "X", "type": "investment", "currency": "USD", "position": position},
    )

    assert response.status_code == 422, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [-1, _INT32_MAX + 1])
async def test_wallet_position_out_of_range_is_refused(client: AsyncClient, auth_headers: dict, position: int):
    created = await client.post("/api/asset-groups", headers=auth_headers, json={"name": "W", "position": position})
    assert created.status_code == 422, created.text

    wallet = await _wallet(client, auth_headers, "Brokerage")
    patched = await client.patch(f"/api/asset-groups/{wallet}", headers=auth_headers, json={"position": position})
    assert patched.status_code == 422, patched.text


@pytest.mark.asyncio
async def test_a_wallet_saved_out_of_range_before_the_bound_still_lists(
    client: AsyncClient, auth_headers: dict, session
):
    wallet = await _wallet(client, auth_headers, "Old")
    stored = await session.get(AssetGroup, uuid.UUID(wallet))
    stored.position = -5
    await session.commit()

    response = await client.get("/api/asset-groups", headers=auth_headers)

    assert response.status_code == 200, response.text
    assert [w["position"] for w in response.json() if w["id"] == wallet] == [-5]


@pytest.mark.asyncio
async def test_position_bounds_are_inclusive_and_reorder_keeps_one_to_n(client: AsyncClient, auth_headers: dict):
    alpha = await _holding(client, auth_headers, "Alpha", None)
    beta = await _holding(client, auth_headers, "Beta", None)
    gamma = await _holding(client, auth_headers, "Gamma", None)
    for holding, position in ((alpha, 0), (beta, _INT32_MAX)):
        response = await client.patch(f"/api/assets/{holding}", headers=auth_headers, json={"position": position})
        assert response.status_code == 200, response.text
        assert response.json()["position"] == position

    assert (await _reorder(client, auth_headers, [gamma, beta, alpha])).status_code == 204

    listed = [a for a in (await client.get("/api/assets", headers=auth_headers)).json() if a["group_id"] is None]
    assert [(a["name"], a["position"]) for a in listed] == [("Gamma", 1), ("Beta", 2), ("Alpha", 3)]
