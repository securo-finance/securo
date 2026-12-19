"""The dashboard's open bill takes off the credit earlier cycles left (#2603).

Since #2345 the page of a card without bills from the bank shows the cycle's
spending minus the credit an earlier cycle left on the card. The open bill the
dashboard widget reads (`open_bill_total`) is the same figure, so a card in
credit asks for nothing. The card closes on the 10th and falls due on the
20th; today is December 21, after the December bill fell due, so the cycle to
pay runs from December 10 to January 9.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.credit_card_bill import CreditCardBill
from app.models.fx_rate import FxRate
from app.models.transaction import CARD_PAYMENT, Transaction
from app.services import account_service, card_bill_status_service, transaction_service
from app.services.credit_card_service import compute_effective_date

TODAY = date(2026, 12, 21)
CLOSE_DAY, DUE_DAY = 10, 20
CYCLE = (date(2026, 12, 10), date(2027, 1, 9))


@pytest.fixture(autouse=True)
def today(monkeypatch):
    for module in (account_service, card_bill_status_service, transaction_service):
        monkeypatch.setattr(module, "app_today", lambda: TODAY)


async def _card(session, user, workspace, currency="BRL") -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Card", type="credit_card", balance=Decimal("0"), currency=currency,
        statement_close_day=CLOSE_DAY, payment_due_day=DUE_DAY,
    )
    session.add(account)
    await session.commit()
    return account


@pytest_asyncio.fixture
async def card(session, test_user, test_workspace):
    return await _card(session, test_user, test_workspace)


async def _rows(session, card, *rows) -> None:
    for amount, on, kind, *extra in rows:
        session.add(Transaction(
            id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
            account_id=card.id, description="ENTRY", amount=Decimal(amount),
            currency=card.currency, date=on, type=kind, source="manual", status="posted",
            effective_date=compute_effective_date(on, CLOSE_DAY, DUE_DAY),
            **(extra[0] if extra else {}),
        ))
    await session.commit()


async def _listed(client, headers, card) -> dict:
    listed = (await client.get("/api/accounts", headers=headers)).json()
    one = (await client.get(f"/api/accounts/{card.id}", headers=headers)).json()
    row = next(a for a in listed if a["id"] == str(card.id))
    assert one["open_bill_total"] == row["open_bill_total"]
    return row


async def _page(client, headers, card, **params) -> dict:
    return (await client.get(
        f"/api/accounts/{card.id}/summary",
        params={"from": CYCLE[0].isoformat(), "to": CYCLE[1].isoformat(), **params},
        headers=headers,
    )).json()


@pytest.mark.asyncio
async def test_a_card_in_credit_asks_for_nothing(client, auth_headers, session, card):
    # 400 bought, 700 paid (300 over), then 120.37 and 89.90: the card enters
    # the cycle with 89.73 of credit, more than the cycle's 45.50.
    await _rows(
        session, card,
        ("400.00", date(2026, 9, 15), "debit"),
        ("700.00", date(2026, 10, 20), "credit"),
        ("120.37", date(2026, 11, 15), "debit"),
        ("89.90", date(2026, 12, 2), "debit"),
        ("45.50", date(2026, 12, 15), "debit"),
    )

    row = await _listed(client, auth_headers, card)
    page = await _page(client, auth_headers, card)

    assert page["projected_expenses"] == pytest.approx(45.50)
    assert page["carried_credit"] == pytest.approx(89.73)
    assert row["current_balance"] == pytest.approx(44.23)
    assert row["open_bill_total"] == pytest.approx(0.00)


@pytest.mark.asyncio
async def test_a_smaller_credit_is_taken_off_the_bill(client, auth_headers, session, card):
    await _rows(
        session, card,
        ("50.00", date(2026, 11, 20), "credit"),
        ("150.00", date(2026, 12, 15), "debit"),
    )

    row = await _listed(client, auth_headers, card)
    page = await _page(client, auth_headers, card)

    assert row["open_bill_total"] == pytest.approx(100.00)
    assert row["open_bill_total"] == pytest.approx(
        page["projected_expenses"] - page["carried_credit"]
    )


@pytest.mark.asyncio
async def test_a_card_in_another_currency_matches_its_page_to_the_cent(
    client, auth_headers, session, test_user, test_workspace
):
    # Converted apart, 75.03 and 25.01 at 0.5 round to 37.52 - 12.50 = 25.02;
    # the page converts the net once, 25.01, and so does the widget.
    session.add(FxRate(
        base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("0.5"), source="test",
    ))
    await session.commit()
    card = await _card(session, test_user, test_workspace, currency="USD")
    await _rows(
        session, card,
        ("25.01", date(2026, 11, 20), "credit"),
        ("75.03", date(2026, 12, 15), "debit"),
    )

    row = await _listed(client, auth_headers, card)
    page = await _page(client, auth_headers, card)

    assert row["open_bill_total"] == pytest.approx(50.02)
    shown = Decimal(str(page["projected_expenses_primary"])) - Decimal(
        str(page["carried_credit_primary"])
    )
    assert shown == Decimal("25.01")
    assert Decimal(str(row["open_bill_total_primary"])) == shown


@pytest.mark.asyncio
async def test_a_net_on_a_half_cent_is_converted_alike(
    client, auth_headers, session, test_user, test_workspace
):
    # 10.10 + 20.20 - 25.23 sums in floats to 5.0699...; rounded first it is
    # 5.07, which at 0.5 lands on 2.535. Both figures convert the same net.
    session.add(FxRate(
        base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("0.5"), source="test",
    ))
    await session.commit()
    card = await _card(session, test_user, test_workspace, currency="USD")
    await _rows(
        session, card,
        ("25.23", date(2026, 11, 20), "credit"),
        ("10.10", date(2026, 12, 12), "debit"),
        ("20.20", date(2026, 12, 15), "debit"),
    )

    row = await _listed(client, auth_headers, card)
    page = await _page(client, auth_headers, card)

    assert row["open_bill_total"] == pytest.approx(5.07)
    shown = Decimal(str(page["projected_expenses_primary"])) - Decimal(
        str(page["carried_credit_primary"])
    )
    assert Decimal(str(row["open_bill_total_primary"])) == shown


@pytest.mark.asyncio
async def test_a_card_with_bills_from_the_bank_is_left_as_it_was(
    client, auth_headers, session, card
):
    # The bank's bill due on November 20 was paid with 50 over. The page of a
    # card with bills shows the cycle's spending as it is, and so does the widget.
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="bill-nov", due_date=date(2026, 11, 20),
        total_amount=Decimal("100.00"), currency="BRL",
    ))
    await session.commit()
    await _rows(
        session, card,
        ("100.00", date(2026, 10, 15), "debit"),
        ("150.00", date(2026, 11, 18), "credit", {"card_credit_kind": CARD_PAYMENT}),
        ("45.50", date(2026, 12, 15), "debit"),
    )

    row = await _listed(client, auth_headers, card)
    page = await _page(client, auth_headers, card, unbilled_only="true")

    assert page["carried_credit"] > 0
    assert row["open_bill_total"] == pytest.approx(page["projected_expenses"])
    assert row["open_bill_total"] == pytest.approx(45.50)


@pytest.mark.asyncio
async def test_older_debt_stays_out_of_the_bill(client, auth_headers, session, card):
    await _rows(
        session, card,
        ("300.00", date(2026, 11, 15), "debit"),
        ("45.50", date(2026, 12, 15), "debit"),
    )

    row = await _listed(client, auth_headers, card)

    assert row["current_balance"] == pytest.approx(-345.50)
    assert row["open_bill_total"] == pytest.approx(45.50)
