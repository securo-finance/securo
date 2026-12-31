"""What a fiscal document says of a client, kept on its record."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

URL = "/api/payees"
DETAILS = {"street": "Rua A", "municipality": "3106200", "postal_code": "30110000"}


async def _make(client: AsyncClient, headers, name: str, **values) -> dict:
    made = await client.post(URL, headers=headers, json={"name": name, **values})
    assert made.status_code == 201, made.text
    return made.json()


async def _read(client: AsyncClient, headers, payee_id: str) -> dict:
    return (await client.get(f"{URL}/{payee_id}", headers=headers)).json()


async def test_they_are_saved_without_the_blanks(client, auth_headers, test_workspace):
    made = await _make(
        client,
        auth_headers,
        "Acme",
        address="Rua A 10, BH",
        fiscal_details={**DETAILS, "street": " Rua A ", "complement": " "},
    )
    assert made["fiscal_details"] == DETAILS
    # The one written freely is another thing, and stays as it is.
    assert made["address"] == "Rua A 10, BH"


async def test_other_changes_leave_them_alone(client, auth_headers, test_workspace):
    made = await _make(client, auth_headers, "Acme", fiscal_details=DETAILS)
    one = f"{URL}/{made['id']}"
    kept = await client.patch(one, headers=auth_headers, json={"name": "Acme SA"})
    assert kept.json()["fiscal_details"] == DETAILS
    cleared = await client.patch(one, headers=auth_headers, json={"fiscal_details": {"street": ""}})
    assert cleared.json()["fiscal_details"] == {}


async def test_a_client_nobody_filled_in_says_so(client, auth_headers, test_workspace):
    assert (await _make(client, auth_headers, "Acme"))["fiscal_details"] is None


@pytest.mark.parametrize(
    "details",
    [{"street": "x" * 2001}, {"street": ["Rua A"]}, {str(n): "x" for n in range(51)}],
    ids=["too long", "not a text", "too many"],
)
async def test_nonsense_is_refused(client, auth_headers, test_workspace, details):
    body = {"name": "Acme", "fiscal_details": details}
    assert (await client.post(URL, headers=auth_headers, json=body)).status_code == 422


async def test_a_viewer_reads_and_does_not_change_them(
    client, auth_headers, viewer_auth_headers, test_workspace
):
    made = await _make(client, auth_headers, "Acme", fiscal_details=DETAILS)
    assert (await _read(client, viewer_auth_headers, made["id"]))["fiscal_details"] == DETAILS
    refused = await client.patch(
        f"{URL}/{made['id']}", headers=viewer_auth_headers, json={"fiscal_details": {}}
    )
    assert refused.status_code == 403


@pytest.mark.parametrize(
    ("target", "expected"),
    [(None, DETAILS), ({}, DETAILS), ({"street": "Main"}, {"street": "Main"})],
    ids=["never filled in", "cleared", "has its own"],
)
async def test_a_merge_keeps_one_address_whole(
    client, auth_headers, test_workspace, target, expected
):
    bare = await _make(client, auth_headers, "Bare")
    source = await _make(client, auth_headers, "Dup", fiscal_details=DETAILS)
    other = await _make(client, auth_headers, "Late", fiscal_details={"street": "Third"})
    kept = await _make(client, auth_headers, "Main", fiscal_details=target)
    merged = await client.post(
        f"{URL}/merge",
        headers=auth_headers,
        json={"target_id": kept["id"], "source_ids": [bare["id"], source["id"], other["id"]]},
    )
    assert merged.status_code == 200, merged.text
    assert (await _read(client, auth_headers, kept["id"]))["fiscal_details"] == expected
