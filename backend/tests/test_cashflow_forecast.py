import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.category import Category
from app.models.fx_rate import FxRate
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.workspace import Workspace
from app.services.cashflow_forecast_service import _date_matches_cadence, generate_cashflow_forecast
from app.services.recurring_detector_service import detect_recurring_patterns
from app.schemas.forecast import CadenceEnum
from tests.test_recurring_detector import irregular_store_purchases


def _opening_balance_tx(user_id, workspace_id, account_id, amount, tx_type, tx_date):
    """Mirror the opening_balance row account_service.create_account writes."""
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        description="Opening balance",
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency="USD",
        date=tx_date,
        effective_date=tx_date,
        type=tx_type,
        source="opening_balance",
        status="posted",
    )


def test_date_matches_cadence():
    anchor = date(2026, 1, 1)
    assert _date_matches_cadence(date(2026, 1, 8), anchor, CadenceEnum.WEEKLY) is True
    assert _date_matches_cadence(date(2026, 1, 9), anchor, CadenceEnum.WEEKLY) is False
    assert _date_matches_cadence(date(2026, 1, 15), anchor, CadenceEnum.BI_WEEKLY) is True
    assert _date_matches_cadence(date(2026, 2, 1), anchor, CadenceEnum.MONTHLY) is True
    assert _date_matches_cadence(date(2026, 2, 2), anchor, CadenceEnum.MONTHLY) is False


def test_date_matches_calendar_cadence_at_month_end():
    assert _date_matches_cadence(
        date(2026, 4, 30), date(2026, 1, 31), CadenceEnum.QUARTERLY
    )
    assert _date_matches_cadence(
        date(2027, 2, 28), date(2024, 2, 29), CadenceEnum.ANNUAL
    )
    assert not _date_matches_cadence(
        date(2026, 4, 29), date(2026, 1, 31), CadenceEnum.QUARTERLY
    )


@pytest.mark.asyncio
async def test_cashflow_forecast_simulation(session):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="Forecast Simulation WS", default_currency="USD")
    session.add(ws)
    await session.flush()

    # Checking account with $10,000 balance
    checking = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Main Checking",
        type="checking",
        balance=Decimal("10000.00"),
        currency="USD",
    )
    # Credit card with $1,000 debt
    cc = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Credit Card",
        type="credit_card",
        balance=Decimal("1000.00"),
        currency="USD",
    )
    session.add_all([checking, cc])
    await session.flush()
    session.add_all([
        _opening_balance_tx(user_id, ws.id, checking.id, "10000.00", "credit", date(2026, 5, 1)),
        _opening_balance_tx(user_id, ws.id, cc.id, "1000.00", "debit", date(2026, 5, 1)),
    ])

    ref_date = date(2026, 9, 1)

    # Add 3 historical recurring monthly rent payments ($2,000) on 1st of month
    for m in range(6, 9):
        tx_date = date(2026, m, 1)
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            account_id=checking.id,
            description="Apartment Rent",
            payee="Landlord LLC",
            amount=Decimal("2000.00"),
            amount_primary=Decimal("2000.00"),
            currency="USD",
            date=tx_date,
            effective_date=tx_date,
            type="debit",
            source="manual",
            status="posted",
        )
        session.add(tx)

    # Add 3 historical bi-weekly salaries ($3,000)
    for i in range(3):
        tx_date = date(2026, 8, 1) + timedelta(days=i * 14)
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            account_id=checking.id,
            description="Employer Direct Deposit",
            payee="Acme Corp",
            amount=Decimal("3000.00"),
            amount_primary=Decimal("3000.00"),
            currency="USD",
            date=tx_date,
            effective_date=tx_date,
            type="credit",
            source="manual",
            status="posted",
        )
        session.add(tx)

    await session.commit()

    # Generate 60-day forecast
    forecast = await generate_cashflow_forecast(
        session,
        ws.id,
        horizon_days=60,
        include_discretionary_burn=False,
        reference_date=ref_date,
    )


    assert forecast.workspace_id == ws.id
    assert forecast.summary.horizon_days == 60
    # Checking: $10,000 opening - 3 x $2,000 rent + 3 x $3,000 salary = $13,000
    # Runway starts from cash alone; the $1,000 card debt is reported beside it.
    assert forecast.summary.starting_liquid_balance == Decimal("13000.00")
    assert forecast.summary.credit_card_balance == Decimal("-1000.00")
    assert len(forecast.daily_trajectory) == 61  # day 0 to day 60
    assert forecast.summary.total_projected_inflow > Decimal("0.00")
    assert forecast.summary.total_projected_outflow > Decimal("0.00")
    assert forecast.summary.has_shortfall_risk is False


@pytest.mark.asyncio
async def test_cashflow_forecast_skips_transactions_linked_to_manual_recurring(session):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="Forecast Linked WS", default_currency="USD")
    session.add(ws)
    await session.flush()

    checking = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Main Checking",
        type="checking",
        balance=Decimal("10000.00"),
        currency="USD",
    )
    session.add(checking)
    await session.flush()

    rent = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        account_id=checking.id,
        description="Apartment Rent",
        amount=Decimal("2000.00"),
        currency="USD",
        type="debit",
        frequency="monthly",
        start_date=date(2026, 6, 1),
        next_occurrence=date(2026, 10, 1),
        is_active=True,
    )
    session.add(rent)
    await session.flush()

    # Posted rent payments generated from the manual rule carry a payee that
    # differs from the rule's description.
    for m in range(6, 10):
        tx_date = date(2026, m, 1)
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=user_id,
                workspace_id=ws.id,
                account_id=checking.id,
                recurring_transaction_id=rent.id,
                description="Apartment Rent",
                payee="Landlord LLC",
                amount=Decimal("2000.00"),
                amount_primary=Decimal("2000.00"),
                currency="USD",
                date=tx_date,
                effective_date=tx_date,
                type="debit",
                source="recurring",
                status="posted",
            )
        )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        ws.id,
        horizon_days=45,
        include_discretionary_burn=True,
        reference_date=date(2026, 9, 2),
    )

    rent_day = next(p for p in forecast.daily_trajectory if p.date == date(2026, 10, 1))
    assert rent_day.recurring_outflow == Decimal("2000.00")
    assert forecast.summary.total_projected_discretionary == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_starts_from_current_balance_of_manual_accounts(session):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="Forecast Current Balance WS", default_currency="USD")
    session.add(ws)
    await session.flush()

    # Manual account: the stored balance column keeps the opening balance,
    # the current balance comes from the transactions.
    checking = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Manual Checking",
        type="checking",
        balance=Decimal("1000.00"),
        currency="USD",
    )
    euro_savings = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Euro Savings",
        type="savings",
        balance=Decimal("0.00"),
        currency="EUR",
    )
    session.add_all([checking, euro_savings])
    await session.flush()

    ref_date = date(2026, 9, 1)
    session.add(FxRate(base_currency="USD", quote_currency="EUR", date=ref_date,
                       rate=Decimal("0.5"), source="test"))
    session.add(_opening_balance_tx(user_id, ws.id, checking.id, "1000.00", "credit", date(2026, 8, 1)))
    for tx_date, amount, tx_type in [
        (date(2026, 8, 5), "250.00", "credit"),
        (date(2026, 8, 12), "400.00", "debit"),
        (date(2026, 8, 20), "75.50", "debit"),
    ]:
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=user_id,
                workspace_id=ws.id,
                account_id=checking.id,
                description="Groceries" if tx_type == "debit" else "Refund",
                amount=Decimal(amount),
                amount_primary=Decimal(amount),
                currency="USD",
                date=tx_date,
                effective_date=tx_date,
                type=tx_type,
                source="manual",
                status="posted",
            )
        )
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            account_id=euro_savings.id,
            description="Transfer in",
            amount=Decimal("100.00"),
            currency="EUR",
            date=date(2026, 8, 10),
            effective_date=date(2026, 8, 10),
            type="credit",
            source="manual",
            status="posted",
        )
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        ws.id,
        horizon_days=30,
        include_discretionary_burn=False,
        reference_date=ref_date,
    )

    # Checking: 1,000 opening + 250 - 400 - 75.50 = 774.50 (not the stored 1,000)
    # Savings: EUR 100 at 0.5 EUR per USD = USD 200
    assert forecast.summary.starting_liquid_balance == Decimal("974.50")


@pytest.mark.asyncio
async def test_cashflow_forecast_excludes_reserved_balances(session):
    """Provider-reported reserves do not extend the liquidity runway (ADR 0022)."""
    from datetime import datetime, timezone

    from app.models.account_reserved_balance import AccountReservedBalance
    from app.models.bank_connection import BankConnection

    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="Forecast Reserved WS", default_currency="USD")
    session.add(ws)
    await session.flush()

    conn = BankConnection(
        id=uuid.uuid4(), user_id=user_id, workspace_id=ws.id, provider="pluggy",
        external_id="ext-reserved", institution_name="Mercado Pago",
        credentials={}, status="active",
        last_sync_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()

    account = Account(
        id=uuid.uuid4(), user_id=user_id, workspace_id=ws.id, connection_id=conn.id,
        name="Mercado Pago", type="checking",
        balance=Decimal("1000.00"), currency="USD",
    )
    session.add(account)
    await session.flush()
    session.add(
        AccountReservedBalance(
            id=uuid.uuid4(), workspace_id=ws.id, account_id=account.id,
            external_id="round-up", name="Round-up savings", currency="USD",
            amount=Decimal("2000.00"),
        )
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        ws.id,
        horizon_days=30,
        include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.starting_liquid_balance == Decimal("1000.00")


async def _forecast_workspace(session, name):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name=name, default_currency="USD")
    session.add(ws)
    await session.flush()
    checking = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Main Checking",
        type="checking",
        balance=Decimal("5000.00"),
        currency="USD",
    )
    session.add(checking)
    await session.flush()
    session.add(_opening_balance_tx(user_id, ws.id, checking.id, "5000.00", "credit", date(2026, 8, 1)))
    return user_id, ws, checking


def _manual_recurring(user_id, workspace_id, account_id, description, frequency, next_occurrence, **kwargs):
    return RecurringTransaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        description=description,
        amount=kwargs.pop("amount", Decimal("100.00")),
        currency=kwargs.pop("currency", "USD"),
        type="debit",
        frequency=frequency,
        start_date=kwargs.pop("start_date", next_occurrence),
        next_occurrence=next_occurrence,
        is_active=True,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_cashflow_forecast_bills_semiannual_manual_recurring_once(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Semiannual WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Car Insurance", "semiannual", date(2026, 9, 10)
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=90, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    charge_days = [p.date for p in forecast.daily_trajectory if p.recurring_outflow > 0]
    assert charge_days == [date(2026, 9, 10)]
    assert forecast.summary.total_projected_outflow == Decimal("100.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_stops_manual_recurring_at_end_date(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast End Date WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Gym", "monthly", date(2026, 9, 5),
        end_date=date(2026, 10, 15),
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=90, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    charge_days = [p.date for p in forecast.daily_trajectory if p.recurring_outflow > 0]
    assert charge_days == [date(2026, 9, 5), date(2026, 10, 5)]


@pytest.mark.asyncio
async def test_cashflow_forecast_leaves_out_balances_without_fx_rate(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Missing FX WS")
    franc = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Franc Savings",
        type="savings",
        balance=Decimal("0.00"),
        currency="CHF",
    )
    session.add(franc)
    await session.flush()
    session.add(Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        account_id=franc.id,
        description="Deposit",
        amount=Decimal("1000.00"),
        currency="CHF",
        date=date(2026, 8, 10),
        effective_date=date(2026, 8, 10),
        type="credit",
        source="manual",
        status="posted",
    ))
    session.add(_manual_recurring(
        user_id, ws.id, franc.id, "Zurich Rent", "monthly", date(2026, 9, 3), currency="CHF",
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=10, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    # No CHF rate: the CHF balance and the CHF bill are left out rather than
    # counted as if they were dollars, and the currency is reported.
    assert forecast.summary.starting_liquid_balance == Decimal("5000.00")
    assert forecast.summary.total_projected_outflow == Decimal("0.00")
    assert forecast.summary.unconverted_currencies == ["CHF"]


@pytest.mark.asyncio
async def test_cashflow_forecast_counts_shared_credit_line_once(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Shared Line WS")
    cards = [
        Account(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            name=name,
            type="credit_card",
            balance=Decimal("800.00"),
            currency="USD",
            shared_balance_group="line-1",
        )
        for name in ("Card A", "Card B")
    ]
    session.add_all(cards)
    await session.flush()
    for card in cards:
        session.add(_opening_balance_tx(user_id, ws.id, card.id, "800.00", "debit", date(2026, 8, 1)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=10, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    # Both cards report the same 800 of debt on one line, so it is counted once.
    assert forecast.summary.credit_card_balance == Decimal("-800.00")
    assert forecast.summary.starting_liquid_balance == Decimal("5000.00")


async def _category(session, user_id, workspace_id, name):
    category = Category(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        name=name,
        icon="circle",
        color="#000000",
    )
    session.add(category)
    await session.flush()
    return category


def _posted_debit(user_id, workspace_id, account_id, payee, amount, tx_date, **kwargs):
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        description=payee,
        payee=payee,
        amount=Decimal(amount),
        amount_primary=kwargs.pop("amount_primary", Decimal(amount)),
        currency=kwargs.pop("currency", "USD"),
        date=tx_date,
        effective_date=tx_date,
        type=kwargs.pop("type", "debit"),
        source=kwargs.pop("source", "manual"),
        status=kwargs.pop("status", "posted"),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_cashflow_forecast_keeps_pending_detected_outflow_scheduled(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Pending WS")
    # Billed on the 1st for three months, then July's charge was the last one:
    # 47 days later the pattern is pending (late), not lapsed.
    for tx_date in (date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Streamly", "15.00", tx_date))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 8, 17),
    )

    charge_day = next(p for p in forecast.daily_trajectory if p.date == date(2026, 9, 1))
    assert charge_day.recurring_outflow == Decimal("15.00")
    assert charge_day.events == ["-15.00 Streamly (pending)"]
    assert forecast.summary.total_projected_outflow == Decimal("15.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_counts_manual_bill_once_when_bank_rows_use_another_payee(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Same Bill WS")
    utilities = await _category(session, user_id, ws.id, "Utilities")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Electricity", "monthly", date(2026, 9, 15),
        amount=Decimal("120.00"), category_id=utilities.id,
    ))
    # The same bill imported from the bank, not linked to the rule and under
    # the utility's own name.
    for tx_date, amount in (
        (date(2026, 6, 15), "118.00"),
        (date(2026, 7, 15), "121.00"),
        (date(2026, 8, 15), "122.00"),
    ):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "PG&E Web Online", amount, tx_date,
            source="sync", category_id=utilities.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=60, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("240.00")
    bill_day = next(p for p in forecast.daily_trajectory if p.date == date(2026, 9, 15))
    assert bill_day.events == ["-120.00 Electricity"]


_EXACT_PAYDAYS = (
    date(2026, 7, 15), date(2026, 7, 31), date(2026, 8, 15),
    date(2026, 8, 31), date(2026, 9, 15), date(2026, 9, 30),
)
_BIWEEKLY_PAYDAYS = (
    date(2026, 7, 22), date(2026, 8, 5), date(2026, 8, 19),
    date(2026, 9, 2), date(2026, 9, 16), date(2026, 9, 30),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("history", "rule_settings", "projected_income"),
    [
        (_EXACT_PAYDAYS, {}, "6000.00"),
        (_BIWEEKLY_PAYDAYS, {}, "12000.00"),
        # 15 Aug 2026 is a Saturday: the bank pays on Friday the 14th.
        (
            (date(2026, 7, 15), date(2026, 7, 31), date(2026, 8, 14),
             date(2026, 8, 31), date(2026, 9, 15), date(2026, 9, 30)),
            {},
            "6000.00",
        ),
        # Or on Monday the 17th.
        (
            (date(2026, 7, 15), date(2026, 7, 31), date(2026, 8, 17),
             date(2026, 8, 31), date(2026, 9, 15), date(2026, 9, 30)),
            {},
            "6000.00",
        ),
        (_EXACT_PAYDAYS, {"weekend_adjustment": "previous_friday"}, "6000.00"),
        (_EXACT_PAYDAYS, {"weekend_adjustment": "next_monday"}, "6000.00"),
        (_EXACT_PAYDAYS, {"end_date": date(2027, 12, 31)}, "6000.00"),
        (_BIWEEKLY_PAYDAYS, {"weekend_adjustment": "previous_friday"}, "12000.00"),
    ],
    ids=[
        "twice-monthly-payroll", "separate-biweekly-payroll",
        "weekend-payday-paid-friday", "weekend-payday-paid-monday",
        "rule-moves-to-friday", "rule-moves-to-monday", "rule-with-end-date",
        "separate-biweekly-payroll-rule-moves-to-friday",
    ],
)
async def test_cashflow_forecast_matches_monthly_payroll_by_date(
    session, history, rule_settings, projected_income,
):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Twice Monthly Payroll")
    for next_date in (date(2026, 10, 15), date(2026, 10, 31)):
        payroll = _manual_recurring(
            user_id, ws.id, checking.id, "Payroll", "monthly", next_date,
            amount=Decimal("1000.00"), **rule_settings,
        )
        payroll.type = "credit"
        session.add(payroll)
    for tx_date in history:
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Payroll", "1000.00", tx_date,
            source="sync", type="credit",
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=91, include_discretionary_burn=False,
        reference_date=date(2026, 10, 1),
    )

    assert forecast.summary.total_projected_inflow == Decimal(projected_income)


_UNEVEN_PAYDAYS = tuple(
    (date(2026, month, day), amount)
    for month in (7, 8, 9)
    for day, amount in ((5, "600.00"), (20, "400.00"))
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("history", "projected_income"),
    [
        (_UNEVEN_PAYDAYS, "3000.00"),
        # One more small half than large: the detected median is the small one.
        (_UNEVEN_PAYDAYS[1:], "3000.00"),
        # A real biweekly deposit of the same name drifts around the month:
        # it is another income, not the two halves.
        (tuple((d, "500.00") for d in _BIWEEKLY_PAYDAYS), "6000.00"),
    ],
    ids=["twice-monthly-uneven-halves", "uneven-halves-odd-count", "separate-biweekly-payroll"],
)
async def test_cashflow_forecast_matches_twice_monthly_payroll_with_uneven_halves(
    session, history, projected_income,
):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Uneven Payroll")
    for next_date, amount in ((date(2026, 10, 5), "600.00"), (date(2026, 10, 20), "400.00")):
        payroll = _manual_recurring(
            user_id, ws.id, checking.id, "Payroll", "monthly", next_date,
            amount=Decimal(amount),
        )
        payroll.type = "credit"
        session.add(payroll)
    for tx_date, amount in history:
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Payroll", amount, tx_date,
            source="sync", type="credit",
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=91, include_discretionary_burn=False,
        reference_date=date(2026, 10, 1),
    )

    assert forecast.summary.total_projected_inflow == Decimal(projected_income)


@pytest.mark.asyncio
async def test_cashflow_forecast_third_payroll_rule_keeps_the_twice_monthly_match(session):
    # A monthly bonus under the same name is a third rule; the two 1000 halves
    # still explain the detected payroll, so it is not projected again.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Payroll Bonus")
    for next_date, amount in (
        (date(2026, 10, 15), "1000.00"),
        (date(2026, 10, 31), "1000.00"),
        (date(2026, 10, 10), "100.00"),
    ):
        payroll = _manual_recurring(
            user_id, ws.id, checking.id, "Payroll", "monthly", next_date,
            amount=Decimal(amount),
        )
        payroll.type = "credit"
        session.add(payroll)
    for tx_date in _EXACT_PAYDAYS:
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Payroll", "1000.00", tx_date,
            source="sync", type="credit",
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=91, include_discretionary_burn=False,
        reference_date=date(2026, 10, 1),
    )

    assert forecast.summary.total_projected_inflow == Decimal("6300.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_keeps_unrelated_bill_on_same_cadence(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Other Bill WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Electricity", "monthly", date(2026, 9, 15),
        amount=Decimal("120.00"),
    ))
    # Monthly too, same account, but a different amount: a separate bill.
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "City Water Dept", "45.00", tx_date, source="sync"
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("165.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_starts_on_the_workspace_calendar_day(session):
    from zoneinfo import ZoneInfo

    from app.core.app_clock import today_in, use_resolved_timezone

    _, ws, _ = await _forecast_workspace(session, "Forecast Clock WS")
    await session.commit()

    # UTC+14 and UTC-11 are always on different calendar days.
    starts = {}
    for name in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):
        zone = ZoneInfo(name)
        with use_resolved_timezone(zone):
            forecast = await generate_cashflow_forecast(
                session, ws.id, horizon_days=7, include_discretionary_burn=False,
            )
        starts[name] = (forecast.summary.start_date, today_in(zone))

    for start_date, expected in starts.values():
        assert start_date == expected
    assert starts["Pacific/Kiritimati"][0] != starts["Pacific/Pago_Pago"][0]


@pytest.mark.asyncio
async def test_cashflow_forecast_keeps_similar_bill_in_another_category(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Near Amount WS")
    utilities = await _category(session, user_id, ws.id, "Utilities")
    fitness = await _category(session, user_id, ws.id, "Fitness")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Electricity", "monthly", date(2026, 9, 15),
        amount=Decimal("120.00"), category_id=utilities.id,
    ))
    # Same account, same cadence, within 10% of the rule: still another bill.
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Iron Gym", "115.00", tx_date, category_id=fitness.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("235.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_rule_name_inside_another_bill_keeps_that_bill(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Name Inside WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Gas", "monthly", date(2026, 9, 15), amount=Decimal("40.00"),
    ))
    # The rule's name sits inside this payee, but the amount says another bill.
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Gas Station Club", "200.00", tx_date))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("240.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_name_match_needs_a_whole_word(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Whole Word WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Rent", "monthly", date(2026, 9, 15), amount=Decimal("500.00"),
    ))
    # "rent" is inside "parent", same amount and cadence, unrelated bill.
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Parent Care", "500.00", tx_date))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("1000.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_name_match_within_guards_counts_bill_once(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Name Guarded WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Netflix", "monthly", date(2026, 9, 15), amount=Decimal("15.00"),
    ))
    for tx_date in (date(2026, 6, 15), date(2026, 7, 15), date(2026, 8, 15)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "POS DEBIT NETFLIX.COM", "15.00", tx_date))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("15.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule_name", "spellings"),
    [
        # The latest charge names the detected item, and it is the glued one.
        ("Spotify", ("EBN *SPOTIFY", "EBN*SPOTIFY", "EBN *SPOTIFY", "EBN*SPOTIFY")),
        ("Spotify", ("EBN*SPOTIFY", "EBN*SPOTIFY", "EBN*SPOTIFY", "EBN*SPOTIFY")),
        # A rule named the way the bank glues it, without the asterisk.
        ("EBNSPOTIFY", ("EBN*SPOTIFY", "EBN*SPOTIFY", "EBN*SPOTIFY", "EBN*SPOTIFY")),
    ],
    ids=["mixed-spellings-latest-glued", "always-glued", "rule-named-glued"],
)
async def test_cashflow_forecast_manual_rule_absorbs_charge_glued_to_asterisk(session, rule_name, spellings):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Glued Asterisk WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, rule_name, "monthly", date(2026, 9, 10), amount=Decimal("40.90"),
    ))
    for month, name in zip((5, 6, 7, 8), spellings):
        session.add(_posted_debit(user_id, ws.id, checking.id, name, "40.90", date(2026, month, 10)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=60, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("81.80")
    bill_day = next(p for p in forecast.daily_trajectory if p.date == date(2026, 9, 10))
    assert bill_day.events == [f"-40.90 {rule_name}"]


@pytest.mark.asyncio
async def test_cashflow_forecast_burn_keeps_one_off_named_like_a_rule(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Burn Name WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Gas", "monthly", date(2026, 9, 15), amount=Decimal("40.00"),
    ))
    session.add(_posted_debit(user_id, ws.id, checking.id, "Gas Station", "900.00", date(2026, 8, 20)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("10.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_burn_keeps_debit_named_like_a_detected_inflow(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Burn Inflow WS")
    for tx_date in (date(2026, 6, 1), date(2026, 7, 1), date(2026, 8, 1)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Venmo", "300.00", tx_date, type="credit",
        ))
    session.add(_posted_debit(user_id, ws.id, checking.id, "Venmo", "900.00", date(2026, 8, 20)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("10.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_burn_leaves_out_every_spelling_of_a_detected_charge(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Burn Spelling WS")
    # One monthly charge the bank prints two ways; all of it is recurring.
    for tx_date, name in (
        (date(2026, 6, 10), "EBN*SPOTIFY"),
        (date(2026, 7, 10), "EBN   *SPOTIFY"),
        (date(2026, 8, 10), "EBN*SPOTIFY"),
    ):
        session.add(_posted_debit(user_id, ws.id, checking.id, name, "40.90", tx_date))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_burn_leaves_out_detected_charge_with_stacked_prefixes(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Burn Prefix WS")
    # Normalizing twice would strip "card purchase" too and miss these charges.
    for tx_date in (date(2026, 6, 10), date(2026, 7, 10), date(2026, 8, 10)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "POS DEBIT CARD PURCHASE NETFLIX", "40.90", tx_date,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_burn_leaves_out_payment_of_multi_word_manual_bill(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Burn Rent WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Apartment Rent", "monthly", date(2026, 9, 15),
        amount=Decimal("900.00"),
    ))
    session.add(_posted_debit(user_id, ws.id, checking.id, "APARTMENT RENT", "900.00", date(2026, 8, 15)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_burn_divides_by_the_full_window(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Burn Window WS")
    # One purchase three days ago is 900 over 90 days, not 900 over 3 days.
    session.add(_posted_debit(user_id, ws.id, checking.id, "Sofa Shop", "900.00", date(2026, 8, 29)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("10.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_leaves_out_foreign_history_without_fx_rate(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast History FX WS")
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Zurich Gym", "100.00", tx_date,
            currency="CHF", amount_primary=None,
        ))
    session.add(_posted_debit(
        user_id, ws.id, checking.id, "Bern Cafe", "900.00", date(2026, 8, 29),
        currency="CHF", amount_primary=None,
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("0.00")
    assert forecast.summary.total_projected_discretionary == Decimal("0.00")
    assert forecast.summary.unconverted_currencies == ["CHF"]


@pytest.mark.asyncio
async def test_cashflow_forecast_converts_foreign_history_with_a_rate(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast History Rate WS")
    # USD/SEK of 0.5: 100 kronor are 200 dollars.
    session.add(FxRate(
        base_currency="USD", quote_currency="SEK", date=date(2026, 6, 1),
        rate=Decimal("0.5"), source="test",
    ))
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Malmo Gym", "100.00", tx_date,
            currency="SEK", amount_primary=None,
        ))
    session.add(_posted_debit(
        user_id, ws.id, checking.id, "Lund Cafe", "450.00", date(2026, 8, 29),
        currency="SEK", amount_primary=None,
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("200.00")
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("10.00")
    assert forecast.summary.unconverted_currencies == []


@pytest.mark.asyncio
async def test_detector_reports_amounts_in_workspace_currency(session):
    user_id, ws, checking = await _forecast_workspace(session, "Detector FX WS")
    session.add(FxRate(
        base_currency="USD", quote_currency="DKK", date=date(2026, 6, 1),
        rate=Decimal("0.5"), source="test",
    ))
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Aarhus Gym", "100.00", tx_date,
            currency="DKK", amount_primary=None,
        ))
    for tx_date in (date(2026, 6, 21), date(2026, 7, 21), date(2026, 8, 21)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Oslo Gym", "100.00", tx_date,
            currency="NOK", amount_primary=None,
        ))
    await session.commit()

    detected = await detect_recurring_patterns(
        session, ws.id, reference_date=date(2026, 9, 1),
    )

    assert [(i.normalized_key, i.average_amount, i.currency) for i in detected.items] == [
        ("aarhus gym", Decimal("200.00"), "USD"),
    ]
    assert detected.unconverted_currencies == ["NOK"]


@pytest.mark.asyncio
async def test_cashflow_forecast_card_debt_does_not_end_the_runway(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Card Runway WS")
    card = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Card",
        type="credit_card",
        balance=Decimal("0.00"),
        currency="USD",
    )
    session.add(card)
    await session.flush()
    session.add(_opening_balance_tx(user_id, ws.id, card.id, "8000.00", "debit", date(2026, 8, 1)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=10, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    # 5,000 in checking against 8,000 on a card is not out of money today.
    assert forecast.summary.starting_liquid_balance == Decimal("5000.00")
    assert forecast.summary.credit_card_balance == Decimal("-8000.00")
    assert forecast.summary.has_shortfall_risk is False
    assert forecast.summary.runway_days is None


@pytest.mark.asyncio
async def test_cashflow_forecast_liquid_balance_counts_spendable_account_types(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Liquid Types WS")
    for name, account_type, amount, tx_type in (
        ("Savings", "savings", "1000.00", "credit"),
        ("Wallet", "wallet", "200.00", "credit"),
        ("Brokerage", "investment", "9000.00", "credit"),
        ("Car Loan", "loan", "7000.00", "debit"),
    ):
        account = Account(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            name=name,
            type=account_type,
            balance=Decimal("0.00"),
            currency="USD",
        )
        session.add(account)
        await session.flush()
        session.add(_opening_balance_tx(user_id, ws.id, account.id, amount, tx_type, date(2026, 8, 1)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=7, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.starting_liquid_balance == Decimal("6200.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_puts_a_business_day_rule_on_its_real_day(session):
    """The 5th business day with Santa Catarina holidays, not the nominal 1st.

    December 2026: Tue 1 to Fri 4, then Mon 7. January 2027: the 1st is a
    holiday, so Mon 4 to Fri 8. The forecast must place each occurrence on the
    same day the Recurring page shows, or the projected balance is off for a week.
    """
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Business Day WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Rent", "monthly", date(2026, 12, 1),
        business_day=5, holiday_calendar="BR-SC",
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=60, include_discretionary_burn=False,
        reference_date=date(2026, 11, 25),
    )

    charge_days = [p.date for p in forecast.daily_trajectory if p.recurring_outflow > 0]
    assert charge_days == [date(2026, 12, 7), date(2027, 1, 8)]


@pytest.mark.asyncio
async def test_cashflow_forecast_counts_salary_once_after_a_split_bonus_month(session):
    # #2355: the bank names the payer, the rule names the job, and the bonus
    # month was split into category lines, so the latest row has no category.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Bonus Payroll WS")
    salary = await _category(session, user_id, ws.id, "Salary")
    bonus = await _category(session, user_id, ws.id, "Bonus")
    rule = _manual_recurring(
        user_id, ws.id, checking.id, "Salary (Acme)", "monthly", date(2026, 9, 25),
        amount=Decimal("1000.00"), category_id=salary.id,
    )
    rule.type = "credit"
    session.add(rule)
    payer = "TRF CR SEPA+ 0042 DE ACME, UNIPESSOAL LDA"
    for tx_date in (date(2026, 6, 25), date(2026, 7, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, payer, "1000.00", tx_date,
            source="sync", type="credit", category_id=salary.id,
        ))
    bonus_month = _posted_debit(
        user_id, ws.id, checking.id, payer, "1800.00", date(2026, 8, 25),
        source="sync", type="credit", has_category_lines=True,
    )
    session.add(bonus_month)
    await session.flush()
    for position, category, amount in ((0, salary, "1000.00"), (1, bonus, "800.00")):
        session.add(TransactionCategoryLine(
            id=uuid.uuid4(), workspace_id=ws.id, transaction_id=bonus_month.id,
            category_id=category.id, amount=Decimal(amount), position=position,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_inflow == Decimal("1000.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_same_name_rule_wins_over_a_different_amount(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Same Name WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Netflix", "monthly", date(2026, 9, 15), amount=Decimal("15.00"),
    ))
    # 30% above the rule: the price went up, or a bad month skewed the history.
    for tx_date in (date(2026, 6, 15), date(2026, 7, 15), date(2026, 8, 15)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Netflix", "19.50", tx_date, source="sync"))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("15.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_same_name_on_another_account_is_another_bill(session):
    # A second plan of the same service, billed on another account.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Same Name Other Account WS")
    savings = Account(
        id=uuid.uuid4(), user_id=user_id, workspace_id=ws.id, name="Savings",
        type="savings", balance=Decimal("0.00"), currency="USD",
    )
    session.add(savings)
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Netflix", "monthly", date(2026, 9, 15), amount=Decimal("55.00"),
    ))
    for tx_date in (date(2026, 6, 15), date(2026, 7, 15), date(2026, 8, 15)):
        session.add(_posted_debit(user_id, ws.id, savings.id, "Netflix", "20.00", tx_date, source="sync"))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("75.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_keeps_another_bill_in_the_same_category(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Same Category WS")
    utilities = await _category(session, user_id, ws.id, "Utilities")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Electricity", "monthly", date(2026, 9, 15),
        amount=Decimal("120.00"), category_id=utilities.id,
    ))
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Fiber Internet Co", "60.00", tx_date,
            source="sync", category_id=utilities.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("180.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_keeps_an_uncategorized_bill_of_the_same_amount(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Uncategorized Bill WS")
    utilities = await _category(session, user_id, ws.id, "Utilities")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Electricity", "monthly", date(2026, 9, 15),
        amount=Decimal("120.00"), category_id=utilities.id,
    ))
    for tx_date in (date(2026, 6, 20), date(2026, 7, 20), date(2026, 8, 20)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Fiber Internet Co", "120.00", tx_date, source="sync",
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("240.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_rule_without_fx_rate_keeps_the_detected_bill(session):
    # The rule cannot be scheduled with no rate, so the detected bill of the
    # same name is the only one left to count.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Rule No Rate WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Netflix", "monthly", date(2026, 9, 15),
        amount=Decimal("15.00"), currency="CHF",
    ))
    for tx_date in (date(2026, 6, 15), date(2026, 7, 15), date(2026, 8, 15)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Netflix", "15.00", tx_date, source="sync"))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("15.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_leaves_out_irregular_store_purchases(session):
    # Irregular purchases at one store sit next to the bills #2355 counted
    # twice: the store stays out, and each bill is still counted once.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Irregular Store WS")
    store_purchases, last = irregular_store_purchases(user_id, ws.id, checking.id, start=date(2026, 7, 3))
    session.add_all(store_purchases)
    today = last + timedelta(days=25)
    gym = _manual_recurring(
        user_id, ws.id, checking.id, "Academia", "monthly", date(2026, 12, 28), amount=Decimal("89.90"),
    )
    salary = _manual_recurring(
        user_id, ws.id, checking.id, "Salário", "monthly", date(2027, 1, 5), amount=Decimal("5000.00"),
    )
    salary.type = "credit"
    session.add_all([gym, salary])
    for month in (9, 10, 11):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Academia", "99.90", date(2026, month, 28)))
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Salário", "5000.00", date(2026, month, 5), type="credit",
        ))
        session.add(_posted_debit(user_id, ws.id, checking.id, "Streaming", "39.90", date(2026, month, 22)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False, reference_date=today,
    )

    events = [event for point in forecast.daily_trajectory for event in point.events]
    assert not [event for event in events if "Tok&Stok" in event]
    assert sorted(events) == ["+5000.00 Salário", "-39.90 Streaming", "-89.90 Academia"]
    assert forecast.summary.total_projected_outflow == Decimal("129.80")
    assert forecast.summary.total_projected_inflow == Decimal("5000.00")


# #1622: a bill charged every three weeks has no manual frequency, so it is
# entered as a monthly item at its average (annual / 12) under its own name,
# while the bank names the charges after the company.
async def _three_weekly_bill(session, name):
    user_id, ws, checking = await _forecast_workspace(session, name)
    household = await _category(session, user_id, ws.id, "Household")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Maid Green", "monthly", date(2026, 9, 15),
        amount=Decimal("216.67"), category_id=household.id,
    ))
    return user_id, ws, checking, household


@pytest.mark.asyncio
async def test_cashflow_forecast_three_weekly_bill_with_skipped_visits_is_the_monthly_item(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Skips WS")
    # Two skipped visits stretch the average gap into the monthly band.
    for tx_date in (
        date(2026, 3, 31), date(2026, 5, 12), date(2026, 6, 23),
        date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25),
    ):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("216.67")


@pytest.mark.asyncio
async def test_cashflow_forecast_three_weekly_bill_stays_out_of_the_burn(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Burn WS")
    # Every 21 days: too long for biweekly, too short for monthly, so the
    # detector leaves it and it would land in the daily burn.
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    # Other spending in the same category is still everyday spending.
    for tx_date in (date(2026, 7, 2), date(2026, 8, 10)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Corner Hardware", "45.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("1.00")
    assert forecast.summary.total_projected_discretionary == Decimal("30.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_three_weekly_bill_keeps_an_unrelated_purchase_in_the_burn(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Other Buy WS")
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    # A one-off purchase from the same company, on a visit's date, is not the bill.
    session.add(_posted_debit(
        user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "1000.00", date(2026, 8, 4),
        source="sync", category_id=household.id,
    ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # 1000.00 over the 90-day window; the four visits stay out.
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("11.11")


@pytest.mark.asyncio
async def test_cashflow_forecast_three_weekly_bill_takes_one_merchant_only(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly One Merchant WS")
    # Another merchant on the same beat and amount, in the same category: one
    # of the two is the Maid Green bill, the other stays everyday spending.
    for payee, dates in (
        ("GUZMAN & FRANKLIN SER", (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25))),
        ("Garden Co", (date(2026, 6, 25), date(2026, 7, 16), date(2026, 8, 6), date(2026, 8, 27))),
    ):
        for tx_date in dates:
            session.add(_posted_debit(
                user_id, ws.id, checking.id, payee, "150.00", tx_date,
                source="sync", category_id=household.id,
            ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # 600.00 over the 90-day window.
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("6.67")


@pytest.mark.asyncio
@pytest.mark.parametrize("garden_first", [False, True])
async def test_cashflow_forecast_tied_charge_runs_pair_the_same_way_in_any_row_order(session, garden_first):
    user_id, ws, checking, household = await _three_weekly_bill(
        session, f"Forecast Three Weekly Tie WS {garden_first}"
    )
    # Two merchants on the same beat and amount, neither named like the item:
    # they tie on name and cost. The longer run is the bill whichever row the
    # database hands back first.
    runs = [
        ("GUZMAN & FRANKLIN SER", (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25))),
        ("Garden Co", (date(2026, 7, 16), date(2026, 8, 6), date(2026, 8, 27))),
    ]
    if garden_first:
        runs.reverse()
    for payee, dates in runs:
        for tx_date in dates:
            session.add(_posted_debit(
                user_id, ws.id, checking.id, payee, "150.00", tx_date,
                source="sync", category_id=household.id,
            ))
            await session.flush()
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # Garden Co's 450.00 stays in the burn over the 90-day window.
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("5.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_three_weekly_bill_split_into_lines_stays_out_of_the_burn(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Split WS")
    supplies = await _category(session, user_id, ws.id, "Supplies")
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        charge = _posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", has_category_lines=True,
        )
        session.add(charge)
        await session.flush()
        for position, category, amount in ((0, household, "130.00"), (1, supplies, "20.00")):
            session.add(TransactionCategoryLine(
                id=uuid.uuid4(), workspace_id=ws.id, transaction_id=charge.id,
                category_id=category.id, amount=Decimal(amount), position=position,
            ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_three_weekly_bill_drops_one_detected_pattern_only(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly One Pattern WS")
    for payee, shift in (("GUZMAN & FRANKLIN SER", 0), ("Garden Co", 2)):
        for tx_date in (
            date(2026, 3, 31), date(2026, 5, 12), date(2026, 6, 23),
            date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25),
        ):
            session.add(_posted_debit(
                user_id, ws.id, checking.id, payee, "150.00", tx_date + timedelta(days=shift),
                source="sync", category_id=household.id,
            ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    # Maid Green, plus the one pattern it does not stand for.
    assert forecast.summary.total_projected_outflow == Decimal("366.67")


# Known limit, documented in #2613: a new item with no payments yet, under
# another name than the merchant and costing within 10% a month of that
# merchant's run, is read as that bill. The data alone cannot tell it from
# #1622 (no linked payments, different name, same monthly cost), so the run
# leaves the burn. This test pins that choice; change it only with a signal
# that keeps the #1622 cases above passing.
@pytest.mark.asyncio
async def test_cashflow_forecast_new_item_without_history_takes_a_same_cost_run_known_limit(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Known Limit New Item WS")
    streaming = await _category(session, user_id, ws.id, "Streaming")
    # Starts after the reference date, so it has no payments of its own yet.
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "New Streaming", "monthly", date(2026, 9, 15),
        amount=Decimal("72.00"), category_id=streaming.id,
    ))
    # An unrelated merchant every 21 days: about 72.46 a month.
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "SPOTIFY", "50.00", tx_date,
            source="sync", category_id=streaming.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # The limit: the SPOTIFY run stays out of the burn instead of 2.22/day.
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")
    assert forecast.summary.total_projected_outflow == Decimal("72.00")


_SKIPPED_VISITS = (
    date(2026, 3, 31), date(2026, 5, 12), date(2026, 6, 23),
    date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25),
)


@pytest.mark.asyncio
async def test_cashflow_forecast_lapsed_pattern_does_not_take_the_monthly_item(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Lapsed WS")
    # The item's own name, paid by hand until May: stopped, so not the bill now.
    for tx_date in (date(2026, 3, 6), date(2026, 4, 6), date(2026, 5, 6)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Maid Green", "216.67", tx_date,
            source="sync", category_id=household.id,
        ))
    for tx_date in _SKIPPED_VISITS:
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("216.67")


@pytest.mark.asyncio
async def test_cashflow_forecast_one_merchant_billing_two_items_in_two_categories(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Two Items WS")
    pool = await _category(session, user_id, ws.id, "Pool")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Pool Care", "monthly", date(2026, 9, 15),
        amount=Decimal("433.33"), category_id=pool.id,
    ))
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        for amount, category in (("150.00", household), ("300.00", pool)):
            session.add(_posted_debit(
                user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", amount, tx_date,
                source="sync", category_id=category.id,
            ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_named_charge_run_wins_the_item_over_an_unnamed_pattern(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Named Run WS")
    # A detected monthly pattern under another payee costs the same a month...
    for tx_date in _SKIPPED_VISITS:
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    # ...but the charges carrying the item's own name are its bill.
    for tx_date in (date(2026, 6, 26), date(2026, 7, 17), date(2026, 8, 7), date(2026, 8, 28)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Maid Green", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


async def _ended_three_weekly_bill(session, name):
    user_id, ws, checking = await _forecast_workspace(session, name)
    household = await _category(session, user_id, ws.id, "Household")
    # The item ended in July, but the visits go on.
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Maid Green", "monthly", date(2026, 7, 15),
        amount=Decimal("216.67"), category_id=household.id, end_date=date(2026, 7, 31),
    ))
    return user_id, ws, checking, household


@pytest.mark.asyncio
async def test_cashflow_forecast_ended_item_does_not_drop_the_pattern_that_goes_on(session):
    user_id, ws, checking, household = await _ended_three_weekly_bill(session, "Forecast Ended Item Pattern WS")
    for tx_date in _SKIPPED_VISITS:
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    # The ended item schedules nothing, so the detected visits stay scheduled.
    assert forecast.summary.total_projected_outflow == Decimal("150.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_ended_item_leaves_the_visits_in_the_burn(session):
    user_id, ws, checking, household = await _ended_three_weekly_bill(session, "Forecast Ended Item Burn WS")
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # 600.00 over the 90-day window: nothing else schedules these visits.
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("6.67")


@pytest.mark.asyncio
async def test_cashflow_forecast_item_whose_last_date_moves_past_its_end_keeps_its_visits(session):
    # The item's last date (Saturday Aug 29, also its end) moves to Monday
    # Aug 31, after today: it is still scheduled, so its visits are its bill.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Ended Moved Date WS")
    household = await _category(session, user_id, ws.id, "Household")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Maid Green", "monthly", date(2026, 8, 29),
        start_date=date(2026, 6, 29), amount=Decimal("216.67"), category_id=household.id,
        end_date=date(2026, 8, 29), weekend_adjustment="next_monday",
    ))
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 8, 30),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_ended_item_keeps_its_same_name_pattern_out(session):
    # Ending the item is how a person takes a cancelled bill out of the
    # forecast: the pattern under the item's own name does not come back.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Ended Same Name WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Netflix", "monthly", date(2026, 7, 15),
        amount=Decimal("15.00"), end_date=date(2026, 7, 31),
    ))
    for tx_date in (date(2026, 6, 15), date(2026, 7, 15), date(2026, 8, 15)):
        session.add(_posted_debit(user_id, ws.id, checking.id, "Netflix", "15.00", tx_date, source="sync"))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.summary.total_projected_outflow == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_cancelled_gym_stays_out_of_the_forecast(session):
    # QA of #2613: a gym paid on the 25th from June to November, whose item
    # the person ended on Dec 1 when they cancelled it.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Cancelled Gym WS")
    gym = await _category(session, user_id, ws.id, "Gym")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "Academia Fit", "monthly", date(2026, 12, 25),
        start_date=date(2026, 6, 25), amount=Decimal("100.00"), category_id=gym.id,
        end_date=date(2026, 12, 1),
    ))
    for month in range(6, 12):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Academia Fit", "100.00", date(2026, month, 25),
            category_id=gym.id,
        ))
    await session.commit()

    for horizon in (30, 90):
        forecast = await generate_cashflow_forecast(
            session, ws.id, horizon_days=horizon, include_discretionary_burn=True,
            reference_date=date(2026, 12, 20),
        )
        assert forecast.summary.total_projected_outflow == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_ended_item_payments_stay_out_of_the_burn(session):
    # QA of #2613: the last payment of an item that ended is still the item's,
    # not everyday spending.
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Ended Item Payment WS")
    session.add(_manual_recurring(
        user_id, ws.id, checking.id, "G t2", "monthly", date(2026, 11, 20),
        start_date=date(2026, 10, 20), amount=Decimal("120.00"), end_date=date(2026, 11, 20),
    ))
    session.add(_posted_debit(user_id, ws.id, checking.id, "G t2", "120.00", date(2026, 11, 20)))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 12, 20),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


async def _three_weekly_bill_with_payment(session, name, tx_date, status):
    """The three-weekly bill plus one row linked to its item."""
    user_id, ws, checking, household = await _three_weekly_bill(session, name)
    rule = next(o for o in session.new if isinstance(o, RecurringTransaction))
    session.add(_posted_debit(
        user_id, ws.id, checking.id, "Maid Green", "216.67", tx_date,
        category_id=household.id, status=status, recurring_transaction_id=rule.id,
    ))
    for visit in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", visit,
            source="sync", category_id=household.id,
        ))
    await session.commit()
    return await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )


@pytest.mark.asyncio
async def test_cashflow_forecast_pending_placeholder_does_not_link_the_item(session):
    # A pending placeholder the scheduler made is not a payment: the item can
    # still take the visits paid under the bank's payee.
    forecast = await _three_weekly_bill_with_payment(
        session, "Forecast Pending Placeholder WS", date(2026, 8, 15), "pending",
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("0.00")


@pytest.mark.asyncio
async def test_cashflow_forecast_payment_linked_today_links_the_item(session):
    # The item's own payment, linked today, makes it linked: the other 21-day
    # run on its account and category stays everyday spending.
    forecast = await _three_weekly_bill_with_payment(
        session, "Forecast Linked Today WS", date(2026, 9, 1), "posted",
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("6.67")


@pytest.mark.asyncio
async def test_cashflow_forecast_stopped_named_run_does_not_take_the_monthly_item(session):
    user_id, ws, checking, household = await _three_weekly_bill(session, "Forecast Three Weekly Stopped Run WS")
    # Charges under the item's own name stopped in June: not its bill now.
    for tx_date in (date(2026, 6, 4), date(2026, 6, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Maid Green", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    # The visits that go on under the bank's payee are.
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # Only the stopped 300.00 stays in the 90-day burn.
    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("3.33")


@pytest.mark.asyncio
async def test_cashflow_forecast_item_with_linked_payments_leaves_another_stream_in_the_burn(session):
    user_id, ws, checking = await _forecast_workspace(session, "Forecast Linked Item WS")
    household = await _category(session, user_id, ws.id, "Household")
    rule = _manual_recurring(
        user_id, ws.id, checking.id, "Maid Green", "monthly", date(2026, 9, 15),
        amount=Decimal("216.67"), category_id=household.id,
    )
    session.add(rule)
    # The item's own payments are linked to it...
    for tx_date in (date(2026, 6, 15), date(2026, 7, 15), date(2026, 8, 15)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "Maid Green", "216.67", tx_date,
            category_id=household.id, recurring_transaction_id=rule.id,
        ))
    # ...so visits from another merchant that cost the same a month are another expense.
    for tx_date in (date(2026, 6, 23), date(2026, 7, 14), date(2026, 8, 4), date(2026, 8, 25)):
        session.add(_posted_debit(
            user_id, ws.id, checking.id, "GUZMAN & FRANKLIN SER", "150.00", tx_date,
            source="sync", category_id=household.id,
        ))
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session, ws.id, horizon_days=30, include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    assert forecast.daily_trajectory[1].discretionary_burn == Decimal("6.67")
