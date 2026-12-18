"""An edit only stops a bill when it moves the bill's end or calendar.

A bill whose end already sits before its next occurrence (an older version
saved some ending before they start) used to be switched off by any edit,
a rename included, and a request to switch it back on answered 200 while
the bill stayed off. Now only a change to the end date or the schedule
stops it, and switching on a bill that has already ended is a 422 that
says why.
"""
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.recurring_transaction import RecurringTransaction
from app.schemas.recurring_transaction import ALREADY_ENDED

START = app_today()


async def _create(client, auth_headers, account):
    resp = await client.post(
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
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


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


async def _ended_bill(client, auth_headers, session, account, *, active):
    created = await _create(client, auth_headers, account)
    stored = await _stored(session, created["id"])
    # Started three months ago, ended last month, next occurrence still today.
    stored.start_date = START - timedelta(days=90)
    stored.end_date = START - timedelta(days=30)
    stored.next_occurrence = START
    stored.is_active = active
    await session.commit()
    return created


@pytest.mark.asyncio
async def test_renaming_or_repricing_keeps_an_ended_bill_active(
    client, auth_headers, session, test_account
):
    created = await _ended_bill(client, auth_headers, session, test_account, active=True)

    for change in ({"description": "Renamed"}, {"amount": "120"}):
        resp = await _patch(client, auth_headers, created["id"], **change)
        assert resp.status_code == 200, (change, resp.text)
        assert resp.json()["is_active"] is True, change

    assert (await _stored(session, created["id"])).is_active is True


@pytest.mark.asyncio
async def test_saving_the_whole_form_unchanged_keeps_an_ended_bill_active(
    client, auth_headers, session, test_account
):
    # The edit dialog sends every field back, the end date and is_active too.
    created = await _ended_bill(client, auth_headers, session, test_account, active=True)

    resp = await _patch(
        client, auth_headers, created["id"],
        description="Renamed", is_active=True, frequency="monthly",
        start_date=(START - timedelta(days=90)).isoformat(),
        end_date=(START - timedelta(days=30)).isoformat(),
    )

    assert resp.status_code == 200, resp.text
    assert (await _stored(session, created["id"])).is_active is True


@pytest.mark.asyncio
async def test_switching_on_a_bill_that_already_ended_is_refused(
    client, auth_headers, session, test_account
):
    created = await _ended_bill(client, auth_headers, session, test_account, active=False)

    resp = await _patch(client, auth_headers, created["id"], is_active=True, description="Back")

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == ALREADY_ENDED
    stored = await _stored(session, created["id"])
    assert stored.is_active is False
    assert stored.description == created["description"]


@pytest.mark.asyncio
async def test_switching_on_with_a_later_end_reactivates(
    client, auth_headers, session, test_account
):
    created = await _ended_bill(client, auth_headers, session, test_account, active=False)
    stored = await _stored(session, created["id"])

    resp = await _patch(
        client, auth_headers, created["id"],
        is_active=True, end_date=(stored.next_occurrence + timedelta(days=60)).isoformat(),
    )

    assert resp.status_code == 200, resp.text
    assert (await _stored(session, created["id"])).is_active is True


@pytest.mark.asyncio
async def test_moving_the_end_before_the_next_occurrence_still_stops_the_bill(
    client, auth_headers, session, test_account
):
    created = await _create(client, auth_headers, test_account)
    stored = await _stored(session, created["id"])
    stored.next_occurrence = START + timedelta(days=40)
    await session.commit()

    resp = await _patch(
        client, auth_headers, created["id"], end_date=(START + timedelta(days=10)).isoformat()
    )

    assert resp.status_code == 200, resp.text
    assert (await _stored(session, created["id"])).is_active is False


@pytest.mark.asyncio
async def test_a_refused_switch_on_keeps_a_repriced_foreign_bill_unsaved(
    client, auth_headers, session, test_account
):
    # A bill in another currency with no stored rate: repricing it converts
    # again, and that conversion must not fetch and commit the edit before
    # the switch-on is refused.
    created = await _ended_bill(client, auth_headers, session, test_account, active=False)
    stored = await _stored(session, created["id"])
    stored.currency = "EUR"
    await session.commit()

    resp = await _patch(client, auth_headers, created["id"], is_active=True, amount="120")

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == ALREADY_ENDED
    stored = await _stored(session, created["id"])
    assert stored.is_active is False
    assert stored.amount == 100
