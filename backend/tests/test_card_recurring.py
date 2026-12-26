import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.forecast import CardRecurringKindEnum
from app.services.card_recurring_service import amount_bands, brand_key, detect_card_recurring


def test_brand_key_drops_acquirer_prefixes_domains_and_installments():
    assert brand_key("NETFLIX.COM") == brand_key("NETFLIX ENTRETENIMENTO") == "netflix"
    assert brand_key("EBN*SPOTIFY") == brand_key("EBN         *SPOTIFY") == "spotify"
    assert brand_key("DL     *UBER*RIDES") == brand_key("DL*UberRides") == "uber"
    assert brand_key("MP*MELIMAIS") == "melimais"
    assert brand_key("PG *TRADEMAP      08/12") == "trademap"
    assert brand_key("Apple.Com/Bill") == brand_key("Apple.Com/Bill.") == "apple"
    assert brand_key("Applecombill") == "apple"
    # A kind of shop is not a shop: the next word tells them apart.
    assert brand_key("CONVENIENCIA DO LUIZ") != brand_key("CONVENIENCIA MAIOLIN")
    assert brand_key("CASA DE CARNES DO ALEM") != brand_key("CASA DE CARNES SAO JUD")
    assert brand_key("MERCADO E ACOUGUE NELO") != brand_key("MERCADO*MERCADOLIVRE")
    assert (
        brand_key("IFD*JJL HAMBURGUERIA LT")
        == brand_key("IFD*BR")
        == brand_key("IFD*iFood")
        == "ifood"
    )
    assert brand_key("MERCADO*MERCADOLIVRE") == brand_key("MERCADOLIVRE*AJAMIX") == "mercadolivre"
    assert (
        brand_key("TIM*TIM 119960589") == brand_key("TIM*Tim") == "tim"
    )  # same line with the punctuation gone


def test_amount_bands_split_two_plans_and_keep_a_price_increase():
    amounts = [Decimal(a) for a in ("19.90", "59.90", "19.90", "64.90", "19.90", "59.90")]
    bands = amount_bands(amounts)
    assert sorted(sorted(b) for b in bands) == [
        [Decimal("19.90")] * 3,
        [Decimal("59.90"), Decimal("59.90"), Decimal("64.90")],
    ]


async def _card_workspace(session):
    user_id = uuid.uuid4()
    ws = Workspace(id=uuid.uuid4(), name="Card WS", default_currency="BRL")
    card = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Card",
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
    )
    checking = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        name="Checking",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add_all([ws, card, checking])
    await session.flush()
    return user_id, ws, card, checking


def _tx(user_id, ws, account, description, amount, tx_date, **kwargs):
    return Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=ws.id,
        account_id=account.id,
        description=description,
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency="BRL",
        date=tx_date,
        effective_date=tx_date,
        type=kwargs.pop("type", "debit"),
        source="sync",
        status="posted",
        **kwargs,
    )


def ride(month, day):
    return f"{12 + month * 1.3 + day * 0.7:.2f}"


@pytest.mark.asyncio
async def test_detects_subscriptions_habits_and_leaves_out_installments_and_pix(session):
    user_id, ws, card, checking = await _card_workspace(session)
    for m in range(1, 7):
        d = date(2026, m, 17)
        # One service under two names, and two plans under one name.
        session.add(
            _tx(user_id, ws, card, "NETFLIX.COM" if m % 3 else "NETFLIX ENTRETENIMENTO", "44.90", d)
        )
        session.add(_tx(user_id, ws, card, "Apple.Com/Bill", "19.90", date(2026, m, 5)))
        session.add(_tx(user_id, ws, card, "Apple.Com/Bill", "59.90", date(2026, m, 27)))
        # A habit: several rides a month, every one a different amount.
        for day in (3, 9, 15, 22):
            session.add(_tx(user_id, ws, card, "DL*UberRides", ride(m, day), date(2026, m, day)))
        # Pix to the same person every month is not a card charge.
        session.add(_tx(user_id, ws, checking, "PIX ENVIADO Fulano", "100.00", d))
    # An installment plan is left out, however regular.
    for n in range(1, 7):
        session.add(
            _tx(
                user_id,
                ws,
                card,
                f"LOJA X {n:02d}/06",
                "50.00",
                date(2026, n, 9),
                installment_number=n,
                total_installments=6,
            )
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    subs = {
        (i.brand, i.last_amount)
        for i in result.items
        if i.kind == CardRecurringKindEnum.SUBSCRIPTION
    }
    assert subs == {
        ("netflix", Decimal("44.90")),
        ("apple", Decimal("19.90")),
        ("apple", Decimal("59.90")),
    }
    netflix = next(i for i in result.items if i.brand == "netflix")
    assert netflix.occurrence_count == 6
    assert sorted(netflix.merchant_names) == ["NETFLIX ENTRETENIMENTO", "NETFLIX.COM"]
    assert netflix.is_active

    habits = [i for i in result.items if i.kind == CardRecurringKindEnum.HABIT]
    assert [h.brand for h in habits] == ["uber"]
    assert habits[0].occurrence_count == 24
    assert habits[0].annual_cost == sum(
        Decimal(ride(m, day)) for m in range(1, 7) for day in (3, 9, 15, 22)
    )

    assert result.installment_rows_left_out == 6
    assert not any(i.brand in ("pix", "loja") for i in result.items)
    assert result.active_subscriptions_monthly == Decimal("124.70")


@pytest.mark.asyncio
async def test_a_subscription_that_stopped_is_not_active(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 5):
        session.add(_tx(user_id, ws, card, "Gym Club", "99.00", date(2026, m, 10)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 9, 1))

    [item] = result.items
    assert item.kind == CardRecurringKindEnum.SUBSCRIPTION
    assert not item.is_active
    assert result.active_subscriptions_monthly == Decimal("0")


@pytest.mark.asyncio
async def test_marketplace_sellers_and_a_regular_store_are_habits_not_subscriptions(session):
    user_id, ws, card, _ = await _card_workspace(session)
    sellers = ["5PRODUTOS", "AJAMIX", "MK4DOLMAS", "LOJAZ", "CASAB", "OUTRA"]
    for m in range(1, 7):
        # Different sellers of one marketplace, now and then at the same price.
        session.add(
            _tx(user_id, ws, card, f"MERCADOLIVRE*{sellers[m - 1]}", "116.65", date(2026, m, 12))
        )
        # A pet shop: the same bag of food every month, other buys in between.
        session.add(_tx(user_id, ws, card, "COBASI", "88.99", date(2026, m, 4)))
        for day, amount in (
            (19, ("37.50", "212.00", "64.90", "18.00", "149.90", "95.30")[m - 1]),
            (25, ("230.00", "41.20", "120.00", "301.70", "55.00", "176.40")[m - 1]),
        ):
            session.add(_tx(user_id, ws, card, "COBASI", amount, date(2026, m, day)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert {(i.brand, i.kind) for i in result.items} == {
        ("mercadolivre", CardRecurringKindEnum.HABIT),
        ("cobasi", CardRecurringKindEnum.HABIT),
    }
    assert result.active_subscriptions_monthly == Decimal("0")


@pytest.mark.asyncio
async def test_stopped_items_come_after_the_active_ones(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        session.add(
            _tx(user_id, ws, card, "Gym Club", "199.00", date(2026, m, 10))
        )  # stopped, costlier
    for m in range(4, 12):
        session.add(_tx(user_id, ws, card, "Streamy", "9.90", date(2026, m, 10)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 11, 20))

    assert [(i.brand, i.is_active) for i in result.items] == [("streamy", True), ("gym", False)]


@pytest.mark.asyncio
async def test_one_merchant_printed_two_ways_after_an_acquirer_code_is_one_seller(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        name = "EBN*NETFLIX.COM" if m % 2 else "EBN*NETFLIX ENTRETENIMENTO"
        session.add(_tx(user_id, ws, card, name, "44.90", date(2026, m, 17)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert [(i.brand, i.kind) for i in result.items] == [
        ("netflix", CardRecurringKindEnum.SUBSCRIPTION)
    ]


@pytest.mark.asyncio
async def test_an_installment_marked_only_on_the_bank_line_is_left_out(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for n in range(1, 7):
        session.add(
            _tx(user_id, ws, card, f"STORE {n:02d}/06", "50.00", date(2026, n, 9), payee="Store")
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert result.items == []
    assert result.installment_rows_left_out == 6


@pytest.mark.asyncio
async def test_marketplace_sellers_sharing_a_first_word_stay_apart(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        seller = "ACME TOOLS" if m % 2 else "ACME BOOKS"
        session.add(_tx(user_id, ws, card, f"MERCADOLIVRE*{seller}", "116.65", date(2026, m, 12)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert [(i.brand, i.kind) for i in result.items] == [
        ("mercadolivre", CardRecurringKindEnum.HABIT)
    ]


@pytest.mark.asyncio
async def test_a_date_on_the_line_is_not_an_installment(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        session.add(
            _tx(
                user_id,
                ws,
                card,
                f"NETFLIX 28/{m:02d}",
                "50.00",
                date(2026, m, 28),
                payee="Netflix",
            )
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert result.installment_rows_left_out == 0
    assert [(i.brand, i.kind) for i in result.items] == [
        ("netflix", CardRecurringKindEnum.SUBSCRIPTION)
    ]


@pytest.mark.asyncio
async def test_the_charge_date_printed_on_the_line_is_not_an_installment(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        session.add(
            _tx(
                user_id, ws, card, f"SPOTIFY 05/{m:02d}", "21.90", date(2026, m, 5), payee="Spotify"
            )
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert result.installment_rows_left_out == 0
    assert [(i.brand, i.kind) for i in result.items] == [
        ("spotify", CardRecurringKindEnum.SUBSCRIPTION)
    ]


@pytest.mark.asyncio
async def test_a_foreign_charge_uses_the_amount_the_bank_billed(session):
    user_id, ws, card, _ = await _card_workspace(session)
    billed = {9: ("19.59", "104.82"), 10: ("19.95", "104.15"), 11: ("17.68", "103.40")}
    for m, (usd, brl) in billed.items():
        tx = _tx(user_id, ws, card, "Openai *Chatgpt Subscr", usd, date(2026, m, 14))
        tx.currency = "USD"
        tx.amount_account = Decimal(brl)
        tx.amount_account_source = "bank"
        session.add(tx)
    await session.commit()

    # No FX rate is stored: the bank's own BRL amounts are enough.
    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 11, 20))

    assert result.unconverted_currencies == []
    [item] = result.items
    assert (item.brand, item.kind) == ("openai", CardRecurringKindEnum.SUBSCRIPTION)
    assert item.monthly_cost == Decimal("103.40")
    assert item.currency == "BRL"


@pytest.mark.asyncio
async def test_a_seller_printed_with_and_without_its_legal_suffix_is_one_seller(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        seller = "ACME TOOLS" if m % 2 else "ACME TOOLS LTDA"
        session.add(_tx(user_id, ws, card, f"MERCADOLIVRE*{seller}", "29.90", date(2026, m, 12)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert [(i.brand, i.kind) for i in result.items] == [
        ("mercadolivre", CardRecurringKindEnum.SUBSCRIPTION)
    ]


@pytest.mark.asyncio
async def test_a_labelled_installment_on_its_own_date_is_left_out(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 7):
        # Charged on the 1st of month m, labelled installment 01/m by chance.
        session.add(_tx(user_id, ws, card, f"STORE PARCELA 01/{m:02d}", "50.00", date(2026, m, 1)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 7, 1))

    assert result.items == []
    assert result.installment_rows_left_out == 5  # 01/01 is no installment of 1


# A supplier billed on the 9th of every month, each bill a different amount.
_SUPPLIER_BILLS = (
    "757.50 1383.52 990.17 1259.99 1050.00 1100.00 980.00 1210.00 870.00 1020.00 1088.19 843.76"
).split()


@pytest.mark.asyncio
async def test_a_supplier_billed_monthly_at_varying_amounts_is_one_active_subscription(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for n, amount in enumerate(_SUPPLIER_BILLS):
        billed_on = date(2025 + (11 + n) // 12, (11 + n) % 12 + 1, 9)  # Dec 2025 to Nov 2026
        session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", amount, billed_on))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 4))

    # Its amounts fall in several bands; it used to be two stopped "plans".
    [item] = result.items
    assert (item.brand, item.kind, item.is_active) == (
        "embalagens",
        CardRecurringKindEnum.SUBSCRIPTION,
        True,
    )
    assert item.occurrence_count == 12
    assert item.annual_cost == sum(Decimal(a) for a in _SUPPLIER_BILLS) == Decimal("12553.13")
    assert item.monthly_cost == Decimal("1046.09")
    assert item.key == "embalagens:monthly"  # stays the same as the amounts change
    assert item.amount_varies  # the screen labels 1046.09 as an average


@pytest.mark.asyncio
async def test_a_store_visited_now_and_then_is_not_a_subscription(session):
    user_id, ws, card, _ = await _card_workspace(session)
    # Six buys near one price: gaps of 14, 0, 31, 81 and 82 days, median 31.
    for d in ("02-15", "03-01", "03-01", "04-01", "06-21", "09-11"):
        session.add(
            _tx(user_id, ws, card, "CARREFOUR PINHEIROS", "614.39", date.fromisoformat(f"2026-{d}"))
        )
    for d, amount in (("02-06", "120.00"), ("03-08", "85.00")):
        session.add(
            _tx(user_id, ws, card, "CARREFOUR PINHEIROS", amount, date.fromisoformat(f"2026-{d}"))
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 10, 5))

    assert result.items == []


@pytest.mark.asyncio
async def test_fixed_subscriptions_and_a_fee_that_skipped_a_month_keep_their_price(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 9):
        session.add(_tx(user_id, ws, card, "NETFLIX.COM", "44.90", date(2026, m, 17)))
        session.add(_tx(user_id, ws, card, "EBN*SPOTIFY", "21.90", date(2026, m, 2)))
        session.add(_tx(user_id, ws, card, "SMART FIT", "119.90", date(2026, m, 5)))
    # A school fee with no charge in April: one gap of 61 days among monthly ones.
    for m in (1, 2, 3, 5, 6, 7, 8):
        session.add(_tx(user_id, ws, card, "ESCOLA ABC", "850.00", date(2026, m, 10)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 8, 20))

    subs = {
        i.key: (i.monthly_cost, i.is_active)
        for i in result.items
        if i.kind == CardRecurringKindEnum.SUBSCRIPTION
    }
    assert subs == {
        "netflix:monthly": (Decimal("44.90"), True),
        "spotify:monthly": (Decimal("21.90"), True),
        "smart:monthly": (Decimal("119.90"), True),
        "escola:monthly": (Decimal("850.00"), True),
    }


@pytest.mark.asyncio
async def test_a_bill_keeps_its_key_when_an_old_amount_leaves_the_window(session):
    user_id, ws, card, _ = await _card_workspace(session)
    # One bill of 150, then 100 every month: two bands while the 150 is seen.
    session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", "150.00", date(2025, 12, 9)))
    for m in range(1, 12):
        session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", "100.00", date(2026, m, 9)))
    await session.commit()

    before = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 4))
    after = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 10))

    # A row hidden by its key must stay hidden once the 150 is out of the year.
    assert [(i.key, i.monthly_cost) for i in before.items] == [
        ("embalagens:monthly", Decimal("100.00"))
    ]
    assert [(i.key, i.monthly_cost) for i in after.items] == [
        ("embalagens:monthly", Decimal("100.00"))
    ]


@pytest.mark.asyncio
async def test_a_price_change_past_one_band_shows_the_current_price(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 9):
        # Up 40% in June; up 59% in August, one charge ago; down 50% in May.
        session.add(
            _tx(user_id, ws, card, "NETFLIX.COM", "39.90" if m < 6 else "55.90", date(2026, m, 17))
        )
        session.add(
            _tx(user_id, ws, card, "EBN*SPOTIFY", "21.90" if m < 8 else "34.90", date(2026, m, 2))
        )
        session.add(
            _tx(user_id, ws, card, "SMART FIT", "149.90" if m < 5 else "74.90", date(2026, m, 5))
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 8, 20))

    assert {
        i.key: (i.kind, i.monthly_cost, i.annual_cost, i.is_active, i.occurrence_count)
        for i in result.items
    } == {
        "netflix:monthly": (
            CardRecurringKindEnum.SUBSCRIPTION,
            Decimal("55.90"),
            Decimal("670.80"),
            True,
            8,
        ),
        "spotify:monthly": (
            CardRecurringKindEnum.SUBSCRIPTION,
            Decimal("34.90"),
            Decimal("418.80"),
            True,
            8,
        ),
        "smart:monthly": (
            CardRecurringKindEnum.SUBSCRIPTION,
            Decimal("74.90"),
            Decimal("898.80"),
            True,
            8,
        ),
    }


@pytest.mark.asyncio
async def test_a_discount_that_ended_shows_the_regular_price_not_an_average(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 13):
        # Half price from May to July, then back to 55.90.
        session.add(
            _tx(
                user_id,
                ws,
                card,
                "NETFLIX.COM",
                "27.95" if 5 <= m <= 7 else "55.90",
                date(2026, m, 17),
            )
        )
        # One month at half price in March.
        session.add(
            _tx(user_id, ws, card, "SMART FIT", "59.95" if m == 3 else "119.90", date(2026, m, 5))
        )
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 20))

    assert {
        i.key: (i.kind, i.monthly_cost, i.annual_cost, i.is_active, i.occurrence_count)
        for i in result.items
    } == {
        # The averages would be 48.91 and 114.90.
        "netflix:monthly": (
            CardRecurringKindEnum.SUBSCRIPTION,
            Decimal("55.90"),
            Decimal("670.80"),
            True,
            12,
        ),
        "smart:monthly": (
            CardRecurringKindEnum.SUBSCRIPTION,
            Decimal("119.90"),
            Decimal("1438.80"),
            True,
            12,
        ),
    }


@pytest.mark.asyncio
async def test_a_varying_bill_seen_all_year_costs_what_was_billed(session):
    user_id, ws, card, _ = await _card_workspace(session)
    # Dec 2025 to Nov 2026 with no bill in May: 11 bills over the year.
    bills = [a for n, a in enumerate(_SUPPLIER_BILLS) if n != 5]
    months = [(2025, 12)] + [(2026, m) for m in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11)]
    for (year, month), amount in zip(months, bills):
        session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", amount, date(year, month, 9)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 4))

    [item] = result.items
    assert item.annual_cost == sum(Decimal(a) for a in bills) == Decimal("11453.13")
    assert item.monthly_cost == Decimal("1041.19")  # average bill; x12 would be 12494.32


@pytest.mark.asyncio
async def test_a_varying_bill_on_the_window_start_day_counts_twelve_bills_a_year(session):
    user_id, ws, card, _ = await _card_workspace(session)
    # Billed on the 4th from Dec 2025 to Dec 2026, looked at on Dec 4 2026:
    # the window holds both Dec 4ths, 13 bills, but a year holds 12.
    bills = [*_SUPPLIER_BILLS, "1100.00"]
    months = [(2025, 12)] + [(2026, m) for m in range(1, 13)]
    for (year, month), amount in zip(months, bills):
        session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", amount, date(year, month, 4)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 4))

    [item] = result.items
    assert item.annual_cost == sum(Decimal(a) for a in bills[1:]) == Decimal("12895.63")


@pytest.mark.asyncio
async def test_a_varying_bill_seen_for_part_of_the_year_costs_its_average_times_twelve(session):
    user_id, ws, card, _ = await _card_workspace(session)
    bills = _SUPPLIER_BILLS[:7]
    for m, amount in zip(range(5, 12), bills):  # May to Nov 2026
        session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", amount, date(2026, m, 9)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 4))

    [item] = result.items
    assert sum(Decimal(a) for a in bills) == Decimal("7521.18")
    assert item.monthly_cost == Decimal("1074.45")
    assert item.annual_cost == Decimal("12893.45")  # 7521.18 / 7 x 12


@pytest.mark.asyncio
async def test_two_plans_of_one_brand_keep_a_key_each(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 9):
        session.add(_tx(user_id, ws, card, "GOOGLE STORAGE", "9.99", date(2026, m, 3)))
        session.add(_tx(user_id, ws, card, "GOOGLE YOUTUBE", "41.90", date(2026, m, 20)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 8, 25))

    assert sorted(i.key for i in result.items) == ["google:41.90", "google:9.99"]


@pytest.mark.asyncio
async def test_a_one_off_purchase_after_the_last_bill_is_not_the_new_price(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 12):
        session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "14.90", date(2026, m, 9)))
    # 21 days after the last bill, before the next one is due.
    session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "49.90", date(2026, 11, 30)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 2))

    [item] = result.items
    assert (item.key, item.last_amount, item.monthly_cost, item.annual_cost) == (
        "apple:monthly",
        Decimal("14.90"),
        Decimal("14.90"),
        Decimal("178.80"),
    )
    assert result.active_subscriptions_monthly == Decimal("14.90")
    assert result.active_subscriptions_annual == Decimal("178.80")
    assert not item.amount_varies


@pytest.mark.asyncio
async def test_a_one_off_purchase_does_not_change_a_subscriptions_key(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 12):
        session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "14.90", date(2026, m, 9)))
    await session.commit()

    async def subscription_ids(reference_date):
        result = await detect_card_recurring(session, ws.id, reference_date=reference_date)
        return [i.key for i in result.items if i.kind == CardRecurringKindEnum.SUBSCRIPTION]

    assert await subscription_ids(date(2026, 11, 12)) == ["apple:monthly"]
    # One purchase two days after a bill, then the plan goes on into 2027.
    session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "49.90", date(2026, 11, 11)))
    session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "14.90", date(2026, 12, 9)))
    for m in range(1, 4):
        session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "14.90", date(2027, m, 9)))
    await session.commit()

    assert await subscription_ids(date(2026, 11, 12)) == ["apple:monthly"]
    assert await subscription_ids(date(2027, 3, 12)) == ["apple:monthly"]


@pytest.mark.asyncio
async def test_a_one_off_purchase_after_a_price_change_is_not_the_new_price(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 6):
        session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "14.90", date(2026, m, 9)))
    for m in range(6, 12):
        session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "29.90", date(2026, m, 9)))
    session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "49.90", date(2026, 11, 30)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 12, 2))

    [item] = result.items
    assert (item.key, item.monthly_cost, item.annual_cost) == (
        "apple:monthly",
        Decimal("29.90"),
        Decimal("358.80"),
    )
    assert not item.amount_varies  # a price change shows the current price, not an average


@pytest.mark.asyncio
async def test_a_one_off_purchase_beside_a_varying_bill_keeps_it_a_subscription(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for m in range(1, 12):
        amount = "100.00" if m % 2 else "200.00"
        session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", amount, date(2026, m, 9)))
    session.add(_tx(user_id, ws, card, "EMBALAGENS PAULISTA", "500.00", date(2026, 11, 11)))
    await session.commit()

    result = await detect_card_recurring(session, ws.id, reference_date=date(2026, 11, 20))

    [item] = result.items
    assert item.kind == CardRecurringKindEnum.SUBSCRIPTION
    assert (item.key, item.monthly_cost) == ("embalagens:monthly", Decimal("145.45"))
    assert result.active_subscriptions_monthly == Decimal("145.45")


@pytest.mark.asyncio
async def test_a_plan_keeps_its_key_when_the_brands_other_plan_stops_qualifying(session):
    user_id, ws, card, _ = await _card_workspace(session)
    for n in range(13):
        session.add(
            _tx(user_id, ws, card, "APPLE.COM/BILL", "19.90", date(2026 + n // 12, n % 12 + 1, 5))
        )
    for m in range(1, 4):
        session.add(_tx(user_id, ws, card, "APPLE.COM/BILL", "59.90", date(2026, m, 27)))
    await session.commit()

    async def plan_key(reference_date):
        result = await detect_card_recurring(session, ws.id, reference_date=reference_date)
        [key] = [i.key for i in result.items if i.last_amount == Decimal("19.90")]
        return key

    # The 59.90 plan still has three charges in the window, then only two.
    assert await plan_key(date(2027, 1, 20)) == await plan_key(date(2027, 2, 1)) == "apple:monthly"
