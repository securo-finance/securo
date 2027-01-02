"""Forecast participation regressions for accounts flagged out of rollups.

These tests describe the corrected public contract: the cash-flow forecast
treats a flagged account's money as invisible before balances, manual rules,
detected patterns and discretionary burn are derived. They are expected to
fail (assertion level) against the integrated pre-correction candidate.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

import mcp_server.tools  # noqa: F401 -- register the real tool handlers
from app.models.account import Account
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.services.cashflow_forecast_service import generate_cashflow_forecast
from app.services.recurring_detector_service import detect_recurring_patterns
from mcp_server.auth import CallContext
from mcp_server.registry import call_tool


def _opening(user_id, workspace_id, account, amount, tx_type, day, currency="USD"):
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        description="Opening balance",
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency=currency,
        date=day,
        effective_date=day,
        type=tx_type,
        source="opening_balance",
        status="posted",
    )


def _account(user_id, workspace, name, account_type="checking", flagged=False, group=None):
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace.id,
        name=name,
        type=account_type,
        balance=Decimal("0.00"),
        currency="USD",
        exclude_from_reports=flagged,
        shared_balance_group=group,
    )
    return account


def _rule(user_id, workspace, account, description, amount, next_occurrence, currency="USD"):
    return RecurringTransaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace.id,
        account_id=account.id if account is not None else None,
        description=description,
        amount=Decimal(amount),
        currency=currency,
        type="debit",
        frequency="monthly",
        start_date=next_occurrence,
        next_occurrence=next_occurrence,
        is_active=True,
    )


def _debit(user_id, workspace, account, description, amount, day):
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace.id,
        account_id=account.id,
        description=description,
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency="USD",
        date=day,
        effective_date=day,
        type="debit",
        source="manual",
        status="posted",
    )


@pytest.mark.asyncio
async def test_flagged_balance_not_starting_cash_and_flagged_card_not_shared_slot(session):
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast flagged liquidity", default_currency="USD")
    session.add(workspace)
    await session.flush()

    included_checking = _account(user_id, workspace, "B Included Checking")
    flagged_checking = _account(user_id, workspace, "A Flagged Checking", flagged=True)
    # The flagged card sorts first: an unfiltered pass claims the shared line
    # and hides the included sibling's debt.
    flagged_card = _account(user_id, workspace, "A Flagged Card", "credit_card", True, "shared-line")
    included_card = _account(user_id, workspace, "B Included Card", "credit_card", False, "shared-line")
    session.add_all([included_checking, flagged_checking, flagged_card, included_card])
    await session.flush()
    session.add_all(
        [
            _opening(user_id, workspace.id, included_checking, "100.25", "credit", date(2026, 8, 1)),
            _opening(user_id, workspace.id, flagged_checking, "900.50", "credit", date(2026, 8, 1)),
            _opening(user_id, workspace.id, flagged_card, "900.00", "debit", date(2026, 8, 1)),
            _opening(user_id, workspace.id, included_card, "300.00", "debit", date(2026, 8, 1)),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=10,
        include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    # RED against pre-correction: (1000.75, -900.00).
    assert (
        forecast.summary.starting_liquid_balance,
        forecast.summary.credit_card_balance,
    ) == (Decimal("100.25"), Decimal("-300.00"))

    # Positive control: unflagging restores both balances; the shared line is
    # still counted once (the first card by name).
    flagged_checking.exclude_from_reports = False
    flagged_card.exclude_from_reports = False
    await session.commit()
    restored = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=10,
        include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )
    assert restored.summary.starting_liquid_balance == Decimal("1000.75")
    assert restored.summary.credit_card_balance == Decimal("-900.00")


@pytest.mark.asyncio
async def test_flagged_manual_not_scheduled_and_accountless_kept(session):
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast flagged manual", default_currency="USD")
    session.add(workspace)
    await session.flush()
    checking = _account(user_id, workspace, "Included Checking")
    flagged = _account(user_id, workspace, "Flagged Checking", flagged=True)
    session.add_all([checking, flagged])
    await session.flush()
    session.add(_opening(user_id, workspace.id, checking, "5000.00", "credit", date(2026, 8, 1)))
    session.add_all(
        [
            _rule(user_id, workspace, checking, "Included Rent", "100.00", date(2026, 9, 6)),
            _rule(user_id, workspace, flagged, "Flagged Gym", "500.00", date(2026, 9, 5)),
            _rule(user_id, workspace, None, "Accountless Insurance", "200.00", date(2026, 9, 7)),
            # A flagged rule whose currency has no stored rate must not even
            # reach the missing-rate report.
            _rule(user_id, workspace, flagged, "Flagged Zurich", "300.00", date(2026, 9, 8), "CHF"),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=30,
        include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )

    by_day = {point.date: point for point in forecast.daily_trajectory}
    # RED against pre-correction: (800.00, 500.00, 100.00, 200.00, ['CHF']).
    assert (
        forecast.summary.total_projected_outflow,
        by_day[date(2026, 9, 5)].recurring_outflow,
        by_day[date(2026, 9, 6)].recurring_outflow,
        by_day[date(2026, 9, 7)].recurring_outflow,
        forecast.summary.unconverted_currencies,
    ) == (Decimal("300.00"), Decimal("0.00"), Decimal("100.00"), Decimal("200.00"), [])

    # Positive control: unflagging restores the flagged rule and its warning.
    flagged.exclude_from_reports = False
    await session.commit()
    restored = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=30,
        include_discretionary_burn=False,
        reference_date=date(2026, 9, 1),
    )
    assert restored.summary.total_projected_outflow == Decimal("800.00")
    assert restored.summary.unconverted_currencies == ["CHF"]


@pytest.mark.asyncio
async def test_mixed_merchant_not_a_pattern_before_clustering(session):
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast mixed merchant", default_currency="USD")
    session.add(workspace)
    await session.flush()
    checking = _account(user_id, workspace, "Included Checking")
    flagged = _account(user_id, workspace, "Flagged Checking", flagged=True)
    session.add_all([checking, flagged])
    await session.flush()
    session.add(_opening(user_id, workspace.id, checking, "5000.00", "credit", date(2026, 8, 1)))
    session.add_all(
        [
            _debit(user_id, workspace, checking, "Streamly", "30.00", date(2026, 4, 10)),
            _debit(user_id, workspace, checking, "Streamly", "30.00", date(2026, 5, 11)),
            _debit(user_id, workspace, flagged, "Streamly", "300.00", date(2026, 6, 10)),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=60,
        include_discretionary_burn=False,
        reference_date=date(2026, 7, 15),
    )

    events = [event for point in forecast.daily_trajectory for event in point.events]
    # Without the flagged June charge, the remaining pattern is stale.
    assert (
        [event for event in events if "Streamly" in event],
        forecast.summary.total_projected_outflow,
    ) == ([], Decimal("0.00"))

    # The standalone detector keeps its current visible behavior: the mixed
    # cluster is still reported there (the forecast opts into filtering).
    detected = await detect_recurring_patterns(
        session,
        workspace.id,
        min_occurrences=2,
        lookback_days=180,
        reference_date=date(2026, 7, 15),
    )
    streamly = next(item for item in detected.items if item.normalized_key.lower() == "streamly")
    # The detector reports the median, even when one charge is an outlier.
    assert (streamly.occurrence_count, streamly.average_amount) == (3, Decimal("30.00"))


@pytest.mark.asyncio
async def test_all_included_observations_still_qualify_at_own_amount(session):
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast included merchant", default_currency="USD")
    session.add(workspace)
    await session.flush()
    checking = _account(user_id, workspace, "Included Checking")
    session.add(checking)
    await session.flush()
    session.add(_opening(user_id, workspace.id, checking, "5000.00", "credit", date(2026, 8, 1)))
    session.add_all(
        [
            _debit(user_id, workspace, checking, "Streamly", "30.00", date(2026, 4, 10)),
            _debit(user_id, workspace, checking, "Streamly", "30.00", date(2026, 5, 11)),
            _debit(user_id, workspace, checking, "Streamly", "30.00", date(2026, 6, 10)),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=60,
        include_discretionary_burn=False,
        reference_date=date(2026, 7, 15),
    )

    events = [event for point in forecast.daily_trajectory for event in point.events]
    assert [event for event in events if "Streamly" in event] == [
        "-30.00 Streamly",
        "-30.00 Streamly",
    ]
    assert forecast.summary.total_projected_outflow == Decimal("60.00")


@pytest.mark.asyncio
async def test_recent_included_observation_last_does_not_join_flagged_history(session):
    """The latest row is the included one, so a post-filter by last account fails.

    One flagged observation first and one recent included observation last
    make a quarterly pair (minimum two) before filtering. The sole eligible
    observation must not form a forecast pattern after the flag is applied.
    """
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast last-row mixed", default_currency="USD")
    session.add(workspace)
    await session.flush()
    checking = _account(user_id, workspace, "Included Checking")
    flagged = _account(user_id, workspace, "Flagged Checking", flagged=True)
    session.add_all([checking, flagged])
    await session.flush()
    session.add(_opening(user_id, workspace.id, checking, "5000.00", "credit", date(2026, 8, 1)))
    session.add_all(
        [
            _debit(user_id, workspace, flagged, "Streamly", "400.00", date(2026, 4, 5)),
            _debit(user_id, workspace, checking, "Streamly", "100.00", date(2026, 7, 5)),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=90,
        include_discretionary_burn=False,
        reference_date=date(2026, 7, 15),
    )

    events = [event for point in forecast.daily_trajectory for event in point.events]
    assert ([event for event in events if "Streamly" in event], forecast.summary.total_projected_outflow) == (
        [],
        Decimal("0.00"),
    )

    # Standalone detection keeps the mixed view: two observations, quarterly,
    # and the last transaction's account is the included one.
    detected = await detect_recurring_patterns(
        session,
        workspace.id,
        min_occurrences=2,
        lookback_days=180,
        reference_date=date(2026, 7, 15),
    )
    streamly = next(item for item in detected.items if item.normalized_key.lower() == "streamly")
    assert (streamly.occurrence_count, streamly.average_amount, streamly.account_id) == (
        2,
        Decimal("250.00"),
        checking.id,
    )


@pytest.mark.asyncio
async def test_two_recent_included_observations_still_form_a_pattern(session):
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast two included", default_currency="USD")
    session.add(workspace)
    await session.flush()
    checking = _account(user_id, workspace, "Included Checking")
    session.add(checking)
    await session.flush()
    session.add(_opening(user_id, workspace.id, checking, "5000.00", "credit", date(2026, 8, 1)))
    session.add_all(
        [
            _debit(user_id, workspace, checking, "Streamly", "100.00", date(2026, 4, 5)),
            _debit(user_id, workspace, checking, "Streamly", "100.00", date(2026, 7, 5)),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=90,
        include_discretionary_burn=False,
        reference_date=date(2026, 7, 15),
    )

    events = [event for point in forecast.daily_trajectory for event in point.events]
    assert [event for event in events if "Streamly" in event] == ["-100.00 Streamly"]
    assert forecast.summary.total_projected_outflow == Decimal("100.00")


@pytest.mark.asyncio
async def test_flagged_history_not_burn(session):
    user_id = uuid.uuid4()
    workspace = Workspace(id=uuid.uuid4(), name="Forecast flagged burn", default_currency="USD")
    session.add(workspace)
    await session.flush()
    checking = _account(user_id, workspace, "Included Checking")
    flagged = _account(user_id, workspace, "Flagged Checking", flagged=True)
    session.add_all([checking, flagged])
    await session.flush()
    session.add(_opening(user_id, workspace.id, checking, "5000.00", "credit", date(2026, 8, 1)))
    session.add_all(
        [
            _debit(user_id, workspace, checking, "Coffee Shop", "30.00", date(2026, 8, 20)),
            _debit(user_id, workspace, flagged, "Coffee Shop", "300.00", date(2026, 8, 20)),
        ]
    )
    await session.commit()

    forecast = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=3,
        include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )

    # RED against pre-correction: (3.67, 11.01).
    assert (
        forecast.daily_trajectory[1].discretionary_burn,
        forecast.summary.total_projected_discretionary,
    ) == (Decimal("0.33"), Decimal("0.99"))

    # Positive control: the included line still burns when the flag lifts.
    flagged.exclude_from_reports = False
    await session.commit()
    restored = await generate_cashflow_forecast(
        session,
        workspace.id,
        horizon_days=3,
        include_discretionary_burn=True,
        reference_date=date(2026, 9, 1),
    )
    assert restored.daily_trajectory[1].discretionary_burn == Decimal("3.67")
    assert restored.summary.total_projected_discretionary == Decimal("11.01")


@pytest.mark.asyncio
async def test_forecast_public_consumers_share_starting_liquidity(
    client, auth_headers, session, test_user, test_workspace
):
    """HTTP and the registered MCP tool must read the same implicit rollup."""
    included = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Included Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    flagged = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Flagged Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="BRL",
        exclude_from_reports=True,
    )
    session.add_all([included, flagged])
    await session.flush()
    for account, amount in ((included, "100.25"), (flagged, "900.50")):
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=account.id,
                description="Opening balance",
                amount=Decimal(amount),
                amount_primary=Decimal(amount),
                currency="BRL",
                date=date(2026, 8, 1),
                effective_date=date(2026, 8, 1),
                type="credit",
                source="opening_balance",
                status="posted",
            )
        )
    await session.commit()

    response = await client.get("/api/forecast/cashflow", headers=auth_headers, params={"horizon_days": 10})
    assert response.status_code == 200, response.text
    assert Decimal(str(response.json()["summary"]["starting_liquid_balance"])) == Decimal("100.25")

    result = await call_tool(
        session,
        CallContext(user_id=test_user.id, workspace_id=test_workspace.id),
        "get_cashflow_forecast",
        {"horizon_days": 10},
    )
    assert Decimal(str(result["summary"]["starting_liquid_balance"])) == Decimal("100.25")
    # The flag itself is still visible to the accounts list.
    rows = (await session.execute(select(Account.id, Account.exclude_from_reports))).all()
    assert dict(rows)[flagged.id] is True
