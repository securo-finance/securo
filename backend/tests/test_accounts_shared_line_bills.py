"""Issue #684: per-card open bill on shared credit lines in the account list.

Every card on one consolidated line repeats the contract-wide balance, so the
list also reports the card's own open bill (earliest due_date on or after
today). Non-shared cards and shared cards without an open bill get null.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.credit_card_bill import CreditCardBill
from app.models.fx_rate import FxRate
from app.models.transaction import CARD_PAYMENT, Transaction

SHARED_LINE = "test-provider:line-684"


async def _make_card(
    session: AsyncSession,
    user_id,
    workspace_id,
    name: str,
    external_id: str,
    *,
    shared: bool = True,
    currency: str = "BRL",
    opening: Decimal = Decimal("1500.00"),
) -> Account:
    """A manual credit card with an opening balance transaction."""
    account = Account(
        id=uuid.uuid4(),
        user_id=user_id,
        name=name,
        type="credit_card",
        shared_balance_group=SHARED_LINE if shared else None,
        currency=currency,
        external_id=external_id,
    )
    session.add(account)
    await session.flush()
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            account_id=account.id,
            description="OPENING BALANCE",
            amount=opening,
            date=app_today().replace(day=1),
            type="debit",
            source="opening_balance",
            currency=currency,
        )
    )
    await session.commit()
    await session.refresh(account)
    return account


async def _add_bill(
    session: AsyncSession,
    user_id,
    workspace_id,
    account_id,
    external_id: str,
    due_in_days: int,
    total,
    currency: str = "BRL",
):
    bill = CreditCardBill(
        id=uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account_id,
        external_id=external_id,
        due_date=app_today() + timedelta(days=due_in_days),
        total_amount=Decimal(str(total)),
        currency=currency,
    )
    session.add(bill)
    await session.commit()


@pytest.mark.asyncio
async def test_list_accounts_shared_line_per_card_open_bill(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Each card of a shared line reports its own open bill, not the line's balance."""
    one = await _make_card(session, test_user.id, test_workspace.id, "R684 Card One", "acc-684-1")
    two = await _make_card(session, test_user.id, test_workspace.id, "R684 Card Two", "acc-684-2")
    await _add_bill(session, test_user.id, test_workspace.id, one.id, "bill-1", 5, "820.50")
    await _add_bill(session, test_user.id, test_workspace.id, two.id, "bill-2", 12, "2140.00")

    resp = await client.get("/api/accounts", headers=auth_headers)
    assert resp.status_code == 200
    by_name = {a["name"]: a for a in resp.json()}
    card_one, card_two = by_name["R684 Card One"], by_name["R684 Card Two"]

    # The line's balance is still reported on both cards: that duplication is
    # what the sidebar hides now, not something the API stops sending.
    assert card_one["current_balance"] == pytest.approx(-1500.0)
    assert card_two["current_balance"] == pytest.approx(-1500.0)

    # Each card's row carries its own open bill.
    assert card_one["open_bill_total"] == pytest.approx(820.50)
    assert card_two["open_bill_total"] == pytest.approx(2140.00)
    # BRL is this user's primary currency: no separate primary field.
    assert card_one["open_bill_total_primary"] is None


@pytest.mark.asyncio
async def test_list_accounts_shared_line_earliest_open_bill_wins(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """With several open bills, the earliest due one is the card's open bill."""
    card = await _make_card(session, test_user.id, test_workspace.id, "R684 Card", "acc-684-3")
    await _add_bill(session, test_user.id, test_workspace.id, card.id, "bill-early", 3, "100.00")
    await _add_bill(session, test_user.id, test_workspace.id, card.id, "bill-late", 10, "900.00")

    resp = await client.get("/api/accounts", headers=auth_headers)
    card_row = next(a for a in resp.json() if a["name"] == "R684 Card")
    assert card_row["open_bill_total"] == pytest.approx(100.00)


@pytest.mark.asyncio
async def test_list_accounts_shared_line_no_open_bill_is_null(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Only past-due bills, or no bills at all: the row falls back to the balance."""
    past = await _make_card(session, test_user.id, test_workspace.id, "R684 Card Past", "acc-684-4")
    await _make_card(session, test_user.id, test_workspace.id, "R684 Card Bare", "acc-684-5")
    await _add_bill(session, test_user.id, test_workspace.id, past.id, "bill-past", -2, "300.00")

    resp = await client.get("/api/accounts", headers=auth_headers)
    by_name = {a["name"]: a for a in resp.json()}
    assert by_name["R684 Card Past"]["open_bill_total"] is None
    assert by_name["R684 Card Bare"]["open_bill_total"] is None
    # ...and the balance still shows as before.
    assert by_name["R684 Card Past"]["current_balance"] == pytest.approx(-1500.0)


@pytest.mark.asyncio
async def test_list_accounts_non_shared_card_has_no_open_bill(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The field is restricted to shared lines: a solo card reports null."""
    card = await _make_card(
        session, test_user.id, test_workspace.id, "R684 Solo Card", "acc-684-6", shared=False
    )
    await _add_bill(session, test_user.id, test_workspace.id, card.id, "bill-solo", 5, "700.00")

    resp = await client.get("/api/accounts", headers=auth_headers)
    card_row = next(a for a in resp.json() if a["name"] == "R684 Solo Card")
    assert card_row["open_bill_total"] is None
    assert card_row["open_bill_total_primary"] is None


@pytest.mark.asyncio
async def test_list_accounts_shared_line_open_bill_foreign_currency(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A foreign-currency card's bill converts with the same rate as its balance."""
    session.add(FxRate(
        base_currency="USD", quote_currency="BRL", date=app_today(),
        rate=Decimal("5.0"), source="test",
    ))
    await session.commit()
    card = await _make_card(
        session, test_user.id, test_workspace.id, "R684 USD Card", "acc-684-7",
        currency="USD", opening=Decimal("100.00"),
    )
    await _add_bill(
        session, test_user.id, test_workspace.id, card.id, "bill-usd", 5, "200.00", currency="USD"
    )

    resp = await client.get("/api/accounts", headers=auth_headers)
    card_row = next(a for a in resp.json() if a["name"] == "R684 USD Card")
    assert card_row["open_bill_total"] == pytest.approx(200.0)
    assert card_row["open_bill_total_primary"] == pytest.approx(1000.0)
    assert card_row["balance_primary"] == pytest.approx(-500.0)
    assert card_row["fx_fallback"] is False

    # The single-account route converts the same way as the list.
    single = (await client.get(f"/api/accounts/{card.id}", headers=auth_headers)).json()
    assert single["open_bill_total_primary"] == pytest.approx(1000.0)
    assert single["balance_primary"] == pytest.approx(-500.0)


async def _line_with_bills(session, user_id, workspace_id, *, second_bill: bool = True):
    """Two cards on one line, a 500 bill on each due in 4 days, closed 6 days ago;
    the line's balance also holds 2000 of installments due on later bills."""
    one = await _make_card(session, user_id, workspace_id, "R2582 Card One", "acc-2582-1", opening=Decimal("3000"))
    two = await _make_card(session, user_id, workspace_id, "R2582 Card Two", "acc-2582-2", opening=Decimal("3000"))
    closed = (app_today() - timedelta(days=6)).isoformat()
    for card, external_id in ((one, "bill-2582-1"), (two, "bill-2582-2"))[: 2 if second_bill else 1]:
        session.add(CreditCardBill(
            id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id, account_id=card.id,
            external_id=external_id, due_date=app_today() + timedelta(days=4),
            total_amount=Decimal("500"), currency="BRL", raw_data={"closingDate": closed},
        ))
    await session.commit()
    return one, two


async def _pay(session, user_id, card, amount: str, days_ago: int = 2, **fields):
    session.add(Transaction(
        id=uuid.uuid4(), user_id=user_id, account_id=card.id, description="PAGAMENTO FATURA",
        amount=Decimal(amount), date=app_today() - timedelta(days=days_ago), type="credit",
        source="manual", card_credit_kind=CARD_PAYMENT, **{"currency": "BRL", **fields},
    ))
    await session.commit()


async def _earlier_bill(session, user_id, workspace_id, card, external_id, total, *, currency="BRL", payments=None):
    session.add(CreditCardBill(
        id=uuid.uuid4(), user_id=user_id, workspace_id=workspace_id, account_id=card.id,
        external_id=external_id, due_date=app_today() - timedelta(days=26),
        total_amount=Decimal(total), currency=currency, payments=payments,
        raw_data={"closingDate": (app_today() - timedelta(days=36)).isoformat()},
    ))
    await session.commit()


async def _cards(client, auth_headers):
    resp = await client.get("/api/accounts", headers=auth_headers)
    assert resp.status_code == 200
    by_name = {a["name"]: a for a in resp.json()}
    return by_name["R2582 Card One"], by_name["R2582 Card Two"]


@pytest.mark.asyncio
async def test_a_shared_line_paid_before_its_due_date_owes_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The line's payment lands on one card; the line's bills are settled together (#2582)."""
    one, _ = await _line_with_bills(session, test_user.id, test_workspace.id)
    await _pay(session, test_user.id, one, "1000")

    card_one, card_two = await _cards(client, auth_headers)
    assert card_one["line_open_bill_total"] == pytest.approx(0)
    assert card_two["line_open_bill_total"] == pytest.approx(0)
    # Each card still reports its own bill, as the sidebar shows it (#684).
    assert card_one["open_bill_total"] == pytest.approx(500)
    assert card_two["open_bill_total"] == pytest.approx(500)

    single = await client.get(f"/api/accounts/{one.id}", headers=auth_headers)
    assert single.json()["line_open_bill_total"] == pytest.approx(0)


@pytest.mark.asyncio
async def test_a_shared_line_partly_paid_owes_the_rest(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    one, two = await _line_with_bills(session, test_user.id, test_workspace.id)
    await _pay(session, test_user.id, one, "350")
    await _pay(session, test_user.id, two, "250", days_ago=1)
    # A payment before the bills closed is for the bill before them.
    await _pay(session, test_user.id, two, "900", days_ago=10)

    card_one, card_two = await _cards(client, auth_headers)
    assert card_one["line_open_bill_total"] == pytest.approx(400)
    assert card_two["line_open_bill_total"] == pytest.approx(400)


@pytest.mark.asyncio
async def test_a_shared_line_with_a_card_without_a_bill_is_unknown(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    one, _ = await _line_with_bills(session, test_user.id, test_workspace.id, second_bill=False)
    await _pay(session, test_user.id, one, "500")

    card_one, card_two = await _cards(client, auth_headers)
    assert card_one["line_open_bill_total"] is None
    assert card_two["line_open_bill_total"] is None


@pytest.mark.asyncio
async def test_a_card_off_a_shared_line_has_no_line_bill(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    await _make_card(session, test_user.id, test_workspace.id, "R2582 Solo", "acc-2582-s", shared=False)
    resp = await client.get("/api/accounts", headers=auth_headers)
    solo = next(a for a in resp.json() if a["name"] == "R2582 Solo")
    assert solo["line_open_bill_total"] is None


@pytest.mark.asyncio
async def test_a_shared_line_payment_listed_on_an_earlier_bill_counts(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The bank may list the line's payment on the bill before, with no credit row."""
    one, _ = await _line_with_bills(session, test_user.id, test_workspace.id)
    listed = {
        "external_id": "p-2582", "amount": "1000.00", "currency": "BRL",
        "date": (app_today() - timedelta(days=2)).isoformat(),
    }
    await _earlier_bill(session, test_user.id, test_workspace.id, one, "bill-2582-0", "300", payments=[listed])

    card_one, card_two = await _cards(client, auth_headers)
    assert card_one["line_open_bill_total"] == pytest.approx(0)
    assert card_two["line_open_bill_total"] == pytest.approx(0)


@pytest.mark.asyncio
async def test_a_shared_line_leaves_a_credit_to_its_own_currency_bills(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A USD credit on a card that has had USD bills pays those, not the BRL line (as settle_bills)."""
    one, two = await _line_with_bills(session, test_user.id, test_workspace.id)
    await _earlier_bill(session, test_user.id, test_workspace.id, one, "bill-2582-usd", "100", currency="USD")
    await _pay(session, test_user.id, one, "100", currency="USD", amount_account=Decimal("540"))
    # Card two never had a USD bill: its USD credit pays the line, converted.
    await _pay(session, test_user.id, two, "50", currency="USD", amount_account=Decimal("270"))

    card_one, _ = await _cards(client, auth_headers)
    assert card_one["line_open_bill_total"] == pytest.approx(730)
