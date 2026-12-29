"""A paid bill stops warning that it is due (#681, ADR 0085).

The card closes on the 3rd and falls due on the 12th. Today is December 10,
so the newest closed bill closed on December 3 and falls due on the 12th.
"""

import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import CARD_PAYMENT, CARD_REFUND, Transaction
from app.plugins.contract import Bill
from app.providers.base import BillData, BillPaymentData
from app.services import card_bill_status_service
from app.services.connection_service import _sync_credit_card_bills

TODAY = date(2026, 12, 10)
DUE = date(2026, 12, 12)


@pytest.fixture(autouse=True)
def today(monkeypatch):
    clock = {"today": TODAY}
    monkeypatch.setattr(card_bill_status_service, "app_today", lambda: clock["today"])
    return clock


class _Card:
    def __init__(self, session, client, headers, workspace_id, user_id, account):
        self.session, self.client, self.headers = session, client, headers
        self.workspace_id, self.user_id = workspace_id, user_id
        self.account, self.id = account, account.id

    async def bill(self, total="1000", due=DUE, **fields) -> None:
        self.session.add(CreditCardBill(
            user_id=self.user_id, workspace_id=self.workspace_id, account_id=self.id,
            due_date=due, total_amount=Decimal(total),
            **{"external_id": f"bill-{due}", "currency": "BRL", **fields},
        ))
        await self.session.commit()

    async def row(self, amount, on, type="credit", account_id=None, **fields) -> Transaction:
        tx = Transaction(**{
            "id": uuid.uuid4(), "user_id": self.user_id, "workspace_id": self.workspace_id,
            "account_id": account_id or self.id, "description": "ENTRY",
            "amount": Decimal(amount), "currency": "BRL", "date": on, "type": type,
            "source": "manual", "status": "posted", **fields,
        })
        if "effective_date" not in fields:
            tx.effective_date = card_bill_status_service.compute_effective_date(
                on, self.account.statement_close_day, self.account.payment_due_day
            )
        self.session.add(tx)
        await self.session.commit()
        return tx

    async def pay(self, amount, on, **fields) -> Transaction:
        return await self.row(amount, on, **{"card_credit_kind": CARD_PAYMENT, **fields})

    async def current(self) -> dict | None:
        listed = (await self.client.get("/api/accounts", headers=self.headers)).json()
        one = (await self.client.get(f"/api/accounts/{self.id}", headers=self.headers)).json()
        from_list = next(a for a in listed if a["id"] == str(self.id))["current_bill"]
        assert one["current_bill"] == from_list
        return from_list

    async def bills(self) -> dict[str, dict | None]:
        response = await self.client.get(f"/api/accounts/{self.id}/bills", headers=self.headers)
        assert response.status_code == 200
        assert all("raw_data" not in b and "payments" not in b for b in response.json())
        return {b["due_date"]: b["settlement"] for b in response.json()}


def _listed(amount, on, external_id="p-1", currency="BRL") -> dict:
    return {"external_id": external_id, "amount": amount, "date": on, "currency": currency}


def _state(settlement: dict | None) -> tuple:
    assert settlement is not None
    return (
        settlement["status"], settlement["paid_amount"],
        settlement["pending_amount"], settlement["remaining_amount"],
    )


@pytest_asyncio.fixture
async def card(session, client, auth_headers, test_user, test_workspace):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Card",
        type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=3, payment_due_day=12,
    )
    session.add(account)
    await session.commit()
    return _Card(session, client, auth_headers, test_workspace.id, test_user.id, account)


# ---- Published bills -------------------------------------------------------


async def test_paid_by_the_payments_the_bank_lists(card):
    await card.bill(payments=[_listed("1000.00", "2026-12-08")])
    current = await card.current()
    assert _state(current) == ("paid", 1000, 0, 0)
    assert (current["due_date"], current["last_payment_date"]) == ("2026-12-12", "2026-12-08")
    assert await card.bills() == {"2026-12-12": current}


async def test_paid_by_the_credit_on_the_card(card):
    await card.bill()
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


async def test_a_payment_in_both_places_counts_once(card):
    await card.bill(payments=[_listed("400.00", "2026-12-08")])
    await card.pay("400", date(2026, 12, 9))
    assert _state(await card.current()) == ("partial", 400, 0, 600)


async def test_two_equal_payments_with_one_listed_count_twice(card):
    await card.bill(payments=[_listed("400.00", "2026-12-08")])
    await card.pay("400", date(2026, 12, 8))
    await card.pay("400", date(2026, 12, 9))
    assert _state(await card.current()) == ("partial", 800, 0, 200)


async def test_a_payment_listed_on_two_bills_counts_once(card):
    payment = _listed("400.00", "2026-12-08")
    await card.bill("700", date(2026, 11, 12), payments=[payment])
    await card.bill(payments=[payment])
    assert _state(await card.current()) == ("partial", 400, 0, 600)


async def test_a_payment_listed_on_two_bills_under_two_ids_counts_once(card):
    """A bank can list a payment on the bill before and on the bill after,
    each time under an id of its own."""
    await card.bill("700", date(2026, 11, 12), payments=[_listed("400.00", "2026-12-08", "p-1")])
    await card.bill(payments=[_listed("400.00", "2026-12-08", "p-2")])
    assert _state(await card.current()) == ("partial", 400, 0, 600)


async def test_two_equal_payments_on_one_bill_stay_two_when_another_lists_one(card):
    await card.bill("700", date(2026, 11, 12), payments=[_listed("400.00", "2026-12-08", "p-1")])
    await card.bill(payments=[
        _listed("400.00", "2026-12-08", "p-2"), _listed("400.00", "2026-12-08", "p-3"),
    ])
    assert _state(await card.current()) == ("partial", 800, 0, 200)


async def test_a_payment_without_id_listed_on_two_bills_counts_once(card):
    payment = _listed("300.00", "2026-12-08", None)
    await card.bill("700", date(2026, 11, 12), payments=[payment])
    # Two on the same bill are two payments.
    await card.bill(payments=[payment, payment])
    assert _state(await card.current()) == ("partial", 600, 0, 400)


@pytest.mark.parametrize("days", [(8, 12), (12, 8)])
async def test_every_listed_payment_finds_its_credit(card, today, days):
    """The credit of the 9th is the nearest to both, but only one of them has another."""
    today["today"] = date(2026, 12, 12)
    await card.bill(payments=[_listed("400.00", f"2026-12-{day:02}", f"p-{day}") for day in days])
    await card.pay("400", date(2026, 12, 4))
    await card.pay("400", date(2026, 12, 9))
    assert _state(await card.current()) == ("partial", 800, 0, 200)


async def test_a_listed_payment_takes_the_nearest_credit(card):
    """The credit of the 3rd paid the previous bill."""
    await card.bill("400", date(2026, 11, 12))
    await card.bill(payments=[_listed("400.00", "2026-12-08")])
    await card.pay("400", date(2026, 12, 3))
    await card.pay("400", date(2026, 12, 8))
    settled = await card.bills()
    assert _state(settled["2026-11-12"]) == ("paid", 400, 0, 0)
    assert _state(settled["2026-12-12"]) == ("partial", 400, 0, 600)


async def test_pending_payment_is_processing_not_paid(card):
    await card.bill()
    await card.pay("1000", date(2026, 12, 9), status="pending")
    current = await card.current()
    assert _state(current) == ("open", 0, 1000, 1000)
    assert current["last_payment_date"] is None


async def test_pending_payment_whose_debit_posted_is_paid(card, test_account):
    await card.bill()
    pair = uuid.uuid4()
    await card.pay("1000", date(2026, 12, 9), status="pending", transfer_pair_id=pair)
    await card.row("1000", date(2026, 12, 9), "debit", test_account.id, transfer_pair_id=pair)
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


async def test_paid_ahead_of_the_next_bill_is_not_paid_on_this_one(card, today):
    """#2557: the bill is paid on the 8th; the 500 of the 9th is for the next one."""
    await card.bill()
    await card.pay("1000", date(2026, 12, 8))
    await card.pay("500", date(2026, 12, 9))
    current = await card.current()
    assert _state(current) == ("paid", 1000, 0, 0)
    assert current["last_payment_date"] == "2026-12-08"


async def test_a_pending_payment_beyond_the_bill_is_not_processing_for_it(card):
    await card.bill()
    await card.pay("600", date(2026, 12, 8))
    await card.pay("900", date(2026, 12, 9), status="pending")
    assert _state(await card.current()) == ("partial", 600, 400, 400)


async def test_overdue_without_payment_stays_open(card, today):
    today["today"] = date(2026, 12, 20)
    await card.bill()
    current = await card.current()
    assert _state(current) == ("open", 0, 0, 1000)
    assert current["due_date"] == "2026-12-12"


async def test_previous_bills_payment_does_not_settle_this_one(card):
    await card.bill("1000", date(2026, 11, 12))
    await card.bill(payments=[_listed("1000.00", "2026-11-11")])
    await card.pay("1000", date(2026, 11, 11))
    bills = await card.bills()
    assert _state(bills["2026-11-12"]) == ("paid", 1000, 0, 0)
    assert _state(bills["2026-12-12"]) == ("open", 0, 0, 1000)


async def test_refund_does_not_settle(card, session):
    transfers = Category(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        name="Transfers", icon="x", color="#000000", treat_as_transfer=True,
    )
    session.add(transfers)
    await session.commit()
    await card.bill()
    await card.row("1000", date(2026, 12, 8), card_credit_kind=CARD_REFUND, category_id=transfers.id)
    await card.row("1000", date(2026, 12, 8), description="ESTORNO LOJA")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


async def test_ignored_payment_does_not_settle(card):
    await card.bill()
    await card.pay("1000", date(2026, 12, 8), is_ignored=True)
    assert _state(await card.current()) == ("open", 0, 0, 1000)


async def test_payment_on_the_due_day_of_a_card_that_closes_that_day(card, session, today):
    today["today"] = date(2026, 12, 12)
    card.account.statement_close_day = 12
    await session.commit()
    await card.bill()
    await card.pay("1000", date(2026, 12, 12))
    assert _state((await card.bills())["2026-12-12"]) == ("paid", 1000, 0, 0)


async def test_the_banks_closing_date_comes_before_the_close_day(card):
    await card.bill(raw_data={"billClosingDate": "2026-12-06"})
    await card.pay("1000", date(2026, 12, 5))
    assert _state(await card.current()) == ("open", 0, 0, 1000)


async def test_a_bill_still_open_for_purchases_has_no_settlement(card):
    await card.bill(payments=[_listed("1000.00", "2026-12-08")])
    await card.bill("50", date(2027, 1, 12))
    assert (await card.bills())["2027-01-12"] is None
    assert (await card.current())["due_date"] == "2026-12-12"


async def test_nothing_to_pay_is_paid(card):
    await card.bill("-20")
    assert _state(await card.current()) == ("paid", 0, 0, 0)


async def test_bill_in_another_currency_takes_only_its_own_payments(card):
    await card.bill("100", currency="USD", payments=[
        _listed("30.00", "2026-12-08", "p-1", "USD"), _listed("100.00", "2026-12-08", "p-2", "BRL"),
    ])
    await card.pay("70", date(2026, 12, 8))
    current = await card.current()
    assert _state(current) == ("partial", 30, 0, 70)
    assert current["currency"] == "USD"


async def test_bills_in_two_currencies_are_settled_apart(card):
    """They close on the same day, and the payment of one leaves the other as it was."""
    await card.bill("100", external_id="usd", currency="USD", payments=[
        _listed("100.00", "2026-12-08", "p-1", "USD"),
    ])
    await card.bill("100", external_id="brl")
    current = await card.current()
    assert (current["currency"], _state(current)) == ("BRL", ("open", 0, 0, 100))
    await card.pay("30", date(2026, 12, 8))
    response = await card.client.get(f"/api/accounts/{card.id}/bills", headers=card.headers)
    assert {b["currency"]: _state(b["settlement"]) for b in response.json()} == {
        "USD": ("paid", 100, 0, 0), "BRL": ("partial", 30, 0, 70),
    }


@pytest.mark.parametrize("payment_id", [None, "p-1"])
async def test_a_payment_listed_on_a_bill_in_another_currency_pays_its_own(card, payment_id):
    await card.bill("100", external_id="usd", currency="USD")
    await card.bill("100", external_id="brl", payments=[
        _listed("100.00", "2026-12-08", payment_id, "USD"), _listed("100.00", "2026-12-08", payment_id, "BRL"),
    ])
    response = await card.client.get(f"/api/accounts/{card.id}/bills", headers=card.headers)
    assert {b["currency"]: _state(b["settlement"]) for b in response.json()} == {
        "USD": ("paid", 100, 0, 0), "BRL": ("paid", 100, 0, 0),
    }


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("converted", [Decimal("540"), None])
async def test_a_credit_in_another_currency_pays_the_bill_in_it(card, listed, converted):
    payments = [_listed("100.00", "2026-12-08", "p-1", "USD")] if listed else None
    await card.bill("100", external_id="usd", currency="USD", payments=payments)
    await card.bill(external_id="brl")
    await card.pay("100", date(2026, 12, 8), currency="USD", amount_account=converted)
    response = await card.client.get(f"/api/accounts/{card.id}/bills", headers=card.headers)
    assert {b["currency"]: _state(b["settlement"]) for b in response.json()} == {
        "USD": ("paid", 100, 0, 0), "BRL": ("open", 0, 0, 1000),
    }


@pytest.mark.parametrize("usd_due", [date(2026, 11, 12), date(2026, 6, 12)])
async def test_a_credits_currency_counts_bills_that_were_not_asked_for(card, usd_due):
    """The June bill is older than the ones the account looks at."""
    await card.bill("100", usd_due, currency="USD")
    await card.bill()
    await card.pay("100", date(2026, 12, 8), currency="USD", amount_account=Decimal("540"))
    assert _state(await card.current()) == ("open", 0, 0, 1000)
    for limit in (1, 2):
        response = await card.client.get(
            f"/api/accounts/{card.id}/bills?limit={limit}", headers=card.headers
        )
        newest = next(b for b in response.json() if b["currency"] == "BRL")
        assert _state(newest["settlement"]) == ("open", 0, 0, 1000)


async def test_a_payment_listed_on_a_bill_that_was_not_asked_for_counts(card):
    await card.bill("700", date(2026, 11, 12), payments=[_listed("400.00", "2026-12-08")])
    await card.bill()
    current = await card.current()
    assert _state(current) == ("partial", 400, 0, 600)
    response = await card.client.get(f"/api/accounts/{card.id}/bills?limit=1", headers=card.headers)
    assert [(b["due_date"], b["settlement"]) for b in response.json()] == [("2026-12-12", current)]


async def test_a_credit_in_a_currency_without_bills_pays_converted(card):
    await card.bill()
    await card.pay("100", date(2026, 12, 8), currency="USD", amount_account=Decimal("540"))
    assert _state(await card.current()) == ("partial", 540, 0, 460)


async def test_the_oldest_bill_looked_at_keeps_a_payment_from_before_its_due_date(card, session):
    """Bills are read from September 1, and this one was paid on August 30."""
    card.account.statement_close_day, card.account.payment_due_day = 25, 2
    await session.commit()
    await card.bill(due=date(2026, 9, 2))
    assert _state(await card.current()) == ("open", 0, 0, 1000)
    await card.pay("1000", date(2026, 8, 30))
    assert await card.current() is None


@pytest.mark.parametrize("other_card", [False, True])
async def test_shared_line_card_is_overdue_only_when_alone(card, session, today, monkeypatch, other_card):
    # Both the account fallback and the settlement service use the same day.
    monkeypatch.setattr("app.services.account_service.app_today", lambda: today["today"])
    card.account.shared_balance_group = "line"
    if other_card:
        session.add(Account(
            id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
            name="Another Card", type="credit_card", balance=Decimal("0"), currency="BRL",
            shared_balance_group="line", statement_close_day=3, payment_due_day=12,
        ))
    await session.commit()
    await card.bill()
    assert _state(await card.current()) == ("open", 0, 0, 1000)
    today["today"] = date(2026, 12, 20)
    current = await card.current()
    if other_card:
        assert current is None
    else:
        assert _state(current) == ("open", 0, 0, 1000)
        assert current["due_date"] == "2026-12-12"


async def test_the_newest_bill_takes_a_late_payment_until_the_next_is_published(card, today):
    """January closed on the 3rd, but the bank has not published its bill."""
    today["today"] = date(2027, 1, 10)
    await card.bill()
    await card.pay("400", date(2027, 1, 8))
    assert _state(await card.current()) == ("partial", 400, 0, 600)
    await card.bill("1600", date(2027, 1, 12))
    bills = await card.bills()
    assert _state(bills["2026-12-12"]) == ("open", 0, 0, 1000)
    assert _state(bills["2027-01-12"]) == ("partial", 400, 0, 1200)


async def test_a_bill_from_before_the_last_cycle_is_shown_only_while_unpaid(card, today):
    """The bank has not published the bill that closed on January 3."""
    today["today"] = date(2027, 1, 10)
    await card.bill()
    assert _state(await card.current()) == ("open", 0, 0, 1000)
    await card.pay("1000", date(2026, 12, 20))
    assert await card.current() is None


# ---- No published bills ----------------------------------------------------


async def test_manual_card_follows_its_own_rows(card):
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.row("70", date(2026, 12, 5), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)
    await card.pay("400", date(2026, 12, 6))
    assert _state(await card.current()) == ("partial", 400, 0, 600)
    await card.pay("600", date(2026, 12, 7))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize(("amount", "state"), [
    ("400", ("partial", 400, 0, 600)), ("1000", ("paid", 1000, 0, 0)),
])
async def test_a_payment_moved_by_hand_to_the_bill_counts_once(
    card, session, connected, amount, state
):
    if connected:
        await _connect(card, session)
    await card.row("1000", date(2026, 11, 20), "debit")
    payment = await card.pay(amount, date(2026, 12, 8))
    before = await card.current()
    assert (_state(before), before["total_amount"]) == (state, 1000)
    response = await card.client.patch(
        f"/api/transactions/{payment.id}", headers=card.headers,
        json={"effective_bill_date": "2026-12-12"},
    )
    assert response.status_code == 200
    await session.refresh(payment)
    assert payment.effective_date == DUE
    assert await card.current() == before


@pytest.mark.parametrize("connected", [True, False])
async def test_a_previous_payment_moved_by_hand_stays_with_its_bill(card, session, connected):
    if connected:
        await _connect(card, session)
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("300", date(2026, 11, 11), effective_date=date(2026, 11, 12))
    await card.row("1000", date(2026, 11, 20), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


@pytest.mark.parametrize(("status", "paid"), [("posted", 1000), ("pending", 0)])
async def test_a_recurring_payment_counts_once_posted(card, status, paid):
    """On a manual card it is a real row; pending, it only holds the bank's place."""
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 8), source="recurring", status=status)
    assert (await card.current())["paid_amount"] == paid


async def test_manual_card_pays_older_debt_first(card):
    await card.row("300", date(2026, 10, 20), "debit")
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 6))
    assert _state(await card.current()) == ("partial", 700, 0, 300)


async def test_manual_card_previous_payment_is_not_this_bills(card):
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("300", date(2026, 11, 11))
    await card.row("1000", date(2026, 11, 20), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


async def test_manual_card_refund_reduces_the_bill_without_paying_it(card):
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.row("200", date(2026, 11, 25), description="ESTORNO LOJA")
    current = await card.current()
    assert _state(current) == ("open", 0, 0, 800)
    assert current["total_amount"] == 800


async def test_manual_card_past_due_keeps_the_next_due_date(card, today):
    today["today"] = date(2026, 12, 20)
    await card.row("1000", date(2026, 11, 20), "debit")
    assert await card.current() is None
    await card.pay("1000", date(2026, 12, 11))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


async def _connect(card, session) -> None:
    connection = BankConnection(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id, provider="test",
        external_id="item", institution_name="Bank", credentials={}, status="active",
    )
    session.add(connection)
    card.account.connection_id = connection.id
    await session.commit()


async def test_connected_card_without_bills_looks_one_cycle_back(card, session):
    await _connect(card, session)
    # The history starts with the payment of a bill whose purchases were never synced.
    await card.pay("900", date(2026, 10, 11))
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("300", date(2026, 11, 11))
    await card.row("1000", date(2026, 11, 20), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


@pytest.mark.parametrize("connected", [True, False])
async def test_a_payment_ahead_of_the_close_reduces_the_bill(card, session, connected):
    if connected:
        await _connect(card, session)
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("300", date(2026, 11, 11))
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("400", date(2026, 11, 28))
    assert _state(await card.current()) == ("open", 0, 0, 600)
    await card.pay("600", date(2026, 11, 30))
    assert _state(await card.current()) == ("paid", 0, 0, 0)


async def test_connected_card_paid_before_every_close_owes_only_the_newest_bill(card, session):
    await _connect(card, session)
    for month in (9, 10):
        await card.row("300", date(2026, month, 20), "debit")
        await card.pay("300", date(2026, month, 25))
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


@pytest.mark.parametrize("opening", ["500", "1500"])
async def test_an_opening_credit_of_a_synced_card_pays_no_bill(card, session, opening):
    await _connect(card, session)
    await card.row(opening, date(2026, 9, 1), source="opening_balance")
    await card.row("1000", date(2026, 11, 20), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


async def test_a_new_connection_pays_the_unseen_bill_before_the_open_one(card, session):
    """The history starts after November's close: the 900 pays the bill before it."""
    await _connect(card, session)
    await card.row("900", date(2026, 11, 4), "debit", source="opening_balance")
    await card.row("200", date(2026, 11, 5), "debit")
    await card.pay("900", date(2026, 11, 10))
    await card.row("100", date(2026, 11, 20), "debit")
    current = await card.current()
    assert (_state(current), current["total_amount"]) == (("open", 0, 0, 300), 300)


@pytest.mark.parametrize(("paid_on", "paid"), [(date(2026, 12, 8), 300), (date(2026, 11, 30), 0)])
async def test_a_payment_the_bank_never_listed_is_not_owed_again(card, session, paid_on, paid):
    """October's bill has no payment here, and the opening credit says the bank
    got it. The next one can be paid after the close or before it."""
    await _connect(card, session)
    await card.row("300", date(2026, 9, 1), source="opening_balance")
    await card.row("300", date(2026, 9, 20), "debit")
    await card.pay("300", date(2026, 10, 8))
    await card.row("300", date(2026, 10, 20), "debit")
    await card.row("300", date(2026, 11, 20), "debit")
    await card.pay("300", paid_on)
    assert _state(await card.current()) == ("paid", paid, 0, 0)


async def _connect_closing_on_the_20th(card, session, today) -> None:
    """Due on the 28th, read on November 26."""
    card.account.statement_close_day, card.account.payment_due_day = 20, 28
    today["today"] = date(2026, 11, 26)
    await _connect(card, session)


async def test_cards_of_different_lines_are_read_apart(card, session, client, auth_headers, today):
    await _connect_closing_on_the_20th(card, session, today)
    other = Account(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id, name="Other",
        type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, connection_id=card.account.connection_id,
    )
    session.add(other)
    await session.commit()
    for account_id in (card.id, other.id):
        await card.row("100", date(2026, 11, 5), "debit", account_id=account_id)

    listed = (await client.get("/api/accounts", headers=auth_headers)).json()

    assert [a["current_bill"]["remaining_amount"] for a in listed] == [100, 100]


async def test_a_payment_a_few_days_late_is_not_covered_by_an_opening_credit(card, session, today):
    await _connect_closing_on_the_20th(card, session, today)
    await card.row("300", date(2026, 9, 4), source="opening_balance")
    await card.row("300", date(2026, 10, 5), "debit")
    await card.row("300", date(2026, 11, 1), "debit")
    await card.pay("300", date(2026, 11, 3))
    assert _state(await card.current()) == ("open", 0, 0, 300)


async def test_paying_down_old_debt_never_pays_the_new_purchases(card, session, today):
    """3000 from before the history, 300 bought and 700 paid every month."""
    await _connect_closing_on_the_20th(card, session, today)
    await card.row("3000", date(2026, 7, 31), "debit", source="opening_balance")
    for month in (8, 9, 10, 11):
        await card.row("300", date(2026, month, 5), "debit")
        await card.pay("700", date(2026, month, 10))
    assert _state(await card.current()) == ("open", 0, 0, 300)


async def test_old_debt_paid_long_after_the_history_starts_pays_no_new_purchase(card, session, today):
    await _connect_closing_on_the_20th(card, session, today)
    await card.row("900", date(2026, 8, 14), "debit", source="opening_balance")
    await card.row("10", date(2026, 8, 15), "debit")
    await card.pay("10", date(2026, 8, 24))
    await card.row("200", date(2026, 10, 23), "debit")
    await card.pay("900", date(2026, 10, 27))
    await card.row("100", date(2026, 11, 5), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 300)


@pytest.mark.parametrize("refunded_on", [date(2026, 10, 15), date(2026, 10, 25)])
async def test_a_refund_on_a_synced_card_takes_its_part_of_the_older_bill(card, session, refunded_on):
    """Listed before or after the purchase, 100 back leaves 200 of 300 to pay."""
    await _connect(card, session)
    await card.row("900", date(2026, 1, 5), "debit", source="opening_balance")
    await card.row("100", refunded_on)
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("200", date(2026, 11, 11))
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


async def test_an_ignored_purchase_of_a_synced_card_owes_nothing(card, session):
    await _connect(card, session)
    await card.row("300", date(2026, 10, 20), "debit", is_ignored=True)
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


async def test_a_purchase_paid_the_day_it_was_made_is_paid(card, session):
    await _connect(card, session)
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("300", date(2026, 10, 20))
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 0, 0)


async def test_a_payment_older_than_the_page_loads_is_not_a_refund(card, session):
    await _connect(card, session)
    await card.row("2400", date(2026, 1, 20), "debit", source="opening_balance")
    await card.pay("2400", date(2026, 1, 25))
    await card.row("1000", date(2026, 11, 20), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


@pytest.mark.parametrize("unseen", ["purchases", "carried debt"])
async def test_paying_debt_from_before_the_history_does_not_reduce_the_bill(card, session, unseen):
    """The opening balance holds what was owed before the synced rows."""
    await _connect(card, session)
    await card.row("900", date(2026, 9, 1), "debit", source="opening_balance")
    if unseen == "carried debt":
        await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("900" if unseen == "purchases" else "1200", date(2026, 11, 11))
    await card.row("1000", date(2026, 11, 20), "debit")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


@pytest.mark.parametrize("connected", [True, False])
async def test_a_pending_payment_ahead_of_the_close_is_processing(card, session, connected):
    if connected:
        await _connect(card, session)
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 11, 30), status="pending")
    assert _state(await card.current()) == ("open", 0, 1000, 1000)


async def test_a_pending_payment_does_not_change_what_a_confirmed_one_pays(card, session):
    await _connect(card, session)
    await card.row("900", date(2026, 9, 1), "debit", source="opening_balance")
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 11, 30), status="pending")
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("paid", 1000, 1000, 0)


async def test_a_pending_payment_of_an_earlier_cycle_leaves_its_debt_owed(card):
    await card.row("300", date(2026, 10, 20), "debit")
    await card.pay("300", date(2026, 10, 30), status="pending")
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("1000", date(2026, 12, 8))
    assert _state(await card.current()) == ("partial", 700, 0, 300)


@pytest.mark.parametrize("connected", [True, False])
async def test_a_recurring_payment_the_bank_never_listed_changes_nothing(card, session, connected):
    if connected:
        await _connect(card, session)
    await card.row("1000", date(2026, 11, 20), "debit")
    await card.pay("500", date(2026, 11, 30), source="recurring", status="pending")
    assert _state(await card.current()) == ("open", 0, 0, 1000)


async def test_card_without_cycle_days_or_purchases_has_no_bill(card, session):
    assert await card.current() is None
    card.account.statement_close_day = None
    await session.commit()
    await card.row("1000", date(2026, 11, 20), "debit")
    assert await card.current() is None


# ---- Sync ------------------------------------------------------------------


async def test_sync_stores_payments_and_keeps_them_when_unreported(card, session):
    async def sync(payments) -> list | None:
        provider = AsyncMock()
        provider.get_bills.return_value = [
            BillData("bill-1", DUE, Decimal("1000"), payments=payments)
        ]
        stored = await _sync_credit_card_bills(session, card.user_id, card.account, provider, {})
        await session.commit()
        return stored["bill-1"].payments

    assert await sync(None) is None
    listed = [BillPaymentData(Decimal("1000.00"), date(2026, 12, 8), "BRL", "p-1")]
    assert await sync(listed) == [_listed("1000.00", "2026-12-08")]
    assert _state(await card.current()) == ("paid", 1000, 0, 0)
    assert await sync(None) == [_listed("1000.00", "2026-12-08")]
    assert await sync([]) == []


@pytest.mark.parametrize("sent, kept", [("600.004", "600.00"), ("600.005", "600.01")])
async def test_a_listed_payment_is_kept_with_the_cents_of_its_credit(card, session, sent, kept):
    """A plugin may send more decimals than the credit's column keeps."""
    provider = AsyncMock()
    provider.get_bills.return_value = [
        BillData("bill-1", DUE, Decimal("1000"), payments=[
            BillPaymentData(Decimal(sent), date(2026, 12, 8), "BRL", "p-1")
        ])
    ]
    stored = await _sync_credit_card_bills(session, card.user_id, card.account, provider, {})
    await card.pay(kept, date(2026, 12, 8))
    await session.refresh(stored["bill-1"])
    assert stored["bill-1"].payments == [_listed(kept, "2026-12-08")]
    current = await card.current()
    assert (current["status"], current["paid_amount"]) == ("partial", float(kept))


def test_plugin_bill_payments():
    bill = {"external_id": "b", "due_date": "2026-12-12", "total_amount": "10", "currency": "BRL"}
    assert Bill.model_validate(bill).to_data().payments is None
    paid = {**bill, "payments": [{"date": "2026-12-08", "amount": "10", "currency": "BRL"}]}
    assert Bill.model_validate(paid).to_data().payments == [
        BillPaymentData(Decimal("10"), date(2026, 12, 8), "BRL")
    ]


# ---- A past month's cut-off (the month sheet) -------------------------------


def _cutoff_card() -> Account:
    return Account(
        id=uuid.uuid4(), name="Card", type="credit_card", currency="BRL",
        statement_close_day=3, payment_due_day=12,
    )


def _october_bill(account: Account, **fields) -> CreditCardBill:
    return CreditCardBill(**{
        "id": uuid.uuid4(), "account_id": account.id, "due_date": date(2026, 10, 12),
        "total_amount": Decimal("90"), "currency": "BRL", **fields,
    })


def _credit(on, *, pending=False, confirmed_on=None) -> card_bill_status_service.PaymentCredit:
    return card_bill_status_service.PaymentCredit(
        transaction_id=uuid.uuid4(), currency="BRL", amount=Decimal("90"),
        account_amount=Decimal("90"), date=on, pending=pending, confirmed_on=confirmed_on,
    )


def _paid_in_october(account, bill, credits) -> Decimal:
    settlements = card_bill_status_service.settle_bills(
        account, [bill], credits, date(2026, 11, 12), currencies={"BRL"}, paid_by=date(2026, 10, 31),
    )
    return settlements[bill.id].paid_amount


@pytest.mark.parametrize(("ledger", "paid"), [(date(2026, 10, 31), Decimal("90")), (None, Decimal("0"))])
def test_a_ledger_payment_keeps_its_date_when_the_bank_lists_it_a_day_later(ledger, paid):
    account = _cutoff_card()
    bill = _october_bill(account, payments=[_listed("90.00", "2026-11-01")])
    credits = [_credit(ledger)] if ledger else []
    assert _paid_in_october(account, bill, credits) == paid


@pytest.mark.parametrize(("debited", "paid"), [(date(2026, 11, 2), Decimal("0")), (date(2026, 10, 31), Decimal("90"))])
def test_a_pending_credit_counts_from_the_day_its_debit_posted(debited, paid):
    account = _cutoff_card()
    bill = _october_bill(account)
    credits = [_credit(date(2026, 10, 31), confirmed_on=debited)]
    assert _paid_in_october(account, bill, credits) == paid


def test_a_cut_off_keeps_the_pair_the_merge_made():
    """Two listed payments of 90 and one ledger credit: the credit is the
    October 30 one, so the November 2 payment stays out of October."""
    account = _cutoff_card()
    bill = _october_bill(account, total_amount=Decimal("180"), payments=[
        _listed("90.00", "2026-10-30", "p-1"), _listed("90.00", "2026-11-02", "p-2"),
    ])
    assert _paid_in_october(account, bill, [_credit(date(2026, 10, 31))]) == Decimal("90")


def test_a_cut_off_tells_two_equal_payments_of_a_day_apart():
    """Listed on the same day, the ledger has one in October and one in November."""
    account = _cutoff_card()
    bill = _october_bill(account, total_amount=Decimal("180"), payments=[
        _listed("90.00", "2026-11-01", "p-1"), _listed("90.00", "2026-11-01", "p-2"),
    ])
    credits = [_credit(date(2026, 10, 31)), _credit(date(2026, 11, 2))]
    assert _paid_in_october(account, bill, credits) == Decimal("90")


def test_a_cut_off_settles_a_paid_bill_by_the_ledger_day():
    """Listed after the next bill closed, a payment the ledger shows on October
    31 still settles October's bill in October's sheet."""
    account = _cutoff_card()
    october = _october_bill(account)
    november = CreditCardBill(
        id=uuid.uuid4(), account_id=account.id, due_date=date(2026, 11, 12),
        total_amount=Decimal("50"), currency="BRL", payments=[_listed("90.00", "2026-11-04")],
    )
    settlements = card_bill_status_service.settle_bills(
        account, [october, november], [_credit(date(2026, 10, 31))], date(2026, 11, 12),
        currencies={"BRL"}, paid_by=date(2026, 10, 31),
    )
    assert settlements[october.id].paid_amount == Decimal("90")


async def test_a_cut_off_counts_a_payment_by_the_day_its_debit_posted(card, today):
    """The bank lists a payment on October 31; the card's credit posts on
    November 1, paired with the account's debit of October 31: October paid it."""
    today["today"] = date(2026, 11, 12)
    bill = CreditCardBill(
        user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
        due_date=date(2026, 10, 12), total_amount=Decimal("90"), currency="BRL",
        external_id="bill-oct", payments=[_listed("90.00", "2026-10-31")],
    )
    card.session.add(bill)
    checking = Account(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id, name="Checking",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    card.session.add(checking)
    await card.session.commit()
    pair = uuid.uuid4()
    await card.pay("90", date(2026, 11, 1), transfer_pair_id=pair)
    await card.row("90", date(2026, 10, 31), type="debit", account_id=checking.id, transfer_pair_id=pair)

    settlements = await card_bill_status_service.get_bill_settlements(
        card.session, card.account, [bill], paid_by=date(2026, 10, 31),
    )

    assert settlements[bill.id].paid_amount == Decimal("90")
