import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.forecast import CadenceEnum, FlowDirectionEnum, SubscriptionStatusEnum
from app.services.recurring_detector_service import (
    calculate_cadence,
    compute_next_occurrence,
    detect_recurring_patterns,
    is_likely_subscription,
    merchant_key,
    normalize_merchant_name,
)


def test_normalize_merchant_name():
    assert normalize_merchant_name("POS DEBIT NETFLIX.COM 12/24 CA USA") == "NETFLIX.COM"
    assert normalize_merchant_name("ACH DEBIT SPOTIFY USA #987654") == "SPOTIFY USA"
    assert normalize_merchant_name("SQ *COFFEE SHOP 2026-08-01") == "COFFEE SHOP"
    assert normalize_merchant_name("DIRECT DEBIT GYM MEMBERSHIP") == "GYM MEMBERSHIP"
    assert normalize_merchant_name("AMZN MKTP US*1A2B3C4D") != ""
    assert normalize_merchant_name(None) == "Unknown"
    assert normalize_merchant_name("") == "Unknown"


def test_normalize_merchant_name_keeps_words_apart_around_an_asterisk():
    # Banks glue the processor to the merchant; the merchant must stay a word.
    assert normalize_merchant_name("EBN*SPOTIFY") == "EBN SPOTIFY"
    assert normalize_merchant_name("EBN *SPOTIFY") == "EBN SPOTIFY"
    assert normalize_merchant_name("IFD*RESTAURANTE BOM") == "IFD RESTAURANTE BOM"
    assert normalize_merchant_name("STORE#1234ABC") == "STORE"


def test_merchant_key_ignores_the_space_left_by_a_removed_asterisk():
    # The space keeps words apart in the name; it must not change the group.
    assert normalize_merchant_name("ACME*US") == "ACME US"
    assert merchant_key("ACME*US") == merchant_key("ACMEUS") == "acmeus"
    assert normalize_merchant_name("ACME CA*") == "ACME"
    assert merchant_key("ACME CA*") == merchant_key("ACME CA") == "acme"



def test_calculate_cadence():
    assert calculate_cadence(7.1)[0] == CadenceEnum.WEEKLY
    assert calculate_cadence(14.2)[0] == CadenceEnum.BI_WEEKLY
    assert calculate_cadence(30.1)[0] == CadenceEnum.MONTHLY
    assert calculate_cadence(91.0)[0] == CadenceEnum.QUARTERLY
    assert calculate_cadence(182.0)[0] == CadenceEnum.SEMI_ANNUAL
    assert calculate_cadence(365.0)[0] == CadenceEnum.ANNUAL
    assert calculate_cadence(45.0)[0] == CadenceEnum.IRREGULAR


def test_is_likely_subscription():
    assert is_likely_subscription("Netflix", FlowDirectionEnum.OUTFLOW) is True
    assert is_likely_subscription("Spotify Premium", FlowDirectionEnum.OUTFLOW) is True
    assert is_likely_subscription("Amazon Prime", FlowDirectionEnum.OUTFLOW) is True
    assert is_likely_subscription("Employer Salary", FlowDirectionEnum.INFLOW) is False
    assert is_likely_subscription("Planet Fitness Gym", FlowDirectionEnum.OUTFLOW) is True


def test_compute_next_occurrence():
    base = date(2026, 1, 15)
    assert compute_next_occurrence(base, CadenceEnum.WEEKLY, 7.0) == date(2026, 1, 22)
    assert compute_next_occurrence(base, CadenceEnum.BI_WEEKLY, 14.0) == date(2026, 1, 29)
    assert compute_next_occurrence(base, CadenceEnum.MONTHLY, 30.0) == date(2026, 2, 15)
    assert compute_next_occurrence(base, CadenceEnum.ANNUAL, 365.0) == date(2027, 1, 15)


def test_compute_next_occurrence_preserves_month_end_anchor():
    february = compute_next_occurrence(
        date(2026, 1, 31), CadenceEnum.MONTHLY, 30.0, anchor_day=31
    )
    march = compute_next_occurrence(
        february, CadenceEnum.MONTHLY, 30.0, anchor_day=31
    )
    assert february == date(2026, 2, 28)
    assert march == date(2026, 3, 31)


@pytest.mark.asyncio
async def test_detect_recurring_patterns_empty(session):
    ws_id = uuid.uuid4()
    res = await detect_recurring_patterns(session, ws_id)
    assert res.total_detected == 0
    assert res.active_subscriptions_count == 0
    assert res.items == []


@pytest.mark.asyncio
async def test_detect_recurring_patterns_skips_transactions_without_merchant_identity(session):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="No Merchant Workspace", default_currency="USD")
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add_all([ws, account])
    await session.flush()

    for tx_date in (date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)):
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=user_id,
                workspace_id=ws.id,
                account_id=account.id,
                description="",
                payee=None,
                amount=Decimal("10.00"),
                amount_primary=Decimal("10.00"),
                currency="USD",
                date=tx_date,
                effective_date=tx_date,
                type="debit",
                source="manual",
                status="posted",
            )
        )
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, min_occurrences=2, reference_date=date(2026, 8, 1)
    )
    assert result.items == []


@pytest.mark.asyncio
async def test_detect_monthly_subscription_pattern(session):
    # Setup test workspace, account, and monthly transactions
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="Forecast Test Workspace", default_currency="USD")
    session.add(ws)
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Checking",
        type="checking",
        balance=Decimal("5000.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()


    ref_date = date(2026, 8, 1)

    # Insert 4 monthly Netflix charges
    for i in range(4):
        tx_date = date(2026, 4 + i, 15)
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            account_id=acc.id,
            description="Netflix Subscription",
            payee="Netflix",
            amount=Decimal("19.99"),
            amount_primary=Decimal("19.99"),
            currency="USD",
            date=tx_date,
            effective_date=tx_date,
            type="debit",
            source="manual",
            status="posted",
        )
        session.add(tx)

    # Insert 4 bi-weekly payroll deposits
    for i in range(4):
        tx_date = date(2026, 6, 1) + timedelta(days=i * 14)
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            workspace_id=ws.id,
            account_id=acc.id,
            description="TechCorp Payroll Deposit",
            payee="TechCorp Inc",
            amount=Decimal("3500.00"),
            amount_primary=Decimal("3500.00"),
            currency="USD",
            date=tx_date,
            effective_date=tx_date,
            type="credit",
            source="manual",
            status="posted",
        )
        session.add(tx)

    await session.commit()

    res = await detect_recurring_patterns(
        session, ws.id, min_occurrences=3, lookback_days=180, reference_date=ref_date
    )


    assert res.total_detected >= 2
    # Verify Netflix
    netflix_item = next((item for item in res.items if "netflix" in item.normalized_key.lower()), None)
    assert netflix_item is not None
    assert netflix_item.cadence == CadenceEnum.MONTHLY
    assert netflix_item.direction == FlowDirectionEnum.OUTFLOW
    assert netflix_item.average_amount == Decimal("19.99")
    assert netflix_item.is_subscription is True
    assert netflix_item.confidence_score >= 0.70
    assert netflix_item.status == SubscriptionStatusEnum.ACTIVE

    # Verify Payroll
    payroll_item = next((item for item in res.items if "techcorp" in item.normalized_key.lower()), None)
    assert payroll_item is not None
    assert payroll_item.cadence == CadenceEnum.BI_WEEKLY
    assert payroll_item.direction == FlowDirectionEnum.INFLOW
    assert payroll_item.average_amount == Decimal("3500.00")


async def _detector_workspace(session, name):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name=name, default_currency="USD")
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="USD",
    )
    session.add_all([ws, account])
    await session.flush()
    return user_id, ws, account


def _posted_tx(user_id, workspace_id, account_id, payee, amount, tx_date, **kwargs):
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        description=kwargs.pop("description", payee),
        payee=payee,
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency="USD",
        date=tx_date,
        effective_date=tx_date,
        type=kwargs.pop("type", "debit"),
        source=kwargs.pop("source", "manual"),
        status="posted",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_detector_ignores_opening_balances(session):
    user_id, ws, _ = await _detector_workspace(session, "Opening Balances WS")
    # One opening balance per account, created a month apart.
    for tx_date in (date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)):
        account = Account(
            id=uuid.uuid4(), user_id=user_id, workspace_id=ws.id, name=f"Acc {tx_date}",
            type="checking", balance=Decimal("500.00"), currency="USD",
        )
        session.add(account)
        await session.flush()
        session.add(_posted_tx(
            user_id, ws.id, account.id, None, "500.00", tx_date,
            description="Opening balance", type="credit", source="opening_balance",
        ))
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, min_occurrences=2, reference_date=date(2026, 7, 15)
    )
    assert result.items == []


@pytest.mark.asyncio
async def test_detector_ignores_rows_marked_ignored(session):
    user_id, ws, account = await _detector_workspace(session, "Ignored Rows WS")
    for tx_date in (date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)):
        session.add(_posted_tx(
            user_id, ws.id, account.id, "Netflix", "15.99", tx_date, is_ignored=True,
        ))
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, min_occurrences=2, reference_date=date(2026, 7, 15)
    )
    assert result.items == []


@pytest.mark.asyncio
async def test_detector_needs_more_than_two_charges_for_a_weekly_pattern(session):
    user_id, ws, account = await _detector_workspace(session, "Two One-Offs WS")
    for tx_date in (date(2026, 7, 1), date(2026, 7, 8)):
        session.add(_posted_tx(user_id, ws.id, account.id, "Hardware Store", "42.00", tx_date))
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, min_occurrences=2, reference_date=date(2026, 7, 10)
    )
    assert result.items == []


def test_merchant_key_ignores_spacing_and_punctuation():
    # Banks print the same merchant with or without spaces and dots around
    # the separators, e.g. "EBN*SPOTIFY" one month and "EBN   *SPOTIFY" the next.
    assert merchant_key("EBN*SPOTIFY") == merchant_key("EBN         *SPOTIFY")
    assert merchant_key("Apple.Com/Bill") == merchant_key("Applecombill") == merchant_key("Apple.Com/Bill.")
    assert merchant_key("Netflix") != merchant_key("Spotify")


def test_merchant_key_keeps_emoji_and_symbols_apart():
    # An emoji is how someone told two places apart, not punctuation.
    assert merchant_key("Café ☕") != merchant_key("Café 🍕")
    assert merchant_key("Café ☕") == merchant_key("Café  ☕")
    # The emoji's presentation selector is not part of the merchant.
    assert merchant_key("Café ☕️") == merchant_key("Café ☕")
    assert merchant_key("☕") != merchant_key("🍕")
    # A skin tone is part of the emoji, not a separator.
    assert merchant_key("👍🏽") != merchant_key("👍🏿")
    assert merchant_key("Bar 👍🏽") != merchant_key("Bar 👍🏿")
    # Other modifier symbols stay punctuation.
    assert merchant_key("Apple´s") == merchant_key("Apples")


@pytest.mark.asyncio
async def test_detector_keeps_merchants_told_apart_by_an_emoji(session):
    user_id, ws, account = await _detector_workspace(session, "Emoji WS")
    for month in range(5, 12):
        session.add(_posted_tx(
            user_id, ws.id, account.id, None, "15.00", date(2026, month, 10),
            description="Café ☕",
        ))
        session.add(_posted_tx(
            user_id, ws.id, account.id, None, "70.00", date(2026, month, 18),
            description="Café 🍕",
        ))
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, min_occurrences=3, reference_date=date(2026, 12, 1)
    )

    by_amount = sorted(result.items, key=lambda item: item.average_amount)
    assert [item.average_amount for item in by_amount] == [Decimal("15.00"), Decimal("70.00")]
    assert all(item.cadence == CadenceEnum.MONTHLY for item in by_amount)
    assert all(item.occurrence_count == 7 for item in by_amount)


@pytest.mark.asyncio
async def test_detector_groups_a_merchant_printed_two_ways(session):
    user_id, ws, account = await _detector_workspace(session, "Spacing WS")
    spellings = ["EBN*SPOTIFY", "EBN         *SPOTIFY"]
    for i in range(6):
        session.add(_posted_tx(
            user_id, ws.id, account.id, None, "40.90", date(2026, 1 + i, 17),
            description=spellings[i % 2],
        ))
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, min_occurrences=3, reference_date=date(2026, 7, 1)
    )
    assert len(result.items) == 1
    item = result.items[0]
    assert item.cadence == CadenceEnum.MONTHLY
    assert item.occurrence_count == 6


@pytest.mark.asyncio
async def test_detector_expected_amount_ignores_a_one_off_bonus(session):
    # #2355: the third payday carries a bonus of 0.8X; the mean would be 1.27X.
    user_id, ws, account = await _detector_workspace(session, "Bonus Month WS")
    for tx_date, amount in (
        (date(2026, 6, 25), "1000.00"),
        (date(2026, 7, 25), "1000.00"),
        (date(2026, 8, 25), "1800.00"),
    ):
        session.add(_posted_tx(user_id, ws.id, account.id, "Acme Payroll", amount, tx_date, type="credit"))
    await session.commit()

    result = await detect_recurring_patterns(session, ws.id, reference_date=date(2026, 9, 1))

    [item] = result.items
    assert item.average_amount == Decimal("1000.00")


# Fifteen unrelated purchases at one store, 64 to 590, on irregular days (two
# of them on the same day) within the forecast's 180-day lookback: the median (401.20) sits above the mean (349.11), so the spread measured around
# the median looked steadier than it is and pushed the series past the cut.
_IRREGULAR_STORE_GAPS = (4, 27, 11, 3, 27, 11, 0, 4, 9, 13, 3, 6, 27, 0)
_IRREGULAR_STORE_AMOUNTS = (
    "489.90", "412.90", "64.00", "529.50", "590.00", "78.30", "455.10", "401.20",
    "120.00", "361.74", "298.40", "520.00", "95.60", "447.80", "372.15",
)


def irregular_store_purchases(user_id, workspace_id, account_id, payee="Tok&Stok", start=date(2026, 5, 4)):
    """The purchases of the irregular store series, and the day of the last one."""
    tx_date, txs = start, []
    for gap, amount in zip((0, *_IRREGULAR_STORE_GAPS), _IRREGULAR_STORE_AMOUNTS, strict=True):
        tx_date += timedelta(days=gap)
        txs.append(_posted_tx(user_id, workspace_id, account_id, payee, amount, tx_date))
    return txs, tx_date


@pytest.mark.asyncio
async def test_detector_leaves_out_irregular_purchases_at_one_store(session):
    user_id, ws, account = await _detector_workspace(session, "Irregular Store WS")
    txs, last = irregular_store_purchases(user_id, ws.id, account.id)
    session.add_all(txs)
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, lookback_days=180, reference_date=last + timedelta(days=25),
    )

    assert result.items == []


@pytest.mark.asyncio
async def test_detector_keeps_a_steady_amount_on_the_irregular_store_days(session):
    # The same days at one price: the amounts, not the days, keep the store out.
    user_id, ws, account = await _detector_workspace(session, "Irregular Store Steady WS")
    txs, last = irregular_store_purchases(user_id, ws.id, account.id)
    for tx in txs:
        tx.amount = tx.amount_primary = Decimal("361.74")
    session.add_all(txs)
    await session.commit()

    result = await detect_recurring_patterns(
        session, ws.id, lookback_days=180, reference_date=last + timedelta(days=25),
    )

    [item] = result.items
    assert item.cadence == CadenceEnum.BI_WEEKLY
    assert item.status == SubscriptionStatusEnum.PENDING
