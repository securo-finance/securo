"""Projected installments of a connected card's purchase.

A provider that lists only the installment of the open bill leaves the months
after it empty. ``refresh_installment_projections`` writes the installments
still to come from the latest one the bank sent, as pending sync rows that
forecasts already read, and drops each one when the real installment lands.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.providers.base import TransactionData
from app.services import connection_service
from app.services.account_service import sync_opening_balance_for_connected_account
from app.services.installment_projection_service import (
    PROJECTION_PREFIX,
    is_projection,
    refresh_installment_projections,
)
from app.services.loan_schedule import add_months

PURCHASE_TOTAL = Decimal("1200.00")


async def _card(session, user, workspace, *, connected: bool = True, kind: str = "credit_card") -> Account:
    connection_id = None
    if connected:
        conn = BankConnection(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
            external_id=f"ext-{uuid.uuid4().hex[:8]}", institution_name="Card Bank",
            credentials={}, status="active",
            last_sync_at=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc),
        )
        session.add(conn)
        await session.flush()
        connection_id = conn.id
    card = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        connection_id=connection_id, name="Card", type=kind,
        balance=Decimal("500"), currency="BRL",
    )
    session.add(card)
    await session.commit()
    return card


def _installment(
    card: Account, number: int, *, on, due, category_id: Optional[uuid.UUID] = None,
    description: Optional[str] = None,
) -> Transaction:
    purchased = add_months(on, -(number - 1))
    return Transaction(
        id=uuid.uuid4(), user_id=card.user_id, workspace_id=card.workspace_id,
        account_id=card.id, external_id=f"pluggy-{uuid.uuid4().hex[:8]}",
        description=description or "STORE*ONLINE",
        amount=Decimal("100.00"), currency="BRL", date=on, effective_date=due,
        type="debit", source="sync", status="posted", category_id=category_id,
        installment_number=number, total_installments=12,
        installment_purchase_date=purchased,
        installment_total_amount=PURCHASE_TOTAL,
        created_at=datetime.now(timezone.utc),
    )


async def _projections(session, card: Account) -> list[Transaction]:
    rows = (
        await session.execute(
            select(Transaction)
            .where(
                Transaction.account_id == card.id,
                Transaction.external_id.like(f"{PROJECTION_PREFIX}%"),
            )
            .order_by(Transaction.installment_number)
        )
    ).scalars().all()
    return list(rows)


def _billed_this_month():
    """Installment 5 of 12: dated ten days ago, its bill due in five days."""
    today = app_today()
    return today - timedelta(days=10), today + timedelta(days=5)


@pytest.mark.asyncio
async def test_projects_the_installments_after_the_latest_one_sent(
    session, test_user, test_workspace, test_categories
):
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    category = test_categories[0]
    session.add(_installment(card, 4, on=add_months(on, -1), due=add_months(due, -1)))
    session.add(_installment(
        card, 5, on=on, due=due, category_id=category.id,
        description="STORE*ONLINE 05/12",
    ))
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    projected = await _projections(session, card)
    assert [tx.installment_number for tx in projected] == [6, 7, 8, 9, 10, 11, 12]
    for months, tx in enumerate(projected, start=1):
        assert is_projection(tx)
        assert tx.source == "sync"
        assert tx.status == "pending"
        assert tx.amount == Decimal("100.00")
        assert tx.total_installments == 12
        assert tx.installment_total_amount == PURCHASE_TOTAL
        assert tx.installment_purchase_date == add_months(on, -4)
        assert tx.category_id == category.id
        assert tx.effective_date == add_months(due, months)
        assert tx.date == max(add_months(on, months), app_today() + timedelta(days=1))
        assert tx.date > app_today()
        assert tx.description == f"STORE*ONLINE {tx.installment_number:02d}/12"


@pytest.mark.asyncio
async def test_the_real_installment_replaces_its_projection(
    session, test_user, test_workspace
):
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()
    await refresh_installment_projections(session, card)
    await session.commit()
    seventh = next(
        tx for tx in await _projections(session, card) if tx.installment_number == 7
    )

    session.add(_installment(card, 6, on=add_months(on, 1), due=add_months(due, 1)))
    await session.commit()
    await refresh_installment_projections(session, card)
    await session.commit()

    projected = await _projections(session, card)
    assert [tx.installment_number for tx in projected] == [7, 8, 9, 10, 11, 12]
    # Rewritten in place, not deleted and written again.
    assert projected[0].id == seventh.id
    sixth = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == card.id, Transaction.installment_number == 6
            )
        )
    ).scalars().all()
    assert len(sixth) == 1 and not is_projection(sixth[0])


@pytest.mark.asyncio
async def test_running_again_changes_nothing(session, test_user, test_workspace):
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()
    first = [(tx.id, tx.external_id) for tx in await _projections(session, card)]
    await refresh_installment_projections(session, card)
    await session.commit()

    assert [(tx.id, tx.external_id) for tx in await _projections(session, card)] == first


@pytest.mark.asyncio
async def test_an_ignored_projection_stays_ignored_and_single(
    session, test_user, test_workspace
):
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()
    await refresh_installment_projections(session, card)
    await session.commit()
    projected = await _projections(session, card)
    projected[0].is_ignored = True
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    again = await _projections(session, card)
    assert len(again) == 7
    assert [tx.is_ignored for tx in again] == [True] + [False] * 6


@pytest.mark.asyncio
async def test_a_finished_purchase_is_not_projected(
    session, test_user, test_workspace
):
    """Nothing after the last installment."""
    card = await _card(session, test_user, test_workspace)
    today = app_today()
    session.add(_installment(card, 12, on=today - timedelta(days=10), due=today + timedelta(days=5)))
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    assert await _projections(session, card) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("months_ago", [2, 3, 7])
async def test_a_purchase_whose_next_installment_never_came_is_not_projected(
    session, test_user, test_workspace, months_ago
):
    """Installment 1 of 8 and then nothing, while later bills came due: the
    purchase was cancelled (the bank refunded it the same day), so none of
    its installments will come."""
    card = await _card(session, test_user, test_workspace)
    today = app_today()
    on = add_months(today, -months_ago) - timedelta(days=10)
    first = _installment(card, 1, on=on, due=on + timedelta(days=24))
    first.total_installments = 8
    session.add(first)
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    assert await _projections(session, card) == []


@pytest.mark.asyncio
async def test_a_projection_goes_when_its_purchase_stops(
    session, test_user, test_workspace
):
    """Projected while current; once the next bill is due without the next
    installment, the projections already written are deleted."""
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()
    await refresh_installment_projections(session, card)
    await session.commit()
    assert len(await _projections(session, card)) == 7

    with patch(
        "app.services.installment_projection_service.app_today",
        return_value=add_months(due, 1),
    ):
        await refresh_installment_projections(session, card)
    await session.commit()

    assert await _projections(session, card) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("connected", "kind"), [(False, "credit_card"), (True, "checking")])
async def test_only_a_connected_card_projects(
    session, test_user, test_workspace, connected, kind
):
    card = await _card(session, test_user, test_workspace, connected=connected, kind=kind)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    assert await _projections(session, card) == []


@pytest.mark.asyncio
async def test_projections_leave_the_opening_balance_alone(
    session, test_user, test_workspace
):
    """The provider balance is today's: rows dated after today stay out of it."""
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()

    async def opening() -> tuple[str, Decimal]:
        await sync_opening_balance_for_connected_account(session, card)
        await session.commit()
        row = (
            await session.execute(
                select(Transaction).where(
                    Transaction.account_id == card.id,
                    Transaction.source == "opening_balance",
                )
            )
        ).scalar_one()
        return (row.type, row.amount)

    before = await opening()
    await refresh_installment_projections(session, card)
    await session.commit()

    assert await opening() == before


@pytest.mark.asyncio
async def test_sync_matching_never_takes_a_projection_for_the_real_installment(
    session, test_user, test_workspace
):
    """Same purchase, number, amount and type: the fingerprint match of a
    provider row would take the projection without the synthetic-row guard."""
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    session.add(_installment(card, 5, on=on, due=due))
    await session.commit()
    await refresh_installment_projections(session, card)
    await session.commit()
    sixth = (await _projections(session, card))[0]

    incoming = TransactionData(
        external_id="pluggy-real-6",
        description="STORE*ONLINE",
        amount=Decimal("100.00"),
        date=sixth.date,
        type="debit",
        currency="BRL",
        status="posted",
        installment_number=6,
        total_installments=12,
        installment_total_amount=PURCHASE_TOTAL,
        installment_purchase_date=sixth.installment_purchase_date,
    )
    dup = await connection_service._find_synced_duplicate(
        session, card.id, incoming, {"pluggy-real-6"},
        incoming_batch=[incoming], provider="pluggy",
    )

    assert dup is None


@pytest.mark.asyncio
async def test_installments_dated_a_day_off_their_purchase_are_one_purchase(
    session, test_user, test_workspace
):
    """A bank that dates the first installment's purchase on the 11th and the
    others on the 12th, rounds the first apart and sends no purchase total:
    still one purchase, with its last installment projected once."""
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    first = _installment(card, 1, on=add_months(on, -4), due=add_months(due, -4))
    first.installment_purchase_date = add_months(on, -4) - timedelta(days=1)
    first.amount = Decimal("50.03")
    session.add(first)
    for number in (2, 3, 4, 5):
        later = _installment(
            card, number, on=add_months(on, number - 5), due=add_months(due, number - 5)
        )
        later.installment_purchase_date = add_months(on, -4)
        later.amount = Decimal("50.00")
        session.add(later)
    for tx in session.new:
        tx.total_installments = 6
        tx.installment_total_amount = None
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    projected = await _projections(session, card)
    assert [(tx.installment_number, tx.amount) for tx in projected] == [(6, Decimal("50.00"))]


@pytest.mark.asyncio
async def test_two_equal_purchases_on_close_days_stay_two(
    session, test_user, test_workspace
):
    """Both sent their own installment 5: each projects its own 6 to 12."""
    card = await _card(session, test_user, test_workspace)
    on, due = _billed_this_month()
    one = _installment(card, 5, on=on, due=due)
    other = _installment(card, 5, on=on, due=due)
    other.installment_purchase_date = add_months(on, -4) + timedelta(days=1)
    session.add_all([one, other])
    await session.commit()

    await refresh_installment_projections(session, card)
    await session.commit()

    projected = await _projections(session, card)
    assert len(projected) == 14
    assert len({tx.external_id for tx in projected}) == 14
