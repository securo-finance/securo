"""Internal QA task 377: an exact split may give the viewer a negative share
of an expense another workspace paid (they are owed money on it). That share
lowers the viewer's expenses. The dashboard card already reads it signed;
the report's summary and its donut took its abs() and added it instead."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.fx_rate import FxRate
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import dashboard_service, report_service
from app.services.transaction_service import get_transactions
from tests.test_cross_workspace_group_shares import (
    _make_category,
    _record_split_expense,
    _trip_group,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("stamped", [True, False])
async def test_a_negative_share_lowers_the_report_and_its_donut(
    session: AsyncSession, test_user, test_workspace, stamped
):
    _group, me, friend, guest, guest_ws = await _trip_group(
        session, test_user, test_workspace, linked_self=False
    )
    my_transport = await _make_category(
        session, test_user, test_workspace, "Transport", "#0EA5E9"
    )
    their_transport = await _make_category(session, guest, guest_ws, "Transport", "#38BDF8")
    # The viewer's 100 bus fare, split equally: 50 is theirs.
    await _record_split_expense(
        session, test_user, test_workspace, [me, friend], "100.00", "Bus",
        category=my_transport, amount_primary="100.00",
    )
    # The guest paid a 40 taxi and owes the viewer 20 of it: a -20 share.
    await _record_split_expense(
        session, guest, guest_ws, [me, friend], "40.00", "Refunded taxi",
        category=their_transport,
        amount_primary="40.00" if stamped else None,
        splits=TransactionSplitsInput(
            share_type="exact",
            splits=[
                TransactionSplitInput(group_member_id=me.id, share_amount=Decimal("-20.00")),
                TransactionSplitInput(group_member_id=friend.id, share_amount=Decimal("60.00")),
            ],
        ),
    )
    month = date.today().replace(day=1)
    month_end = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    report = await report_service.get_income_expenses_report(
        session, test_workspace.id, test_user.id, months=1, currency="BRL"
    )
    card = await dashboard_service.get_summary(
        session, test_workspace.id, test_user.id, month=month
    )
    _rows, _total, footer = await get_transactions(
        session, test_workspace.id, test_user.id,
        from_date=month, to_date=month_end,
        include_summary=True, user_pnl_only=True,
    )

    summary = {b.key: b.value for b in report.summary.breakdowns}
    slices = {c.label: c.value for c in report.composition if c.group == "expenses"}
    # On main the report, its Transport slice and the card's converted figure
    # read 70 (50 + 20); the footer and the card's nominal figure read 30.
    assert summary["expenses"] == pytest.approx(30.0)
    assert slices == {"Transport": pytest.approx(30.0)}
    assert card.monthly_expenses_primary == pytest.approx(30.0)
    assert float(footer["expense"]) == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_the_footer_converts_an_unstamped_share_from_another_currency(
    session: AsyncSession, test_user, test_workspace
):
    """A viewer showing EUR, shares of BRL rows another workspace entered
    without a stamp: the footer read -20 BRL as -20 EUR."""
    today = app_today()
    session.add_all([
        FxRate(id=uuid.uuid4(), base_currency="USD", quote_currency="BRL",
               rate=Decimal("5"), date=today, source="test"),
        FxRate(id=uuid.uuid4(), base_currency="USD", quote_currency="EUR",
               rate=Decimal("1"), date=today, source="test"),
    ])
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "EUR"}
    await session.commit()
    _group, me, friend, guest, guest_ws = await _trip_group(
        session, test_user, test_workspace, linked_self=False
    )
    # The viewer's own 10 € lunch, stamped.
    await _record_split_expense(
        session, test_user, test_workspace, [me], "10.00", "Lunch", amount_primary="10.00",
    )
    # R$ 200 hotel, half each: 20 € for the viewer.
    await _record_split_expense(session, guest, guest_ws, [me, friend], "200.00", "Hotel")
    # R$ 40 taxi the viewer is owed R$ 20 of: -4 €.
    await _record_split_expense(
        session, guest, guest_ws, [me, friend], "40.00", "Refunded taxi",
        splits=TransactionSplitsInput(
            share_type="exact",
            splits=[
                TransactionSplitInput(group_member_id=me.id, share_amount=Decimal("-20.00")),
                TransactionSplitInput(group_member_id=friend.id, share_amount=Decimal("60.00")),
            ],
        ),
    )
    month = today.replace(day=1)
    month_end = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    report = await report_service.get_income_expenses_report(
        session, test_workspace.id, test_user.id, months=1, currency="EUR"
    )
    card = await dashboard_service.get_summary(
        session, test_workspace.id, test_user.id, month=month
    )
    _rows, _total, footer = await get_transactions(
        session, test_workspace.id, test_user.id,
        from_date=month, to_date=month_end,
        include_summary=True, user_pnl_only=True,
    )

    summary = {b.key: b.value for b in report.summary.breakdowns}
    assert summary["expenses"] == pytest.approx(26.0)
    assert card.monthly_expenses_primary == pytest.approx(26.0)
    assert float(footer["expense"]) == pytest.approx(26.0)
