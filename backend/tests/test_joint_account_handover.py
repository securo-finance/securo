"""A pending purchase across a joint account's change of primary connection."""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.providers.base import AccountData, TransactionData, hash_account_identifier
from app.services import connection_service, dashboard_service
from tests.test_joint_accounts import _patch_sync_helpers


async def _setup(session, user, ws, stored, raw=None):
    fp = hash_account_identifier("pluggy", "777788889999", institution="connector:201")
    conns = []
    for n in "ab":
        conns.append(BankConnection(
            id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, provider="pluggy",
            external_id=f"item-{n}", institution_name="Bank",
            credentials={"item_id": f"item-{n}", "connector_id": "201"},
            status="active", created_at=datetime.now(timezone.utc)))
    session.add_all(conns)
    await session.flush()
    acc = Account(id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id,
                  connection_id=conns[0].id, external_id="acc-a", account_fingerprint=fp,
                  masked_number="9999", name="Joint", type="checking",
                  balance=Decimal("500"), currency="BRL")
    session.add(acc)
    await session.flush()
    for n, c in zip("ab", conns):
        session.add(AccountConnectionLink(
            workspace_id=ws.id, account_id=acc.id, connection_id=c.id,
            external_id=f"acc-{n}", account_fingerprint=fp,
            is_primary_feed=n == "a", status="active"))
    for i, (ext, desc, status) in enumerate(stored):
        session.add(Transaction(
            id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, account_id=acc.id,
            external_id=ext, source_connection_id=conns[0].id, description=desc,
            original_description=desc, amount=Decimal("39.83"), currency="BRL",
            date=app_today(), type="debit", source="sync", status=status,
            notes=f"note {ext}", raw_data=raw,
            created_at=datetime.now(timezone.utc) + timedelta(seconds=i)))
    await session.commit()
    return fp, conns[0].id, conns[1].id, acc.id


async def _sync(session, user_id, ws_id, conn_id, fp, incoming, raw=None, partial=False,
                currency="BRL"):
    prov = AsyncMock()
    prov.refresh_credentials = AsyncMock(return_value={"item_id": "item-b", "connector_id": "201"})
    prov.get_institution_logo = AsyncMock(return_value=None)
    prov.get_accounts = AsyncMock(return_value=[AccountData(
        external_id="acc-b", account_fingerprint=fp, masked_number="9999",
        name="Joint", type="checking", balance=Decimal("500"), currency="BRL")])
    prov.get_transactions = AsyncMock(return_value=[TransactionData(
        external_id=e, description=d, amount=Decimal("39.83"), date=app_today(),
        type="debit", currency=currency, status=s, raw_data=raw) for e, d, s in incoming])
    prov.get_bills = AsyncMock(return_value=[])
    prov.incomplete_account_ids = set()
    prov.truncated_account_ids = set()
    prov.under_covered_account_ids = {"acc-b"} if partial else set()
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=prov), p1, p2, p3:
        await connection_service.sync_connection(session, conn_id, ws_id, user_id)


async def _rows(session, acc_id):
    session.expire_all()
    rows = (await session.execute(select(Transaction).where(
        Transaction.account_id == acc_id, Transaction.source == "sync"
    ).order_by(Transaction.external_id))).scalars().all()
    return [(r.external_id, r.status, r.notes) for r in rows]


# Stored by the old feed, sent by the new one, and which stored row each entry keeps.
MARKET_PENDING = ("Market", "pending")
MARKET_POSTED = ("Market", "posted")
CASES = {
    "one": ([MARKET_PENDING], [MARKET_PENDING], ["a1"]),
    "two_equal": ([MARKET_PENDING] * 2, [MARKET_PENDING] * 2, ["a1", "a2"]),
    "other_merchant": ([MARKET_PENDING], [MARKET_PENDING, ("Pharmacy", "pending")], ["a1", None]),
    "settled_at_handover": ([MARKET_PENDING], [MARKET_POSTED], ["a1"]),
    "equal_posted_and_pending": (
        [MARKET_POSTED, MARKET_PENDING], [MARKET_POSTED, MARKET_PENDING], ["a1", "a2"]),
    "equal_pending_listed_first": (
        [MARKET_POSTED, MARKET_PENDING], [MARKET_PENDING, MARKET_POSTED], ["a2", "a1"]),
    "one_of_two_settled": ([MARKET_PENDING] * 2, [MARKET_PENDING, MARKET_POSTED], ["a2", "a1"]),
}


def _with_ids(feed, entries):
    return [(f"{feed}{i}", desc, status) for i, (desc, status) in enumerate(entries, 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_purchases_survive_the_handover_once(session, test_user, test_workspace, case):
    stored, sent, kept = CASES[case]
    user_id, ws_id = test_user.id, test_workspace.id
    fp, old, new, acc_id = await _setup(
        session, test_user, test_workspace, _with_ids("a", stored))
    incoming = _with_ids("b", sent)
    notes = [(f"b{i}", f"note {k}" if k else None) for i, k in enumerate(kept, 1)]

    assert await connection_service.delete_connection(session, old, ws_id, keep_accounts=False)
    for _ in range(3):
        await _sync(session, user_id, ws_id, new, fp, incoming)
        rows = await _rows(session, acc_id)
        assert [(e, n) for e, _, n in rows] == notes
        assert [s for _, s, _ in rows] == [s for _, _, s in incoming]

    await _sync(session, user_id, ws_id, new, fp, [(e, d, "posted") for e, d, _ in incoming])
    assert await _rows(session, acc_id) == [(e, "posted", n) for e, n in notes]
    summary = await dashboard_service.get_summary(
        session, ws_id, user_id, account_ids=[acc_id])
    assert summary.monthly_expenses == pytest.approx(39.83 * len(incoming))


@pytest.mark.asyncio
async def test_new_equal_purchase_after_the_handover_is_kept(session, test_user, test_workspace):
    user_id, ws_id = test_user.id, test_workspace.id
    fp, old, new, acc_id = await _setup(
        session, test_user, test_workspace, _with_ids("a", [MARKET_PENDING]))
    await connection_service.delete_connection(session, old, ws_id, keep_accounts=False)
    await _sync(session, user_id, ws_id, new, fp, _with_ids("b", [MARKET_PENDING]))
    await _sync(session, user_id, ws_id, new, fp, _with_ids("b", [MARKET_PENDING] * 2))
    assert [e for e, _, _ in await _rows(session, acc_id)] == ["b1", "b2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["posted", "pending"])
@pytest.mark.parametrize("raw", [None, {"posted": 1760000000}])
async def test_under_covered_read_waits_for_the_full_one(
    session, test_user, test_workspace, raw, status
):
    user_id, ws_id = test_user.id, test_workspace.id
    both = [("Market", status)] * 2
    fp, old, new, acc_id = await _setup(
        session, test_user, test_workspace, _with_ids("a", both), raw)
    await connection_service.delete_connection(session, old, ws_id, keep_accounts=False)

    await _sync(session, user_id, ws_id, new, fp, [("b2", "Market", status)], raw, partial=True)
    assert await _rows(session, acc_id) == [("a1", status, "note a1"), ("a2", status, "note a2")]

    await _sync(session, user_id, ws_id, new, fp, _with_ids("b", both), raw)
    assert await _rows(session, acc_id) == [("b1", status, "note a1"), ("b2", status, "note a2")]


@pytest.mark.asyncio
async def test_same_timestamp_in_another_currency_is_its_own_purchase(
    session, test_user, test_workspace
):
    user_id, ws_id = test_user.id, test_workspace.id
    raw = {"posted": 1760000000}
    fp, old, new, acc_id = await _setup(
        session, test_user, test_workspace, _with_ids("a", [MARKET_POSTED]), raw)
    await connection_service.delete_connection(session, old, ws_id, keep_accounts=False)
    await _sync(
        session, user_id, ws_id, new, fp, _with_ids("b", [MARKET_POSTED]), raw, currency="EUR")
    assert await _rows(session, acc_id) == [("a1", "posted", "note a1"), ("b1", "posted", None)]


@pytest.mark.asyncio
async def test_handover_preserves_distinct_timestamps_when_new_feed_reverses_order(
    session, test_user, test_workspace
):
    """Two identical same-day purchases with distinct timestamps (09:00 vs 17:00)
    must keep their original notes/identities even when the failover feed lists
    the 17:00 purchase before the 09:00 purchase."""
    user_id, ws_id = test_user.id, test_workspace.id
    raw_09 = {"posted": 1760000400}
    raw_17 = {"posted": 1760029200}
    fp, old, new, acc_id = await _setup(
        session, test_user, test_workspace, _with_ids("a", [MARKET_POSTED] * 2)
    )
    rows = (
        await session.execute(
            select(Transaction)
            .where(Transaction.account_id == acc_id)
            .order_by(Transaction.external_id)
        )
    ).scalars().all()
    rows[0].raw_data = raw_09  # a1 = 09:00 ("note a1")
    rows[1].raw_data = raw_17  # a2 = 17:00 ("note a2")
    await session.commit()

    await connection_service.delete_connection(session, old, ws_id, keep_accounts=False)

    # New feed lists 17:00 (`b_17`) BEFORE 09:00 (`b_09`).
    prov = AsyncMock()
    prov.refresh_credentials = AsyncMock(
        return_value={"item_id": "item-b", "connector_id": "201"}
    )
    prov.get_institution_logo = AsyncMock(return_value=None)
    prov.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-b",
                account_fingerprint=fp,
                masked_number="9999",
                name="Joint",
                type="checking",
                balance=Decimal("500"),
                currency="BRL",
            )
        ]
    )
    prov.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="b_17",
                description="Market",
                amount=Decimal("39.83"),
                date=app_today(),
                type="debit",
                currency="BRL",
                status="posted",
                raw_data=raw_17,
            ),
            TransactionData(
                external_id="b_09",
                description="Market",
                amount=Decimal("39.83"),
                date=app_today(),
                type="debit",
                currency="BRL",
                status="posted",
                raw_data=raw_09,
            ),
        ]
    )
    prov.get_bills = AsyncMock(return_value=[])
    prov.incomplete_account_ids = set()
    prov.truncated_account_ids = set()
    prov.under_covered_account_ids = set()
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=prov), p1, p2, p3:
        await connection_service.sync_connection(session, new, ws_id, user_id)

    assert await _rows(session, acc_id) == [
        ("b_09", "posted", "note a1"),
        ("b_17", "posted", "note a2"),
    ]
