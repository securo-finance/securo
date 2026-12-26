"""Tests for manual installment transactions.

Covers the series creation helper, the single-installment create path, and
the this/future/all scoped update + delete behavior.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.transaction import (
    InstallmentSeriesCreate,
    TransactionCreate,
    TransactionUpdate,
)
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import group_service
from app.services.transaction_service import (
    create_installment_series,
    create_transaction,
    delete_transaction,
    get_transaction,
    update_transaction,
)


@pytest_asyncio.fixture
async def installment_account(session: AsyncSession, test_user) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Installment Acc",
        type="checking",
        balance=Decimal("10000"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


def _series_payload(account: Account, **overrides) -> InstallmentSeriesCreate:
    base = {
        "description": "Notebook",
        "amount": Decimal("100.00"),
        "date": date(2026, 1, 15),
        "type": "debit",
        "account_id": account.id,
    }
    base.update(overrides.pop("base", {}))
    return InstallmentSeriesCreate(base=base, **overrides)


def _transaction(account: Account, **overrides) -> Transaction:
    data = dict(
        id=uuid.uuid4(),
        user_id=account.user_id,
        account_id=account.id,
        description="Parcela",
        amount=Decimal("100.00"),
        date=date(2026, 1, 15),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    data.update(overrides)
    return Transaction(**data)


# ---------------------------------------------------------------------------
# create_installment_series — helper behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_installment_series_monthly_defaults(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(installment_account, installments=3),
    )

    assert len(created) == 3
    numbers = [t.installment_number for t in created]
    assert numbers == [1, 2, 3]
    assert all(t.installment_series_id is not None for t in created)
    assert len({t.installment_series_id for t in created}) == 1
    for tx in created:
        assert tx.total_installments == 3
        assert tx.installment_total_amount == Decimal("300.00")
        assert tx.installment_purchase_date == date(2026, 1, 15)
        assert tx.account_id == installment_account.id
        assert tx.description == "Notebook"
        assert tx.source == "manual"

    # Default total = amount * n, so equal split keeps per-parcel == typed amount.
    assert [t.amount for t in created] == [
        Decimal("100.00"),
        Decimal("100.00"),
        Decimal("100.00"),
    ]
    # First installment posted, later ones pending.
    assert created[0].status == "posted"
    assert created[1].status == "pending"
    assert created[2].status == "pending"
    # Dates advance monthly.
    assert [t.date for t in created] == [
        date(2026, 1, 15),
        date(2026, 2, 15),
        date(2026, 3, 15),
    ]


@pytest.mark.asyncio
async def test_create_installment_series_repeats_amount_for_every_parcel(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    # "Repeat as installments": no total is split — every parcel stores the
    # base amount as-is, even for a large count where rounding a split total
    # could otherwise produce a negative or zero last parcel.
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            installments=360,
            base={"amount": Decimal("100.00")},
        ),
    )

    assert len(created) == 360
    assert all(t.amount == Decimal("100.00") for t in created)
    assert sum(t.amount for t in created) == Decimal("36000.00")
    assert all(t.installment_total_amount == Decimal("36000.00") for t in created)


@pytest.mark.asyncio
async def test_create_installment_series_repeats_amount_primary_per_parcel(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    # FX override rides along on the series base: every parcel stores the
    # base amount_primary as-is and derives the same rate, matching the
    # single-transaction create path.
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            installments=3,
            base={"amount_primary": Decimal("200.00")},
        ),
    )

    assert len(created) == 3
    for tx in created:
        assert tx.amount == Decimal("100.00")
        assert tx.amount_primary == Decimal("200.00")
        assert tx.fx_rate_used == Decimal("2")
    # Identical across parcels, not re-derived proportionally per parcel.
    assert len({t.fx_rate_used for t in created}) == 1


@pytest.mark.asyncio
async def test_create_installment_series_weekly(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(installment_account, installments=3, frequency="weekly"),
    )
    assert [t.date for t in created] == [
        date(2026, 1, 15),
        date(2026, 1, 22),
        date(2026, 1, 29),
    ]


@pytest.mark.asyncio
async def test_create_installment_series_biweekly(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(installment_account, installments=3, frequency="biweekly"),
    )
    assert [transaction.date for transaction in created] == [
        date(2026, 1, 15),
        date(2026, 1, 29),
        date(2026, 2, 12),
    ]


@pytest.mark.asyncio
async def test_create_installment_series_yearly(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(installment_account, installments=2, frequency="yearly"),
    )
    assert [t.date for t in created] == [date(2026, 1, 15), date(2027, 1, 15)]


@pytest.mark.asyncio
async def test_create_installment_series_quarterly(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(installment_account, installments=4, frequency="quarterly"),
    )
    # Matches the recurring-transaction cadence so "repeat as installments"
    # offers the same frequencies as a recurring bill.
    assert [t.date for t in created] == [
        date(2026, 1, 15),
        date(2026, 4, 15),
        date(2026, 7, 15),
        date(2026, 10, 15),
    ]


@pytest.mark.asyncio
async def test_create_installment_series_month_end_clamping(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            base={"date": date(2026, 1, 31)},
            installments=3,
        ),
    )
    # Jan 31 -> Feb 28 (clamped) -> Mar 31 (recovers to intended day).
    assert [t.date for t in created] == [
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
    ]


@pytest.mark.asyncio
async def test_create_installment_series_semiannual_month_end(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            base={"date": date(2024, 8, 31)},
            installments=3,
            frequency="semiannual",
        ),
    )
    assert [transaction.date for transaction in created] == [
        date(2024, 8, 31),
        date(2025, 2, 28),
        date(2025, 8, 31),
    ]


@pytest.mark.asyncio
async def test_create_installment_series_first_status_pending(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account, installments=2, first_installment_status="pending"
        ),
    )
    assert created[0].status == "pending"
    assert created[1].status == "pending"


@pytest.mark.asyncio
async def test_create_installment_series_posts_every_parcel_when_asked(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(installment_account, installments=3, installments_status="posted"),
    )
    assert [t.status for t in created] == ["posted", "posted", "posted"]


@pytest.mark.asyncio
async def test_create_installment_series_posted_follows_a_pending_first_parcel(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            installments=3,
            first_installment_status="pending",
            installments_status="posted",
        ),
    )
    assert [t.status for t in created] == ["pending", "posted", "posted"]


@pytest.mark.asyncio
async def test_create_installment_series_rejects_posted_on_connected_account(
    session: AsyncSession, test_user, test_workspace, test_account
):
    with pytest.raises(ValueError, match="bank-connected"):
        await create_installment_series(
            session,
            test_workspace.id,
            test_user.id,
            _series_payload(test_account, installments=2, installments_status="posted"),
        )
    rows = (await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))).scalars().all()
    assert rows == []

    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(test_account, installments=2),
    )
    assert [t.status for t in created] == ["posted", "pending"]


@pytest.mark.asyncio
async def test_posted_future_parcels_stay_out_of_the_current_balance(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    from app.core.app_clock import app_today
    from app.services.account_service import get_account_with_balances

    today = app_today()
    await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            base={"date": today + timedelta(days=30), "amount": Decimal("100.00")},
            installments=3,
            first_installment_status="posted",
            installments_status="posted",
        ),
    )
    account = await get_account_with_balances(
        session, installment_account.id, test_workspace.id
    )
    assert account is not None
    assert Decimal(str(account["current_balance"])) == Decimal("0")


@pytest.mark.asyncio
async def test_create_installment_series_applies_splits_per_parcel(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    # Split-with-group rides along on the series base; every parcel must be
    # split the same way the single-transaction path does.
    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Raid")
    )
    member_a = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="A")
    )
    member_b = await group_service.create_member(
        session, group.id, test_workspace.id, GroupMemberCreate(name="B")
    )
    assert member_a is not None and member_b is not None
    members = [member_a, member_b]

    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            installment_account,
            installments=2,
            base={
                "splits": TransactionSplitsInput(
                    share_type="equal",
                    splits=[TransactionSplitInput(group_member_id=m.id) for m in members],
                )
            },
        ),
    )
    assert len(created) == 2
    for tx in created:
        rows = (
            await session.execute(
                select(TransactionSplit).where(TransactionSplit.transaction_id == tx.id)
            )
        ).scalars().all()
        assert len(rows) == 2
        by_member = {r.group_member_id: r.share_amount for r in rows}
        # base.amount is the per-parcel amount (100.00); split equally into
        # two members = 50.00 each, matching the single-transaction path.
        assert by_member[members[0].id] == Decimal("50.00")
        assert by_member[members[1].id] == Decimal("50.00")


async def _split_series(session, test_workspace, test_user, account, share_type, shares):
    group = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Raid")
    )
    members = []
    for name in ("A", "B"):
        member = await group_service.create_member(
            session, group.id, test_workspace.id, GroupMemberCreate(name=name)
        )
        assert member is not None
        members.append(member)
    created = await create_installment_series(
        session,
        test_workspace.id,
        test_user.id,
        _series_payload(
            account,
            installments=2,
            base={
                "splits": TransactionSplitsInput(
                    share_type=share_type,
                    splits=[
                        TransactionSplitInput(group_member_id=m.id, share_amount=a)
                        for m, a in zip(members, shares)
                    ],
                )
            },
        ),
    )
    return created, members


async def _shares_of(session, tx) -> list[Decimal]:
    rows = (
        await session.execute(
            select(TransactionSplit)
            .where(TransactionSplit.transaction_id == tx.id)
            .order_by(TransactionSplit.share_amount)
        )
    ).scalars().all()
    return [r.share_amount for r in rows]


@pytest.mark.asyncio
async def test_series_amount_edit_redivides_every_split_parcel(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """A new amount for the whole series divides each parcel's equal split
    again, not only the opened one's."""
    created, _ = await _split_series(
        session, test_workspace, test_user, installment_account, "equal", [None, None]
    )
    await update_transaction(
        session, created[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(amount=Decimal("30.00"), apply_to="all"),
    )
    for tx in created:
        assert await _shares_of(session, tx) == [Decimal("15.00"), Decimal("15.00")]


@pytest.mark.asyncio
async def test_series_amount_edit_refuses_typed_split_sibling_untouched(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    created, _ = await _split_series(
        session, test_workspace, test_user, installment_account,
        "exact", [Decimal("70.00"), Decimal("30.00")],
    )
    with pytest.raises(ValueError, match="sum to the transaction amount"):
        await update_transaction(
            session, created[0].id, test_workspace.id, test_user.id,
            TransactionUpdate(amount=Decimal("30.00"), apply_to="all"),
        )
    await session.rollback()
    for tx in created:
        await session.refresh(tx)
        assert tx.amount == Decimal("100.00")
        assert await _shares_of(session, tx) == [Decimal("30.00"), Decimal("70.00")]


@pytest.mark.asyncio
async def test_create_installment_series_invalid_account(
    session: AsyncSession, test_user, test_workspace
):
    with pytest.raises(ValueError, match="Account not found"):
        await create_installment_series(
            session,
            test_workspace.id,
            test_user.id,
            InstallmentSeriesCreate(
                base=TransactionCreate(
                    description="Orphan",
                    amount=Decimal("10"),
                    date=date(2026, 1, 15),
                    type="debit",
                    account_id=uuid.uuid4(),
                ),
                installments=2,
            ),
        )


# ---------------------------------------------------------------------------
# Single installment create via the regular endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_single_installment_persists_fingerprint(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    txn = await create_transaction(
        session,
        test_workspace.id,
        test_user.id,
        TransactionCreate(
            description="Parcela avulsa",
            amount=Decimal("50.00"),
            date=date(2026, 2, 10),
            type="debit",
            account_id=installment_account.id,
            installment_number=3,
            total_installments=6,
            installment_total_amount=Decimal("300.00"),
            installment_purchase_date=date(2025, 12, 10),
        ),
    )
    assert txn.installment_number == 3
    assert txn.total_installments == 6
    assert txn.installment_total_amount == Decimal("300.00")
    assert txn.installment_purchase_date == date(2025, 12, 10)


# ---------------------------------------------------------------------------
# update_transaction — installment scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_installment_this_only(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    await update_transaction(
        session, series[1].id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Only this one", apply_to="this"),
    )
    untouched = await get_transaction(session, series[0].id, test_workspace.id)
    edited = await get_transaction(session, series[1].id, test_workspace.id)
    later = await get_transaction(session, series[2].id, test_workspace.id)
    assert untouched is not None and edited is not None and later is not None
    assert untouched.description == "Notebook"
    assert edited.description == "Only this one"
    assert later.description == "Notebook"


@pytest.mark.asyncio
async def test_update_installment_future(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    await update_transaction(
        session, series[1].id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Future ones", apply_to="future"),
    )
    untouched = await get_transaction(session, series[0].id, test_workspace.id)
    edited = await get_transaction(session, series[1].id, test_workspace.id)
    later = await get_transaction(session, series[2].id, test_workspace.id)
    assert untouched is not None and edited is not None and later is not None
    assert untouched.description == "Notebook"
    assert edited.description == "Future ones"
    assert later.description == "Future ones"


@pytest.mark.asyncio
async def test_update_installment_all(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    await update_transaction(
        session, series[2].id, test_workspace.id, test_user.id,
        TransactionUpdate(description="All parcels", apply_to="all"),
    )
    for tx in series:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        assert reloaded.description == "All parcels"


@pytest.mark.asyncio
async def test_update_installment_amount_all_resyncs_series_total(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Repricing the whole series updates the stored total on every parcel."""
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    assert all(t.installment_total_amount == Decimal("300.00") for t in series)

    await update_transaction(
        session, series[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(amount=Decimal("150.00"), apply_to="all"),
    )

    for tx in series:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        assert reloaded.amount == Decimal("150.00")
        assert reloaded.installment_total_amount == Decimal("450.00")


@pytest.mark.asyncio
async def test_update_installment_amount_this_only_resyncs_series_total(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Repricing a single parcel still changes what the series is worth."""
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )

    await update_transaction(
        session, series[1].id, test_workspace.id, test_user.id,
        TransactionUpdate(amount=Decimal("200.00")),
    )

    amounts = []
    for tx in series:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        amounts.append(reloaded.amount)
        # 100 + 200 + 100
        assert reloaded.installment_total_amount == Decimal("400.00")
    assert amounts == [Decimal("100.00"), Decimal("200.00"), Decimal("100.00")]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["manual", "sync"])
@pytest.mark.parametrize("scope", ["this", "future", "all"])
async def test_unchanged_installment_amount_preserves_series_total(
    session: AsyncSession, test_user, test_workspace, installment_account, source, scope
):
    series_id = uuid.uuid4()
    rows = [
        _transaction(
            installment_account,
            workspace_id=test_workspace.id,
            source=source,
            installment_series_id=series_id,
            installment_number=i,
            total_installments=2,
            installment_total_amount=Decimal("275.00"),
            installment_purchase_date=date(2026, 1, 15),
        )
        for i in (1, 2)
    ]
    session.add_all(rows)
    await session.commit()

    await update_transaction(
        session, rows[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(amount=Decimal("100.00"), notes="Updated", apply_to=scope),
    )

    for row in rows:
        await session.refresh(row)
        assert row.amount == Decimal("100.00")
        assert row.installment_total_amount == Decimal("275.00")
    assert rows[0].notes == "Updated"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["future", "all"])
async def test_unchanged_anchor_amount_resyncs_when_sibling_changes(
    session: AsyncSession, test_user, test_workspace, installment_account, scope
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=2),
    )
    await update_transaction(
        session, series[1].id, test_workspace.id, test_user.id,
        TransactionUpdate(amount=Decimal("175.00")),
    )

    await update_transaction(
        session, series[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(amount=Decimal("100.00"), apply_to=scope),
    )

    for row in series:
        await session.refresh(row)
        assert row.amount == Decimal("100.00")
        assert row.installment_total_amount == Decimal("200.00")


@pytest.mark.asyncio
async def test_update_installment_amount_leaves_synced_total_alone(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Provider-synced installment amounts are provider-owned, including
    series rows without an installment_series_id."""
    rows = [
        _transaction(
            installment_account,
            workspace_id=test_workspace.id,
            source="sync",
            installment_number=i,
            total_installments=2,
            installment_total_amount=Decimal("200.00"),
            installment_purchase_date=date(2026, 1, 15),
        )
        for i in (1, 2)
    ]
    session.add_all(rows)
    await session.commit()

    with pytest.raises(
        ValueError, match="Cannot change amount or date on a synchronized transaction"
    ):
        await update_transaction(
            session, rows[0].id, test_workspace.id, test_user.id,
            TransactionUpdate(amount=Decimal("175.00")),
        )

    for tx in rows:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        assert reloaded.installment_total_amount == Decimal("200.00")
        assert reloaded.amount == Decimal("100.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "future"])
async def test_scoped_installment_update_rejects_before_partial_mutation(
    session: AsyncSession,
    test_user,
    test_workspace,
    installment_account,
    scope,
):
    series_id = uuid.uuid4()
    manual = _transaction(
        installment_account,
        workspace_id=test_workspace.id,
        installment_series_id=series_id,
        installment_number=1,
        total_installments=2,
        installment_total_amount=Decimal("200.00"),
        installment_purchase_date=date(2026, 1, 15),
    )
    synced = _transaction(
        installment_account,
        workspace_id=test_workspace.id,
        source="sync",
        installment_series_id=series_id,
        installment_number=2,
        total_installments=2,
        installment_total_amount=Decimal("200.00"),
        installment_purchase_date=date(2026, 1, 15),
    )
    session.add_all([manual, synced])
    await session.commit()

    with pytest.raises(
        ValueError, match="Cannot change amount or date on a synchronized transaction"
    ):
        await update_transaction(
            session,
            manual.id,
            test_workspace.id,
            test_user.id,
            TransactionUpdate(
                amount=Decimal("175.00"),
                description="Must not partially land",
                apply_to=scope,
            ),
        )

    assert manual.amount == Decimal("100.00")
    assert manual.description == "Parcela"
    assert synced.amount == Decimal("100.00")
    assert synced.description == "Parcela"
    for row in (manual, synced):
        await session.refresh(row)
        assert row.amount == Decimal("100.00")
        assert row.description == "Parcela"
        assert row.installment_total_amount == Decimal("200.00")


@pytest.mark.asyncio
async def test_scoped_installment_update_accepts_equal_synced_amount(
    session: AsyncSession,
    test_user,
    test_workspace,
    installment_account,
):
    series_id = uuid.uuid4()
    manual = _transaction(
        installment_account,
        workspace_id=test_workspace.id,
        installment_series_id=series_id,
        installment_number=1,
        total_installments=2,
        installment_total_amount=Decimal("275.00"),
        installment_purchase_date=date(2026, 1, 15),
    )
    synced = _transaction(
        installment_account,
        workspace_id=test_workspace.id,
        source="sync",
        installment_series_id=series_id,
        amount=Decimal("175.00"),
        amount_primary=Decimal("875.00"),
        fx_rate_used=Decimal("5"),
        effective_date=date(2026, 2, 20),
        installment_number=2,
        total_installments=2,
        installment_total_amount=Decimal("275.00"),
        installment_purchase_date=date(2026, 1, 15),
    )
    session.add_all([manual, synced])
    await session.commit()
    protected = (
        synced.amount,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
        synced.installment_total_amount,
    )

    await update_transaction(
        session,
        manual.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(
            amount=Decimal("175.00"),
            description="Updated together",
            apply_to="all",
        ),
    )
    await session.refresh(manual)
    await session.refresh(synced)

    assert manual.amount == Decimal("175.00")
    assert manual.description == "Updated together"
    assert synced.description == "Updated together"
    assert (
        synced.amount,
        synced.amount_primary,
        synced.fx_rate_used,
        synced.effective_date,
        synced.installment_total_amount,
    ) == protected


@pytest.mark.asyncio
async def test_update_installment_scope_repeats_only_whitelist_fields(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Scoped edits only repeat the whitelisted fields (description, amount,
    currency, category, type, payee, account, notes) to sibling installments.
    Date and status changes land on the edited row only; siblings keep their
    own dates and statuses."""
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    # Parcel 2 starts as: Feb 15, 100.00, pending (i > 1).
    await update_transaction(
        session, series[1].id, test_workspace.id, test_user.id,
        TransactionUpdate(
            description="Renamed",
            amount=Decimal("250.00"),
            date=date(2026, 4, 10),
            status="posted",
            apply_to="future",
        ),
    )
    # The edited row reflects the full payload, including its own date/status.
    anchor = await get_transaction(session, series[1].id, test_workspace.id)
    assert anchor is not None
    assert anchor.description == "Renamed"
    assert anchor.amount == Decimal("250.00")
    assert anchor.date == date(2026, 4, 10)
    assert anchor.status == "posted"
    # Sibling gets the whitelisted fields but keeps its own date and status.
    sibling = await get_transaction(session, series[2].id, test_workspace.id)
    assert sibling is not None
    assert sibling.description == "Renamed"
    assert sibling.amount == Decimal("250.00")
    assert sibling.date == date(2026, 3, 15)
    assert sibling.status == "pending"
    # Earlier parcel is outside the "future" scope entirely.
    earlier = await get_transaction(session, series[0].id, test_workspace.id)
    assert earlier is not None
    assert earlier.description == "Notebook"
    assert earlier.amount == Decimal("100.00")
    assert earlier.date == date(2026, 1, 15)


@pytest.mark.asyncio
async def test_update_installment_scope_moves_account_for_whole_series(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Scoped edits apply an account move to every row of the series so the
    whole series lands on the new account together."""
    other = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Other Acc",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(other)
    await session.commit()

    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=2),
    )
    await update_transaction(
        session, series[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(account_id=other.id, apply_to="all"),
    )
    for tx in series:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        assert reloaded.account_id == other.id


@pytest.mark.asyncio
async def test_update_installment_scope_ignored_for_non_installment(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    txn = _transaction(installment_account)
    session.add(txn)
    await session.commit()

    await update_transaction(
        session, txn.id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Scoped but plain", apply_to="all"),
    )
    plain = await get_transaction(session, txn.id, test_workspace.id)
    assert plain is not None
    assert plain.description == "Scoped but plain"


@pytest.mark.asyncio
async def test_update_installment_scope_is_account_scoped(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Two series with identical purchase date/count on different accounts
    must NOT be treated as the same series."""
    other = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Other Acc",
        type="savings",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(other)
    await session.commit()

    series_a = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=2),
    )
    series_b = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(other, installments=2),
    )

    await update_transaction(
        session, series_a[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Account A only", apply_to="all"),
    )
    a_later = await get_transaction(session, series_a[1].id, test_workspace.id)
    b_first = await get_transaction(session, series_b[0].id, test_workspace.id)
    assert a_later is not None and b_first is not None
    assert a_later.description == "Account A only"
    assert b_first.description == "Notebook"


@pytest.mark.asyncio
async def test_update_installment_scope_uses_series_id_for_same_account_and_date(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    """Two same-day purchases on one account must remain separate series."""
    series_a = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    series_b = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )

    assert series_a[0].installment_series_id != series_b[0].installment_series_id

    await update_transaction(
        session, series_a[0].id, test_workspace.id, test_user.id,
        TransactionUpdate(description="Series A only", apply_to="all"),
    )

    for tx in series_a:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        assert reloaded.description == "Series A only"
    for tx in series_b:
        reloaded = await get_transaction(session, tx.id, test_workspace.id)
        assert reloaded is not None
        assert reloaded.description == "Notebook"


# ---------------------------------------------------------------------------
# delete_transaction — installment scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_installment_this_only(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    assert await delete_transaction(session, series[1].id, test_workspace.id) is True
    assert await get_transaction(session, series[0].id, test_workspace.id) is not None
    assert await get_transaction(session, series[1].id, test_workspace.id) is None
    assert await get_transaction(session, series[2].id, test_workspace.id) is not None


@pytest.mark.asyncio
async def test_delete_installment_future(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    assert await delete_transaction(session, series[1].id, test_workspace.id, apply_to="future") is True
    assert await get_transaction(session, series[0].id, test_workspace.id) is not None
    assert await get_transaction(session, series[1].id, test_workspace.id) is None
    assert await get_transaction(session, series[2].id, test_workspace.id) is None


@pytest.mark.asyncio
async def test_delete_installment_all(
    session: AsyncSession, test_user, test_workspace, installment_account
):
    series = await create_installment_series(
        session, test_workspace.id, test_user.id,
        _series_payload(installment_account, installments=3),
    )
    assert await delete_transaction(session, series[0].id, test_workspace.id, apply_to="all") is True
    for tx in series:
        assert await get_transaction(session, tx.id, test_workspace.id) is None


# ---------------------------------------------------------------------------
# API endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_create_installments(
    client: AsyncClient, auth_headers, test_account: Account
):
    raw_payee = "LOJA CADEIRAS 03"
    response = await client.post(
        "/api/transactions/installments",
        headers=auth_headers,
        json={
            "base": {
                "account_id": str(test_account.id),
                "description": "Cadeira gamer",
                "payee_raw": raw_payee,
                "amount": "150.00",
                "date": "2026-03-05",
                "type": "debit",
            },
            "installments": 3,
            "first_installment_status": "posted",
            "frequency": "monthly",
        },
    )
    assert response.status_code == 201
    items = response.json()
    assert len(items) == 3
    series_ids = {item["installment_series_id"] for item in items}
    assert len(series_ids) == 1
    assert next(iter(series_ids)) is not None
    for i, item in enumerate(items, start=1):
        assert item["installment_number"] == i
        assert item["total_installments"] == 3
        assert item["installment_total_amount"] == 450.00
        assert item["installment_purchase_date"] == "2026-03-05"
        assert item["source"] == "manual"
        assert item["payee_raw"] == raw_payee
    assert items[0]["status"] == "posted"
    assert items[1]["status"] == "pending"
    assert [it["date"] for it in items] == ["2026-03-05", "2026-04-05", "2026-05-05"]


@pytest.mark.asyncio
async def test_api_create_installments_validation(
    client: AsyncClient, auth_headers, test_account: Account
):
    response = await client.post(
        "/api/transactions/installments",
        headers=auth_headers,
        json={
            "base": {
                "account_id": str(test_account.id),
                "description": "Single",
                "amount": "150.00",
                "date": "2026-03-05",
                "type": "debit",
            },
            "installments": 1,
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_api_patch_installments_scope_all(
    client: AsyncClient, auth_headers, test_account: Account
):
    response = await client.post(
        "/api/transactions/installments",
        headers=auth_headers,
        json={
            "base": {
                "account_id": str(test_account.id),
                "description": "Sofa",
                "amount": "100.00",
                "date": "2026-03-05",
                "type": "debit",
            },
            "installments": 2,
        },
    )
    assert response.status_code == 201
    items = response.json()
    second = items[1]["id"]

    response = await client.patch(
        f"/api/transactions/{second}",
        headers=auth_headers,
        json={"description": "Sofa novo", "apply_to": "all"},
    )
    assert response.status_code == 200
    assert response.json()["description"] == "Sofa novo"

    listing = await client.get("/api/transactions", headers=auth_headers)
    descs = {t["description"] for t in listing.json()["items"]}
    assert "Sofa novo" in descs
    assert "Sofa" not in descs


@pytest.mark.asyncio
async def test_api_delete_installments_scope_all(
    client: AsyncClient, auth_headers, test_account: Account
):
    response = await client.post(
        "/api/transactions/installments",
        headers=auth_headers,
        json={
            "base": {
                "account_id": str(test_account.id),
                "description": "Delete me",
                "amount": "50.00",
                "date": "2026-03-05",
                "type": "debit",
            },
            "installments": 3,
        },
    )
    items = response.json()
    target = items[1]["id"]

    response = await client.delete(
        f"/api/transactions/{target}",
        headers=auth_headers,
        params={"apply_to": "all"},
    )
    assert response.status_code == 204

    listing = await client.get("/api/transactions", headers=auth_headers)
    assert all(t["description"] != "Delete me" for t in listing.json()["items"])


@pytest.mark.asyncio
async def test_api_delete_installments_scope_this(
    client: AsyncClient, auth_headers, test_account: Account
):
    response = await client.post(
        "/api/transactions/installments",
        headers=auth_headers,
        json={
            "base": {
                "account_id": str(test_account.id),
                "description": "Keep others",
                "amount": "50.00",
                "date": "2026-03-05",
                "type": "debit",
            },
            "installments": 3,
        },
    )
    items = response.json()
    target = items[1]["id"]

    response = await client.delete(
        f"/api/transactions/{target}", headers=auth_headers
    )
    assert response.status_code == 204

    listing = await client.get("/api/transactions", headers=auth_headers)
    remaining = [t for t in listing.json()["items"] if t["description"] == "Keep others"]
    assert len(remaining) == 2


# ---------------------------------------------------------------------------
# Synced installment scoped deletion & reliable series identity (#633)
# ---------------------------------------------------------------------------


def _synced_series(
    account: Account,
    workspace_id: uuid.UUID,
    *,
    prefix: str = "LOJA EXEMPLO",
    purchase_date: date = date(2026, 1, 15),
    total_installments: int = 3,
    amounts: list[Decimal] | None = None,
    total_amount: Decimal | None = Decimal("300.00"),
    currency: str = "BRL",
    tx_type: str = "debit",
    payee: str | None = None,
    card_masked_number: str | None = None,
    raw_purchase_date: str | None = None,
    suffix_fmt: str = " {i}/{n:02d}",
    series_id: uuid.UUID | None = None,
) -> list[Transaction]:
    per_parcel = amounts or [Decimal("100.00")] * total_installments
    rows: list[Transaction] = []
    for i, amt in enumerate(per_parcel, start=1):
        desc = f"{prefix}{suffix_fmt.format(i=i, n=total_installments)}" if suffix_fmt else prefix
        raw_data = (
            {"creditCardMetadata": {"purchaseDate": raw_purchase_date}}
            if raw_purchase_date is not None
            else None
        )
        rows.append(
            _transaction(
                account,
                workspace_id=workspace_id,
                source="sync",
                external_id=f"ext-{uuid.uuid4()}",
                description=desc,
                original_description=desc,
                amount=amt,
                currency=currency,
                date=date(2026, i, 15),
                effective_date=date(2026, i, 15),
                type=tx_type,
                payee=payee,
                card_masked_number=card_masked_number,
                raw_data=raw_data,
                installment_number=i,
                total_installments=total_installments,
                installment_total_amount=total_amount,
                installment_purchase_date=purchase_date,
                installment_series_id=series_id,
            )
        )
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "future"])
async def test_delete_partially_present_unlinked_synced_purchases_preserves_other_purchase(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace, test_account, scope
):
    """Regression: two indistinguishable same-day purchases without installment_series_id
    where only parcel 1/3 of purchase A and parcel 2/3 of purchase B remain must NEVER
    cross-delete when apply_to='all' or 'future' is requested."""
    purchase_a_parcel_1 = _synced_series(
        test_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        raw_purchase_date="2026-01-15T00:00:00.000Z",
        series_id=None,
    )[0]
    purchase_b_parcel_2 = _synced_series(
        test_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        raw_purchase_date="2026-01-15T00:00:00.000Z",
        series_id=None,
    )[1]
    session.add_all([purchase_a_parcel_1, purchase_b_parcel_2])
    await session.commit()

    response = await client.delete(
        f"/api/transactions/{purchase_a_parcel_1.id}",
        headers=auth_headers,
        params={"apply_to": scope},
    )
    assert response.status_code == 204
    assert await get_transaction(session, purchase_a_parcel_1.id, test_workspace.id) is None
    assert await get_transaction(session, purchase_b_parcel_2.id, test_workspace.id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "future"])
async def test_update_partially_present_unlinked_synced_purchases_preserves_other_purchase(
    session: AsyncSession, test_user, test_workspace, installment_account, scope
):
    """Scoped update on an unlinked synced installment (installment_series_id=None)
    must not spill over to another partially present purchase on the same day."""
    purchase_a_parcel_1 = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        series_id=None,
    )[0]
    purchase_b_parcel_2 = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        series_id=None,
    )[1]
    session.add_all([purchase_a_parcel_1, purchase_b_parcel_2])
    await session.commit()

    await update_transaction(
        session,
        purchase_a_parcel_1.id,
        test_workspace.id,
        test_user.id,
        TransactionUpdate(notes="Only A", apply_to=scope),
    )

    a_after = await get_transaction(session, purchase_a_parcel_1.id, test_workspace.id)
    b_after = await get_transaction(session, purchase_b_parcel_2.id, test_workspace.id)
    assert a_after is not None and b_after is not None
    assert a_after.notes == "Only A"
    assert b_after.notes is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "future"])
async def test_delete_unlinked_synced_installments_never_expands_without_series_id(
    session: AsyncSession, test_workspace, installment_account, scope
):
    """Provider-synced rows without installment_series_id have no reliable purchase
    identity, so apply_to='all' or 'future' deletes only the targeted row."""
    rows = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="LOJA EXEMPLO",
        total_installments=3,
        series_id=None,
    )
    session.add_all(rows)
    await session.commit()

    assert await delete_transaction(session, rows[1].id, test_workspace.id, apply_to=scope) is True
    assert await get_transaction(session, rows[0].id, test_workspace.id) is not None
    assert await get_transaction(session, rows[1].id, test_workspace.id) is None
    assert await get_transaction(session, rows[2].id, test_workspace.id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["this", "future", "all"])
async def test_api_delete_synced_installments_with_series_id_deletes_only_own_series(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace, test_account, scope
):
    """Synced parcels carrying a reliable installment_series_id (e.g. manual series
    absorbed by bank sync) support scoped delete while leaving identical same-day
    purchases with a different series ID or no series ID untouched."""
    series_a = _synced_series(
        test_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        series_id=uuid.uuid4(),
    )
    series_b = _synced_series(
        test_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        series_id=uuid.uuid4(),
    )
    unlinked = _synced_series(
        test_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        card_masked_number="1234",
        series_id=None,
    )
    session.add_all([*series_a, *series_b, *unlinked])
    await session.commit()

    response = await client.delete(
        f"/api/transactions/{series_a[1].id}",
        headers=auth_headers,
        params={"apply_to": scope},
    )
    assert response.status_code == 204

    if scope == "this":
        assert await get_transaction(session, series_a[0].id, test_workspace.id) is not None
        assert await get_transaction(session, series_a[1].id, test_workspace.id) is None
        assert await get_transaction(session, series_a[2].id, test_workspace.id) is not None
    elif scope == "future":
        assert await get_transaction(session, series_a[0].id, test_workspace.id) is not None
        assert await get_transaction(session, series_a[1].id, test_workspace.id) is None
        assert await get_transaction(session, series_a[2].id, test_workspace.id) is None
    else:
        for tx in series_a:
            assert await get_transaction(session, tx.id, test_workspace.id) is None

    for tx in (*series_b, *unlinked):
        assert await get_transaction(session, tx.id, test_workspace.id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "future"])
async def test_delete_partially_present_linked_series_isolates_same_day_purchase(
    session: AsyncSession, test_workspace, installment_account, scope
):
    """When two partially present same-day purchases carry distinct installment_series_id
    values (parcels 1/3 & 3/3 of A alongside parcel 2/3 of B), scoped delete on A removes
    only A's remaining parcels and never deletes B's parcel."""
    series_a = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        series_id=uuid.uuid4(),
    )
    series_b = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="AMAZON BR",
        total_installments=3,
        total_amount=Decimal("300.00"),
        series_id=uuid.uuid4(),
    )
    a_1, a_3 = series_a[0], series_a[2]
    b_2 = series_b[1]
    session.add_all([a_1, a_3, b_2])
    await session.commit()

    assert await delete_transaction(session, a_1.id, test_workspace.id, apply_to=scope) is True
    assert await get_transaction(session, a_1.id, test_workspace.id) is None
    assert await get_transaction(session, a_3.id, test_workspace.id) is None
    assert await get_transaction(session, b_2.id, test_workspace.id) is not None


@pytest.mark.asyncio
async def test_delete_single_installment_1_of_1_never_deletes_other_same_day_row(
    session: AsyncSession, test_workspace, installment_account
):
    shared_id = uuid.uuid4()
    first = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="CAFE",
        total_installments=1,
        amounts=[Decimal("20.00")],
        total_amount=Decimal("20.00"),
        suffix_fmt="",
        series_id=shared_id,
    )[0]
    second = _synced_series(
        installment_account,
        test_workspace.id,
        prefix="CAFE",
        total_installments=1,
        amounts=[Decimal("20.00")],
        total_amount=Decimal("20.00"),
        suffix_fmt="",
        series_id=shared_id,
    )[0]
    session.add_all([first, second])
    await session.commit()

    assert await delete_transaction(session, first.id, test_workspace.id, apply_to="all") is True
    assert await get_transaction(session, first.id, test_workspace.id) is None
    assert await get_transaction(session, second.id, test_workspace.id) is not None
