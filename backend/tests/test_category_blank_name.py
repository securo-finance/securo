"""A category or group name that is empty or only spaces is a 422 (task 851).

It used to be saved as is, on create and on update, leaving a row with no
name to show. A name with spaces at its ends is saved without them.
"""

import time

import pytest
from httpx import AsyncClient

from app.schemas.category import _name

PATHS = ["/api/categories", "/api/category-groups"]
BLANK = ["", "   ", "\t\n", "\u200b", " \ufeff\u200d ", "\x85\x1c"]


async def _names(client: AsyncClient, auth_headers, path: str) -> list[str]:
    listed = await client.get(path, headers=auth_headers)
    assert listed.status_code == 200
    return [item["name"] for item in listed.json()]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", BLANK)
async def test_creating_with_a_blank_name_is_a_422(
    client: AsyncClient, auth_headers, path: str, name: str
):
    before = await _names(client, auth_headers, path)

    response = await client.post(path, json={"name": name}, headers=auth_headers)

    assert response.status_code == 422
    assert await _names(client, auth_headers, path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", BLANK)
async def test_renaming_to_a_blank_name_is_a_422(
    client: AsyncClient, auth_headers, path: str, name: str
):
    created = await client.post(path, json={"name": "Pets"}, headers=auth_headers)
    assert created.status_code == 201

    response = await client.patch(
        f"{path}/{created.json()['id']}", json={"name": name}, headers=auth_headers
    )

    assert response.status_code == 422
    assert "Pets" in await _names(client, auth_headers, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_spaces_around_a_name_are_dropped(client: AsyncClient, auth_headers, path: str):
    created = await client.post(path, json={"name": "  Pets "}, headers=auth_headers)
    assert created.status_code == 201
    assert created.json()["name"] == "Pets"

    renamed = await client.patch(
        f"{path}/{created.json()['id']}", json={"name": " Animals\t"}, headers=auth_headers
    )

    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Animals"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_invisible_characters_around_a_name_are_dropped(
    client: AsyncClient, auth_headers, path: str
):
    created = await client.post(path, json={"name": "\u200bPets\ufeff"}, headers=auth_headers)
    assert created.status_code == 201
    assert created.json()["name"] == "Pets"


def test_a_long_run_of_spaces_inside_a_name_is_kept_and_quick():
    """The edges are found in one pass from each end: 16,000 spaces inside a
    name took about two seconds with an end-anchored regex."""
    name = "A" + " " * 16000 + "B"
    started = time.perf_counter()
    assert _name(" " + name + "\u200b") == name
    assert time.perf_counter() - started < 0.5
