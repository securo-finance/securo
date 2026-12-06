"""Category and category group colors are #rgb or #rrggbb (internal QA task 830).

A free-text color such as "red" used to be saved as is, and the edit dialog
then opened with an invalid color and Save disabled.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category

BAD_COLORS = ["red", "#12", "#1234", "#12345", "#1234567", "#ggg", "112233", " #112233", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/categories", "/api/category-groups"])
@pytest.mark.parametrize("color", BAD_COLORS)
async def test_create_refuses_a_color_that_is_not_hex(
    client: AsyncClient, auth_headers, path: str, color: str
):
    response = await client.post(path, json={"name": "Pets", "color": color}, headers=auth_headers)
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/categories", "/api/category-groups"])
@pytest.mark.parametrize("color", BAD_COLORS)
async def test_update_refuses_a_color_that_is_not_hex(
    client: AsyncClient, auth_headers, path: str, color: str
):
    created = await client.post(path, json={"name": "Pets"}, headers=auth_headers)
    assert created.status_code == 201
    item_id = created.json()["id"]

    response = await client.patch(f"{path}/{item_id}", json={"color": color}, headers=auth_headers)
    assert response.status_code == 422

    after = await client.get(path, headers=auth_headers)
    stored = next(item for item in after.json() if item["id"] == item_id)
    assert stored["color"] == "#6B7280"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/categories", "/api/category-groups"])
@pytest.mark.parametrize(
    ("color", "saved"),
    [("#abc", "#aabbcc"), ("#A1B", "#AA11BB"), ("#22c55e", "#22c55e"), ("#E1B99D", "#E1B99D")],
)
async def test_hex_colors_are_saved_as_rrggbb(
    client: AsyncClient, auth_headers, path: str, color: str, saved: str
):
    created = await client.post(path, json={"name": "Pets", "color": color}, headers=auth_headers)
    assert created.status_code == 201
    assert created.json()["color"] == saved

    updated = await client.patch(
        f"{path}/{created.json()['id']}", json={"color": "#fff"}, headers=auth_headers
    )
    assert updated.status_code == 200
    assert updated.json()["color"] == "#ffffff"


@pytest.mark.asyncio
async def test_a_category_stored_with_a_bad_color_still_reads_and_updates(
    client: AsyncClient, auth_headers, session: AsyncSession, test_categories: list[Category]
):
    """Rows saved before the check keep working: listing them does not fail,
    and they can be fixed or renamed."""
    category = test_categories[0]
    category.color = "red"
    await session.commit()

    listed = await client.get("/api/categories", headers=auth_headers)
    assert listed.status_code == 200
    assert next(c for c in listed.json() if c["id"] == str(category.id))["color"] == "red"

    renamed = await client.patch(
        f"/api/categories/{category.id}", json={"name": "Comida"}, headers=auth_headers
    )
    assert renamed.status_code == 200

    fixed = await client.patch(
        f"/api/categories/{category.id}", json={"color": "#22c55e"}, headers=auth_headers
    )
    assert fixed.status_code == 200
    assert fixed.json()["color"] == "#22c55e"
