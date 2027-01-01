"""A Pluggy transaction is dated on its day in Brazil (#2717).

Pluggy sends `date` as a UTC timestamp, so a purchase after 21:00 in Brasília
carries the next day's date. Rows stored on that UTC day before the fix keep
it, and must still match when the same entry comes back under another id.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.providers.pluggy import PluggyProvider
from app.services.connection_service import _find_synced_duplicate

EVENING = "2026-12-26T01:02:00.000Z"  # 22:02 on the 25th in Brasília


def _raw(when: str, *, external_id="new-id", status="POSTED", **extra) -> dict:
    return {
        "id": external_id, "description": "PADARIA CENTRAL", "amount": 25.5,
        "currencyCode": "BRL", "date": when, "type": "DEBIT", "status": status, **extra,
    }


def _parse(raw: dict):
    parsed = PluggyProvider().parse_raw_transaction(raw)
    assert parsed is not None
    return parsed


@pytest.mark.parametrize(
    "when,day",
    [
        (EVENING, date(2026, 12, 25)),
        ("2026-12-26T00:30:00Z", date(2026, 12, 25)),
        ("2027-01-01T02:59:59.999Z", date(2026, 12, 31)),
        ("2026-12-26T03:00:00.000Z", date(2026, 12, 26)),
        ("2026-12-26T15:00:00.000Z", date(2026, 12, 26)),
        # A day without a time, as some connectors send it.
        ("2026-12-26T00:00:00.000Z", date(2026, 12, 26)),
        ("2026-12-26T00:00:00.001Z", date(2026, 12, 26)),
        ("2026-12-26", date(2026, 12, 26)),
        ("2026-12-26Tinvalid", date(2026, 12, 26)),
    ],
)
def test_transaction_is_dated_on_its_day_in_brazil(when, day):
    assert _parse(_raw(when)).date == day


def test_previous_date_is_set_only_when_the_day_changed():
    assert _parse(_raw(EVENING)).previous_date == date(2026, 12, 26)
    assert _parse(_raw("2026-12-26T15:00:00.000Z")).previous_date is None


def test_future_installment_of_an_evening_purchase_counts_from_its_day():
    parsed = _parse(_raw(
        "2026-07-01T01:00:00.000Z", status="PENDING",
        creditCardMetadata={
            "installmentNumber": 2, "totalInstallments": 3,
            "purchaseDate": "2026-07-01T01:00:00.000Z",
        },
    ))
    assert (parsed.date, parsed.previous_date) == (date(2026, 7, 30), date(2026, 8, 1))


async def _stored(session: AsyncSession, user_id, status: str, day: date, when: str):
    account = Account(
        id=uuid.uuid4(), user_id=user_id, name="Checking", type="checking",
        balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    row = Transaction(
        id=uuid.uuid4(), user_id=user_id, account_id=account.id, external_id="old-id",
        description="PADARIA CENTRAL", original_description="PADARIA CENTRAL",
        amount=Decimal("25.50"), date=day, type="debit", currency="BRL",
        source="sync", status=status, raw_data=_raw(when, external_id="old-id"),
        created_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await session.commit()
    return account, row


async def _twin(session: AsyncSession, account: Account, when: str = EVENING):
    incoming = _parse(_raw(when))
    return await _find_synced_duplicate(
        session, account.id, incoming, {incoming.external_id},
        incoming_batch=[incoming], provider="pluggy", allow_booked_dedup=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
async def test_row_stored_on_the_utc_day_matches_under_a_new_id(
    session: AsyncSession, test_user, status,
):
    account, row = await _stored(session, test_user.id, status, date(2026, 12, 26), EVENING)
    match = await _twin(session, account)
    assert match is not None and match.id == row.id


@pytest.mark.asyncio
async def test_pending_row_on_the_utc_day_matches_when_it_posts_at_another_time(
    session: AsyncSession, test_user,
):
    account, row = await _stored(session, test_user.id, "pending", date(2026, 12, 26), EVENING)
    match = await _twin(session, account, "2026-12-26T01:05:00.000Z")
    assert match is not None and match.id == row.id


@pytest.mark.asyncio
async def test_evening_purchase_posts_onto_its_own_pending_row(session: AsyncSession, test_user):
    """An equal purchase of the same afternoon, stored first, is left alone."""
    account, _ = await _stored(
        session, test_user.id, "pending", date(2026, 12, 25), "2026-12-25T18:00:00.000Z",
    )
    evening = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id, external_id="old-id-2",
        description="PADARIA CENTRAL", original_description="PADARIA CENTRAL",
        amount=Decimal("25.50"), date=date(2026, 12, 26), type="debit", currency="BRL",
        source="sync", status="pending", raw_data=_raw(EVENING, external_id="old-id-2"),
        created_at=datetime.now(timezone.utc),
    )
    session.add(evening)
    await session.commit()
    match = await _twin(session, account, "2026-12-26T01:05:00.000Z")
    assert match is not None and match.id == evening.id


@pytest.mark.asyncio
async def test_equal_purchases_of_one_day_keep_their_rows_in_another_order(
    session: AsyncSession, test_user,
):
    """Under new ids and listed in reverse, each purchase finds its own row by its time."""
    afternoon = "2026-12-25T18:00:00.000Z"
    account, first = await _stored(session, test_user.id, "posted", date(2026, 12, 25), afternoon)
    second = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id, external_id="old-id-2",
        description="PADARIA CENTRAL", original_description="PADARIA CENTRAL",
        amount=Decimal("25.50"), date=date(2026, 12, 25), type="debit", currency="BRL",
        source="sync", status="posted", raw_data=_raw(EVENING, external_id="old-id-2"),
        created_at=first.created_at + timedelta(seconds=1),
    )
    session.add(second)
    await session.commit()

    batch = [
        _parse(_raw(EVENING, external_id="new-evening")),
        _parse(_raw(afternoon, external_id="new-afternoon")),
    ]
    matched = {}
    for incoming in batch:
        match = await _find_synced_duplicate(
            session, account.id, incoming, {t.external_id for t in batch},
            incoming_batch=batch, provider="pluggy", allow_booked_dedup=True,
        )
        matched[incoming.external_id] = match and match.id
    assert matched == {"new-evening": second.id, "new-afternoon": first.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "posted"])
async def test_purchase_of_the_next_day_is_not_taken_for_the_evening_one(
    session: AsyncSession, test_user, status,
):
    account, _ = await _stored(
        session, test_user.id, status, date(2026, 12, 26), "2026-12-26T15:00:00.000Z",
    )
    assert await _twin(session, account) is None
