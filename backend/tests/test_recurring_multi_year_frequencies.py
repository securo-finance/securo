"""Recurring bills every 4 weeks, every 2 years and every 3 years (#2032).

A gym charging every 28 days, a document renewed every 2 years, a policy
renewed every 3: each schedule generates its own dates, keeps the day the
user chose (29 February included) and, for the multi-year ones, takes a
business-day rule like the yearly schedule does.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.forecast import CadenceEnum
from app.schemas.recurring_transaction import RecurringTransactionCreate, RecurringTransactionUpdate
from app.services.cashflow_forecast_service import _FREQUENCY_TO_CADENCE
from app.services.recurring_transaction_service import (
    _advance_date,
    create_recurring_transaction,
    generate_pending,
    get_occurrences_in_range,
)


@pytest_asyncio.fixture
async def account(session: AsyncSession, test_user, test_workspace) -> Account:
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Conta",
        type="checking",
        balance=Decimal("10000"),
        currency="BRL",
    )
    session.add(acc)
    await session.commit()
    await session.refresh(acc)
    return acc


async def _make_bill(session, test_workspace, test_user, account, **overrides):
    data = RecurringTransactionCreate.model_validate({
        "description": "Academia",
        "amount": Decimal("99.90"),
        "currency": "BRL",
        "type": "debit",
        "frequency": "fourweekly",
        "start_date": date(2026, 1, 5),
        "account_id": account.id,
        **overrides,
    })
    return await create_recurring_transaction(session, test_workspace.id, test_user.id, data)


async def _generated_dates(session, recurring_id) -> list[date]:
    rows = (await session.execute(
        select(Transaction.date)
        .where(Transaction.recurring_transaction_id == recurring_id)
        .order_by(Transaction.date)
    )).scalars().all()
    return list(rows)


def test_advance_date_fourweekly():
    assert _advance_date(date(2026, 1, 5), "fourweekly") == date(2026, 2, 2)
    # Not monthly: thirteen charges a year, so the day drifts.
    assert _advance_date(date(2026, 2, 2), "fourweekly") == date(2026, 3, 2)
    assert _advance_date(date(2026, 12, 14), "fourweekly") == date(2027, 1, 11)


def test_advance_date_biennial_keeps_29_february():
    first = _advance_date(date(2024, 2, 29), "biennial", intended_day=29)
    assert first == date(2026, 2, 28)
    assert _advance_date(first, "biennial", intended_day=29) == date(2028, 2, 29)
    assert _advance_date(date(2026, 3, 15), "biennial") == date(2028, 3, 15)


def test_advance_date_triennial():
    assert _advance_date(date(2026, 3, 15), "triennial") == date(2029, 3, 15)
    first = _advance_date(date(2024, 2, 29), "triennial", intended_day=29)
    assert first == date(2027, 2, 28)
    second = _advance_date(first, "triennial", intended_day=29)
    assert second == date(2030, 2, 28)
    third = _advance_date(second, "triennial", intended_day=29)
    assert _advance_date(third, "triennial", intended_day=29) == date(2036, 2, 29)


@pytest.mark.parametrize(
    ("frequency", "start", "expected"),
    [
        (
            "fourweekly", date(2026, 1, 5),
            [date(2026, 1, 5), date(2026, 2, 2), date(2026, 3, 2), date(2026, 3, 30)],
        ),
        (
            "biennial", date(2024, 2, 29),
            [date(2024, 2, 29), date(2026, 2, 28), date(2028, 2, 29), date(2030, 2, 28)],
        ),
        (
            "triennial", date(2025, 6, 10),
            [date(2025, 6, 10), date(2028, 6, 10), date(2031, 6, 10)],
        ),
    ],
)
def test_occurrences_in_range(frequency, start, expected):
    assert get_occurrences_in_range(
        start=start, frequency=frequency, end_date=None,
        range_start=start, range_end=expected[-1] + timedelta(days=1),
        intended_day=start.day,
    ) == expected


@pytest.mark.parametrize("frequency", ["fourweekly", "biennial", "triennial"])
def test_schemas_accept_the_new_frequencies(frequency):
    assert RecurringTransactionUpdate(frequency=frequency).frequency == frequency


def test_update_still_rejects_an_unknown_frequency():
    with pytest.raises(ValidationError):
        RecurringTransactionUpdate(frequency="every_5_years")  # ty: ignore[invalid-argument-type]


@pytest.mark.asyncio
async def test_fourweekly_bill_generates_every_28_days(
    session: AsyncSession, test_user, test_workspace, account
):
    bill = await _make_bill(session, test_workspace, test_user, account)

    await generate_pending(session, test_user.id, up_to=date(2026, 4, 1))

    assert await _generated_dates(session, bill.id) == [
        date(2026, 1, 5), date(2026, 2, 2), date(2026, 3, 2), date(2026, 3, 30),
    ]


@pytest.mark.asyncio
async def test_biennial_bill_on_29_february_generates_its_leap_days(
    session: AsyncSession, test_user, test_workspace, account
):
    bill = await _make_bill(
        session, test_workspace, test_user, account,
        description="CNH", frequency="biennial", start_date=date(2024, 2, 29), day_of_month=29,
    )

    await generate_pending(session, test_user.id, up_to=date(2028, 3, 1))

    assert await _generated_dates(session, bill.id) == [
        date(2024, 2, 29), date(2026, 2, 28), date(2028, 2, 29),
    ]


@pytest.mark.asyncio
async def test_triennial_bill_generates_every_three_years(
    session: AsyncSession, test_user, test_workspace, account
):
    bill = await _make_bill(
        session, test_workspace, test_user, account,
        description="Seguro", frequency="triennial", start_date=date(2023, 8, 31), day_of_month=31,
    )

    await generate_pending(session, test_user.id, up_to=date(2029, 12, 31))

    assert await _generated_dates(session, bill.id) == [date(2023, 8, 31), date(2026, 8, 31), date(2029, 8, 31)]
    assert bill.next_occurrence == date(2032, 8, 31)


@pytest.mark.asyncio
async def test_biennial_bill_takes_a_business_day_rule(
    session: AsyncSession, test_user, test_workspace, account
):
    # The 5th business day of March 2026 is Friday the 6th, and of March 2028
    # Tuesday the 7th.
    bill = await _make_bill(
        session, test_workspace, test_user, account,
        description="IPVA", frequency="biennial", start_date=date(2026, 3, 1), business_day=5,
    )

    await generate_pending(session, test_user.id, up_to=date(2028, 3, 31))

    assert await _generated_dates(session, bill.id) == [date(2026, 3, 6), date(2028, 3, 7)]


@pytest.mark.asyncio
async def test_fourweekly_bill_refuses_a_business_day_rule(
    session: AsyncSession, test_user, test_workspace, account
):
    # Every 4 weeks is not a day of a month, like weekly and biweekly.
    with pytest.raises(ValueError, match="business_day requires"):
        await _make_bill(session, test_workspace, test_user, account, business_day=5)


def test_forecast_matches_a_fourweekly_bill_with_the_monthly_pattern():
    # The detector reads 28-day gaps as monthly: the gym it finds is the
    # manual bill, not a second one to add to the forecast.
    assert _FREQUENCY_TO_CADENCE["fourweekly"] == CadenceEnum.MONTHLY
    assert "biennial" not in _FREQUENCY_TO_CADENCE
    assert "triennial" not in _FREQUENCY_TO_CADENCE
