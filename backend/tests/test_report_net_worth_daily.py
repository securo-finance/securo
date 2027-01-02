"""A daily net worth year reads the database a fixed number of times.

Issue #866: Reports › Net worth with the daily interval took 7 to 25 seconds
over a year. Every account in another currency and every asset was converted
once per day with a fresh rate lookup (two to six ``fx_rates`` reads each), and
each day's balance was its own SUM column over every row. The report now reads
each currency's rates once and each account's rows once, so the number of
queries does not grow with the days or the holdings, and every point still
matches the single-snapshot read.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import event

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.services.dashboard_service import _account_balance_at, _account_balances_at
from app.services.report_service import _net_worth_at, get_net_worth_report

pytestmark = pytest.mark.asyncio


async def _seed(session, user, workspace, *, assets: int):
    today = app_today()
    user.preferences = {**(user.preferences or {}), "currency_display": "EUR"}
    # Weekday rates only, so weekends fall back to the closest earlier day.
    for quote, rate in (("BRL", Decimal("5.0")), ("EUR", Decimal("0.9"))):
        for days_ago in range(400, -1, -1):
            day = today - timedelta(days=days_ago)
            if day.weekday() < 5:
                session.add(FxRate(
                    base_currency="USD", quote_currency=quote, date=day,
                    rate=rate + Decimal(days_ago % 7) / 100, source="test",
                ))
    connection = BankConnection(
        id=uuid.uuid4(), user_id=user.id, provider="test",
        workspace_id=workspace.id,
        external_id=f"r866-{uuid.uuid4().hex[:8]}", institution_name="R866 bank",
        credentials={}, status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.flush()
    accounts = [
        Account(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="R866 BRL", type="checking",
                balance=Decimal("0"), currency="BRL"),
        Account(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="R866 USD", type="savings",
                balance=Decimal("0"), currency="USD"),
        Account(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="R866 card", type="credit_card",
                balance=Decimal("750"), currency="BRL", connection_id=connection.id,
                credit_limit=Decimal("5000")),
    ]
    session.add_all(accounts)
    ignored_category = Category(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="R866 ignored", icon="x", color="#000000", is_ignored=True,
    )
    session.add(ignored_category)
    await session.flush()

    def row(account, days_ago, amount, **fields):
        return Transaction(**{
            "id": uuid.uuid4(), "user_id": user.id, "workspace_id": workspace.id,
            "account_id": account.id, "description": "R866",
            "amount": Decimal(amount), "currency": account.currency,
            "type": "debit", "date": today - timedelta(days=days_ago),
            "source": "manual", "status": "posted",
            "created_at": datetime.now(timezone.utc), **fields,
        })

    for i, account in enumerate(accounts):
        for days_ago in range(390, -1, -9):
            session.add(row(
                account, days_ago, 100 + i * 10 + days_ago % 13,
                type="credit" if days_ago % 2 else "debit",
            ))
        # One row for each filter, each with its own amount, so a balance that
        # lets one in is off by a figure no other row can hide.
        session.add_all([
            row(account, 40, 1000, status="pending"),
            row(account, 27, 20000, is_ignored=True),
            row(account, 33, 300000, category_id=ignored_category.id),
        ])
    # A purchase in four installments on the connected card, whose balance
    # holds all of them from the day of the purchase.
    session.add_all(
        row(
            accounts[2], days_ago, 60, source="sync",
            installment_number=number, total_installments=4,
            installment_purchase_date=today - timedelta(days=75),
        )
        for number, days_ago in enumerate((75, 45, 15, -15), start=1)
    )
    for i in range(assets):
        asset = Asset(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
            name=f"R866 asset {i}", type="investment",
            currency=("BRL", "USD", "EUR")[i % 3],
            purchase_date=today - timedelta(days=500), purchase_price=Decimal("1000"),
            sell_date=today - timedelta(days=60) if i == 1 else None,
            sell_price=Decimal("1200") if i == 1 else None,
            # The sync archives a holding the bank stops sending and dates its
            # sale: it stays in the days before that.
            is_archived=i == 1,
        )
        session.add(asset)
        await session.flush()
        for days_ago in range(420, -1, -5):
            session.add(AssetValue(
                asset_id=asset.id, workspace_id=workspace.id,
                amount=Decimal(1000 + i + days_ago % 17),
                date=today - timedelta(days=days_ago), source="manual",
            ))
    await session.commit()
    return accounts


async def _count_queries(session, call):
    statements: list[str] = []
    connection = await session.connection()

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        result = await call()
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)
    return result, len(statements)


async def test_a_daily_year_reads_a_fixed_number_of_queries(
    session, test_user, test_workspace,
):
    await _seed(session, test_user, test_workspace, assets=3)

    async def report(months):
        return await get_net_worth_report(
            session, test_workspace.id, test_user.id, months=months, interval="daily",
        )

    short, short_queries = await _count_queries(session, lambda: report(3))
    year, year_queries = await _count_queries(session, lambda: report(12))

    assert len(year.trend) > 360
    # One conversion per account and asset per day used to read fx_rates each
    # time: thousands of queries for this year, growing with every day.
    assert year_queries == short_queries
    assert year_queries < 30, year_queries
    assert len(short.trend) < len(year.trend)


async def test_more_holdings_do_not_add_queries(session, test_user, test_workspace):
    await _seed(session, test_user, test_workspace, assets=2)

    async def report():
        return await get_net_worth_report(
            session, test_workspace.id, test_user.id, months=12, interval="daily",
        )

    _, few = await _count_queries(session, report)
    for i in range(6):
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name=f"R866 extra {i}", type="investment", currency="USD",
            purchase_date=app_today() - timedelta(days=300),
            purchase_price=Decimal("500"),
        )
        session.add(asset)
    await session.commit()
    _, many = await _count_queries(session, report)

    assert many == few


async def test_every_daily_point_matches_the_single_snapshot(
    session, test_user, test_workspace,
):
    """The shared rate book, balances and asset series give each day exactly
    the snapshot computed on its own, with its own reads."""
    await _seed(session, test_user, test_workspace, assets=3)
    today = app_today()

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=12, interval="daily",
    )

    for point in report.trend[::23] + report.trend[-3:]:
        cutoff = datetime.strptime(point.date, "%Y-%m-%d").date()
        alone = await _net_worth_at(session, test_workspace.id, cutoff, "EUR")
        assert point.value == alone.value, cutoff
        assert point.breakdowns == alone.breakdowns, cutoff
        assert [(c.key, c.value) for c in point.composition] == [
            (c.key, c.value) for c in alone.composition
        ], cutoff
    assert report.trend[-1].date == today.isoformat()
    assert any(c.group == "assets" for c in report.trend[-1].composition)


async def test_running_balances_match_the_single_account_read(
    session, test_user, test_workspace,
):
    accounts = await _seed(session, test_user, test_workspace, assets=0)
    today = app_today()
    cutoffs = [today - timedelta(days=d) for d in range(400, -3, -1)]
    cutoffs.append(today + timedelta(days=5))

    batched = await _account_balances_at(session, accounts, cutoffs)

    for account in accounts:
        for cutoff in cutoffs[::17] + cutoffs[-6:]:
            expected = await _account_balance_at(session, account, cutoff)
            assert batched[(account.id, cutoff)] == pytest.approx(expected, abs=1e-9), (
                account.name, cutoff,
            )


async def test_rows_that_do_not_count_stay_out_of_the_running_balances(
    session, test_user, test_workspace,
):
    """Absolute figures, so a filter lost from both reads is still caught."""
    accounts = await _seed(session, test_user, test_workspace, assets=0)
    today = app_today()
    before, after = today - timedelta(days=41), today - timedelta(days=26)

    balances = await _account_balances_at(session, accounts, [before, after])
    with_pending = await _account_balances_at(
        session, accounts, [before, after], include_pending=True,
    )

    for i, account in enumerate(accounts):
        # The only posted rows in between: days 39 and 30.
        counted = Decimal(0)
        for days_ago in (39, 30):
            amount = 100 + i * 10 + days_ago % 13
            counted += amount if days_ago % 2 else -amount
        moved = balances[(account.id, after)] - balances[(account.id, before)]
        assert moved == pytest.approx(float(counted), abs=1e-9), account.name
        moved = with_pending[(account.id, after)] - with_pending[(account.id, before)]
        assert moved == pytest.approx(float(counted) - 1000, abs=1e-9), account.name


async def test_an_archived_holding_stays_in_the_days_it_was_held(
    session, test_user, test_workspace,
):
    await _seed(session, test_user, test_workspace, assets=3)
    sold_on = app_today() - timedelta(days=60)

    report = await get_net_worth_report(
        session, test_workspace.id, test_user.id, months=12, interval="daily",
    )

    held = [
        point.date for point in report.trend
        if any(item.label == "R866 asset 1" for item in point.composition)
    ]
    assert held[0] == report.trend[0].date
    assert held[-1] == (sold_on - timedelta(days=1)).isoformat()

