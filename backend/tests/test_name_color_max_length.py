"""A name or color that does not fit its column is refused with 422, never a database error.

Names are String(100) and colors String(7). SQLite does not enforce VARCHAR
lengths, so these checks hold only through the request schemas.
"""

import pytest
from httpx import AsyncClient

SQL_MARKERS = ("sqlalchemy", "asyncpg", "varying", "truncat", "INSERT", "UPDATE")

GROUP = {"kind": "social", "default_currency": "USD"}


def _assert_rejected(response, field: str, message: str) -> None:
    assert response.status_code == 422, response.text
    for marker in SQL_MARKERS:
        assert marker not in response.text
    errors = [err for err in response.json()["detail"] if err["loc"][-1] == field]
    assert errors, response.text
    assert message in errors[0]["msg"]


async def _create_and_patch(client, auth_headers, path, payload, field, too_long, fits, message):
    created = await client.post(path, headers=auth_headers, json={**payload, field: too_long})
    _assert_rejected(created, field, message)

    ok = await client.post(path, headers=auth_headers, json={**payload, field: fits})
    assert ok.status_code == 201, ok.text
    assert ok.json()[field] == fits

    updated = await client.patch(
        f"{path}/{ok.json()['id']}", headers=auth_headers, json={field: too_long}
    )
    _assert_rejected(updated, field, message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, payload",
    [
        ("/api/categories", {"color": "#000000"}),
        ("/api/category-groups", {"color": "#000000"}),
        ("/api/asset-groups", {}),
    ],
)
async def test_name_over_100_chars_is_422(client: AsyncClient, auth_headers, path, payload):
    await _create_and_patch(
        client,
        auth_headers,
        path,
        payload,
        "name",
        too_long="n" * 101,
        fits="n" * 100,
        message="at most 100 characters",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, payload",
    [
        ("/api/asset-groups", {"name": "Wallet"}),
        ("/api/collections", {"name": "Household"}),
        ("/api/groups", {"name": "Trip", **GROUP}),
    ],
)
async def test_color_that_is_not_hex_is_422(client: AsyncClient, auth_headers, path, payload):
    await _create_and_patch(
        client,
        auth_headers,
        path,
        payload,
        "color",
        too_long="#1234567",
        fits="#a1b2c3",
        message="#rgb or #rrggbb",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, payload",
    [
        ("/api/asset-groups", {"name": "Wallet"}),
        ("/api/collections", {"name": "Household"}),
        ("/api/groups", {"name": "Trip", **GROUP}),
    ],
)
async def test_short_hex_color_is_saved_long(client: AsyncClient, auth_headers, path, payload):
    created = await client.post(path, headers=auth_headers, json={**payload, "color": "#abc"})
    assert created.status_code == 201, created.text
    assert created.json()["color"] == "#aabbcc"
