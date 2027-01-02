"""A scheduled payment the bank paid under a new id stops counting (#1735).

Itaú lists a scheduled loan installment through Pluggy as a pending row and
reports the debit that pays it as a separate posted row, with another id,
another operation type and another text, so the pending↔posted twin match
never pairs them. Pluggy drops a scheduled payment from its feed once it is
paid or cancelled. When the re-read by date no longer returns the pending row
and exactly one posted row of the same amount, direction and currency landed
within a few days, the pending row goes. Anything ambiguous stays.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.providers.base import AccountData, TransactionData
from app.services.connection_service import PENDING_CATCH_UP_KEY, sync_connection
from app.services.fx_rate_service import ACCOUNT_AMOUNT_FROM_USER

ACCOUNT_EXT_ID = "checking-1"
AMOUNT = Decimal("970.81")
SCHEDULED_TEXT = "Saída FINANC IMOBILIARIO 008/3"
DEBIT_TEXT = "Parcela 008 de 36 Crédito com Garantia de Imóvel"


async def _setup(session: AsyncSession, user_id):
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user_id, provider="test",
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        institution_name="Itaú", credentials={"token": "fake"},
        status="active",
        settings={PENDING_CATCH_UP_KEY: datetime.now(timezone.utc).isoformat()},
        last_sync_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    account = Account(
        id=uuid.uuid4(), user_id=user_id, connection_id=conn.id,
        external_id=ACCOUNT_EXT_ID, name="Checking", type="checking",
        balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    return conn, account


def _scheduled(session, user_id, account, external_id="sched-1", days_ago=0, **overrides):
    fields = dict(
        id=uuid.uuid4(), user_id=user_id, account_id=account.id,
        external_id=external_id, description=SCHEDULED_TEXT,
        original_description=SCHEDULED_TEXT, amount=AMOUNT,
        date=app_today() - timedelta(days=days_ago), type="debit",
        currency="BRL", source="sync", status="pending",
        raw_data={"operationType": "CONVENIO_ARRECADACAO"},
        created_at=datetime.now(timezone.utc) - timedelta(days=13),
    )
    fields.update(overrides)
    tx = Transaction(**fields)
    session.add(tx)
    return tx


def _debit(external_id="debit-1", days_ago=0, *, status="posted", description=DEBIT_TEXT,
           amount=AMOUNT, type="debit", currency="BRL") -> TransactionData:
    return TransactionData(
        external_id=external_id, description=description, amount=amount,
        date=app_today() - timedelta(days=days_ago), type=type,
        currency=currency, status=status,
    )


def _provider(listed=(), reread=()):
    provider = AsyncMock()
    provider.rereads_by_date = True
    provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    provider.get_accounts = AsyncMock(return_value=[
        AccountData(external_id=ACCOUNT_EXT_ID, name="Checking", type="checking",
                    balance=Decimal("0"), currency="BRL"),
    ])
    provider.get_bills = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_transactions = AsyncMock(return_value=list(listed))
    provider.get_transactions_by_date = AsyncMock(return_value=list(reread))
    return provider


async def _sync(session, conn, workspace_id, user_id, provider):
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, workspace_id, user_id)


async def _rows(session, account):
    return {
        tx.external_id: tx
        for tx in (await session.execute(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.source == "sync",
            )
        )).scalars()
    }


@pytest.mark.asyncio
async def test_scheduled_installment_paid_under_a_new_id_counts_once(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    rows = await _rows(session, account)
    assert set(rows) == {"debit-1"}
    assert rows["debit-1"].status == "posted"
    assert rows["debit-1"].description == DEBIT_TEXT


@pytest.mark.asyncio
async def test_debit_on_the_next_business_day_still_pays_it(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, days_ago=3)
    await session.commit()

    debit = _debit(days_ago=0)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"debit-1"}


@pytest.mark.asyncio
async def test_scheduled_row_the_provider_still_lists_stays(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    debit = _debit()
    still_scheduled = _debit("sched-1", status="pending", description=SCHEDULED_TEXT)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit, still_scheduled]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_failed_reread_is_no_evidence(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    provider = _provider(listed=[_debit()])
    provider.get_transactions_by_date.side_effect = RuntimeError("timeout")
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_different_amount_does_not_pay_it(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    debit = _debit(amount=Decimal("970.80"))
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_debit_too_far_from_the_date_does_not_pay_it(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, days_ago=10)
    await session.commit()

    debit = _debit(days_ago=0)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_two_equal_debits_leave_the_scheduled_row_alone(
    session: AsyncSession, test_user, test_workspace,
):
    """Two real payments of the same amount: which one paid it is unknown."""
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    debits = [_debit("debit-1"), _debit("debit-2", description="PIX ENVIADO JOAO")]
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=debits, reread=debits))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1", "debit-2"}


@pytest.mark.asyncio
async def test_two_scheduled_rows_one_debit_leave_both_alone(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, "sched-1")
    _scheduled(session, test_user.id, account, "sched-2", description="Saída CONSORCIO 004/60",
               original_description="Saída CONSORCIO 004/60")
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "sched-2", "debit-1"}


@pytest.mark.asyncio
async def test_scheduled_row_the_user_worked_on_stays(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, notes="installment 8, check the contract")
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_flagged_scheduled_row_stays(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, is_flagged=True)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_scheduled_row_left_out_of_pnl_stays(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, exclude_from_pnl=True)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    rows = await _rows(session, account)
    assert set(rows) == {"sched-1", "debit-1"}
    assert rows["debit-1"].exclude_from_pnl is False


@pytest.mark.asyncio
async def test_scheduled_row_linked_to_a_reimbursement_stays(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    scheduled = _scheduled(session, test_user.id, account)
    refund = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        description="REEMBOLSO", amount=AMOUNT, date=app_today(), type="credit",
        currency="BRL", source="manual", status="posted",
    )
    session.add(refund)
    await session.flush()
    session.add(ReimbursementAllocation(
        workspace_id=test_workspace.id, anchor_id=scheduled.id,
        counterpart_id=refund.id, amount=AMOUNT,
    ))
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_second_sync_of_the_same_feed_changes_nothing(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))
    first = {ext: tx.id for ext, tx in (await _rows(session, account)).items()}
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert first.keys() == {"debit-1"}
    assert {ext: tx.id for ext, tx in (await _rows(session, account)).items()} == first


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"transfer_pair_id": uuid.uuid4()}, id="transfer-pair"),
        pytest.param(
            {"amount_primary_typed": AMOUNT, "amount_primary_typed_currency": "BRL"},
            id="typed-conversion",
        ),
        pytest.param(
            {"amount_account": AMOUNT, "amount_account_source": ACCOUNT_AMOUNT_FROM_USER},
            id="typed-account-amount",
        ),
    ],
)
@pytest.mark.asyncio
async def test_scheduled_row_the_user_tied_or_converted_stays(
    session: AsyncSession, test_user, test_workspace, overrides,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, **overrides)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_debit_in_another_currency_does_not_pay_it(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    debit = _debit(currency="USD")
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_credit_of_the_same_amount_does_not_pay_it(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    await session.commit()

    credit = _debit(type="credit", description="PIX RECEBIDO")
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[credit], reread=[credit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_only_the_scheduled_row_within_the_window_goes(
    session: AsyncSession, test_user, test_workspace,
):
    """Nine days apart, one debit: the other row is too far to claim it."""
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, "sched-1", days_ago=0)
    _scheduled(session, test_user.id, account, "sched-2", days_ago=9)
    await session.commit()

    debit = _debit(days_ago=0)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-2", "debit-1"}


@pytest.mark.asyncio
async def test_a_stored_debit_the_provider_lists_as_pending_again_does_not_pay_it(
    session: AsyncSession, test_user, test_workspace,
):
    """Stored as posted, returned as pending: not a payment the bank confirms."""
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        external_id="debit-1", description=DEBIT_TEXT, original_description=DEBIT_TEXT,
        amount=AMOUNT, date=app_today(), type="debit", currency="BRL",
        source="sync", status="posted",
    ))
    await session.commit()

    debit = _debit(status="pending")
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_debit_the_provider_revised_is_matched_on_its_new_amount(
    session: AsyncSession, test_user, test_workspace,
):
    """Stored at the installment's amount, returned by the re-read at another."""
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account)
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, account_id=account.id,
        external_id="debit-1", description=DEBIT_TEXT, original_description=DEBIT_TEXT,
        amount=AMOUNT, date=app_today(), type="debit", currency="BRL",
        source="sync", status="posted",
    ))
    await session.commit()

    revised = _debit(amount=Decimal("975.00"))
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[], reread=[revised]))

    rows = await _rows(session, account)
    assert set(rows) == {"sched-1", "debit-1"}
    assert rows["debit-1"].amount == AMOUNT


@pytest.mark.asyncio
async def test_a_row_of_another_feed_on_the_same_account_stays(
    session: AsyncSession, test_user, test_workspace,
):
    # A joint account taken over by a new feed: the old feed's row is not in
    # this feed's namespace, so its absence here proves nothing.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, source_connection_id=uuid.uuid4())
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_debit_an_equal_listed_installment_could_take_pays_neither(
    session: AsyncSession, test_user, test_workspace,
):
    # sched-2 is still listed and fits the same debit: dropping sched-1 now
    # would let that debit pay sched-2 too once it leaves the feed.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, "sched-1", source_connection_id=conn.id)
    _scheduled(session, test_user.id, account, "sched-2", source_connection_id=conn.id)
    await session.commit()

    debit = _debit()
    still_listed = _debit("sched-2", status="pending", description=SCHEDULED_TEXT)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit, still_listed], reread=[debit, still_listed]))

    assert set(await _rows(session, account)) == {"sched-1", "sched-2", "debit-1"}


@pytest.mark.asyncio
async def test_a_listed_installment_near_the_debit_but_far_from_the_gone_one_claims_it(
    session: AsyncSession, test_user, test_workspace,
):
    # sched-1 nine days ago, sched-2 today, the debit four days ago: it fits
    # both, so the one still listed counts as a rival though it is more than
    # five days from sched-1.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, "sched-1", days_ago=9,
               source_connection_id=conn.id)
    _scheduled(session, test_user.id, account, "sched-2", source_connection_id=conn.id)
    await session.commit()

    debit = _debit(days_ago=4)
    still_listed = _debit("sched-2", status="pending", description=SCHEDULED_TEXT)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit, still_listed], reread=[debit, still_listed]))

    assert set(await _rows(session, account)) == {"sched-1", "sched-2", "debit-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("hold_id", ["debit-1", "hold-1"])
async def test_a_debit_that_settled_another_pending_row_this_sync_pays_nothing_else(
    session: AsyncSession, test_user, test_workspace, hold_id,
):
    # The debit settles its own pending row (same id, or its twin under
    # another id) in the listing; it cannot also pay the scheduled row.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, "sched-1", source_connection_id=conn.id)
    _scheduled(session, test_user.id, account, hold_id, description=DEBIT_TEXT,
               original_description=DEBIT_TEXT, raw_data={},
               source_connection_id=conn.id)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    rows = await _rows(session, account)
    assert set(rows) == {"sched-1", "debit-1"}
    assert rows["debit-1"].status == "posted"
    assert rows["sched-1"].status == "pending"


@pytest.mark.asyncio
async def test_an_equal_debit_returned_but_not_stored_makes_it_ambiguous(
    session: AsyncSession, test_user, test_workspace,
):
    # debit-2 is returned by the re-read but was never stored here (the user
    # deleted it long ago): it could be the payer as well, so nothing goes.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, source_connection_id=conn.id)
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit, _debit("debit-2", days_ago=2)]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_row_the_provider_dated_before_the_reread_stays(
    session: AsyncSession, test_user, test_workspace,
):
    # Stored today, but the provider dated it 60 days ago (as a card
    # installment carries its purchase date): the re-read from 45 days back
    # never asked for it, so its absence proves nothing.
    conn, account = await _setup(session, test_user.id)
    provider_date = (app_today() - timedelta(days=60)).isoformat()
    _scheduled(session, test_user.id, account, source_connection_id=conn.id,
               raw_data={"date": f"{provider_date}T03:00:00.000Z"})
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}


@pytest.mark.asyncio
async def test_a_debit_one_read_calls_pending_does_not_pay_it(
    session: AsyncSession, test_user, test_workspace,
):
    # The listing calls the debit posted and the re-read calls it pending:
    # the provider has not settled on it, so it pays nothing yet.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, source_connection_id=conn.id)
    await session.commit()

    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[_debit()], reread=[_debit(status="pending")]))

    assert "sched-1" in await _rows(session, account)


@pytest.mark.asyncio
@pytest.mark.parametrize("rival", ["dated_before_reread", "other_feed"])
async def test_a_gone_row_not_judged_here_still_claims_the_debit(
    session: AsyncSession, test_user, test_workspace, rival,
):
    # sched-2 also left the feed, but is not judged here: the provider dated
    # it before the re-read, or it belongs to another feed. It still fits the
    # one debit, so the debit could have paid either and both stay.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, "sched-1", source_connection_id=conn.id)
    if rival == "dated_before_reread":
        provider_date = (app_today() - timedelta(days=60)).isoformat()
        _scheduled(session, test_user.id, account, "sched-2", source_connection_id=conn.id,
                   raw_data={"date": f"{provider_date}T03:00:00.000Z"})
    else:
        _scheduled(session, test_user.id, account, "sched-2",
                   source_connection_id=uuid.uuid4())
    await session.commit()

    debit = _debit()
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit], reread=[debit]))

    assert set(await _rows(session, account)) == {"sched-1", "sched-2", "debit-1"}


@pytest.mark.asyncio
async def test_a_debit_the_listing_calls_pending_does_not_pay_it_without_pending_import(
    session: AsyncSession, test_user, test_workspace,
):
    # With pending rows not imported, the listing's pending entries are
    # dropped before the scheduled check; the listing still called the
    # stored debit pending, so it pays nothing yet.
    conn, account = await _setup(session, test_user.id)
    conn.settings = {**conn.settings, "import_pending": False}
    _scheduled(session, test_user.id, account, source_connection_id=conn.id)
    _scheduled(session, test_user.id, account, "debit-1", description=DEBIT_TEXT,
               original_description=DEBIT_TEXT, raw_data={}, status="posted",
               source_connection_id=conn.id)
    await session.commit()

    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[_debit(status="pending")], reread=[_debit()]))

    assert "sched-1" in await _rows(session, account)


@pytest.mark.asyncio
async def test_a_pending_credit_that_left_the_feed_stays(
    session: AsyncSession, test_user, test_workspace,
):
    # A scheduled payment leaves the account; an expected credit that left
    # the feed is not taken as paid by an equal credit.
    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, source_connection_id=conn.id, type="credit")
    await session.commit()

    credit = _debit("credit-1", type="credit", description="TED RECEBIDA")
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[credit], reread=[credit]))

    assert set(await _rows(session, account)) == {"sched-1", "credit-1"}


@pytest.mark.asyncio
async def test_an_equal_debit_the_person_deleted_still_makes_it_ambiguous(
    session: AsyncSession, test_user, test_workspace,
):
    # The person deleted debit-2 (#2277): it is not imported again, but the
    # provider still returns it, so it could be the payer as well and the
    # scheduled row stays.
    from app.models.deleted_synced_transaction import DeletedSyncedTransaction

    conn, account = await _setup(session, test_user.id)
    _scheduled(session, test_user.id, account, source_connection_id=conn.id)
    session.add(DeletedSyncedTransaction(
        workspace_id=test_workspace.id, account_id=account.id, external_id="debit-2"
    ))
    await session.commit()

    debit, deleted = _debit(), _debit("debit-2", days_ago=2)
    await _sync(session, conn, test_workspace.id, test_user.id,
                _provider(listed=[debit, deleted], reread=[debit, deleted]))

    assert set(await _rows(session, account)) == {"sched-1", "debit-1"}
