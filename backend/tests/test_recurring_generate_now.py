"""Generating one recurring transaction's next occurrence on request (#2400)."""
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction

URL = "/api/recurring-transactions"


async def _create(client, headers, account, **overrides) -> dict:
    payload = {
        "description": "Electricity",
        "amount": 120.00,
        "currency": "BRL",
        "type": "debit",
        "frequency": "monthly",
        "start_date": (app_today() + timedelta(days=20)).isoformat(),
        "account_id": str(account.id),
        **overrides,
    }
    response = await client.post(URL, json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _generate(client, headers, bill: dict, next_occurrence: str | None = None):
    """Ask for the occurrence the bill showed when it was read."""
    return await client.post(
        f"{URL}/{bill['id']}/generate",
        json={"next_occurrence": next_occurrence or bill["next_occurrence"]},
        headers=headers,
    )


async def _rows(session, recurring_id: str) -> list[Transaction]:
    result = await session.execute(
        select(Transaction)
        .where(Transaction.recurring_transaction_id == uuid.UUID(recurring_id))
        .order_by(Transaction.date)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_generates_an_occurrence_that_is_not_due_yet(
    client, auth_headers, session, test_account
):
    """A bill paid before its day is put on the books without waiting for it."""
    bill = await _create(client, auth_headers, test_account)
    other = await _create(client, auth_headers, test_account, description="Water")
    due = date.fromisoformat(bill["next_occurrence"])

    # The button for every pending bill has nothing to do yet.
    pending = await client.post(f"{URL}/generate", headers=auth_headers)
    assert pending.json() == {"generated": 0}

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["generated"], body["linked"]) == (1, 0)
    assert body["due_date"] == due.isoformat()
    # The schedule moved on by one period.
    assert date.fromisoformat(body["recurring"]["next_occurrence"]) > due
    rows = await _rows(session, bill["id"])
    # On a synced account it waits, as pending, for the bank's own row.
    assert [(row.date, row.source, row.status) for row in rows] == [(due, "recurring", "pending")]
    assert rows[0].amount == 120
    # Only this bill was generated.
    assert await _rows(session, other["id"]) == []
    listed = (await client.get(URL, headers=auth_headers)).json()
    assert next(r for r in listed if r["id"] == other["id"])["next_occurrence"] == other["next_occurrence"]


@pytest.mark.asyncio
async def test_each_request_generates_one_occurrence(client, auth_headers, session, test_account):
    """Several occurrences overdue: one click settles the oldest, not all of them."""
    start = app_today() - timedelta(days=30)
    bill = await _create(
        client, auth_headers, test_account,
        frequency="weekly", start_date=start.isoformat(), auto_generate=False,
    )

    first = await _generate(client, auth_headers, bill)
    assert first.status_code == 200, first.text
    assert [row.date for row in await _rows(session, bill["id"])] == [start]
    assert first.json()["recurring"]["next_occurrence"] == (start + timedelta(days=7)).isoformat()

    second = await _generate(client, auth_headers, first.json()["recurring"])
    assert second.status_code == 200, second.text
    assert [row.date for row in await _rows(session, bill["id"])] == [
        start, start + timedelta(days=7)
    ]


@pytest.mark.asyncio
async def test_links_the_charge_that_already_paid_the_occurrence(
    client, auth_headers, session, test_account
):
    """A real charge for the occurrence is linked; no second row is written."""
    bill = await _create(client, auth_headers, test_account)
    paid = await client.post(
        "/api/transactions",
        json={
            "description": "Electricity",
            "amount": 120.00,
            "currency": "BRL",
            "type": "debit",
            "date": bill["next_occurrence"],
            "account_id": str(test_account.id),
        },
        headers=auth_headers,
    )
    assert paid.status_code == 201, paid.text

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["generated"], body["linked"]) == (0, 1)
    assert body["recurring"]["next_occurrence"] > bill["next_occurrence"]
    rows = await _rows(session, bill["id"])
    assert [str(row.id) for row in rows] == [paid.json()["id"]]


@pytest.mark.asyncio
async def test_last_occurrence_before_the_end_date_stops_the_bill(
    client, auth_headers, session, test_account
):
    start = app_today() + timedelta(days=20)
    bill = await _create(
        client, auth_headers, test_account,
        start_date=start.isoformat(), end_date=(start + timedelta(days=5)).isoformat(),
    )

    response = await _generate(client, auth_headers, bill)
    assert response.status_code == 200, response.text
    assert response.json()["recurring"]["is_active"] is False

    again = await _generate(client, auth_headers, response.json()["recurring"])
    assert again.status_code == 409
    assert "end date" in again.json()["detail"]
    assert len(await _rows(session, bill["id"])) == 1


@pytest.mark.asyncio
async def test_refuses_an_inactive_bill(client, auth_headers, session, test_account):
    bill = await _create(client, auth_headers, test_account)
    off = await client.patch(f"{URL}/{bill['id']}", json={"is_active": False}, headers=auth_headers)
    assert off.status_code == 200, off.text

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 409
    assert "inactive" in response.json()["detail"]
    assert await _rows(session, bill["id"]) == []


@pytest.mark.asyncio
async def test_refuses_a_bill_without_an_account(client, auth_headers, session, test_account):
    """A legacy row with no account says so instead of failing on the insert."""
    bill = await _create(client, auth_headers, test_account)
    row = await session.get(RecurringTransaction, uuid.UUID(bill["id"]))
    row.account_id = None
    await session.commit()

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 409
    assert "account" in response.json()["detail"]


@pytest.mark.asyncio
async def test_unknown_bill_is_not_found(client, auth_headers):
    response = await client.post(
        f"{URL}/{uuid.uuid4()}/generate",
        json={"next_occurrence": app_today().isoformat()},
        headers=auth_headers,
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_viewer_cannot_generate(client, auth_headers, viewer_auth_headers, session, test_account):
    bill = await _create(client, auth_headers, test_account)

    response = await _generate(client, viewer_auth_headers, bill)

    assert response.status_code == 403
    assert await _rows(session, bill["id"]) == []


@pytest.mark.asyncio
async def test_row_is_posted_on_a_manual_account(client, auth_headers, session, test_account):
    """Nothing else writes to a manual account, so the row counts at once."""
    test_account.connection_id = None
    await session.commit()
    bill = await _create(client, auth_headers, test_account)

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 200, response.text
    assert [row.status for row in await _rows(session, bill["id"])] == ["posted"]


@pytest.mark.asyncio
async def test_second_request_from_the_same_date_is_refused(
    client, auth_headers, session, test_account
):
    """Two clicks on a row showing the same next date (two members, or one
    before the list refreshed) generate that occurrence once, not two."""
    bill = await _create(client, auth_headers, test_account)

    first = await _generate(client, auth_headers, bill)
    assert first.status_code == 200, first.text
    moved_to = first.json()["recurring"]["next_occurrence"]

    second = await _generate(client, auth_headers, bill)

    assert second.status_code == 409
    assert "next date has changed" in second.json()["detail"]
    rows = await _rows(session, bill["id"])
    assert [row.date.isoformat() for row in rows] == [bill["next_occurrence"]]
    listed = (await client.get(URL, headers=auth_headers)).json()
    assert next(r for r in listed if r["id"] == bill["id"])["next_occurrence"] == moved_to


@pytest.mark.asyncio
async def test_the_occurrence_asked_for_is_required(client, auth_headers, session, test_account):
    bill = await _create(client, auth_headers, test_account)

    response = await client.post(f"{URL}/{bill['id']}/generate", headers=auth_headers)

    assert response.status_code == 422
    assert await _rows(session, bill["id"]) == []


@pytest.mark.asyncio
async def test_amount_that_does_not_fit_is_a_422(
    client, auth_headers, session, test_account, monkeypatch
):
    """A converted amount past the column bound is refused like on create and
    update, and neither the row nor the pointer is kept."""
    from app.core.money import MoneyOutOfRange
    from app.services import recurring_transaction_service

    bill = await _create(client, auth_headers, test_account)

    async def too_large(*args, **kwargs):
        raise MoneyOutOfRange("amount_primary must be at most 9999999999999.99")

    monkeypatch.setattr(recurring_transaction_service, "stamp_primary_amount", too_large)

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 422
    assert "amount_primary" in response.json()["detail"]
    session.expire_all()
    assert await _rows(session, bill["id"]) == []
    listed = (await client.get(URL, headers=auth_headers)).json()
    assert next(r for r in listed if r["id"] == bill["id"])["next_occurrence"] == bill["next_occurrence"]


def _first_of_next_month(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


async def _bill_started_a_month_before_its_charge(
    client, headers, session, account, charged: date
) -> tuple[dict, date]:
    """A bill made from a real charge, with its start moved one month earlier:
    the charge is linked to the bill, whose next date stays on the first month."""
    account.connection_id = None
    await session.commit()
    charge = await client.post(
        "/api/transactions",
        json={
            "description": "Electricity",
            "amount": 120.00,
            "currency": "BRL",
            "type": "debit",
            "date": charged.isoformat(),
            "account_id": str(account.id),
        },
        headers=headers,
    )
    assert charge.status_code == 201, charge.text
    start = (charged - timedelta(days=1)).replace(day=1)
    bill = await _create(
        client, headers, account,
        start_date=start.isoformat(), source_transaction_id=charge.json()["id"],
    )
    assert bill["next_occurrence"] == start.isoformat()
    return bill, start


@pytest.mark.asyncio
async def test_an_occurrence_a_linked_charge_already_paid_is_not_written_again(
    client, auth_headers, session, test_account
):
    """The charge the bill was made from pays the second month. Asking for
    that month moves the bill on without a second row beside the charge."""
    charged = _first_of_next_month(_first_of_next_month(app_today()))
    bill, start = await _bill_started_a_month_before_its_charge(
        client, auth_headers, session, test_account, charged
    )

    first = await _generate(client, auth_headers, bill)
    assert first.status_code == 200, first.text
    assert (first.json()["generated"], first.json()["linked"]) == (1, 0)
    assert first.json()["recurring"]["next_occurrence"] == charged.isoformat()

    second = await _generate(client, auth_headers, first.json()["recurring"])

    assert second.status_code == 200, second.text
    body = second.json()
    assert (body["generated"], body["linked"]) == (0, 1)
    assert body["due_date"] == charged.isoformat()
    assert body["recurring"]["next_occurrence"] == _first_of_next_month(charged).isoformat()
    rows = await _rows(session, bill["id"])
    assert [(row.date, row.source) for row in rows] == [(start, "recurring"), (charged, "manual")]


@pytest.mark.asyncio
async def test_scheduled_generation_skips_an_occurrence_a_linked_charge_already_paid(
    client, auth_headers, session, test_account
):
    """The same bill, due: Generate Pending writes the first month and passes
    the second, which the linked charge paid."""
    charged = app_today().replace(day=1)
    bill, start = await _bill_started_a_month_before_its_charge(
        client, auth_headers, session, test_account, charged
    )

    response = await client.post(f"{URL}/generate", headers=auth_headers)

    assert response.json() == {"generated": 1}
    rows = await _rows(session, bill["id"])
    assert [(row.date, row.source) for row in rows] == [(start, "recurring"), (charged, "manual")]
    listed = (await client.get(URL, headers=auth_headers)).json()
    assert next(r for r in listed if r["id"] == bill["id"])["next_occurrence"] == (
        _first_of_next_month(charged).isoformat()
    )


# A bill's start and one of its later occurrences, for the periods that are
# neither a week or two nor a plain count of months up to a year.
LONG_PERIODS = pytest.mark.parametrize("frequency, start, charged", [
    ("fourweekly", date(2026, 1, 1), date(2026, 5, 21)),
    ("biennial", date(2018, 3, 10), date(2024, 3, 10)),
    ("triennial", date(2015, 3, 10), date(2024, 3, 10)),
])


async def _bill_whose_next_occurrence_is_paid(
    client, headers, session, account, frequency: str, start: date, charged: date
) -> dict:
    """A bill whose next date is ``charged``, paid by the charge it was made from."""
    account.connection_id = None
    await session.commit()
    charge = await client.post(
        "/api/transactions",
        json={
            "description": "Electricity",
            "amount": 120.00,
            "currency": "BRL",
            "type": "debit",
            "date": charged.isoformat(),
            "account_id": str(account.id),
        },
        headers=headers,
    )
    assert charge.status_code == 201, charge.text
    bill = await _create(
        client, headers, account,
        frequency=frequency, start_date=start.isoformat(),
        source_transaction_id=charge.json()["id"],
    )
    recurring = await session.get(RecurringTransaction, uuid.UUID(bill["id"]))
    recurring.next_occurrence = charged
    await session.commit()
    return {**bill, "next_occurrence": charged.isoformat()}


@pytest.mark.asyncio
@LONG_PERIODS
async def test_a_paid_occurrence_is_found_well_into_a_long_period(
    client, auth_headers, session, test_account, frequency, start, charged
):
    bill = await _bill_whose_next_occurrence_is_paid(
        client, auth_headers, session, test_account, frequency, start, charged
    )

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 200, response.text
    assert (response.json()["generated"], response.json()["linked"]) == (0, 1)
    rows = await _rows(session, bill["id"])
    assert [(row.date, row.source) for row in rows] == [(charged, "manual")]


@pytest.mark.asyncio
@LONG_PERIODS
async def test_scheduled_generation_finds_a_paid_occurrence_of_a_long_period(
    client, auth_headers, session, test_account, frequency, start, charged
):
    bill = await _bill_whose_next_occurrence_is_paid(
        client, auth_headers, session, test_account, frequency, start, charged
    )

    response = await client.post(f"{URL}/generate", headers=auth_headers)

    assert response.status_code == 200, response.text
    rows = await _rows(session, bill["id"])
    assert [row.source for row in rows if row.date == charged] == ["manual"]


@pytest.mark.asyncio
async def test_answers_with_the_day_settled_when_the_weekend_rule_changed(
    client, auth_headers, session, test_account
):
    """The row was read before the bill was set to the Friday before: the
    occurrence is the same, so it is generated, on the day the bill now says."""
    saturday = app_today() + timedelta(days=20)
    saturday += timedelta(days=(5 - saturday.weekday()) % 7)
    bill = await _create(client, auth_headers, test_account, start_date=saturday.isoformat())
    changed = await client.patch(
        f"{URL}/{bill['id']}", json={"weekend_adjustment": "previous_friday"}, headers=auth_headers
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["next_occurrence"] == bill["next_occurrence"]

    response = await _generate(client, auth_headers, bill)

    assert response.status_code == 200, response.text
    friday = saturday - timedelta(days=1)
    assert response.json()["due_date"] == friday.isoformat()
    assert [row.date for row in await _rows(session, bill["id"])] == [friday]
