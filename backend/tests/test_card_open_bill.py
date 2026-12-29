"""What a card pays on its next due date, for every card (issue #2519).

The card closes on the 3rd and falls due on the 12th. Today is December 10:
the bill that closed on December 3 falls due on the 12th, and the purchases
from December 3 on go to the bill due on January 12. The card's balance
counts both, so it overstates what is paid on the 12th.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.credit_card_bill import CreditCardBill
from app.models.fx_rate import FxRate
from app.models.transaction import CARD_PAYMENT, Transaction
from app.services import account_service, card_bill_status_service, transaction_service
from app.services.credit_card_service import compute_effective_date

TODAY = date(2026, 12, 10)
CLOSE_DAY, DUE_DAY = 3, 12
DUE = date(2026, 12, 12)
NEXT_CYCLE = (date(2026, 12, 3), date(2027, 1, 2))


@pytest.fixture(autouse=True)
def today(monkeypatch):
    for module in (account_service, card_bill_status_service, transaction_service):
        monkeypatch.setattr(module, "app_today", lambda: TODAY)


@pytest_asyncio.fixture
async def card(session, test_user, test_workspace):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=CLOSE_DAY, payment_due_day=DUE_DAY,
    )
    session.add(account)
    await session.commit()
    return account


async def _row(session, card, amount, on, type="debit", **fields) -> None:
    session.add(Transaction(**{
        "id": uuid.uuid4(), "user_id": card.user_id, "workspace_id": card.workspace_id,
        "account_id": card.id, "description": "ENTRY", "amount": Decimal(amount),
        "currency": "BRL", "date": on, "type": type, "source": "manual",
        "status": "posted",
        "effective_date": compute_effective_date(on, CLOSE_DAY, DUE_DAY),
        **fields,
    }))
    await session.commit()


async def _published_bill(session, card, total="1000.00") -> None:
    """The bill due on the 12th, with its purchases and one for the next bill."""
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="bill-dec", due_date=DUE, total_amount=Decimal(total), currency="BRL",
    ))
    await session.commit()
    await _row(session, card, "800.00", date(2026, 11, 20))
    await _row(session, card, "200.00", date(2026, 11, 28))
    await _row(session, card, "300.00", date(2026, 12, 5))


async def _listed(client, headers, card) -> dict:
    listed = (await client.get("/api/accounts", headers=headers)).json()
    one = (await client.get(f"/api/accounts/{card.id}", headers=headers)).json()
    row = next(a for a in listed if a["id"] == str(card.id))
    assert one["open_bill_total"] == row["open_bill_total"]
    assert one["line_open_bill_total"] == row["line_open_bill_total"]
    assert one["current_bill"] == row["current_bill"]
    return row


@pytest.mark.asyncio
async def test_a_card_outside_a_shared_line_reports_its_bill_not_its_balance(
    client, auth_headers, session, card
):
    await _published_bill(session, card)

    row = await _listed(client, auth_headers, card)

    assert row["shared_balance_group"] is None
    assert row["current_balance"] == pytest.approx(-1300.00)
    assert row["open_bill_total"] == pytest.approx(1000.00)


@pytest.mark.asyncio
async def test_what_was_paid_of_the_bill_is_left_out(client, auth_headers, session, card):
    await _published_bill(session, card)
    await _row(session, card, "400.00", date(2026, 12, 8), type="credit",
               card_credit_kind=CARD_PAYMENT)

    row = await _listed(client, auth_headers, card)

    assert row["current_bill"]["remaining_amount"] == pytest.approx(600.00)
    assert row["open_bill_total"] == pytest.approx(600.00)


@pytest.mark.asyncio
async def test_a_paid_bill_gives_way_to_the_next_cycle_as_its_page_totals_it(
    client, auth_headers, session, card
):
    await _published_bill(session, card)
    await _row(session, card, "1000.00", date(2026, 12, 8), type="credit",
               card_credit_kind=CARD_PAYMENT)

    row = await _listed(client, auth_headers, card)
    page = (await client.get(
        f"/api/accounts/{card.id}/summary",
        params={"from": NEXT_CYCLE[0].isoformat(), "to": NEXT_CYCLE[1].isoformat(),
                "unbilled_only": "true"},
        headers=auth_headers,
    )).json()

    assert row["current_bill"]["status"] == "paid"
    assert row["open_bill_total"] == pytest.approx(300.00)
    assert row["open_bill_total"] == pytest.approx(page["projected_expenses"])


@pytest.mark.asyncio
async def test_a_card_without_bills_reports_its_open_cycle(client, auth_headers, session, card):
    # Closes on the 20th, due on the 28th: the cycle still open is the next to pay.
    card.statement_close_day, card.payment_due_day = 20, 28
    await session.commit()
    for amount, on in (("150.00", date(2026, 12, 4)), ("45.50", date(2026, 12, 9))):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
            account_id=card.id, description="ENTRY", amount=Decimal(amount),
            currency="BRL", date=on, type="debit", source="manual", status="posted",
            effective_date=compute_effective_date(on, 20, 28),
        ))
    await session.commit()

    row = await _listed(client, auth_headers, card)

    assert row["current_bill"] is None
    assert row["open_bill_total"] == pytest.approx(195.50)


@pytest.mark.asyncio
async def test_a_card_without_cycle_days_has_no_bill(client, auth_headers, session, card):
    card.statement_close_day = None
    card.payment_due_day = None
    await session.commit()
    await _row(session, card, "150.00", date(2026, 12, 4))

    row = await _listed(client, auth_headers, card)

    assert row["open_bill_total"] is None


async def _usd_bill(session, card) -> None:
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="bill-usd", due_date=DUE, total_amount=Decimal("100.00"), currency="USD",
    ))
    await session.commit()


@pytest.mark.asyncio
async def test_a_bill_in_another_currency_is_reported_in_the_cards(
    client, auth_headers, session, card
):
    session.add(FxRate(
        base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("5.0"), source="test",
    ))
    await _usd_bill(session, card)

    row = await _listed(client, auth_headers, card)

    assert row["current_bill"]["currency"] == "USD"
    assert row["open_bill_total"] == pytest.approx(500.00)


@pytest.mark.asyncio
async def test_a_bill_in_another_currency_without_a_rate_is_unknown(
    client, auth_headers, session, card
):
    await _usd_bill(session, card)

    row = await _listed(client, auth_headers, card)

    assert row["current_bill"]["remaining_amount"] == pytest.approx(100.00)
    assert row["open_bill_total"] is None


@pytest.mark.asyncio
async def test_a_bill_that_fails_to_total_leaves_the_list_up(
    client, auth_headers, session, card, monkeypatch
):
    # The open cycle is the next to pay, as in the card without bills above.
    card.statement_close_day, card.payment_due_day = 20, 28
    await session.commit()

    async def fails(*args, **kwargs):
        raise RuntimeError("summary failed")

    monkeypatch.setattr(account_service, "get_account_summary", fails)

    response = await client.get("/api/accounts", headers=auth_headers)

    assert response.status_code == 200
    row = next(a for a in response.json() if a["id"] == str(card.id))
    assert row["open_bill_total"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other_card", [False, True])
async def test_shared_line_without_upcoming_bill_uses_cycle_only_for_one_card(
    client, auth_headers, session, card, other_card
):
    # The December bill was paid, the January bill is not published yet, and
    # the provider marks the card as belonging to a consolidated credit line.
    card.shared_balance_group = "consolidated-test"
    card.statement_close_day, card.payment_due_day = 1, 8
    # Physical and virtual cards on the same account share one bill; their
    # linked-card records must not make this look like a multi-account line.
    session.add_all([
        AccountCard(workspace_id=card.workspace_id, account_id=card.id, masked_number=last_four)
        for last_four in ("1111", "2222", "3333")
    ])
    if other_card:
        session.add(Account(
            id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
            name="Another Card", type="credit_card", balance=Decimal("0"), currency="BRL",
            shared_balance_group=card.shared_balance_group,
            statement_close_day=1, payment_due_day=8,
        ))
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="last-bill", due_date=date(2026, 12, 8),
        total_amount=Decimal("1000.00"), currency="BRL",
    ))
    await session.commit()
    await _row(session, card, "1000.00", date(2026, 11, 20),
               effective_date=date(2026, 12, 8))
    await _row(session, card, "1000.00", date(2026, 12, 4), type="credit",
               card_credit_kind=CARD_PAYMENT, effective_date=date(2027, 1, 8))
    await _row(session, card, "300.00", date(2026, 12, 5),
               effective_date=date(2027, 1, 8))
    await _row(session, card, "900.00", date(2027, 1, 5),
               effective_date=date(2027, 2, 8))

    row = await _listed(client, auth_headers, card)

    assert row["shared_balance_group"] == "consolidated-test"
    if other_card:
        # Even the detail route must know that the line has another card.
        assert row["open_bill_total"] is None
        assert row["line_open_bill_total"] is None
    else:
        page = (await client.get(
            f"/api/accounts/{card.id}/summary",
            params={"from": "2026-12-01", "to": "2026-12-31", "unbilled_only": "true"},
            headers=auth_headers,
        )).json()
        assert row["current_bill"]["status"] == "paid"
        assert row["open_bill_total"] == pytest.approx(300.00)
        assert row["open_bill_total"] == pytest.approx(page["projected_expenses"])
        assert row["line_open_bill_total"] == pytest.approx(300.00)


@pytest.mark.asyncio
@pytest.mark.parametrize("payment, expected", [(None, 1000.00), ("400.00", 600.00)])
async def test_single_card_line_keeps_overdue_bill_before_next_cycle(
    client, auth_headers, session, card, payment, expected
):
    card.shared_balance_group = "consolidated-test"
    card.statement_close_day, card.payment_due_day = 1, 8
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="overdue-bill", due_date=date(2026, 12, 8),
        total_amount=Decimal("1000.00"), currency="BRL",
    ))
    await session.commit()
    await _row(session, card, "1000.00", date(2026, 11, 20),
               effective_date=date(2026, 12, 8))
    if payment is not None:
        await _row(session, card, payment, date(2026, 12, 4), type="credit",
                   card_credit_kind=CARD_PAYMENT, effective_date=date(2027, 1, 8))
    await _row(session, card, "300.00", date(2026, 12, 5),
               effective_date=date(2027, 1, 8))

    row = await _listed(client, auth_headers, card)

    assert row["open_bill_total"] == pytest.approx(expected)
    assert row["line_open_bill_total"] == pytest.approx(expected)
    # The dashboard must pair this amount with the overdue statement's date,
    # not the next cycle's due date.
    bill = row["current_bill"]
    assert bill["due_date"] == "2026-12-08"
    assert bill["total_amount"] == pytest.approx(1000.00)
    assert bill["remaining_amount"] == pytest.approx(expected)
    assert bill["paid_amount"] == pytest.approx(1000.00 - expected)
    assert bill["status"] == ("partial" if payment is not None else "open")


@pytest.mark.asyncio
async def test_single_active_card_with_closed_sibling_does_not_recover_overdue_bill(
    client, auth_headers, session, card
):
    card.shared_balance_group = "consolidated-test"
    card.statement_close_day, card.payment_due_day = 1, 8
    closed = Account(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        name="Closed Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        shared_balance_group=card.shared_balance_group, is_closed=True,
        statement_close_day=1, payment_due_day=8,
    )
    session.add(closed)
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="overdue-bill", due_date=date(2026, 12, 8),
        total_amount=Decimal("1000.00"), currency="BRL",
    ))
    await session.commit()
    await _row(session, card, "1000.00", date(2026, 11, 20),
               effective_date=date(2026, 12, 8))
    # The line's payment landed on the other card before it was closed.
    await _row(session, closed, "1000.00", date(2026, 12, 4), type="credit",
               card_credit_kind=CARD_PAYMENT, effective_date=date(2027, 1, 8))
    await _row(session, card, "300.00", date(2026, 12, 5),
               effective_date=date(2027, 1, 8))

    row = await _listed(client, auth_headers, card)

    assert row["current_bill"] is None
    assert row["open_bill_total"] == pytest.approx(300.00)
    assert row["line_open_bill_total"] == pytest.approx(300.00)


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_old_published_bill_does_not_hide_next_cycle(
    client, auth_headers, session, card, shared
):
    if shared:
        card.shared_balance_group = "consolidated-test"
    card.statement_close_day, card.payment_due_day = 1, 8
    session.add(CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        external_id="old-bill", due_date=date(2026, 3, 8),
        total_amount=Decimal("1000.00"), currency="BRL",
    ))
    await session.commit()
    await _row(session, card, "1000.00", date(2026, 2, 20),
               effective_date=date(2026, 3, 8))
    await _row(session, card, "300.00", date(2026, 12, 5),
               effective_date=date(2027, 1, 8))

    row = await _listed(client, auth_headers, card)

    assert row["current_bill"] is None
    assert row["open_bill_total"] == pytest.approx(300.00)
    if shared:
        assert row["line_open_bill_total"] == pytest.approx(300.00)
    else:
        assert row["line_open_bill_total"] is None


@pytest.mark.asyncio
async def test_single_card_line_with_published_bill_preserves_line_settlement(
    client, auth_headers, session, card
):
    card.shared_balance_group = "consolidated-test"
    await session.commit()
    await _published_bill(session, card)
    await _row(session, card, "400.00", date(2026, 12, 8), type="credit",
               card_credit_kind=CARD_PAYMENT)

    row = await _listed(client, auth_headers, card)

    # The published bill remains the face value on the sidebar, while the
    # dashboard uses the remaining amount of the line, as before.
    assert row["open_bill_total"] == pytest.approx(1000.00)
    assert row["line_open_bill_total"] == pytest.approx(600.00)


@pytest.mark.asyncio
async def test_single_card_line_without_cycle_days_remains_unknown(
    client, auth_headers, session, card
):
    card.shared_balance_group = "consolidated-test"
    card.statement_close_day = None
    card.payment_due_day = None
    await session.commit()
    await _row(session, card, "150.00", date(2026, 12, 4))

    row = await _listed(client, auth_headers, card)

    assert row["open_bill_total"] is None
    assert row["line_open_bill_total"] is None
