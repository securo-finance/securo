"""A recurring bill cannot end before it starts.

An end date before the start date was saved and left a bill with no
occurrence at all. Creating or editing one into that state is a 422; an end
on the start day itself (a single occurrence) and clearing the end stay
allowed.
"""
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.recurring_transaction import RecurringTransaction

START = app_today()
BEFORE = (START - timedelta(days=1)).isoformat()
MESSAGE = "end_date cannot be before start_date"


async def _create(client, auth_headers, account, **overrides):
    return await client.post(
        "/api/recurring-transactions",
        headers=auth_headers,
        json={
            "description": f"Bill {uuid.uuid4()}",
            "amount": "100",
            "currency": "BRL",
            "type": "debit",
            "frequency": "monthly",
            "start_date": START.isoformat(),
            "account_id": str(account.id),
            **overrides,
        },
    )


async def _patch(client, auth_headers, recurring_id, **changes):
    return await client.patch(
        f"/api/recurring-transactions/{recurring_id}", headers=auth_headers, json=changes
    )


async def _stored(session, recurring_id) -> RecurringTransaction:
    row = await session.scalar(
        select(RecurringTransaction)
        .where(RecurringTransaction.id == uuid.UUID(recurring_id))
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


@pytest.mark.asyncio
async def test_create_refuses_an_end_before_the_start(client, auth_headers, session, test_account):
    resp = await _create(client, auth_headers, test_account, end_date=BEFORE)

    assert resp.status_code == 422, resp.text
    assert MESSAGE in resp.text
    assert (await session.scalars(select(RecurringTransaction))).all() == []


@pytest.mark.asyncio
async def test_create_accepts_an_end_on_the_start_day(client, auth_headers, test_account):
    resp = await _create(client, auth_headers, test_account, end_date=START.isoformat())

    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["end_date"] == START.isoformat()


@pytest.mark.asyncio
async def test_edit_refuses_both_dates_out_of_order(client, auth_headers, session, test_account):
    created = (await _create(client, auth_headers, test_account)).json()
    later = (START + timedelta(days=10)).isoformat()

    resp = await _patch(client, auth_headers, created["id"], start_date=later, end_date=BEFORE)

    assert resp.status_code == 422, resp.text
    assert MESSAGE in resp.text
    assert (await _stored(session, created["id"])).end_date is None


@pytest.mark.asyncio
async def test_edit_refuses_an_end_before_the_stored_start(
    client, auth_headers, session, test_account
):
    created = (await _create(client, auth_headers, test_account)).json()

    resp = await _patch(client, auth_headers, created["id"], end_date=BEFORE)

    assert resp.status_code == 422, resp.text
    assert MESSAGE in resp.text
    assert (await _stored(session, created["id"])).end_date is None


@pytest.mark.asyncio
async def test_edit_refuses_a_start_past_the_stored_end(
    client, auth_headers, session, test_account
):
    end = (START + timedelta(days=30)).isoformat()
    created = (await _create(client, auth_headers, test_account, end_date=end)).json()

    resp = await _patch(
        client, auth_headers, created["id"], start_date=(START + timedelta(days=31)).isoformat()
    )

    assert resp.status_code == 422, resp.text
    assert MESSAGE in resp.text
    assert (await _stored(session, created["id"])).start_date == START


@pytest.mark.asyncio
async def test_edit_can_clear_the_end_and_move_both_dates_together(
    client, auth_headers, session, test_account
):
    end = (START + timedelta(days=30)).isoformat()
    created = (await _create(client, auth_headers, test_account, end_date=end)).json()

    cleared = await _patch(client, auth_headers, created["id"], end_date=None)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["end_date"] is None

    new_start, new_end = START + timedelta(days=40), START + timedelta(days=90)
    moved = await _patch(
        client, auth_headers, created["id"],
        start_date=new_start.isoformat(), end_date=new_end.isoformat(),
    )
    assert moved.status_code == 200, moved.text
    stored = await _stored(session, created["id"])
    assert (stored.start_date, stored.end_date) == (new_start, new_end)


@pytest.mark.asyncio
async def test_a_stored_bill_ending_before_its_start_can_still_be_edited(
    client, auth_headers, session, test_account
):
    # An older version saved such bills; pausing one (what the assistant's
    # cancel proposal sends) or renaming it must not trip the date check.
    created = (await _create(client, auth_headers, test_account)).json()
    stored = await _stored(session, created["id"])
    stored.end_date = START - timedelta(days=5)
    await session.commit()

    for change in ({"is_active": False}, {"description": "Renamed"}, {"amount": "120"}):
        resp = await _patch(client, auth_headers, created["id"], **change)
        assert resp.status_code == 200, (change, resp.text)

    assert (await _stored(session, created["id"])).is_active is False
    still_wrong = await _patch(
        client, auth_headers, created["id"], end_date=(START - timedelta(days=1)).isoformat()
    )
    assert still_wrong.status_code == 422, still_wrong.text
