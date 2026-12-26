"""An explicit null on a NOT NULL field of a category or group update is a 422.

It used to reach the row and fail at commit with a NotNullViolation, a 500,
leaving the row as it was (internal QA task 836). Only `group_id` on a
category may be cleared with null.
"""

import pytest
from httpx import AsyncClient

CATEGORY_FIELDS = ["name", "icon", "color", "treat_as_transfer", "is_ignored", "is_hidden"]
GROUP_FIELDS = ["name", "icon", "color", "position", "is_hidden"]


async def _create(client: AsyncClient, auth_headers, path: str) -> dict:
    created = await client.post(
        path, json={"name": "Pets", "icon": "dog", "color": "#123456"}, headers=auth_headers
    )
    assert created.status_code == 201
    return created.json()


async def _stored(client: AsyncClient, auth_headers, path: str, item_id: str) -> dict:
    listed = await client.get(path, headers=auth_headers)
    assert listed.status_code == 200
    return next(item for item in listed.json() if item["id"] == item_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "field"),
    [("/api/categories", f) for f in CATEGORY_FIELDS]
    + [("/api/category-groups", f) for f in GROUP_FIELDS],
)
async def test_explicit_null_on_a_required_field_is_a_422(
    client: AsyncClient, auth_headers, path: str, field: str
):
    created = await _create(client, auth_headers, path)

    response = await client.patch(
        f"{path}/{created['id']}", json={field: None}, headers=auth_headers
    )

    assert response.status_code == 422
    stored = await _stored(client, auth_headers, path, created["id"])
    assert stored["name"] == "Pets"
    assert stored["icon"] == "dog"
    assert stored["color"] == "#123456"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/categories", "/api/category-groups"])
async def test_leaving_a_field_out_keeps_it(client: AsyncClient, auth_headers, path: str):
    created = await _create(client, auth_headers, path)

    response = await client.patch(
        f"{path}/{created['id']}", json={"name": "Animals"}, headers=auth_headers
    )

    assert response.status_code == 200
    stored = await _stored(client, auth_headers, path, created["id"])
    assert stored["name"] == "Animals"
    assert stored["icon"] == "dog"
    assert stored["color"] == "#123456"


@pytest.mark.asyncio
async def test_null_group_still_takes_a_category_out_of_its_group(
    client: AsyncClient, auth_headers
):
    group = await _create(client, auth_headers, "/api/category-groups")
    created = await client.post(
        "/api/categories",
        json={"name": "Vet", "group_id": group["id"]},
        headers=auth_headers,
    )
    assert created.status_code == 201
    assert created.json()["group_id"] == group["id"]

    response = await client.patch(
        f"/api/categories/{created.json()['id']}", json={"group_id": None}, headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json()["group_id"] is None
