"""Tests for cross-connection joint account deduplication and failover (#1341)."""
from __future__ import annotations

import uuid
import warnings
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SAWarning
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.bank_connection import BankConnection
from app.models.institution import Institution
from app.models.notification import Notification
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.providers.base import (
    AccountData,
    ConnectionData,
    TransactionData,
    hash_account_identifier,
)
from app.services import connection_service


def _patch_sync_helpers():
    return (
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    )


@pytest.mark.asyncio
async def test_cross_connection_joint_account_linking_and_failover(
    session: AsyncSession, test_user: User, test_workspace
):
    """A second workspace member connecting the same joint account creates a
    secondary link without duplicating transactions, and fails over if primary
    expires (#1341)."""
    partner = User(
        id=uuid.uuid4(),
        email=f"partner-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
        is_active=True,
    )
    session.add(partner)
    await session.flush()
    session.add(
        WorkspaceMember(
            workspace_id=test_workspace.id,
            user_id=partner.id,
            role="editor",
        )
    )

    fp = hash_account_identifier(
        "enable_banking", "DE89370400440532013001", institution="DE:jointbank"
    )
    assert fp is not None
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="sess-a",
        institution_name="JointBank",
        credentials={"session_id_enc": "a"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=partner.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="sess-b",
        institution_name="JointBank",
        credentials={"session_id_enc": "b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="uid-a",
        stable_external_id="st-a",
        account_fingerprint=fp,
        masked_number="3001",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add(joint_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            connection_id=conn_a.id,
            external_id="uid-a",
            stable_external_id="st-a",
            account_fingerprint=fp,
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    partner_acc_data = AccountData(
        external_id="uid-b",
        stable_external_id="st-b",
        account_fingerprint=fp,
        masked_number="3001",
        name="Joint Checking",
        type="checking",
        balance=Decimal("525.00"),
        currency="EUR",
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id_enc": "b"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[partner_acc_data])
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="tx-from-b",
                description="Groceries",
                amount=Decimal("25.00"),
                date=date(2026, 10, 10),
                type="debit",
                currency="EUR",
            )
        ]
    )
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, partner.id
        )

    # Primary is still active: no duplicate account, no duplicate tx, user_id preserved.
    accs = (
        await session.execute(
            select(Account).where(Account.workspace_id == test_workspace.id)
        )
    ).scalars().all()
    assert len(accs) == 1
    assert accs[0].connection_id == conn_a.id
    assert accs[0].user_id == test_user.id
    assert accs[0].balance == Decimal("525.00")
    mock_provider.get_transactions.assert_not_awaited()

    links = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.account_id == joint_acc.id
            )
        )
    ).scalars().all()
    assert len(links) == 2
    by_conn = {link.connection_id: link for link in links}
    assert by_conn[conn_a.id].is_primary_feed is True
    assert by_conn[conn_b.id].is_primary_feed is False
    assert by_conn[conn_b.id].status == "active"

    # Now expire primary connection and sync conn_b -> failover promotes conn_b.
    conn_a.status = "expired"
    await session.commit()

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, partner.id
        )

    await session.refresh(joint_acc)
    assert joint_acc.connection_id == conn_b.id
    assert joint_acc.external_id == "uid-b"
    mock_provider.get_transactions.assert_awaited_once()
    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_acc.id,
                Transaction.external_id == "tx-from-b",
            )
        )
    ).scalars().all()
    assert len(txns) == 1


@pytest.mark.asyncio
async def test_pending_candidate_confirm_and_reject_flow(
    session: AsyncSession, test_user: User, test_workspace
):
    """Lower-confidence match creates pending link; rejecting allows separate account."""
    conn1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="p1",
        institution_name="Nubank",
        credentials={"token": "1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="p2",
        institution_name="Nubank",
        credentials={"token": "2"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn1, conn2])
    await session.flush()
    acc1 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn1.id,
        external_id="ext-1",
        masked_number="4321",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    session.add(acc1)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=acc1.id,
            connection_id=conn1.id,
            external_id="ext-1",
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    incoming = AccountData(
        external_id="ext-2",
        masked_number="4321",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("200.00"),
        currency="BRL",
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"token": "2"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[incoming])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await connection_service.sync_connection(
            session, conn2.id, test_workspace.id, test_user.id
        )

    pending = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == conn2.id
            )
        )
    ).scalar_one()
    assert pending.status == "pending"
    assert pending.account_id == acc1.id

    rejected = await connection_service.resolve_account_link(
        session, test_workspace.id, conn2.id, pending.id, "reject"
    )
    assert rejected.status == "rejected"

    # Next sync creates a separate Account for conn2 while keeping the rejected row.
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        await connection_service.sync_connection(
            session, conn2.id, test_workspace.id, test_user.id
        )

    accs = (
        await session.execute(
            select(Account).where(Account.workspace_id == test_workspace.id)
        )
    ).scalars().all()
    assert len(accs) == 2


@pytest.mark.asyncio
async def test_find_synced_duplicate_path_4b_booked_rotated_uid(
    session: AsyncSession, test_user: User, test_workspace
):
    """Path 4b deduplicates a booked row without entry_reference when external_id rotates,
    but fails closed when an identical twin exists in the incoming batch."""
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    existing = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="old-fp-1",
        description="Coffee Shop Berlin",
        original_description="Coffee Shop Berlin",
        amount=Decimal("4.50"),
        currency="EUR",
        date=date(2026, 10, 15),
        type="debit",
        source="sync",
        status="posted",
        raw_data={
            "transaction_amount": {"amount": "4.50", "currency": "EUR"},
            "credit_debit_indicator": "DBIT",
            "booking_date": "2026-10-15",
            "creditor": {"name": "Coffee Shop"},
        },
        created_at=datetime.now(timezone.utc),
    )
    session.add(existing)
    await session.commit()

    rotated = TransactionData(
        external_id="new-fp-1",
        description="Coffee Shop Berlin",
        amount=Decimal("4.50"),
        date=date(2026, 10, 15),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={
            "transaction_amount": {"amount": "4.50", "currency": "EUR"},
            "credit_debit_indicator": "DBIT",
            "booking_date": "2026-10-15",
            "creditor": {"name": "Coffee Shop"},
        },
    )
    dup = await connection_service._find_synced_duplicate(
        session,
        acc.id,
        rotated,
        {"new-fp-1"},
        live_external_ids={"new-fp-1"},
        incoming_batch=[rotated],
        provider="enable_banking",
    )
    assert dup is not None and dup.id == existing.id

    # Non-enable_banking providers (e.g. Pluggy) must not match Path 4b unless failover is active.
    assert (
        await connection_service._find_synced_duplicate(
            session,
            acc.id,
            rotated,
            {"new-fp-1"},
            incoming_batch=[rotated],
            provider="pluggy",
        )
        is None
    )

    # Two identical booked charges in the same batch must fail closed.
    twin = TransactionData(
        external_id="new-fp-2",
        description="Coffee Shop Berlin",
        amount=Decimal("4.50"),
        date=date(2026, 10, 15),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data=rotated.raw_data,
    )
    dup_twin = await connection_service._find_synced_duplicate(
        session,
        acc.id,
        rotated,
        {"new-fp-1", "new-fp-2"},
        live_external_ids={"new-fp-1", "new-fp-2"},
        incoming_batch=[rotated, twin],
        provider="enable_banking",
    )
    assert dup_twin is None


@pytest.mark.asyncio
async def test_delete_connection_promotes_joint_account_and_deletes_exclusive(
    session: AsyncSession, test_user: User, test_workspace
):
    """Deleting a connection promotes joint accounts onto the surviving feed
    and deletes exclusive accounts without ORM cascade warnings (#1341)."""
    conn1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="del-c1",
        institution_name="Bank",
        credentials={"t": "1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="del-c2",
        institution_name="Bank",
        credentials={"t": "2"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn1, conn2])
    await session.flush()

    joint_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn1.id,
        external_id="j1",
        name="Joint",
        type="checking",
        balance=Decimal("100"),
        currency="EUR",
    )
    exclusive_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn1.id,
        external_id="e1",
        name="Exclusive",
        type="checking",
        balance=Decimal("50"),
        currency="EUR",
    )
    session.add_all([joint_acc, exclusive_acc])
    await session.flush()
    session.add_all([
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            connection_id=conn1.id,
            external_id="j1",
            is_primary_feed=True,
            status="active",
        ),
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            connection_id=conn2.id,
            external_id="j2",
            stable_external_id="st-j2",
            account_fingerprint="f" * 64,
            is_primary_feed=False,
            status="active",
            last_synced_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        ),
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=exclusive_acc.id,
            connection_id=conn1.id,
            external_id="e1",
            is_primary_feed=True,
            status="active",
        ),
    ])
    await session.commit()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SAWarning)
        ok = await connection_service.delete_connection(
            session, conn1.id, test_workspace.id, keep_accounts=False
        )
    assert ok is True
    assert [w for w in caught if issubclass(w.category, SAWarning)] == []

    conn2_id = conn2.id
    exclusive_acc_id = exclusive_acc.id
    joint_acc_id = joint_acc.id
    session.expire_all()
    assert await session.get(Account, exclusive_acc_id) is None
    surviving_joint = await session.get(Account, joint_acc_id)
    assert surviving_joint is not None
    assert surviving_joint.connection_id == conn2_id
    assert surviving_joint.stable_external_id == "st-j2"
    assert surviving_joint.account_fingerprint == "f" * 64
    promoted_link = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.account_id == joint_acc_id,
                AccountConnectionLink.connection_id == conn2_id,
            )
        )
    ).scalar_one()
    assert promoted_link.is_primary_feed is True
    assert promoted_link.last_synced_at is None


@pytest.mark.asyncio
async def test_oauth_takeover_promotes_joint_account_without_duplicating_transactions(
    session: AsyncSession, test_user: User, test_workspace
):
    """Promoting a new OAuth connection onto an existing joint account whose
    primary is unhealthy does not duplicate existing synced transactions."""
    partner = User(
        id=uuid.uuid4(),
        email=f"oauth-partner-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
        is_active=True,
    )
    session.add(partner)
    await session.flush()
    session.add(
        WorkspaceMember(
            workspace_id=test_workspace.id,
            user_id=partner.id,
            role="editor",
        )
    )

    fp = hash_account_identifier(
        "pluggy", "1234567890", institution="connector:201"
    )
    assert fp is not None
    old_conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-item-old",
        institution_name="Joint Pluggy Bank",
        credentials={"token": "old"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    session.add(old_conn)
    await session.flush()

    joint_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=old_conn.id,
        external_id="pluggy-acc-a",
        account_fingerprint=fp,
        masked_number="7890",
        name="Joint Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(joint_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            connection_id=old_conn.id,
            external_id="pluggy-acc-a",
            account_fingerprint=fp,
            is_primary_feed=True,
            status="active",
        )
    )
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            external_id="pluggy-tx-1",
            description="Existing Coffee",
            original_description="Existing Coffee",
            amount=Decimal("5.50"),
            currency="USD",
            date=date(2026, 10, 10),
            type="debit",
            source="sync",
            status="posted",
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    new_acc_data = AccountData(
        external_id="pluggy-acc-b",
        account_fingerprint=fp,
        masked_number="7890",
        name="Joint Checking",
        type="checking",
        balance=Decimal("90.00"),
        currency="USD",
        institution_name="Joint Pluggy Bank",
        institution_external_id="inst-pluggy-1",
    )
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="pluggy-item-new",
            institution_name="Joint Pluggy Bank",
            credentials={"token": "new"},
            accounts=[new_acc_data],
        )
    )
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="pluggy-tx-1",
                description="Existing Coffee",
                amount=Decimal("5.50"),
                date=date(2026, 10, 10),
                type="debit",
                currency="USD",
                status="posted",
            ),
            TransactionData(
                external_id="pluggy-tx-2",
                description="New Bakery",
                amount=Decimal("10.00"),
                date=date(2026, 10, 11),
                type="debit",
                currency="USD",
                status="posted",
            ),
        ]
    )
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        new_conn = await connection_service.handle_oauth_callback(
            session,
            test_workspace.id,
            partner.id,
            "code-takeover",
            provider_name="pluggy",
        )

    await session.refresh(joint_acc)
    assert joint_acc.connection_id == new_conn.id
    assert joint_acc.external_id == "pluggy-acc-b"
    assert joint_acc.institution_id is not None

    tx_1_rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_acc.id,
                Transaction.external_id == "pluggy-tx-1",
            )
        )
    ).scalars().all()
    assert len(tx_1_rows) == 1

    tx_2_rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_acc.id,
                Transaction.external_id == "pluggy-tx-2",
            )
        )
    ).scalars().all()
    assert len(tx_2_rows) == 1


@pytest.mark.asyncio
async def test_oauth_partner_login_does_not_overwrite_active_first_partner_via_joint_account(
    session: AsyncSession, test_user: User, test_workspace
):
    """Connecting Partner B's login ([Personal_B, Joint_AB]) in a shared
    workspace while Partner A's login ([Personal_A, Joint_AB]) is active must
    NOT overwrite Partner A's credentials; instead it creates Partner B's
    connection, imports Personal_B, and attaches a secondary link to Joint_AB."""
    partner_b = User(
        id=uuid.uuid4(),
        email=f"partner-b-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
        is_active=True,
    )
    session.add(partner_b)
    await session.flush()
    session.add(
        WorkspaceMember(
            workspace_id=test_workspace.id,
            user_id=partner_b.id,
            role="editor",
        )
    )

    fp_a = hash_account_identifier(
        "enable_banking", "DE89370400440532011111", institution="DE:householdbank"
    )
    fp_b = hash_account_identifier(
        "enable_banking", "DE89370400440532022222", institution="DE:householdbank"
    )
    fp_j = hash_account_identifier(
        "enable_banking", "DE89370400440532099999", institution="DE:householdbank"
    )
    assert fp_a and fp_b and fp_j

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="sess-partner-a",
        institution_name="HouseholdBank",
        credentials={"session_id_enc": "partner-a-secret"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn_a)
    await session.flush()

    personal_a = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="uid-pa",
        stable_external_id="st-pa",
        account_fingerprint=fp_a,
        masked_number="1111",
        name="Personal A",
        type="checking",
        balance=Decimal("100.00"),
        currency="EUR",
    )
    joint_ab = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="uid-ja",
        stable_external_id="st-j",
        account_fingerprint=fp_j,
        masked_number="9999",
        name="Joint AB",
        type="checking",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add_all([personal_a, joint_ab])
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=personal_a.id,
                connection_id=conn_a.id,
                external_id="uid-pa",
                stable_external_id="st-pa",
                account_fingerprint=fp_a,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=joint_ab.id,
                connection_id=conn_a.id,
                external_id="uid-ja",
                stable_external_id="st-j",
                account_fingerprint=fp_j,
                is_primary_feed=True,
                status="active",
            ),
        ]
    )
    await session.commit()

    incoming_accounts = [
        AccountData(
            external_id="uid-pb",
            stable_external_id="st-pb",
            account_fingerprint=fp_b,
            masked_number="2222",
            name="Personal B",
            type="checking",
            balance=Decimal("200.00"),
            currency="EUR",
        ),
        AccountData(
            external_id="uid-jb",
            stable_external_id="st-j",
            account_fingerprint=fp_j,
            masked_number="9999",
            name="Joint AB",
            type="checking",
            balance=Decimal("500.00"),
            currency="EUR",
        ),
    ]
    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="sess-partner-b",
            institution_name="HouseholdBank",
            credentials={"session_id_enc": "partner-b-secret"},
            accounts=incoming_accounts,
        )
    )
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        conn_b = await connection_service.handle_oauth_callback(
            session,
            test_workspace.id,
            partner_b.id,
            "code-partner-b",
            provider_name="enable_banking",
        )

    assert conn_b.id != conn_a.id
    await session.refresh(conn_a)
    assert conn_a.external_id == "sess-partner-a"
    assert conn_a.credentials == {"session_id_enc": "partner-a-secret"}

    accs = (
        await session.execute(select(Account).where(Account.workspace_id == test_workspace.id))
    ).scalars().all()
    assert {a.name for a in accs} == {"Personal A", "Personal B", "Joint AB"}
    joint_links = (
        await session.execute(
            select(AccountConnectionLink).where(AccountConnectionLink.account_id == joint_ab.id)
        )
    ).scalars().all()
    assert len(joint_links) == 2
    by_conn = {link.connection_id: link for link in joint_links}
    assert by_conn[conn_a.id].is_primary_feed is True
    assert by_conn[conn_b.id].is_primary_feed is False


@pytest.mark.asyncio
async def test_path_4b_matches_eb_settled_hold_beyond_1d_and_pluggy_failover_dedup(
    session: AsyncSession, test_user: User, test_workspace
):
    """Path 4b matches EB booked rows that settled a hold >1 day earlier (via
    stored_date) and Pluggy joint-account failover deduplicates booked
    transactions with distinct per-item external IDs."""
    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="EB Checking",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()

    settled_hold = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        external_id="old-eb-hold-1",
        description="Hotel Berlin",
        original_description="Hotel Berlin",
        amount=Decimal("120.00"),
        currency="EUR",
        date=date(2026, 10, 10),
        type="debit",
        source="sync",
        status="posted",
        raw_data={
            "transaction_amount": {"amount": "120.00", "currency": "EUR"},
            "credit_debit_indicator": "DBIT",
            "booking_date": "2026-10-14",
            "creditor": {"name": "Hotel Berlin"},
        },
        created_at=datetime.now(timezone.utc),
    )
    session.add(settled_hold)
    await session.commit()

    rotated = TransactionData(
        external_id="new-eb-booked-1",
        description="Hotel Berlin",
        amount=Decimal("120.00"),
        date=date(2026, 10, 14),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={
            "transaction_amount": {"amount": "120.00", "currency": "EUR"},
            "credit_debit_indicator": "DBIT",
            "booking_date": "2026-10-14",
            "creditor": {"name": "Hotel Berlin"},
        },
    )
    # Complete Enable Banking feed (`live_external_ids` set) matches the settled hold.
    dup = await connection_service._find_synced_duplicate(
        session,
        acc.id,
        rotated,
        {"new-eb-booked-1"},
        live_external_ids={"new-eb-booked-1"},
        incoming_batch=[rotated],
        provider="enable_banking",
    )
    assert dup is not None and dup.id == settled_hold.id

    # Truncated Enable Banking feed (`live_external_ids=None`) must NOT match
    # Path 4b even when `allow_booked_dedup=True`, because absence from a partial
    # batch cannot prove the stored row left the feed.
    assert (
        await connection_service._find_synced_duplicate(
            session,
            acc.id,
            rotated,
            {"new-eb-booked-1"},
            live_external_ids=None,
            incoming_batch=[rotated],
            provider="enable_banking",
            allow_booked_dedup=True,
        )
        is None
    )

    twin = TransactionData(
        external_id="new-eb-booked-2",
        description="Hotel Berlin",
        amount=Decimal("120.00"),
        date=date(2026, 10, 14),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data=rotated.raw_data,
    )
    assert (
        await connection_service._find_synced_duplicate(
            session,
            acc.id,
            rotated,
            {"new-eb-booked-1", "new-eb-booked-2"},
            live_external_ids={"new-eb-booked-1", "new-eb-booked-2"},
            incoming_batch=[rotated, twin],
            provider="enable_banking",
        )
        is None
    )

    fp = hash_account_identifier(
        "pluggy", "555566667777", institution="connector:201"
    )
    assert fp is not None
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-item-a",
        institution_name="PluggyBank",
        credentials={"token": "a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-item-b",
        institution_name="PluggyBank",
        credentials={"token": "b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="p-acc-a",
        account_fingerprint=fp,
        masked_number="7777",
        name="Joint Pluggy",
        type="checking",
        balance=Decimal("200.00"),
        currency="BRL",
    )
    session.add(joint)
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=joint.id,
                connection_id=conn_a.id,
                external_id="p-acc-a",
                account_fingerprint=fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=joint.id,
                connection_id=conn_b.id,
                external_id="p-acc-b",
                account_fingerprint=fp,
                is_primary_feed=False,
                status="active",
            ),
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=joint.id,
                external_id="pluggy-item-a-tx-1",
                description="Padaria Central",
                original_description="Padaria Central",
                amount=Decimal("18.50"),
                currency="BRL",
                date=date(2026, 10, 12),
                type="debit",
                source="sync",
                status="posted",
                created_at=datetime.now(timezone.utc),
            ),
        ]
    )
    await session.commit()

    b_acc_data = AccountData(
        external_id="p-acc-b",
        account_fingerprint=fp,
        masked_number="7777",
        name="Joint Pluggy",
        type="checking",
        balance=Decimal("181.50"),
        currency="BRL",
    )
    mock_pluggy = AsyncMock()
    mock_pluggy.refresh_credentials = AsyncMock(return_value={"token": "b"})
    mock_pluggy.get_institution_logo = AsyncMock(return_value=None)
    mock_pluggy.get_accounts = AsyncMock(return_value=[b_acc_data])
    mock_pluggy.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="pluggy-item-b-tx-999",
                description="Padaria Central",
                amount=Decimal("18.50"),
                date=date(2026, 10, 12),
                type="debit",
                currency="BRL",
                status="posted",
            )
        ]
    )
    mock_pluggy.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_pluggy), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )

    synced_txs = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(synced_txs) == 1
    assert synced_txs[0].external_id == "pluggy-item-b-tx-999"


@pytest.mark.asyncio
async def test_primary_promotion_updates_institution_and_enforces_single_active_primary(
    session: AsyncSession, test_user: User, test_workspace
):
    """Partial unique index enforces single active primary link per account, and
    primary promotion updates or clears stale Account.institution_id."""
    conn1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="sf-1",
        institution_name="SimpleFIN",
        credentials={"url": "https://a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="sf-2",
        institution_name="SimpleFIN",
        credentials={"url": "https://b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn1, conn2])
    await session.flush()

    old_inst = Institution(
        id=uuid.uuid4(),
        connection_id=conn1.id,
        external_id="inst-old",
        name="Old Bank",
    )
    new_inst = Institution(
        id=uuid.uuid4(),
        connection_id=conn2.id,
        external_id="inst-new",
        name="New Bank",
    )
    session.add_all([old_inst, new_inst])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn1.id,
        external_id="ext-1",
        institution_id=old_inst.id,
        name="Shared Account",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()

    link1 = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn1.id,
        external_id="ext-1",
        is_primary_feed=True,
        status="active",
    )
    session.add(link1)
    await session.flush()

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(
                AccountConnectionLink(
                    workspace_id=test_workspace.id,
                    account_id=acc.id,
                    connection_id=conn2.id,
                    external_id="ext-2",
                    is_primary_feed=True,
                    status="active",
                )
            )
            await session.flush()

    link2 = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn2.id,
        external_id="ext-2",
        is_primary_feed=False,
        status="active",
    )
    session.add(link2)
    await session.commit()

    promoted = await connection_service._maybe_promote_secondary_link(
        session,
        acc,
        link2,
        conn2,
        AccountData(
            external_id="ext-2",
            name="Shared Account",
            type="checking",
            balance=Decimal("100.00"),
            currency="USD",
        ),
        test_user.id,
        institution=new_inst,
    )
    await session.commit()
    assert promoted is True
    await session.refresh(acc)
    assert acc.institution_id == new_inst.id

    conn3 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="sf-3",
        institution_name="SimpleFIN",
        credentials={"url": "https://c"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn3)
    await session.flush()
    conn2.status = "expired"
    pending_link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn3.id,
        external_id="ext-3",
        is_primary_feed=False,
        status="pending",
    )
    session.add(pending_link)
    await session.commit()

    await connection_service.resolve_account_link(
        session, test_workspace.id, conn3.id, pending_link.id, "confirm"
    )
    await session.refresh(acc)
    assert acc.connection_id == conn3.id
    assert acc.institution_id is None


@pytest.mark.asyncio
async def test_cross_connection_tier2_survives_key_rotation_and_tier1_scoped_by_provider(
    session: AsyncSession, test_user: User, test_workspace
):
    """Tier 2 matches identical same-provider stable_external_id + mask +
    currency + type even after SECRET_KEY rotation, and Tier 1 is provider-scoped."""
    conn_eb1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="eb-1",
        institution_name="EuroBank",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_eb2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="eb-2",
        institution_name="EuroBank",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_plugin = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="plugin:acme/evil",
        external_id="pl-1",
        institution_name="Other",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_eb1, conn_eb2, conn_plugin])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_eb1.id,
        external_id="uid-1",
        stable_external_id="eb-stable-xyz",
        account_fingerprint="1" * 64,
        masked_number="4321",
        name="Euro Joint",
        type="checking",
        balance=Decimal("10.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.commit()

    tier2 = await connection_service._find_cross_connection_match(
        session,
        conn_eb2,
        AccountData(
            external_id="uid-2",
            stable_external_id="eb-stable-xyz",
            account_fingerprint="2" * 64,
            masked_number="4321",
            name="Euro Joint",
            type="checking",
            balance=Decimal("10.00"),
            currency="EUR",
        ),
        set(),
        set(),
    )
    assert tier2 is not None
    assert tier2[0].id == acc.id
    assert tier2[1] == "active"

    cross_prov = await connection_service._find_cross_connection_match(
        session,
        conn_plugin,
        AccountData(
            external_id="pl-acc-1",
            account_fingerprint="1" * 64,
            name="Unrelated",
            type="checking",
            balance=Decimal("10.00"),
            currency="EUR",
        ),
        set(),
        set(),
    )
    assert cross_prov is None


@pytest.mark.asyncio
async def test_secondary_link_without_durable_ids_rebinds_on_rotated_external_id(
    session: AsyncSession, test_user: User, test_workspace
):
    """A secondary link lacking fingerprint & stable_external_id rebinds when
    external_id rotates instead of creating a duplicate account."""
    conn_primary = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="sf-prim",
        institution_name="SimpleFIN",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_secondary = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="sf-sec",
        institution_name="SimpleFIN",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_primary, conn_secondary])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_primary.id,
        external_id="prim-ext-1",
        masked_number="8888",
        name="Household Savings",
        type="savings",
        balance=Decimal("300.00"),
        currency="USD",
    )
    session.add(joint)
    await session.flush()
    sec_link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=joint.id,
        connection_id=conn_secondary.id,
        external_id="sec-ext-old",
        stable_external_id=None,
        account_fingerprint=None,
        is_primary_feed=False,
        status="active",
    )
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=joint.id,
                connection_id=conn_primary.id,
                external_id="prim-ext-1",
                is_primary_feed=True,
                status="active",
            ),
            sec_link,
        ]
    )
    await session.commit()

    rotated = AccountData(
        external_id="sec-ext-rotated",
        masked_number="8888",
        name="Household Savings",
        type="savings",
        balance=Decimal("300.00"),
        currency="USD",
    )
    matched_acc, matched_link, status_tag = await connection_service._resolve_sync_account(
        session,
        conn_secondary,
        rotated,
        None,
        {"sec-ext-rotated"},
        frozenset(),
        set(),
    )
    assert status_tag == "secondary"
    assert matched_acc is not None and matched_acc.id == joint.id
    assert matched_link is not None and matched_link.id == sec_link.id
    assert matched_link.external_id == "sec-ext-rotated"


@pytest.mark.asyncio
async def test_secondary_sync_skips_closed_account_and_failover_preserves_tx_user_id(
    session: AsyncSession, test_user: User, test_workspace
):
    """Secondary sync does not promote or overwrite balance on a closed account,
    and failover preserves Partner A's historical Transaction.user_id."""
    partner = User(
        id=uuid.uuid4(),
        email=f"l11-partner-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
        is_active=True,
    )
    session.add(partner)
    await session.flush()
    session.add(
        WorkspaceMember(
            workspace_id=test_workspace.id,
            user_id=partner.id,
            role="editor",
        )
    )

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="l11-a",
        institution_name="Bank",
        credentials={"t": "a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=partner.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="l11-b",
        institution_name="Bank",
        credentials={"t": "b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    closed_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="closed-a",
        name="Closed Joint",
        type="checking",
        balance=Decimal("42.00"),
        currency="EUR",
        is_closed=True,
    )
    open_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="open-a",
        name="Open Joint",
        type="checking",
        balance=Decimal("100.00"),
        currency="EUR",
        is_closed=False,
    )
    session.add_all([closed_acc, open_acc])
    await session.flush()

    hist_tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=open_acc.id,
        external_id="hist-tx-1",
        description="Dinner",
        original_description="Dinner",
        amount=Decimal("50.00"),
        currency="EUR",
        date=date(2026, 10, 1),
        type="debit",
        source="sync",
        status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=closed_acc.id,
                connection_id=conn_a.id,
                external_id="closed-a",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=closed_acc.id,
                connection_id=conn_b.id,
                external_id="closed-b",
                is_primary_feed=False,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=open_acc.id,
                connection_id=conn_a.id,
                external_id="open-a",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=open_acc.id,
                connection_id=conn_b.id,
                external_id="open-b",
                is_primary_feed=False,
                status="active",
            ),
            hist_tx,
        ]
    )
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"t": "b"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="closed-b",
                name="Closed Joint",
                type="checking",
                balance=Decimal("999.00"),
                currency="EUR",
            ),
            AccountData(
                external_id="open-b",
                name="Open Joint",
                type="checking",
                balance=Decimal("100.00"),
                currency="EUR",
            ),
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, partner.id
        )

    await session.refresh(closed_acc)
    await session.refresh(open_acc)
    await session.refresh(hist_tx)
    assert closed_acc.connection_id == conn_a.id
    assert closed_acc.balance == Decimal("42.00")
    assert open_acc.connection_id == conn_b.id
    assert hist_tx.user_id == test_user.id

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, partner.id
        )
    await session.refresh(hist_tx)
    assert hist_tx.user_id == test_user.id


@pytest.mark.asyncio
async def test_different_pluggy_banks_with_same_account_number_do_not_fold(
    session: AsyncSession, test_user: User, test_workspace
):
    """Two Pluggy connections at different institutions whose branch/account
    numbers normalize identically (Itaú 1234-56789 vs Bradesco 1234/5678-9)
    must stay separate accounts, keeping independent balances and importing
    transactions for both."""
    from app.providers.enable_banking import _aspsp_institution_key, _details_summary
    from app.providers.pluggy import PluggyProvider, _build_account_data

    # Fail closed when institution scope is absent
    assert hash_account_identifier("pluggy", "1234-56789") is None
    assert hash_account_identifier("pluggy", "1234-56789", institution="   ") is None

    # Enable Banking ASPSP + country scope separates same BBAN across banks/countries
    eb_raw = {
        "display_name": "Checking",
        "cash_account_type": "CACC",
        "currency": "EUR",
        "account_id": {"other": {"identification": "1234567890"}},
    }
    nl_ing = _details_summary(
        eb_raw, institution=_aspsp_institution_key({"name": "ING", "country": "NL"})
    )["account_fingerprint"]
    de_ing = _details_summary(
        eb_raw, institution=_aspsp_institution_key({"name": "ING", "country": "DE"})
    )["account_fingerprint"]
    nl_rabo = _details_summary(
        eb_raw, institution=_aspsp_institution_key({"name": "Rabobank", "country": "NL"})
    )["account_fingerprint"]
    assert nl_ing is not None and de_ing is not None and nl_rabo is not None
    assert len({nl_ing, de_ing, nl_rabo}) == 3

    # Build real Pluggy AccountData rows for Itaú vs Bradesco with colliding numbers
    itau_data = _build_account_data(
        {
            "id": "itau-acc-1",
            "name": "Conta Corrente",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 1000.00,
            "number": "1234-56789",
        },
        PluggyProvider._map_account_type,
        connector_id=201,
        connector_name="Itaú",
    )
    bradesco_data = _build_account_data(
        {
            "id": "bradesco-acc-1",
            "name": "Conta Corrente",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 250.00,
            "number": "1234/5678-9",
        },
        PluggyProvider._map_account_type,
        connector_id=205,
        connector_name="Bradesco",
    )
    itau_partner_data = _build_account_data(
        {
            "id": "itau-acc-partner",
            "name": "Conta Corrente",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 1000.00,
            "number": "1234/5678-9",
        },
        PluggyProvider._map_account_type,
        connector_id=201,
        connector_name="Itaú",
    )
    assert itau_data.account_fingerprint is not None
    assert bradesco_data.account_fingerprint is not None
    assert itau_data.account_fingerprint != bradesco_data.account_fingerprint
    assert itau_data.account_fingerprint == itau_partner_data.account_fingerprint

    conn_itau = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-itau",
        institution_name="Itaú",
        credentials={"item_id": "item-itau", "connector_id": "201", "connector_name": "Itaú"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_bradesco = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-bradesco",
        institution_name="Bradesco",
        credentials={
            "item_id": "item-bradesco",
            "connector_id": "205",
            "connector_name": "Bradesco",
        },
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_itau, conn_bradesco])
    await session.commit()

    itau_provider = AsyncMock()
    itau_provider.refresh_credentials = AsyncMock(return_value=conn_itau.credentials)
    itau_provider.get_institution_logo = AsyncMock(return_value=None)
    itau_provider.get_accounts = AsyncMock(return_value=[itau_data])
    itau_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="itau-tx-1",
                description="Padaria Itau",
                amount=Decimal("20.00"),
                date=date(2026, 10, 5),
                type="debit",
                currency="BRL",
            )
        ]
    )
    itau_provider.get_bills = AsyncMock(return_value=[])

    bradesco_provider = AsyncMock()
    bradesco_provider.refresh_credentials = AsyncMock(return_value=conn_bradesco.credentials)
    bradesco_provider.get_institution_logo = AsyncMock(return_value=None)
    bradesco_provider.get_accounts = AsyncMock(return_value=[bradesco_data])
    bradesco_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="bradesco-tx-1",
                description="Mercado Bradesco",
                amount=Decimal("45.00"),
                date=date(2026, 10, 6),
                type="debit",
                currency="BRL",
            )
        ]
    )
    bradesco_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=itau_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_itau.id, test_workspace.id, test_user.id
        )

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=bradesco_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_bradesco.id, test_workspace.id, test_user.id
        )

    accs = (
        await session.execute(
            select(Account)
            .where(Account.workspace_id == test_workspace.id)
            .order_by(Account.balance.desc())
        )
    ).scalars().all()
    assert len(accs) == 2
    by_conn = {a.connection_id: a for a in accs}
    assert by_conn[conn_itau.id].balance == Decimal("1000.00")
    assert by_conn[conn_bradesco.id].balance == Decimal("250.00")

    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.workspace_id == test_workspace.id,
                Transaction.external_id.is_not(None),
            )
        )
    ).scalars().all()
    assert {tx.external_id: tx.account_id for tx in txns} == {
        "itau-tx-1": by_conn[conn_itau.id].id,
        "bradesco-tx-1": by_conn[conn_bradesco.id].id,
    }


@pytest.mark.asyncio
async def test_tier1_fingerprint_match_requires_same_account_type(
    session: AsyncSession, test_user: User, test_workspace
):
    """Tier 1 matching must require acc.type == acc_data.type so a checking and
    savings account sharing an underlying bank identifier never fold together."""
    shared_fp = hash_account_identifier(
        "pluggy", "99887766", institution="connector:201"
    )
    assert shared_fp is not None

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-type-a",
        institution_name="Itaú",
        credentials={"item_id": "item-type-a", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-type-b",
        institution_name="Itaú",
        credentials={"item_id": "item-type-b", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    checking_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="itau-chk-1",
        account_fingerprint=shared_fp,
        masked_number="7766",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("800.00"),
        currency="BRL",
    )
    session.add(checking_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=checking_acc.id,
            connection_id=conn_a.id,
            external_id="itau-chk-1",
            account_fingerprint=shared_fp,
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    savings_incoming = AccountData(
        external_id="itau-sav-1",
        account_fingerprint=shared_fp,
        masked_number="7766",
        name="Poupança",
        type="savings",
        balance=Decimal("3000.00"),
        currency="BRL",
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[savings_incoming])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )

    accs = (
        await session.execute(
            select(Account).where(Account.workspace_id == test_workspace.id)
        )
    ).scalars().all()
    assert len(accs) == 2
    assert {a.type for a in accs} == {"checking", "savings"}


def test_grouped_masked_identifiers_rejected_and_pluggy_transfer_number_scope_stable():
    """Grouped masks like 'XX XX 1234' must not produce fingerprints; optional
    Pluggy transferNumber metadata must match feeds without it while distinct
    known COMPE codes under the same connector conflict across separate feeds."""
    from app.providers.base import (
        fingerprints_conflict,
        fingerprints_match,
        prefer_fingerprint,
    )
    from app.providers.pluggy import PluggyProvider, _build_account_data

    assert hash_account_identifier("pluggy", "XX XX 1234", institution="connector:201") is None
    assert hash_account_identifier("pluggy", "XX-XX-1234", institution="connector:201") is None
    assert hash_account_identifier("pluggy", "x.x.x.x 1234", institution="connector:201") is None
    assert hash_account_identifier("pluggy", "•••• 123456", institution="connector:201") is None
    assert hash_account_identifier("pluggy", "1234-56789", institution="connector:201") is not None

    with_transfer = _build_account_data(
        {
            "id": "p-1",
            "name": "Conta Corrente",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 100.00,
            "number": "1234-56789",
            "bankData": {"transferNumber": "260/1234/56789"},
        },
        PluggyProvider._map_account_type,
        connector_id=201,
        connector_name="Itaú",
    )
    without_transfer = _build_account_data(
        {
            "id": "p-2",
            "name": "Conta Corrente",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 100.00,
            "number": "1234-56789",
        },
        PluggyProvider._map_account_type,
        connector_id=201,
        connector_name="Itaú",
    )
    assert with_transfer.account_fingerprint is not None
    assert without_transfer.account_fingerprint is not None
    assert fingerprints_match(
        with_transfer.account_fingerprint, without_transfer.account_fingerprint
    )
    assert fingerprints_match(
        without_transfer.account_fingerprint, with_transfer.account_fingerprint
    )
    assert not fingerprints_conflict(
        with_transfer.account_fingerprint, without_transfer.account_fingerprint
    )
    # Persisting a feed that omitted transferNumber preserves the stored COMPE tag.
    assert (
        prefer_fingerprint(
            with_transfer.account_fingerprint, without_transfer.account_fingerprint
        )
        == with_transfer.account_fingerprint
    )

    # Two separate single-account feeds under the same multi-institution connector
    # (e.g. XP Bank COMPE 348 vs XP Brokerage COMPE 102) with the same number must
    # NOT match and must conflict even without _annotate_institutions running.
    xp_bank = _build_account_data(
        {
            "id": "xp-bank",
            "name": "Conta",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 100.0,
            "number": "0001-99999",
            "bankData": {"transferNumber": "348/0001/99999"},
        },
        PluggyProvider._map_account_type,
        connector_id=601,
        connector_name="XP",
    )
    xp_broker = _build_account_data(
        {
            "id": "xp-broker",
            "name": "Conta",
            "type": "BANK",
            "subtype": "CHECKING_ACCOUNT",
            "currencyCode": "BRL",
            "balance": 50.0,
            "number": "0001-99999",
            "bankData": {"transferNumber": "102/0001/99999"},
        },
        PluggyProvider._map_account_type,
        connector_id=601,
        connector_name="XP",
    )
    assert xp_bank.account_fingerprint is not None
    assert xp_broker.account_fingerprint is not None
    assert xp_bank.account_fingerprint != xp_broker.account_fingerprint
    assert not fingerprints_match(
        xp_bank.account_fingerprint, xp_broker.account_fingerprint
    )
    assert fingerprints_conflict(
        xp_bank.account_fingerprint, xp_broker.account_fingerprint
    )


@pytest.mark.asyncio
async def test_secret_key_rotation_preserves_pluggy_joint_matching_with_and_without_fallbacks(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """After SECRET_KEY rotation:
    - Without old env key in secret_key_fallbacks, Tier 3 surfaces a pending candidate
      instead of rejecting the unknown-key stored fingerprint as a conflict.
    - With old key in secret_key_fallbacks, a different account sharing the last-4
      mask is still rejected as a known-fallback-key conflict, while the matching joint
      account auto-links in sync_connection and upgrades account.account_fingerprint.
    - Once upgraded to the current key, a different account is rejected as a conflict."""
    from app.core.config import get_settings
    from app.providers.base import hash_account_identifier_with_fallbacks

    monkeypatch.setenv("SECRET_KEY", "old-env-secret-key-aaa")
    get_settings.cache_clear()
    try:
        old_fp = hash_account_identifier(
            "pluggy", "1234-56789", institution="connector:201"
        )
        assert old_fp is not None

        conn_a = BankConnection(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            provider="pluggy",
            external_id="item-rot-a",
            institution_name="Itaú",
            credentials={"item_id": "item-rot-a", "connector_id": "201"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn_b = BankConnection(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            provider="pluggy",
            external_id="item-rot-b",
            institution_name="Itaú",
            credentials={"item_id": "item-rot-b", "connector_id": "201"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn_c = BankConnection(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            provider="pluggy",
            external_id="item-rot-c",
            institution_name="Itaú",
            credentials={"item_id": "item-rot-c", "connector_id": "201"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        session.add_all([conn_a, conn_b, conn_c])
        await session.flush()

        acc = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn_a.id,
            external_id="p-rot-a",
            account_fingerprint=old_fp,
            masked_number="6789",
            name="Conta Corrente",
            type="checking",
            balance=Decimal("400.00"),
            currency="BRL",
        )
        session.add(acc)
        await session.flush()
        session.add(
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_a.id,
                external_id="p-rot-a",
                account_fingerprint=old_fp,
                is_primary_feed=True,
                status="active",
            )
        )
        await session.commit()

        # Rotate SECRET_KEY without retaining old env key in secret_key_fallbacks.
        monkeypatch.setenv("SECRET_KEY", "new-env-secret-key-bbb")
        get_settings.cache_clear()
        new_fp, new_fallbacks = hash_account_identifier_with_fallbacks(
            "pluggy", "1234-56789", institution="connector:201"
        )
        assert new_fp is not None and new_fp != old_fp
        assert old_fp not in new_fallbacks

        rotated_no_fb = await connection_service._find_cross_connection_match(
            session,
            conn_b,
            AccountData(
                external_id="p-rot-b",
                account_fingerprint=new_fp,
                fallback_account_fingerprints=new_fallbacks,
                masked_number="6789",
                name="Conta Corrente",
                type="checking",
                balance=Decimal("400.00"),
                currency="BRL",
            ),
            set(),
            set(),
        )
        assert rotated_no_fb is not None
        assert rotated_no_fb[0].id == acc.id
        assert rotated_no_fb[1] == "pending"

        # Configure old key as fallback: a DIFFERENT account (9999-56789) with the
        # same last-4 mask must still conflict under the known fallback key.
        settings = get_settings()
        settings._secret_key_fallbacks = ("old-env-secret-key-aaa", *settings._secret_key_fallbacks)
        other_fp, other_with_fb = hash_account_identifier_with_fallbacks(
            "pluggy", "9999-56789", institution="connector:201"
        )
        assert other_fp is not None
        known_fb_conflict = await connection_service._find_cross_connection_match(
            session,
            conn_c,
            AccountData(
                external_id="p-other-known-fb",
                account_fingerprint=other_fp,
                fallback_account_fingerprints=other_with_fb,
                masked_number="6789",
                name="Conta Corrente",
                type="checking",
                balance=Decimal("100.00"),
                currency="BRL",
            ),
            set(),
            set(),
        )
        assert known_fb_conflict is None

        # Run real sync_connection with fallback configured: conn_b matches Tier 1
        # and upgrades the stored account.account_fingerprint to new_fp2.
        new_fp2, with_fb = hash_account_identifier_with_fallbacks(
            "pluggy", "1234-56789", institution="connector:201"
        )
        assert new_fp2 is not None and old_fp in with_fb
        mock_provider = AsyncMock()
        mock_provider.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
        mock_provider.get_institution_logo = AsyncMock(return_value=None)
        mock_provider.get_accounts = AsyncMock(
            return_value=[
                AccountData(
                    external_id="p-rot-b",
                    account_fingerprint=new_fp2,
                    fallback_account_fingerprints=with_fb,
                    masked_number="6789",
                    name="Conta Corrente",
                    type="checking",
                    balance=Decimal("425.00"),
                    currency="BRL",
                )
            ]
        )
        mock_provider.get_transactions = AsyncMock(return_value=[])
        mock_provider.get_bills = AsyncMock(return_value=[])
        p1, p2, p3 = _patch_sync_helpers()
        with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
            await connection_service.sync_connection(
                session, conn_b.id, test_workspace.id, test_user.id
            )

        session.expunge_all()
        reloaded_acc = await session.get(Account, acc.id)
        assert reloaded_acc is not None
        assert reloaded_acc.account_fingerprint == new_fp2

        # With stored fingerprint now upgraded to current key by sync_connection,
        # a different account sharing the last-4 mask is rejected as a conflict.
        conn_c_reloaded = await session.get(BankConnection, conn_c.id)
        assert conn_c_reloaded is not None
        conflict = await connection_service._find_cross_connection_match(
            session,
            conn_c_reloaded,
            AccountData(
                external_id="p-other-c",
                account_fingerprint=other_fp,
                masked_number="6789",
                name="Conta Corrente",
                type="checking",
                balance=Decimal("100.00"),
                currency="BRL",
            ),
            set(),
            set(),
        )
        assert conflict is None
    finally:
        monkeypatch.delenv("SECRET_KEY", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_simplefin_fallback_links_preserves_institution_guard(
    session: AsyncSession, test_user: User, test_workspace
):
    """fallback_links must not rebind a primary SimpleFIN link from Institution A
    to a same-named account from Institution B while Institution A is still in the payload."""
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="sf-guard",
        institution_name="SimpleFIN",
        credentials={"access_url": "https://example.invalid"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()

    inst_a = Institution(
        id=uuid.uuid4(),
        connection_id=conn.id,
        external_id="org-a",
        name="Alpha Bank",
    )
    inst_b = Institution(
        id=uuid.uuid4(),
        connection_id=conn.id,
        external_id="org-b",
        name="Beta Bank",
    )
    session.add_all([inst_a, inst_b])
    await session.flush()

    acc_a = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="sf-a-checking",
        institution_id=inst_a.id,
        name="Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="USD",
    )
    session.add(acc_a)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=acc_a.id,
            connection_id=conn.id,
            external_id="sf-a-checking",
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    # Institution A is still in the payload (e.g. only its savings arrived), while
    # Institution B arrives with a new account also named "Checking".
    resolved_acc, resolved_link, status = await connection_service._resolve_sync_account(
        session,
        conn,
        AccountData(
            external_id="sf-b-checking",
            name="Checking",
            type="checking",
            balance=Decimal("75.00"),
            currency="USD",
            institution_external_id="org-b",
            institution_name="Beta Bank",
        ),
        inst_b,
        incoming_external_ids={"sf-a-savings", "sf-b-checking"},
        incoming_institution_external_ids=frozenset({"org-a", "org-b"}),
        claimed_account_ids=set(),
    )
    assert status == "new"
    assert resolved_acc is None and resolved_link is None


@pytest.mark.asyncio
async def test_first_import_truncated_keeps_checkpoint_and_failover_ids(
    session: AsyncSession, test_user: User, test_workspace
):
    """When _run_first_import encounters a truncated or incomplete feed during OAuth
    takeover, last_sync_at stays unset and failover dedup markers are retained."""
    fp = hash_account_identifier("pluggy", "88776655", institution="connector:201")
    assert fp is not None

    conn_expired = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-exp-1",
        institution_name="Itaú",
        credentials={"item_id": "item-exp-1", "connector_id": "201"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn_expired)
    await session.flush()

    joint_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_expired.id,
        external_id="p-old-1",
        account_fingerprint=fp,
        masked_number="6655",
        name="Joint Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    session.add(joint_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            connection_id=conn_expired.id,
            external_id="p-old-1",
            account_fingerprint=fp,
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.truncated_account_ids = {"p-new-1"}
    mock_provider.incomplete_account_ids = set()
    mock_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="item-new-1",
            institution_name="Itaú",
            credentials={"item_id": "item-new-1", "connector_id": "201"},
            accounts=[
                AccountData(
                    external_id="p-new-1",
                    account_fingerprint=fp,
                    masked_number="6655",
                    name="Joint Checking",
                    type="checking",
                    balance=Decimal("100.00"),
                    currency="BRL",
                )
            ],
        )
    )
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="p-new-trunc-tx-1",
                description="Padaria Truncated Page 1",
                amount=Decimal("15.00"),
                date=date(2026, 10, 10),
                type="debit",
                currency="BRL",
                status="posted",
            )
        ]
    )
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        conn_new = await connection_service.handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            "code-trunc",
            provider_name="pluggy",
        )

    assert conn_new.status == "active"
    assert conn_new.last_sync_at is None
    assert str(joint_acc.id) in connection_service._failover_dedup_account_ids(
        conn_new.settings
    )
    imported_tx = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_acc.id,
                Transaction.external_id == "p-new-trunc-tx-1",
            )
        )
    ).scalar_one_or_none()
    assert imported_tx is not None
    new_link = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == conn_new.id,
                AccountConnectionLink.account_id == joint_acc.id,
            )
        )
    ).scalar_one()
    assert new_link.last_synced_at is None



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("truncated", "partial", "cleared"),
    [
        (False, False, True),
        (False, True, True),
        (True, False, False),
        (True, True, False),
    ],
    ids=["complete", "complete-partial", "truncated", "truncated-partial"],
)
async def test_first_import_clears_failover_ids_only_when_complete(
    session: AsyncSession, test_user: User, test_workspace, truncated, partial, cleared
):
    """The joint account's failover marker is cleared when the first import
    lands in full, and only then: a provider's partial-sync warning neither
    clears it early nor keeps it after a complete import."""
    from types import SimpleNamespace

    fp = hash_account_identifier("pluggy", "55667788", institution="connector:201")
    assert fp is not None
    conn_expired = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-exp-fo",
        institution_name="Itaú",
        credentials={"item_id": "item-exp-fo", "connector_id": "201"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn_expired)
    await session.flush()
    joint_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_expired.id,
        external_id="p-old-fo",
        account_fingerprint=fp,
        masked_number="7788",
        name="Joint Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    session.add(joint_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=joint_acc.id,
            connection_id=conn_expired.id,
            external_id="p-old-fo",
            account_fingerprint=fp,
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    mock_provider = AsyncMock()
    mock_provider.truncated_account_ids = {"p-new-fo"} if truncated else set()
    mock_provider.incomplete_account_ids = set()
    mock_provider.partial_products = (
        SimpleNamespace(warning_codes=("004",)) if partial else None
    )
    mock_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="item-new-fo",
            institution_name="Itaú",
            credentials={"item_id": "item-new-fo", "connector_id": "201"},
            accounts=[
                AccountData(
                    external_id="p-new-fo",
                    account_fingerprint=fp,
                    masked_number="7788",
                    name="Joint Checking",
                    type="checking",
                    balance=Decimal("100.00"),
                    currency="BRL",
                )
            ],
        )
    )
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="p-new-fo-tx-1",
                description="Padaria",
                amount=Decimal("15.00"),
                date=date(2026, 10, 10),
                type="debit",
                currency="BRL",
                status="posted",
            )
        ]
    )
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        conn_new = await connection_service.handle_oauth_callback(
            session,
            test_workspace.id,
            test_user.id,
            "code-fo",
            provider_name="pluggy",
        )

    marked = connection_service._failover_dedup_account_ids(conn_new.settings)
    assert (str(joint_acc.id) not in marked) is cleared
    assert (conn_new.last_sync_at is not None) is cleared
    failure = conn_new.last_sync_failure
    assert (failure is not None and failure["code"] == "partial_sync") is partial
    # A partial first import is told at once, not at the next hourly pass.
    told = [
        n
        for n in (
            await session.execute(
                select(Notification).where(Notification.kind == "connection_error")
            )
        ).scalars()
        if (n.data or {}).get("connection_id") == str(conn_new.id)
    ]
    assert [n.data["code"] for n in told] == (["partial_sync"] if partial else [])

@pytest.mark.asyncio
async def test_promoted_secondary_feed_requests_full_history_after_balance_refreshes(
    session: AsyncSession, test_user: User, test_workspace
):
    """A secondary link that refreshed balances on day 29 must still request full
    history (since=None) on its first transaction import when promoted on day 30,
    and then switch to the incremental window once that import completes."""
    fp = hash_account_identifier("pluggy", "44332211", institution="connector:201")
    assert fp is not None

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-hist-a",
        institution_name="Itaú",
        credentials={"item_id": "item-hist-a", "connector_id": "201"},
        status="active",
        last_sync_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-hist-b",
        institution_name="Itaú",
        credentials={"item_id": "item-hist-b", "connector_id": "201"},
        status="active",
        last_sync_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="p-hist-a",
        account_fingerprint=fp,
        masked_number="2211",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(joint)
    await session.flush()
    link_a = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=joint.id,
        connection_id=conn_a.id,
        external_id="p-hist-a",
        account_fingerprint=fp,
        is_primary_feed=True,
        status="active",
        last_synced_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    link_b = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=joint.id,
        connection_id=conn_b.id,
        external_id="p-hist-b",
        account_fingerprint=fp,
        is_primary_feed=False,
        status="active",
        last_synced_at=None,
    )
    session.add_all([link_a, link_b])
    await session.commit()

    acc_b_data = AccountData(
        external_id="p-hist-b",
        account_fingerprint=fp,
        masked_number="2211",
        name="Joint Checking",
        type="checking",
        balance=Decimal("470.00"),
        currency="BRL",
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[acc_b_data])
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    # Day 29: secondary refreshes balance only — must NOT stamp link_b.last_synced_at.
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )
    await session.refresh(link_b)
    assert link_b.last_synced_at is None
    assert mock_provider.get_transactions.call_count == 0

    # Day 30: primary expires; secondary promotes and MUST request since=None (full history).
    conn_a.status = "expired"
    await session.commit()

    seen_sinces: list[date | None] = []

    async def capture_since(_creds, _ext_id, since=None, payee_source="auto"):
        seen_sinces.append(since)
        return []

    mock_provider.get_transactions = AsyncMock(side_effect=capture_since)
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )

    assert seen_sinces == [None]
    await session.refresh(link_b)
    await session.refresh(conn_b)
    assert link_b.last_synced_at is not None
    assert conn_b.last_sync_at is not None
    expected_since = (
        min(link_b.last_synced_at.date(), conn_b.last_sync_at.date())
        - timedelta(days=14)
    )

    # Subsequent sync uses the incremental 14-day window.
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )
    assert len(seen_sinces) == 2
    assert seen_sinces[1] == expected_since

    # Rejected pending link: even though conn_b already has last_sync_at set,
    # its first independent import after rejection must request full history (since=None).
    other_primary = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="p-hist-other-a",
        masked_number="9988",
        name="Household Savings",
        type="savings",
        balance=Decimal("1000.00"),
        currency="BRL",
    )
    session.add(other_primary)
    await session.flush()
    rejected_pending = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=other_primary.id,
        connection_id=conn_b.id,
        external_id="p-hist-other-b",
        is_primary_feed=False,
        status="rejected",
        last_synced_at=None,
    )
    session.add(rejected_pending)
    await session.commit()

    seen_by_ext: dict[str, list[date | None]] = {}

    async def capture_by_ext(_creds, ext_id, since=None, payee_source="auto"):
        seen_by_ext.setdefault(ext_id, []).append(since)
        return []

    mock_provider.get_accounts = AsyncMock(
        return_value=[
            acc_b_data,
            AccountData(
                external_id="p-hist-other-b",
                masked_number="9988",
                name="Household Savings",
                type="savings",
                balance=Decimal("250.00"),
                currency="BRL",
            ),
        ]
    )
    mock_provider.get_transactions = AsyncMock(side_effect=capture_by_ext)
    await session.refresh(link_b)
    await session.refresh(conn_b)
    assert link_b.last_synced_at is not None
    assert conn_b.last_sync_at is not None
    expected_since_mixed = (
        min(link_b.last_synced_at.date(), conn_b.last_sync_at.date())
        - timedelta(days=14)
    )
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )
    assert seen_by_ext["p-hist-b"] == [expected_since_mixed]
    assert seen_by_ext["p-hist-other-b"] == [None]


@pytest.mark.asyncio
async def test_truncated_eb_failover_defers_ambiguous_booked_rekey_until_complete_sync(
    session: AsyncSession, test_user: User, test_workspace
):
    """During a truncated Enable Banking failover read, a reference-less booked
    purchase matching a stored row under the old UID is deferred instead of
    inserting a duplicate, then reconciled in place on the first complete sync."""
    fp = hash_account_identifier(
        "enable_banking", "DE89370400440532013001", institution="DE:jointbank"
    )
    assert fp is not None

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="eb-sess-a",
        institution_name="JointBank",
        credentials={"session_id_enc": "a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="eb-sess-b",
        institution_name="JointBank",
        credentials={"session_id_enc": "b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="eb-uid-a",
        account_fingerprint=fp,
        masked_number="3001",
        name="Joint Euro",
        type="checking",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_a.id,
                external_id="eb-uid-a",
                account_fingerprint=fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_b.id,
                external_id="eb-uid-b",
                account_fingerprint=fp,
                is_primary_feed=False,
                status="active",
            ),
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=acc.id,
                external_id="eb-uid-a-booked-1",
                description="Baeckerei Mitte",
                original_description="Baeckerei Mitte",
                amount=Decimal("12.40"),
                currency="EUR",
                date=date(2026, 10, 12),
                type="debit",
                source="sync",
                status="posted",
                raw_data={
                    "transaction_amount": {"amount": "12.40", "currency": "EUR"},
                    "credit_debit_indicator": "DBIT",
                    "booking_date": "2026-10-12",
                    "creditor": {"name": "Baeckerei Mitte"},
                },
                created_at=datetime.now(timezone.utc),
            ),
        ]
    )
    await session.commit()

    acc_b_data = AccountData(
        external_id="eb-uid-b",
        account_fingerprint=fp,
        masked_number="3001",
        name="Joint Euro",
        type="checking",
        balance=Decimal("487.60"),
        currency="EUR",
    )
    rotated_tx = TransactionData(
        external_id="eb-uid-b-booked-1",
        description="Baeckerei Mitte",
        amount=Decimal("12.40"),
        date=date(2026, 10, 12),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={
            "transaction_amount": {"amount": "12.40", "currency": "EUR"},
            "credit_debit_indicator": "DBIT",
            "booking_date": "2026-10-12",
            "creditor": {"name": "Baeckerei Mitte"},
        },
    )

    # First sync after promotion is truncated: must NOT insert a duplicate row.
    mock_eb = AsyncMock()
    mock_eb.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_eb.get_institution_logo = AsyncMock(return_value=None)
    mock_eb.get_accounts = AsyncMock(return_value=[acc_b_data])
    mock_eb.get_transactions = AsyncMock(return_value=[rotated_tx])
    mock_eb.get_bills = AsyncMock(return_value=[])
    mock_eb.truncated_account_ids = {"eb-uid-b"}
    mock_eb.incomplete_account_ids = set()

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_eb), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )

    txs_after_partial = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txs_after_partial) == 1
    assert txs_after_partial[0].external_id == "eb-uid-a-booked-1"

    # Next sync completes whole: Path 4b reconciles the stored row onto the new UID.
    mock_eb.truncated_account_ids = set()
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_eb), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, test_workspace.id, test_user.id
        )

    txs_after_complete = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txs_after_complete) == 1
    assert txs_after_complete[0].external_id == "eb-uid-b-booked-1"


@pytest.mark.asyncio
async def test_enable_banking_display_fallback_bank_does_not_scope_fingerprints(
    monkeypatch,
):
    """Enable Banking's 'Bank' display fallback for an unnamed ASPSP must never
    be saved as an institution fingerprint scope or produce a 'DE:bank' digest."""
    import httpx

    from app.providers.enable_banking import (
        EnableBankingProvider,
        _aspsp_institution_key,
    )
    from app.providers.psu import PsuContext, psu_present

    assert _aspsp_institution_key({"country": "DE"}) is None
    assert _aspsp_institution_key({"name": "", "country": "DE"}) is None
    assert _aspsp_institution_key({"name": "   ", "country": "DE"}) is None
    assert _aspsp_institution_key({"name": "Bank", "country": "DE"}) is None
    assert _aspsp_institution_key({"name": "  bank ", "country": "DE"}) is None
    assert _aspsp_institution_key({"name": "Deutsche Bank", "country": "DE"}) == "DE:deutsche bank"

    monkeypatch.setattr(EnableBankingProvider, "_jwt_token", classmethod(lambda cls, _s=None: "jwt"))

    def _mock_client(handler):
        return httpx.AsyncClient(
            base_url="https://api.enablebanking.com",
            transport=httpx.MockTransport(handler),
        )

    eb_account = {
        "uid": "eb-unnamed-uid-1",
        "display_name": "Girokonto",
        "cash_account_type": "CACC",
        "currency": "EUR",
        "account_id": {"iban": "DE89370400440532013001"},
    }

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            return httpx.Response(
                200,
                json={
                    "session_id": "sess-unnamed-1",
                    "accounts": [eb_account],
                    "aspsp": {"country": "DE"},
                    "access": {"valid_until": "2027-01-01T00:00:00Z"},
                },
            )
        if request.url.path.endswith("/balances"):
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {
                            "balance_type": "CLBD",
                            "balance_amount": {"amount": "100.00", "currency": "EUR"},
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"aspsps": []})

    provider = EnableBankingProvider()
    monkeypatch.setattr(provider, "_client", lambda: _mock_client(oauth_handler))
    conn_data = await provider.handle_oauth_callback("code-unnamed")
    assert conn_data.institution_name == "Bank"
    assert conn_data.credentials["aspsp"]["name"] is None
    assert conn_data.credentials["aspsp"]["country"] == "DE"
    assert conn_data.accounts[0].account_fingerprint is None

    # Fresh-details sync with the user present must still fail closed (no 'DE:bank'),
    # both for new connections (name=None) and legacy rows that persisted name='Bank'.
    def sync_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/sessions/"):
            return httpx.Response(
                200,
                json={
                    "status": "AUTHORIZED",
                    "aspsp": {"country": "DE"},
                    "accounts_data": [{"uid": "eb-unnamed-uid-1"}],
                },
            )
        if request.url.path.endswith("/details"):
            return httpx.Response(200, json=eb_account)
        if request.url.path.endswith("/balances"):
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {
                            "balance_type": "CLBD",
                            "balance_amount": {"amount": "100.00", "currency": "EUR"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    provider2 = EnableBankingProvider()
    monkeypatch.setattr(provider2, "_client", lambda: _mock_client(sync_handler))
    user_ctx = PsuContext(headers={"Psu-Ip-Address": "203.0.113.10", "Psu-User-Agent": "Test"})
    with psu_present(user_ctx):
        fresh_from_none = await provider2.get_accounts(dict(conn_data.credentials))
        legacy_bank_creds = {
            "session_id": "sess-legacy",
            "aspsp": {"name": "Bank", "country": "DE"},
        }
        fresh_from_legacy = await provider2.get_accounts(legacy_bank_creds)

    assert fresh_from_none[0].account_fingerprint is None
    assert fresh_from_legacy[0].account_fingerprint is None

    # Real named bank in DE still produces a country+name-scoped fingerprint.
    def named_sync_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/sessions/"):
            return httpx.Response(
                200,
                json={
                    "status": "AUTHORIZED",
                    "aspsp": {"name": "Commerzbank", "country": "DE"},
                    "accounts_data": [{"uid": "eb-unnamed-uid-1"}],
                },
            )
        return sync_handler(request)

    provider3 = EnableBankingProvider()
    monkeypatch.setattr(provider3, "_client", lambda: _mock_client(named_sync_handler))
    with psu_present(user_ctx):
        named_accounts = await provider3.get_accounts(
            {"session_id": "sess-named", "aspsp": {"name": "Commerzbank", "country": "DE"}}
        )
    assert named_accounts[0].account_fingerprint == hash_account_identifier(
        "enable_banking", "DE89370400440532013001", institution="DE:commerzbank"
    )


@pytest.mark.asyncio
async def test_feed_rebinding_requires_compatible_type_and_currency(
    session: AsyncSession, test_user: User, test_workspace
):
    """Fingerprint rebinding (including singleton candidates in _disambiguate_account_candidates,
    _resolve_sync_account, and _find_existing_connected_account) must reject mismatched type
    or currency while still rebinding genuine same-type, same-currency rekeys."""
    shared_fp = hash_account_identifier(
        "pluggy", "5566-778899", institution="connector:201"
    )
    assert shared_fp is not None

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-rebind-type",
        institution_name="Itaú",
        credentials={"item_id": "item-rebind-type", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()

    checking = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        external_id="pluggy-chk-old",
        account_fingerprint=shared_fp,
        masked_number="8899",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("1200.00"),
        currency="BRL",
    )
    session.add(checking)
    await session.flush()
    link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=checking.id,
        connection_id=conn.id,
        external_id="pluggy-chk-old",
        account_fingerprint=shared_fp,
        is_primary_feed=True,
        status="active",
    )
    session.add(link)
    await session.commit()

    savings_same_fp = AccountData(
        external_id="pluggy-sav-new",
        account_fingerprint=shared_fp,
        masked_number="8899",
        name="Poupança",
        type="savings",
        balance=Decimal("5000.00"),
        currency="BRL",
    )
    usd_checking_same_fp = AccountData(
        external_id="pluggy-usd-new",
        account_fingerprint=shared_fp,
        masked_number="8899",
        name="USD Checking",
        type="checking",
        balance=Decimal("300.00"),
        currency="USD",
    )
    brl_checking_rekeyed = AccountData(
        external_id="pluggy-chk-rekeyed",
        account_fingerprint=shared_fp,
        masked_number="8899",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("1250.00"),
        currency="BRL",
    )

    # Singleton candidate helper must enforce type and currency.
    assert connection_service._disambiguate_account_candidates([checking], savings_same_fp) is None
    assert connection_service._disambiguate_account_candidates([checking], usd_checking_same_fp) is None
    assert connection_service._disambiguate_account_candidates([checking], brl_checking_rekeyed) is checking

    # Legacy _find_existing_connected_account must enforce type and currency too.
    assert (
        await connection_service._find_existing_connected_account(
            session, conn, savings_same_fp, None, {"pluggy-sav-new"}
        )
        is None
    )
    assert (
        await connection_service._find_existing_connected_account(
            session, conn, usd_checking_same_fp, None, {"pluggy-usd-new"}
        )
        is None
    )

    # Sync payload where checking external_id disappeared and only savings + USD checking
    # sharing the fingerprint arrive: neither may overwrite the BRL checking ledger.
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[savings_same_fp, usd_checking_same_fp]
    )
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn.id, test_workspace.id, test_user.id
        )

    await session.refresh(checking)
    await session.refresh(link)
    assert checking.external_id == "pluggy-chk-old"
    assert checking.balance == Decimal("1200.00")
    assert link.external_id == "pluggy-chk-old"
    accs = (
        await session.execute(
            select(Account).where(Account.workspace_id == test_workspace.id)
        )
    ).scalars().all()
    assert len(accs) == 3
    assert {(a.type, a.currency, a.external_id) for a in accs} == {
        ("checking", "BRL", "pluggy-chk-old"),
        ("savings", "BRL", "pluggy-sav-new"),
        ("checking", "USD", "pluggy-usd-new"),
    }

    # Genuine same-type, same-currency rekey still rebinds the original checking account.
    mock_provider.get_accounts = AsyncMock(
        return_value=[brl_checking_rekeyed, savings_same_fp, usd_checking_same_fp]
    )
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn.id, test_workspace.id, test_user.id
        )

    await session.refresh(checking)
    await session.refresh(link)
    assert checking.external_id == "pluggy-chk-rekeyed"
    assert checking.balance == Decimal("1250.00")
    assert link.external_id == "pluggy-chk-rekeyed"
    accs_after = (
        await session.execute(
            select(Account).where(Account.workspace_id == test_workspace.id)
        )
    ).scalars().all()
    assert len(accs_after) == 3


@pytest.mark.asyncio
async def test_prefer_fingerprint_retains_compe_tag_across_secret_key_rotation(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """After SECRET_KEY rotation, omitting Pluggy transferNumber must retain the
    stored COMPE-tagged fingerprint on both account and primary link so a different
    COMPE under the same connector cannot auto-link until a compatible tagged
    replacement arrives under the new key."""
    from app.core.config import get_settings
    from app.providers.base import (
        hash_account_identifier_with_fallbacks,
        prefer_fingerprint,
    )

    monkeypatch.setenv("SECRET_KEY", "rotation-compe-old-key-a")
    get_settings.cache_clear()
    try:
        fp_348_old = hash_account_identifier(
            "pluggy",
            "0001-99999",
            institution="connector:601",
            sub_institution="compe:348",
        )
        assert fp_348_old is not None

        conn_a = BankConnection(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            provider="pluggy",
            external_id="item-rot-compe-a",
            institution_name="XP",
            credentials={"item_id": "item-rot-compe-a", "connector_id": "601"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn_other = BankConnection(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            provider="pluggy",
            external_id="item-rot-compe-other",
            institution_name="XP",
            credentials={"item_id": "item-rot-compe-other", "connector_id": "601"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        session.add_all([conn_a, conn_other])
        await session.flush()

        acc = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=conn_a.id,
            external_id="xp-348-acc",
            account_fingerprint=fp_348_old,
            masked_number="9999",
            name="Conta XP",
            type="checking",
            balance=Decimal("500.00"),
            currency="BRL",
        )
        session.add(acc)
        await session.flush()
        primary_link = AccountConnectionLink(
            workspace_id=test_workspace.id,
            account_id=acc.id,
            connection_id=conn_a.id,
            external_id="xp-348-acc",
            account_fingerprint=fp_348_old,
            is_primary_feed=True,
            status="active",
        )
        session.add(primary_link)
        await session.commit()

        # Rotate SECRET_KEY to B with A in secret_key_fallbacks.
        monkeypatch.setenv("SECRET_KEY", "rotation-compe-new-key-b")
        get_settings.cache_clear()
        settings = get_settings()
        settings._secret_key_fallbacks = (
            "rotation-compe-old-key-a",
            *settings._secret_key_fallbacks,
        )

        # Primary sync omits transferNumber under key B -> must retain fp_348_old.
        fp_unspec_new, fp_unspec_fbs = hash_account_identifier_with_fallbacks(
            "pluggy", "0001-99999", institution="connector:601", sub_institution=None
        )
        assert fp_unspec_new is not None
        assert (
            prefer_fingerprint(
                fp_348_old, fp_unspec_new, fallback_fps=fp_unspec_fbs
            )
            == fp_348_old
        )

        mock_a = AsyncMock()
        mock_a.refresh_credentials = AsyncMock(return_value=conn_a.credentials)
        mock_a.get_institution_logo = AsyncMock(return_value=None)
        mock_a.get_accounts = AsyncMock(
            return_value=[
                AccountData(
                    external_id="xp-348-acc",
                    account_fingerprint=fp_unspec_new,
                    fallback_account_fingerprints=fp_unspec_fbs,
                    masked_number="9999",
                    name="Conta XP",
                    type="checking",
                    balance=Decimal("510.00"),
                    currency="BRL",
                )
            ]
        )
        mock_a.get_transactions = AsyncMock(return_value=[])
        mock_a.get_bills = AsyncMock(return_value=[])

        p1, p2, p3 = _patch_sync_helpers()
        with patch("app.services.connection_service.get_provider", return_value=mock_a), p1, p2, p3:
            await connection_service.sync_connection(
                session, conn_a.id, test_workspace.id, test_user.id
            )

        await session.refresh(acc)
        await session.refresh(primary_link)
        assert acc.account_fingerprint == fp_348_old
        assert primary_link.account_fingerprint == fp_348_old

        # A different COMPE (102) under key B must NOT match the COMPE 348 account.
        fp_102_new, fp_102_fbs = hash_account_identifier_with_fallbacks(
            "pluggy",
            "0001-99999",
            institution="connector:601",
            sub_institution="compe:102",
        )
        assert fp_102_new is not None
        cross = await connection_service._find_cross_connection_match(
            session,
            conn_other,
            AccountData(
                external_id="xp-102-acc",
                account_fingerprint=fp_102_new,
                fallback_account_fingerprints=fp_102_fbs,
                masked_number="9999",
                name="Conta XP",
                type="checking",
                balance=Decimal("50.00"),
                currency="BRL",
            ),
            set(),
            set(),
        )
        assert cross is None

        # Once the primary feed supplies COMPE 348 under key B, both upgrade to key B.
        fp_348_new, fp_348_fbs = hash_account_identifier_with_fallbacks(
            "pluggy",
            "0001-99999",
            institution="connector:601",
            sub_institution="compe:348",
        )
        assert fp_348_new is not None
        mock_a.get_accounts = AsyncMock(
            return_value=[
                AccountData(
                    external_id="xp-348-acc",
                    account_fingerprint=fp_348_new,
                    fallback_account_fingerprints=fp_348_fbs,
                    masked_number="9999",
                    name="Conta XP",
                    type="checking",
                    balance=Decimal("520.00"),
                    currency="BRL",
                )
            ]
        )
        p1, p2, p3 = _patch_sync_helpers()
        with patch("app.services.connection_service.get_provider", return_value=mock_a), p1, p2, p3:
            await connection_service.sync_connection(
                session, conn_a.id, test_workspace.id, test_user.id
            )

        await session.refresh(acc)
        await session.refresh(primary_link)
        assert acc.account_fingerprint == fp_348_new
        assert primary_link.account_fingerprint == fp_348_new
    finally:
        monkeypatch.delenv("SECRET_KEY", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_pluggy_connector_id_recovery_and_name_to_id_migration(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """Pluggy retries connector_id lookup even when connector_name is already stored,
    migrates stored connector_name digests to the recovered connector_id digest via
    fallback fingerprints, and never equates two distinct known connector IDs."""
    import httpx

    from app.providers.base import fingerprints_conflict, fingerprints_match
    from app.providers.pluggy import PluggyProvider, _build_account_data

    raw_acc = {
        "id": "pluggy-itau-1",
        "name": "Conta Corrente",
        "type": "BANK",
        "subtype": "CHECKING_ACCOUNT",
        "currencyCode": "BRL",
        "balance": 750.00,
        "number": "1234-56789",
    }

    # Initial callback returned connector name without connector id.
    provider = PluggyProvider()
    monkeypatch.setattr(provider, "_ensure_api_key", AsyncMock(return_value="api-key"))
    item_calls: list[str] = []

    def callback_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/items/item-no-cid":
            return httpx.Response(200, json={"id": "item-no-cid", "connector": {"name": "Itaú"}})
        if request.url.path == "/accounts":
            return httpx.Response(200, json={"results": [raw_acc]})
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.providers.pluggy.httpx.AsyncClient",
        lambda *a, **kw: real_async_client(transport=httpx.MockTransport(callback_handler)),
    )
    conn_data = await provider.handle_oauth_callback("item-no-cid")
    assert "connector_id" not in conn_data.credentials
    assert conn_data.credentials["connector_name"] == "Itaú"
    name_fp = conn_data.accounts[0].account_fingerprint
    assert name_fp == hash_account_identifier(
        "pluggy", "1234-56789", institution="connector_name:itaú"
    )

    # Later get_accounts must retry /items/{id} because connector_id is missing,
    # even though connector_name is stored, and also when connector_id is unusable.
    def recovery_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/items/item-no-cid":
            item_calls.append(request.url.path)
            return httpx.Response(
                200,
                json={"id": "item-no-cid", "connector": {"id": 201, "name": "Itaú"}},
            )
        if request.url.path == "/accounts":
            return httpx.Response(200, json={"results": [raw_acc]})
        return httpx.Response(404)

    monkeypatch.setattr(
        "app.providers.pluggy.httpx.AsyncClient",
        lambda *a, **kw: real_async_client(transport=httpx.MockTransport(recovery_handler)),
    )
    creds = dict(conn_data.credentials)
    recovered_accounts = await provider.get_accounts(creds)
    assert item_calls == ["/items/item-no-cid"]
    assert creds["connector_id"] == "201"
    id201_fp = recovered_accounts[0].account_fingerprint
    assert id201_fp == hash_account_identifier(
        "pluggy", "1234-56789", institution="connector:201"
    )
    assert name_fp in recovered_accounts[0].fallback_account_fingerprints

    # Unusable connector_id (blank/bool) also triggers lookup.
    bad_creds = {"item_id": "item-no-cid", "connector_id": "  ", "connector_name": "Itaú"}
    await provider.get_accounts(bad_creds)
    assert bad_creds["connector_id"] == "201"
    assert len(item_calls) == 2

    # Different known connector IDs (201 vs 202) sharing connector_name="Itaú"
    # must NEVER match and MUST conflict.
    id202_data = _build_account_data(
        raw_acc,
        PluggyProvider._map_account_type,
        connector_id=202,
        connector_name="Itaú",
    )
    assert id202_data.account_fingerprint is not None
    assert not fingerprints_match(
        id201_fp,
        id202_data.account_fingerprint,
        fallback_fps=id202_data.fallback_account_fingerprints,
    )
    assert fingerprints_conflict(
        id201_fp,
        id202_data.account_fingerprint,
        fallback_fps=id202_data.fallback_account_fingerprints,
    )

    # Full migration flow: connection stored under name_fp upgrades cleanly when
    # connector_id 201 is recovered, and a separate connector 202 connection stays separate.
    conn_201 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-no-cid",
        institution_name="Itaú",
        credentials={"item_id": "item-no-cid", "connector_name": "Itaú"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_202 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="item-cid-202",
        institution_name="Itaú",
        credentials={"item_id": "item-cid-202", "connector_id": "202", "connector_name": "Itaú"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_201, conn_202])
    await session.flush()
    acc_201 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_201.id,
        external_id="pluggy-itau-old-ext",
        account_fingerprint=name_fp,
        masked_number="6789",
        name="Conta Corrente",
        type="checking",
        balance=Decimal("750.00"),
        currency="BRL",
    )
    session.add(acc_201)
    await session.flush()
    link_201 = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc_201.id,
        connection_id=conn_201.id,
        external_id="pluggy-itau-old-ext",
        account_fingerprint=name_fp,
        is_primary_feed=True,
        status="active",
    )
    session.add(link_201)
    await session.commit()

    # Sync conn_201 with recovered connector_id=201 and rotated external_id:
    # must rebind via name_fp fallback and upgrade both account and link to id201_fp.
    mock_201 = AsyncMock()
    mock_201.refresh_credentials = AsyncMock(return_value=creds)
    mock_201.get_institution_logo = AsyncMock(return_value=None)
    mock_201.get_accounts = AsyncMock(return_value=recovered_accounts)
    mock_201.get_transactions = AsyncMock(return_value=[])
    mock_201.get_bills = AsyncMock(return_value=[])
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_201), p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_201.id, test_workspace.id, test_user.id
        )

    await session.refresh(acc_201)
    await session.refresh(link_201)
    assert acc_201.external_id == "pluggy-itau-1"
    assert acc_201.account_fingerprint == id201_fp
    assert link_201.account_fingerprint == id201_fp

    # Now conn_202 (different known connector_id=202, same name "Itaú" & number) must NOT match.
    cross_202 = await connection_service._find_cross_connection_match(
        session, conn_202, id202_data, set(), set()
    )
    assert cross_202 is None


@pytest.mark.asyncio
async def test_tier1_matches_surviving_pluggy_link_after_enable_banking_takeover(
    session: AsyncSession, test_user: User, test_workspace
):
    """Tier 1 must compare each active link's fingerprint against THAT link's own
    connection provider: after Enable Banking takes over as primary on an account
    with an active Pluggy link, a second Pluggy connection still matches via Tier 1,
    while a Pluggy connection cannot match an Enable Banking link's fingerprint."""
    eb_fp = hash_account_identifier(
        "enable_banking", "DE89370400440532013001", institution="DE:jointbank"
    )
    pluggy_fp = hash_account_identifier(
        "pluggy", "1234-56789", institution="connector:201"
    )
    assert eb_fp is not None and pluggy_fp is not None

    conn_eb = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="enable_banking",
        external_id="eb-primary-takeover",
        institution_name="JointBank",
        credentials={"session_id_enc": "eb"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_pluggy_1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-surviving-link",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-surviving-link", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_pluggy_2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-second-coowner",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-second-coowner", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_eb, conn_pluggy_1, conn_pluggy_2])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_eb.id,
        external_id="eb-uid-primary",
        account_fingerprint=eb_fp,
        masked_number="6789",
        name="Joint Checking",
        type="checking",
        balance=Decimal("900.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_eb.id,
                external_id="eb-uid-primary",
                account_fingerprint=eb_fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_pluggy_1.id,
                external_id="pluggy-ext-1",
                account_fingerprint=pluggy_fp,
                is_primary_feed=False,
                status="active",
            ),
        ]
    )
    await session.commit()

    # Second Pluggy feed matches the surviving active Pluggy link in Tier 1.
    matched = await connection_service._find_cross_connection_match(
        session,
        conn_pluggy_2,
        AccountData(
            external_id="pluggy-ext-2",
            account_fingerprint=pluggy_fp,
            masked_number="6789",
            name="Conta Conjunta",
            type="checking",
            balance=Decimal("900.00"),
            currency="BRL",
        ),
        set(),
        set(),
    )
    assert matched is not None
    assert matched[0].id == acc.id
    assert matched[1] == "active"

    # A Pluggy feed carrying the Enable Banking fingerprint must NOT match the EB link.
    forged_cross_provider = await connection_service._find_cross_connection_match(
        session,
        conn_pluggy_2,
        AccountData(
            external_id="pluggy-forged",
            account_fingerprint=eb_fp,
            masked_number="0000",
            name="Unrelated",
            type="checking",
            balance=Decimal("900.00"),
            currency="BRL",
        ),
        set(),
        set(),
    )
    assert forged_cross_provider is None


@pytest.mark.asyncio
async def test_tier1_rejects_conflicting_compe_even_with_unspecified_secondary_link(
    session: AsyncSession, test_user: User, test_workspace
):
    """When an account has a known COMPE (348) on one active feed and an unspecified
    COMPE on another active feed, a third feed with a conflicting COMPE (102) must
    be rejected rather than matching via the unspecified link, while compatible feeds
    (COMPE 348 or unspecified) still match."""
    fp_348 = hash_account_identifier(
        "pluggy", "0001-99999", institution="connector:601", sub_institution="compe:348"
    )
    fp_102 = hash_account_identifier(
        "pluggy", "0001-99999", institution="connector:601", sub_institution="compe:102"
    )
    fp_unspec = hash_account_identifier(
        "pluggy", "0001-99999", institution="connector:601", sub_institution=None
    )
    assert fp_348 is not None and fp_102 is not None and fp_unspec is not None

    conn_1 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="xp-c1",
        institution_name="XP",
        credentials={"item_id": "xp-c1", "connector_id": "601"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_2 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="xp-c2",
        institution_name="XP",
        credentials={"item_id": "xp-c2", "connector_id": "601"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_3 = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="xp-c3",
        institution_name="XP",
        credentials={"item_id": "xp-c3", "connector_id": "601"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_1, conn_2, conn_3])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_1.id,
        external_id="xp-acc-1",
        account_fingerprint=fp_348,
        masked_number="9999",
        name="Conta XP",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()
    link_1 = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn_1.id,
        external_id="xp-acc-1",
        account_fingerprint=fp_348,
        is_primary_feed=True,
        status="active",
    )
    link_2 = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn_2.id,
        external_id="xp-acc-2",
        account_fingerprint=fp_unspec,
        is_primary_feed=False,
        status="active",
    )
    session.add_all([link_1, link_2])
    await session.commit()

    # Conflicting COMPE 102 must be rejected (neither Tier 1 nor Tier 3).
    res_102 = await connection_service._find_cross_connection_match(
        session,
        conn_3,
        AccountData(
            external_id="xp-acc-3-102",
            account_fingerprint=fp_102,
            masked_number="9999",
            name="Conta XP",
            type="checking",
            balance=Decimal("50.00"),
            currency="BRL",
        ),
        set(),
        set(),
    )
    assert res_102 is None

    # Compatible COMPE 348 and unspecified COMPE still match in Tier 1.
    res_348 = await connection_service._find_cross_connection_match(
        session,
        conn_3,
        AccountData(
            external_id="xp-acc-3-348",
            account_fingerprint=fp_348,
            masked_number="9999",
            name="Conta XP",
            type="checking",
            balance=Decimal("100.00"),
            currency="BRL",
        ),
        set(),
        set(),
    )
    assert res_348 is not None and res_348[0].id == acc.id and res_348[1] == "active"

    res_unspec = await connection_service._find_cross_connection_match(
        session,
        conn_3,
        AccountData(
            external_id="xp-acc-3-unspec",
            account_fingerprint=fp_unspec,
            masked_number="9999",
            name="Conta XP",
            type="checking",
            balance=Decimal("100.00"),
            currency="BRL",
        ),
        set(),
        set(),
    )
    assert res_unspec is not None and res_unspec[0].id == acc.id and res_unspec[1] == "active"

    # Reverse orientation: primary holds unspecified COMPE while secondary holds COMPE 348.
    acc.account_fingerprint = fp_unspec
    link_1.account_fingerprint = fp_unspec
    link_2.account_fingerprint = fp_348
    await session.commit()

    res_102_rev = await connection_service._find_cross_connection_match(
        session,
        conn_3,
        AccountData(
            external_id="xp-acc-3-102-rev",
            account_fingerprint=fp_102,
            masked_number="9999",
            name="Conta XP",
            type="checking",
            balance=Decimal("50.00"),
            currency="BRL",
        ),
        set(),
        set(),
    )
    assert res_102_rev is None


@pytest.mark.asyncio
async def test_reconnect_during_sync_registration_gap_aborts_stale_import(
    session: AsyncSession, test_user: User, test_workspace
):
    """If a reconnect commits in the window between sync's registration commit and
    lock reacquisition, sync must abort without importing stale accounts_data or
    overwriting the reset last_sync_at / link checkpoints (including Pluggy
    update-mode reconnects where external_id and credentials stay unchanged)."""
    from sqlalchemy import update as sa_update

    ws_id = test_workspace.id
    uid = test_user.id
    initial_sync_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    eb_conn_id = uuid.uuid4()
    conn = BankConnection(
        id=eb_conn_id,
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-sess-old",
        institution_name="JointBank",
        credentials={"session_id_enc": "old-enc"},
        status="active",
        last_sync_at=initial_sync_at,
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()

    existing_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=eb_conn_id,
        external_id="eb-existing-uid",
        name="Existing Savings",
        type="savings",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add(existing_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=existing_acc.id,
            connection_id=eb_conn_id,
            external_id="eb-existing-uid",
            is_primary_feed=True,
            status="active",
            last_synced_at=initial_sync_at,
        )
    )
    await session.commit()
    existing_acc_id = existing_acc.id

    stale_acc = AccountData(
        external_id="eb-old-uid-1",
        name="Checking",
        type="checking",
        balance=Decimal("250.00"),
        currency="EUR",
    )
    stale_tx = TransactionData(
        external_id="stale-tx-1",
        description="Stale Auth Purchase",
        amount=Decimal("19.99"),
        date=date(2026, 10, 2),
        type="debit",
        currency="EUR",
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id_enc": "old-enc"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[stale_acc])
    mock_provider.get_transactions = AsyncMock(return_value=[stale_tx])
    mock_provider.get_bills = AsyncMock(return_value=[])

    real_get_connection = connection_service.get_connection
    for_update_calls = 0

    async def get_connection_with_mid_sync_reconnect(
        sess, conn_id, workspace_id, *, for_update: bool = False
    ):
        nonlocal for_update_calls
        if for_update and conn_id == eb_conn_id:
            for_update_calls += 1
            if for_update_calls == 2:
                # Simulate a reconnect committing right after sync's registration
                # commit and before sync reacquires the connection row lock.
                target = await sess.get(BankConnection, conn_id, populate_existing=True)
                assert target is not None
                connection_service._reactivate_connection(
                    target,
                    ConnectionData(
                        external_id="eb-sess-new",
                        institution_name="JointBank",
                        credentials={"session_id_enc": "new-enc"},
                        accounts=[],
                    ),
                )
                await sess.execute(
                    sa_update(AccountConnectionLink)
                    .where(AccountConnectionLink.connection_id == conn_id)
                    .values(last_synced_at=None)
                )
                await sess.commit()
        return await real_get_connection(sess, conn_id, workspace_id, for_update=for_update)

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch("app.services.connection_service.get_provider", return_value=mock_provider),
        patch(
            "app.services.connection_service.get_connection",
            side_effect=get_connection_with_mid_sync_reconnect,
        ),
        p1,
        p2,
        p3,
    ):
        with pytest.raises(connection_service.ConnectionReconnectedError):
            await connection_service.sync_connection(
                session, eb_conn_id, ws_id, uid
            )

    assert mock_provider.get_transactions.call_count == 0
    session.expunge_all()
    reloaded = await session.get(BankConnection, eb_conn_id)
    assert reloaded is not None
    assert reloaded.status == "active"
    assert reloaded.external_id == "eb-sess-new"
    assert reloaded.credentials == {"session_id_enc": "new-enc"}
    assert reloaded.last_sync_at is None
    links = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == eb_conn_id
            )
        )
    ).scalars().all()
    # The pre-existing link stays intact with its reset checkpoint, while the
    # obsolete €250 account discovered by old consent is NOT left published.
    assert [link.external_id for link in links] == ["eb-existing-uid"]
    assert links[0].last_synced_at is None
    eb_accounts = (
        await session.execute(
            select(Account).where(Account.connection_id == eb_conn_id)
        )
    ).scalars().all()
    assert [acc.id for acc in eb_accounts] == [existing_acc_id]
    txns = (
        await session.execute(
            select(Transaction).where(Transaction.workspace_id == ws_id)
        )
    ).scalars().all()
    assert txns == []

    # Same protection for Pluggy update-mode reconnect where external_id,
    # credentials, and last_sync_at=None are all identical and only
    # RECONNECT_GENERATION_KEY changes.
    pluggy_conn_id = uuid.uuid4()
    pluggy_creds = {"item_id": "pluggy-item-same", "connector_id": "201"}
    pluggy_conn = BankConnection(
        id=pluggy_conn_id,
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-item-same",
        institution_name="Itaú",
        credentials=dict(pluggy_creds),
        status="active",
        last_sync_at=None,
        created_at=datetime.now(timezone.utc),
    )
    session.add(pluggy_conn)
    await session.commit()

    pluggy_mock = AsyncMock()
    pluggy_mock.refresh_credentials = AsyncMock(return_value=dict(pluggy_creds))
    pluggy_mock.get_institution_logo = AsyncMock(return_value=None)
    pluggy_mock.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="pluggy-same-acc",
                name="Conta Corrente",
                type="checking",
                balance=Decimal("100.00"),
                currency="BRL",
            )
        ]
    )
    pluggy_mock.get_transactions = AsyncMock(return_value=[stale_tx])
    pluggy_mock.get_bills = AsyncMock(return_value=[])

    pluggy_lock_calls = 0

    async def get_connection_pluggy_update_reconnect(
        sess, conn_id, workspace_id, *, for_update: bool = False
    ):
        nonlocal pluggy_lock_calls
        if for_update and conn_id == pluggy_conn_id:
            pluggy_lock_calls += 1
            if pluggy_lock_calls == 2:
                target = await sess.get(BankConnection, conn_id, populate_existing=True)
                assert target is not None
                connection_service._reactivate_connection(
                    target,
                    ConnectionData(
                        external_id="pluggy-item-same",
                        institution_name="Itaú",
                        credentials=dict(pluggy_creds),
                        accounts=[],
                    ),
                )
                await sess.commit()
        return await real_get_connection(sess, conn_id, workspace_id, for_update=for_update)

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch("app.services.connection_service.get_provider", return_value=pluggy_mock),
        patch(
            "app.services.connection_service.get_connection",
            side_effect=get_connection_pluggy_update_reconnect,
        ),
        p1,
        p2,
        p3,
    ):
        with pytest.raises(connection_service.ConnectionReconnectedError):
            await connection_service.sync_connection(
                session, pluggy_conn_id, ws_id, uid
            )

    assert pluggy_mock.get_transactions.call_count == 0
    session.expunge_all()
    reloaded_pluggy = await session.get(BankConnection, pluggy_conn_id)
    assert reloaded_pluggy is not None
    assert reloaded_pluggy.status == "active"
    assert reloaded_pluggy.last_sync_at is None
    assert (
        await session.execute(
            select(Account).where(Account.connection_id == pluggy_conn_id)
        )
    ).scalars().all() == []
    assert (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == pluggy_conn_id
            )
        )
    ).scalars().all() == []


@pytest.mark.asyncio
async def test_migrated_pluggy_link_rejects_name_only_rebind_while_simplefin_and_mask_or_fp_succeed(
    session: AsyncSession, test_user: User, test_workspace
):
    """Name-only rekeying in fallback_links is strictly limited to SimpleFIN:
    a migrated Pluggy link with no fingerprint, stable_external_id, or mask
    must NOT rebind to a distinct incoming Pluggy account sharing name, type,
    and currency, whereas SimpleFIN name-only rekeying and Pluggy mask or
    fingerprint rekeying still succeed."""
    ws_id = test_workspace.id
    uid = test_user.id

    # 1. Migrated Pluggy link with no fingerprint / stable_external_id / mask
    pluggy_conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-migrated-name-only",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-migrated-name-only", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(pluggy_conn)
    await session.flush()

    pluggy_nomask_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=pluggy_conn.id,
        external_id="pluggy-old-nomask",
        masked_number=None,
        account_fingerprint=None,
        stable_external_id=None,
        name="Checking",
        type="checking",
        balance=Decimal("1000.00"),
        currency="BRL",
    )
    pluggy_masked_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=pluggy_conn.id,
        external_id="pluggy-old-masked",
        masked_number="6789",
        account_fingerprint=None,
        stable_external_id=None,
        name="Masked Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    pluggy_fp = hash_account_identifier(
        "pluggy", "1234-99887", institution="connector:201"
    )
    assert pluggy_fp is not None
    pluggy_fp_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=pluggy_conn.id,
        external_id="pluggy-old-fp",
        masked_number="9887",
        account_fingerprint=None,
        stable_external_id=None,
        name="FP Checking",
        type="checking",
        balance=Decimal("300.00"),
        currency="BRL",
    )
    session.add_all([pluggy_nomask_acc, pluggy_masked_acc, pluggy_fp_acc])
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=pluggy_nomask_acc.id,
                connection_id=pluggy_conn.id,
                external_id="pluggy-old-nomask",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=pluggy_masked_acc.id,
                connection_id=pluggy_conn.id,
                external_id="pluggy-old-masked",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=pluggy_fp_acc.id,
                connection_id=pluggy_conn.id,
                external_id="pluggy-old-fp",
                account_fingerprint=pluggy_fp,
                is_primary_feed=True,
                status="active",
            ),
        ]
    )

    # 2. SimpleFIN link with no fingerprint / stable_external_id / mask
    sf_conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="simplefin",
        external_id="sf-rekey-name-only",
        institution_name="SimpleFIN",
        credentials={"access_url": "https://example.invalid"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(sf_conn)
    await session.flush()
    sf_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=sf_conn.id,
        external_id="sf-old-id",
        masked_number=None,
        name="Checking",
        type="checking",
        balance=Decimal("250.00"),
        currency="USD",
    )
    session.add(sf_acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=sf_acc.id,
            connection_id=sf_conn.id,
            external_id="sf-old-id",
            is_primary_feed=True,
            status="active",
        )
    )
    await session.commit()

    # Migrated Pluggy link with no mask/fp/stable_id must NOT rebind by name alone.
    res_acc, res_link, status = await connection_service._resolve_sync_account(
        session,
        pluggy_conn,
        AccountData(
            external_id="pluggy-distinct-new-id",
            name="Checking",
            type="checking",
            balance=Decimal("10.00"),
            currency="BRL",
        ),
        None,
        incoming_external_ids={"pluggy-distinct-new-id"},
        incoming_institution_external_ids=frozenset(),
        claimed_account_ids=set(),
    )
    assert status == "new"
    assert res_acc is None and res_link is None
    await session.refresh(pluggy_nomask_acc)
    assert pluggy_nomask_acc.external_id == "pluggy-old-nomask"

    # Pluggy migrated link WITH matching masked_number still rebinds cleanly.
    res_masked, link_masked, status_masked = await connection_service._resolve_sync_account(
        session,
        pluggy_conn,
        AccountData(
            external_id="pluggy-rotated-masked",
            masked_number="6789",
            name="Masked Checking",
            type="checking",
            balance=Decimal("500.00"),
            currency="BRL",
        ),
        None,
        incoming_external_ids={"pluggy-rotated-masked"},
        incoming_institution_external_ids=frozenset(),
        claimed_account_ids=set(),
    )
    assert status_masked == "primary"
    assert res_masked is not None and res_masked.id == pluggy_masked_acc.id
    assert link_masked is not None and link_masked.external_id == "pluggy-rotated-masked"
    assert pluggy_masked_acc.external_id == "pluggy-rotated-masked"

    # Pluggy link WITH matching account_fingerprint still rebinds cleanly.
    res_fp, link_fp, status_fp = await connection_service._resolve_sync_account(
        session,
        pluggy_conn,
        AccountData(
            external_id="pluggy-rotated-fp",
            account_fingerprint=pluggy_fp,
            masked_number="9887",
            name="FP Checking",
            type="checking",
            balance=Decimal("300.00"),
            currency="BRL",
        ),
        None,
        incoming_external_ids={"pluggy-rotated-fp"},
        incoming_institution_external_ids=frozenset(),
        claimed_account_ids=set(),
    )
    assert status_fp == "primary"
    assert res_fp is not None and res_fp.id == pluggy_fp_acc.id
    assert link_fp is not None and link_fp.external_id == "pluggy-rotated-fp"
    assert pluggy_fp_acc.external_id == "pluggy-rotated-fp"

    # SimpleFIN name-only rekeying still succeeds.
    res_sf, link_sf, status_sf = await connection_service._resolve_sync_account(
        session,
        sf_conn,
        AccountData(
            external_id="sf-rotated-id",
            name="Checking",
            type="checking",
            balance=Decimal("250.00"),
            currency="USD",
        ),
        None,
        incoming_external_ids={"sf-rotated-id"},
        incoming_institution_external_ids=frozenset(),
        claimed_account_ids=set(),
    )
    assert status_sf == "primary"
    assert res_sf is not None and res_sf.id == sf_acc.id
    assert link_sf is not None and link_sf.external_id == "sf-rotated-id"
    assert sf_acc.external_id == "sf-rotated-id"


def test_migration_168_backfill_links_and_ranks_duplicate_conn_ext():
    """Migration 168 backfill creates primary links for all unique connected
    accounts. When older data holds two accounts with the same
    (connection_id, external_id), one keeps the active feed (open first, then
    the most transactions) and the others get a rejected link, so the upgrade
    never stops on data the person cannot fix while the app is down."""
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "168_account_fingerprint_and_links.py"
    )
    source = mig_path.read_text(encoding="utf-8")
    assert "ON CONFLICT (account_id, connection_id) DO NOTHING" in source
    assert "ON CONFLICT DO NOTHING" not in source

    spec = importlib.util.spec_from_file_location("mig_148_test", mig_path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    def _create_pre_148_schema(conn: sa.Connection) -> None:
        conn.execute(sa.text("CREATE TABLE workspaces (id TEXT PRIMARY KEY)"))
        conn.execute(
            sa.text(
                "CREATE TABLE bank_connections ("
                "id TEXT PRIMARY KEY, "
                "workspace_id TEXT NOT NULL, "
                "last_sync_at TIMESTAMP"
                ")"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE accounts ("
                "id TEXT PRIMARY KEY, "
                "workspace_id TEXT NOT NULL, "
                "connection_id TEXT, "
                "external_id TEXT, "
                "stable_external_id TEXT, "
                "is_closed BOOLEAN NOT NULL DEFAULT 0"
                ")"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE transactions ("
                "id TEXT PRIMARY KEY, "
                "account_id TEXT NOT NULL, "
                "source TEXT NOT NULL"
                ")"
            )
        )

    # Case 0: Offline PostgreSQL SQL generation (`alembic upgrade 167:168 --sql`)
    # must succeed without calling fetchall() and emit both the duplicate check
    # and the targeted backfill insert requiring workspace agreement.
    import io

    pg_sql_buf = io.StringIO()
    pg_offline_ctx = MigrationContext.configure(
        url="postgresql://",
        opts={"as_sql": True, "output_buffer": pg_sql_buf},
    )
    with Operations.context(pg_offline_ctx):
        mig.upgrade()
    emitted_sql = pg_sql_buf.getvalue()
    assert "RAISE EXCEPTION" not in emitted_sql
    assert "ON CONFLICT (account_id, connection_id) DO NOTHING" in emitted_sql
    # The workspace-equality predicate sits in the ranked accounts feeding the
    # link backfill INSERT (not just in the tx UPDATE).
    backfill_start = emitted_sql.index("WITH ranked AS")
    backfill_end = emitted_sql.index("ON CONFLICT (account_id, connection_id) DO NOTHING", backfill_start)
    backfill_sql = emitted_sql[backfill_start:backfill_end]
    assert "INSERT INTO account_connection_links" in backfill_sql
    assert "a.workspace_id = bc.workspace_id" in backfill_sql
    assert "'rejected'" in backfill_sql

    # Case 1: Unique accounts (including NULL external_id fallback, cross-workspace
    # mismatch that must NOT be linked, and manual account)
    engine_ok = sa.create_engine("sqlite:///:memory:")
    try:
        with engine_ok.begin() as conn:
            _create_pre_148_schema(conn)
            ws_id = uuid.uuid4().hex
            ws_other_id = uuid.uuid4().hex
            conn_id = uuid.uuid4().hex
            conn_other_id = uuid.uuid4().hex
            acc1_id = uuid.uuid4().hex
            acc2_id = uuid.uuid4().hex
            acc_null_ext_id = uuid.uuid4().hex
            acc_cross_ws_id = uuid.uuid4().hex
            acc_manual_id = uuid.uuid4().hex
            last_sync = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)

            conn.execute(
                sa.text("INSERT INTO workspaces (id) VALUES (:id)"),
                [{"id": ws_id}, {"id": ws_other_id}],
            )
            conn.execute(
                sa.text(
                    "INSERT INTO bank_connections (id, workspace_id, last_sync_at) "
                    "VALUES (:id, :ws, :ts)"
                ),
                [
                    {"id": conn_id, "ws": ws_id, "ts": last_sync.isoformat()},
                    {"id": conn_other_id, "ws": ws_other_id, "ts": last_sync.isoformat()},
                ],
            )
            tx_connected_sync_id = uuid.uuid4().hex
            tx_disconnected_sync_id = uuid.uuid4().hex
            tx_manual_id = uuid.uuid4().hex
            conn.execute(
                sa.text(
                    "INSERT INTO accounts (id, workspace_id, connection_id, external_id, stable_external_id) "
                    "VALUES (:id, :ws, :cid, :ext, :st)"
                ),
                [
                    {"id": acc1_id, "ws": ws_id, "cid": conn_id, "ext": "ext-1", "st": "st-1"},
                    {"id": acc2_id, "ws": ws_id, "cid": conn_id, "ext": "ext-2", "st": None},
                    {"id": acc_null_ext_id, "ws": ws_id, "cid": conn_id, "ext": None, "st": None},
                    {"id": acc_cross_ws_id, "ws": ws_id, "cid": conn_other_id, "ext": "ext-cross", "st": None},
                    {"id": acc_manual_id, "ws": ws_id, "cid": None, "ext": None, "st": None},
                ],
            )
            conn.execute(
                sa.text(
                    "INSERT INTO transactions (id, account_id, source) "
                    "VALUES (:id, :aid, :src)"
                ),
                [
                    {"id": tx_connected_sync_id, "aid": acc1_id, "src": "sync"},
                    {"id": tx_disconnected_sync_id, "aid": acc_manual_id, "src": "sync"},
                    {"id": tx_manual_id, "aid": acc1_id, "src": "manual"},
                ],
            )

            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

            tx_rows = conn.execute(
                sa.text("SELECT id, source_connection_id FROM transactions")
            ).fetchall()
            by_tx = {row[0]: row[1] for row in tx_rows}
            assert by_tx[tx_connected_sync_id] == conn_id
            assert by_tx[tx_disconnected_sync_id] is None
            assert by_tx[tx_manual_id] is None

            links = conn.execute(
                sa.text(
                    "SELECT account_id, connection_id, external_id, stable_external_id, "
                    "is_primary_feed, status, last_synced_at, workspace_id "
                    "FROM account_connection_links ORDER BY account_id"
                )
            ).fetchall()
            assert len(links) == 3
            by_acc = {row[0]: row for row in links}
            assert set(by_acc) == {acc1_id, acc2_id, acc_null_ext_id}
            assert acc_cross_ws_id not in by_acc
            assert by_acc[acc1_id][2] == "ext-1"
            assert by_acc[acc1_id][3] == "st-1"
            assert by_acc[acc1_id][7] == ws_id
            assert by_acc[acc2_id][2] == "ext-2"
            assert by_acc[acc2_id][7] == ws_id
            assert by_acc[acc_null_ext_id][2] == acc_null_ext_id
            assert by_acc[acc_null_ext_id][7] == ws_id
            assert all(
                row[4] == 1 and row[5] == "active" and row[6] == last_sync.isoformat()
                for row in links
            )
    finally:
        engine_ok.dispose()

    # Case 2: Duplicate (connection_id, external_id) accounts: an open one
    # keeps the feed over a closed one with more rows; among closed ones the
    # account with more transactions wins; the rest are rejected links.
    engine_dup = sa.create_engine("sqlite:///:memory:")
    try:
        with engine_dup.begin() as conn:
            _create_pre_148_schema(conn)
            ws_id = uuid.uuid4().hex
            conn_id = uuid.uuid4().hex
            open_acc = uuid.uuid4().hex
            closed_busy = uuid.uuid4().hex
            closed_a = uuid.uuid4().hex
            closed_b = uuid.uuid4().hex

            conn.execute(sa.text("INSERT INTO workspaces (id) VALUES (:id)"), {"id": ws_id})
            conn.execute(
                sa.text(
                    "INSERT INTO bank_connections (id, workspace_id, last_sync_at) "
                    "VALUES (:id, :ws, NULL)"
                ),
                {"id": conn_id, "ws": ws_id},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO accounts (id, workspace_id, connection_id, external_id, "
                    "stable_external_id, is_closed) VALUES (:id, :ws, :cid, :ext, NULL, :closed)"
                ),
                [
                    {"id": closed_busy, "ws": ws_id, "cid": conn_id, "ext": "dup-1", "closed": 1},
                    {"id": open_acc, "ws": ws_id, "cid": conn_id, "ext": "dup-1", "closed": 0},
                    {"id": closed_a, "ws": ws_id, "cid": conn_id, "ext": "dup-2", "closed": 1},
                    {"id": closed_b, "ws": ws_id, "cid": conn_id, "ext": "dup-2", "closed": 1},
                ],
            )
            conn.execute(
                sa.text("INSERT INTO transactions (id, account_id, source) VALUES (:id, :aid, 'sync')"),
                [{"id": uuid.uuid4().hex, "aid": closed_busy} for _ in range(3)]
                + [{"id": uuid.uuid4().hex, "aid": closed_b} for _ in range(2)],
            )

            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()

            links = conn.execute(
                sa.text(
                    "SELECT account_id, external_id, is_primary_feed, status "
                    "FROM account_connection_links"
                )
            ).fetchall()
            by_acc = {row[0]: row for row in links}
            assert set(by_acc) == {open_acc, closed_busy, closed_a, closed_b}
            assert by_acc[open_acc][2:] == (1, "active")
            assert by_acc[closed_busy][2:] == (0, "rejected")
            assert by_acc[closed_b][2:] == (1, "active")
            assert by_acc[closed_a][2:] == (0, "rejected")
            active = [row for row in links if row[3] == "active"]
            assert sorted(row[1] for row in active) == ["dup-1", "dup-2"]
    finally:
        engine_dup.dispose()


@pytest.mark.asyncio
async def test_failover_reconciles_identical_same_day_purchases_one_to_one_and_guards_unequal_counts(
    session: AsyncSession, test_user: User, test_workspace
):
    """Failover reconciles equal-count identical same-day purchases 1-to-1
    (preserving user edits/categories and avoiding duplicates), keeps singleton
    rekey working, and fails closed without reusing claimed rows when counts
    are unequal (2 incoming vs 1 old, or 1 incoming vs 2 old)."""
    from app.models.category import Category

    ws_id = test_workspace.id
    uid = test_user.id

    coffee_cat = Category(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        name="Coffee",
    )
    session.add(coffee_cat)
    await session.flush()

    fp = hash_account_identifier("pluggy", "777788889999", institution="connector:201")
    assert fp is not None
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-twin-a",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-twin-a", "connector_id": "201"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-twin-b",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-twin-b", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_a.id,
        external_id="p-twin-acc-a",
        account_fingerprint=fp,
        masked_number="9999",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(joint)
    await session.flush()

    t1 = datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)
    coffee_1 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="pluggy-a-coffee-1",
        description="Cafe Central",
        original_description="Cafe Central",
        amount=Decimal("10.00"),
        currency="BRL",
        date=date(2026, 10, 12),
        type="debit",
        source="sync",
        status="posted",
        category_id=coffee_cat.id,
        notes="Morning coffee",
        created_at=t1,
    )
    coffee_2 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="pluggy-a-coffee-2",
        description="Cafe Central",
        original_description="Cafe Central",
        amount=Decimal("10.00"),
        currency="BRL",
        date=date(2026, 10, 12),
        type="debit",
        source="sync",
        status="posted",
        category_id=coffee_cat.id,
        notes="Afternoon coffee",
        created_at=t2,
    )
    bakery = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="pluggy-a-bakery-1",
        description="Padaria Central",
        original_description="Padaria Central",
        amount=Decimal("18.50"),
        currency="BRL",
        date=date(2026, 10, 12),
        type="debit",
        source="sync",
        status="posted",
        notes="Bread",
        created_at=t1,
    )
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=joint.id,
                connection_id=conn_a.id,
                external_id="p-twin-acc-a",
                account_fingerprint=fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=joint.id,
                connection_id=conn_b.id,
                external_id="p-twin-acc-b",
                account_fingerprint=fp,
                is_primary_feed=False,
                status="active",
            ),
            coffee_1,
            coffee_2,
            bakery,
        ]
    )
    await session.commit()

    # (a) & (b): 2 identical coffees + 1 singleton bakery under new failover IDs.
    mock_pluggy = AsyncMock()
    mock_pluggy.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_pluggy.get_institution_logo = AsyncMock(return_value=None)
    mock_pluggy.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="p-twin-acc-b",
                account_fingerprint=fp,
                masked_number="9999",
                name="Joint Checking",
                type="checking",
                balance=Decimal("461.50"),
                currency="BRL",
            )
        ]
    )
    mock_pluggy.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="pluggy-b-coffee-1",
                description="Cafe Central",
                amount=Decimal("10.00"),
                date=date(2026, 10, 12),
                type="debit",
                currency="BRL",
                status="posted",
            ),
            TransactionData(
                external_id="pluggy-b-coffee-2",
                description="Cafe Central",
                amount=Decimal("10.00"),
                date=date(2026, 10, 12),
                type="debit",
                currency="BRL",
                status="posted",
            ),
            TransactionData(
                external_id="pluggy-b-bakery-1",
                description="Padaria Central",
                amount=Decimal("18.50"),
                date=date(2026, 10, 12),
                type="debit",
                currency="BRL",
                status="posted",
            ),
        ]
    )
    mock_pluggy.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_pluggy), p1, p2, p3:
        await connection_service.sync_connection(session, conn_b.id, ws_id, uid)

    sync_txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(sync_txns) == 3
    by_id = {tx.id: tx for tx in sync_txns}
    assert set(by_id) == {coffee_1.id, coffee_2.id, bakery.id}
    assert by_id[coffee_1.id].external_id == "pluggy-b-coffee-1"
    assert by_id[coffee_1.id].category_id == coffee_cat.id
    assert by_id[coffee_1.id].notes == "Morning coffee"
    assert by_id[coffee_2.id].external_id == "pluggy-b-coffee-2"
    assert by_id[coffee_2.id].category_id == coffee_cat.id
    assert by_id[coffee_2.id].notes == "Afternoon coffee"
    assert by_id[bakery.id].external_id == "pluggy-b-bakery-1"
    assert by_id[bakery.id].notes == "Bread"

    # (c) Unequal/ambiguous counts must fail closed and never reuse a claimed row.
    ambig_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        name="Ambiguous Check",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    session.add(ambig_acc)
    await session.flush()
    old_one = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=ambig_acc.id,
        external_id="old-single-1",
        description="Bus Ticket",
        original_description="Bus Ticket",
        amount=Decimal("5.00"),
        currency="BRL",
        date=date(2026, 10, 14),
        type="debit",
        source="sync",
        status="posted",
        created_at=t1,
    )
    old_pair_1 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=ambig_acc.id,
        external_id="old-pair-1",
        description="Metro Ride",
        original_description="Metro Ride",
        amount=Decimal("6.00"),
        currency="BRL",
        date=date(2026, 10, 14),
        type="debit",
        source="sync",
        status="posted",
        created_at=t1,
    )
    old_pair_2 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=ambig_acc.id,
        external_id="old-pair-2",
        description="Metro Ride",
        original_description="Metro Ride",
        amount=Decimal("6.00"),
        currency="BRL",
        date=date(2026, 10, 14),
        type="debit",
        source="sync",
        status="posted",
        created_at=t2,
    )
    session.add_all([old_one, old_pair_1, old_pair_2])
    await session.commit()

    # 2 incoming vs 1 old -> neither matches
    bus_a = TransactionData(
        external_id="new-bus-a",
        description="Bus Ticket",
        amount=Decimal("5.00"),
        date=date(2026, 10, 14),
        type="debit",
        currency="BRL",
        status="posted",
    )
    bus_b = TransactionData(
        external_id="new-bus-b",
        description="Bus Ticket",
        amount=Decimal("5.00"),
        date=date(2026, 10, 14),
        type="debit",
        currency="BRL",
        status="posted",
    )
    for item in (bus_a, bus_b):
        assert (
            await connection_service._find_synced_duplicate(
                session,
                ambig_acc.id,
                item,
                {"new-bus-a", "new-bus-b"},
                incoming_batch=[bus_a, bus_b],
                provider="pluggy",
                allow_booked_dedup=True,
                claimed_booked_ids=set(),
                matched_incoming_external_ids=set(),
            )
            is None
        )

    # 1 incoming vs 2 old -> does not mis-rekey either stored row
    metro_one = TransactionData(
        external_id="new-metro-1",
        description="Metro Ride",
        amount=Decimal("6.00"),
        date=date(2026, 10, 14),
        type="debit",
        currency="BRL",
        status="posted",
    )
    assert (
        await connection_service._find_synced_duplicate(
            session,
            ambig_acc.id,
            metro_one,
            {"new-metro-1"},
            incoming_batch=[metro_one],
            provider="pluggy",
            allow_booked_dedup=True,
            claimed_booked_ids=set(),
            matched_incoming_external_ids=set(),
        )
        is None
    )

    # Already-claimed old row must never be reused.
    claimed = {old_one.id}
    assert (
        await connection_service._find_synced_duplicate(
            session,
            ambig_acc.id,
            bus_a,
            {"new-bus-a"},
            incoming_batch=[bus_a],
            provider="pluggy",
            allow_booked_dedup=True,
            claimed_booked_ids=claimed,
            matched_incoming_external_ids=set(),
        )
        is None
    )


def test_hash_account_identifier_rejects_short_masked_prefixes():
    """Short masked prefixes exposing only a 4-digit (or shorter) suffix must
    return None while full identifiers remain eligible."""
    for masked in (
        "XX 1234",
        "XX-1234",
        "XXX 1234",
        "XXX1234",
        "XX1234",
        "XXXX 1234",
        "XX 1234 XX",
        "XX-1234-XX",
        "XXX 1234 XXX",
        "1234-XX-5678",
        "1234-XXX-5678",
        "12XX3456",
        "DE89XX0400440532013000",
        "** 1234",
        "•• 1234",
    ):
        assert (
            hash_account_identifier("pluggy", masked, institution="connector:201")
            is None
        ), f"Expected masked identifier {masked!r} to be rejected"

    for valid in (
        "1234-56789",
        "DE89370400440532013000",
        "X123456",
        "12345-X",
        "1234X5678",
    ):
        digest = hash_account_identifier("pluggy", valid, institution="connector:201")
        assert digest is not None and len(digest) == 64, f"Expected {valid!r} to hash"


@pytest.mark.asyncio
async def test_empty_oauth_discovery_does_not_advance_checkpoint_and_first_sync_fetches_full_history(
    session: AsyncSession, test_user: User, test_workspace
):
    """When handle_oauth_callback discovers no accounts (e.g. Enable Banking
    returning only UID strings at auth), connection.last_sync_at must stay None
    and the first regular sync discovering accounts must fetch full history
    (since=None), as must any brand-new account discovered on later syncs."""
    ws_id = test_workspace.id
    uid = test_user.id

    oauth_provider = AsyncMock()
    oauth_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="eb-empty-oauth",
            institution_name="NordicBank",
            credentials={"session_id_enc": "enc-1", "account_uids": ["eb-uid-1"]},
            accounts=[],
        )
    )
    oauth_provider.get_holdings = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=oauth_provider), p1, p2, p3:
        conn = await connection_service.handle_oauth_callback(
            session,
            ws_id,
            uid,
            "code-empty-discovery",
            provider_name="enable_banking",
        )

    assert conn.last_sync_at is None

    # First regular sync discovers eb-uid-1: must request since=None (full history).
    sync_provider = AsyncMock()
    sync_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    sync_provider.get_institution_logo = AsyncMock(return_value=None)
    sync_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="eb-uid-1",
                name="Primary Checking",
                type="checking",
                balance=Decimal("200.00"),
                currency="EUR",
            )
        ]
    )
    sync_provider.get_transactions = AsyncMock(return_value=[])
    sync_provider.get_bills = AsyncMock(return_value=[])
    sync_provider.incomplete_account_ids = set()
    sync_provider.truncated_account_ids = set()

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=sync_provider), p1, p2, p3:
        conn, _, _ = await connection_service.sync_connection(session, conn.id, ws_id, uid)

    sync_provider.get_transactions.assert_awaited_once()
    assert sync_provider.get_transactions.await_args is not None
    assert sync_provider.get_transactions.await_args.args[2] is None
    assert conn.last_sync_at is not None

    # Second regular sync discovers a brand-new account eb-uid-2 while eb-uid-1
    # already synced: eb-uid-1 uses incremental window, eb-uid-2 gets since=None.
    sync_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="eb-uid-1",
                name="Primary Checking",
                type="checking",
                balance=Decimal("200.00"),
                currency="EUR",
            ),
            AccountData(
                external_id="eb-uid-2",
                name="New Savings",
                type="savings",
                balance=Decimal("500.00"),
                currency="EUR",
            ),
        ]
    )
    sync_provider.get_transactions = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=sync_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn.id, ws_id, uid)

    calls_by_ext = {
        call.args[1]: call.args[2]
        for call in sync_provider.get_transactions.await_args_list
    }
    assert calls_by_ext["eb-uid-1"] is not None
    assert calls_by_ext["eb-uid-2"] is None


@pytest.mark.asyncio
async def test_regular_sync_new_account_keeps_full_balance_when_transaction_fetch_fails(
    session: AsyncSession, test_user: User, test_workspace
):
    """During a regular sync, pre-import registration of a new account must
    commit the full reported balance (without auto_invested deduction) so a
    failed transaction fetch never leaves a reduced balance without its holding,
    and a subsequent succeeding sync commits the deduction with the holding."""
    from app.models.asset import Asset
    from app.providers.base import HoldingData

    ws_id = test_workspace.id
    uid = test_user.id

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-reg-auto-inv",
        institution_name="AutoInv Bank",
        credentials={"item_id": "pluggy-reg-auto-inv", "connector_id": "201"},
        settings={"sync_assets": True},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    acc_data = AccountData(
        external_id="reg-auto-acc-1",
        name="Auto-Invest Checking",
        type="checking",
        balance=Decimal("1000.00"),
        currency="BRL",
        auto_invested_balance=Decimal("400.00"),
    )
    holding = HoldingData(
        external_id="reg-auto-holding-1",
        name="CDB Automatico",
        currency="BRL",
        current_value=Decimal("400.00"),
        account_external_id="reg-auto-acc-1",
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[acc_data])
    mock_provider.get_holdings = AsyncMock(return_value=[holding])
    mock_provider.get_transactions = AsyncMock(
        side_effect=RuntimeError("transactions fetch failed")
    )
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        with pytest.raises(RuntimeError, match="transactions fetch failed"):
            await connection_service.sync_connection(session, conn.id, ws_id, uid)

    session.expunge_all()
    acc = (
        await session.execute(
            select(Account).where(
                Account.connection_id == conn.id,
                Account.external_id == "reg-auto-acc-1",
            )
        )
    ).scalar_one()
    assert acc.balance == Decimal("1000.00")
    assets = (
        await session.execute(select(Asset).where(Asset.connection_id == conn.id))
    ).scalars().all()
    assert assets == []

    # Next sync succeeds: balance deducts 400 and holding commits together.
    saved_conn_id = conn.id
    mock_provider.get_transactions = AsyncMock(return_value=[])
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, saved_conn_id, ws_id, uid)

    await session.rollback()
    acc_after = (
        await session.execute(
            select(Account).where(
                Account.connection_id == saved_conn_id,
                Account.external_id == "reg-auto-acc-1",
            )
        )
    ).scalar_one()
    assert acc_after.balance == Decimal("600.00")
    assets_after = (
        await session.execute(select(Asset).where(Asset.connection_id == saved_conn_id))
    ).scalars().all()
    assert len(assets_after) == 1
    assert assets_after[0].external_id == "reg-auto-holding-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_first", [False, True])
async def test_failover_pairs_asymmetric_missing_payee_booked_group_one_to_one(
    session: AsyncSession, test_user: User, test_workspace, missing_first: bool
):
    """Under failover dedup, stored Alpha and Beta debits matching incoming
    Alpha and missing-payee rows must resolve uniquely 1-to-1 regardless of
    incoming batch order instead of inserting duplicates."""
    ws_id = test_workspace.id
    uid = test_user.id
    t1 = datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)

    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id=f"pluggy-asym-{missing_first}",
        institution_name="Banco Joint",
        credentials={"item_id": "item-asym", "connector_id": 201},
        status="active",
        created_at=t1,
    )
    session.add(conn_b)
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_b.id,
        external_id="acc-asym-b",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn_b.id,
            external_id="acc-asym-b",
            is_primary_feed=True,
            status="active",
        )
    )
    conn_b.settings = {connection_service.FAILOVER_DEDUP_ACCOUNTS_KEY: [str(acc.id)]}

    old_alpha = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-alpha",
        description="City Market Purchase",
        original_description="City Market Purchase",
        payee="Alpha",
        notes="Alpha note",
        amount=Decimal("25.00"),
        currency="BRL",
        date=date(2026, 10, 20),
        type="debit",
        source="sync",
        status="posted",
        created_at=t1,
    )
    old_beta = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-beta",
        description="City Market Purchase",
        original_description="City Market Purchase",
        payee="Beta",
        notes="Beta note",
        amount=Decimal("25.00"),
        currency="BRL",
        date=date(2026, 10, 20),
        type="debit",
        source="sync",
        status="posted",
        created_at=t2,
    )
    session.add_all([old_alpha, old_beta])
    await session.commit()

    inc_alpha = TransactionData(
        external_id="new-alpha",
        description="City Market Purchase",
        payee="Alpha",
        amount=Decimal("25.00"),
        date=date(2026, 10, 20),
        type="debit",
        currency="BRL",
        status="posted",
    )
    inc_missing = TransactionData(
        external_id="new-missing",
        description="City Market Purchase",
        payee=None,
        amount=Decimal("25.00"),
        date=date(2026, 10, 20),
        type="debit",
        currency="BRL",
        status="posted",
    )
    batch = [inc_missing, inc_alpha] if missing_first else [inc_alpha, inc_missing]

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-asym-b",
                name="Joint Checking",
                type="checking",
                balance=Decimal("500.00"),
                currency="BRL",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=batch)
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, ws_id, uid, provider=mock_provider
        )

    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(rows) == 2
    by_id = {r.id: r for r in rows}
    assert by_id[old_alpha.id].external_id == "new-alpha"
    assert by_id[old_alpha.id].notes == "Alpha note"
    assert by_id[old_beta.id].external_id == "new-missing"
    assert by_id[old_beta.id].notes == "Beta note"


@pytest.mark.asyncio
async def test_failover_reserves_unique_exact_description_matches_before_creation_order(
    session: AsyncSession, test_user: User, test_workspace
):
    """When two purchases share 9/10 description words (fuzzy overlap >= 0.9)
    but each has a unique exact description match, exact matches must be
    reserved before falling back to creation order so notes/categories never swap."""
    ws_id = test_workspace.id
    uid = test_user.id
    t1 = datetime(2026, 10, 21, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 21, 10, 0, tzinfo=timezone.utc)

    desc_1 = "Downtown Specialty Coffee Roasters Main Street Plaza Store Terminal One"
    desc_2 = "Downtown Specialty Coffee Roasters Main Street Plaza Store Terminal Two"

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-exact-priority",
        institution_name="Banco Joint",
        credentials={"item_id": "item-ep", "connector_id": 201},
        status="active",
        created_at=t1,
    )
    session.add(conn)
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id="acc-ep",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn.id,
            external_id="acc-ep",
            is_primary_feed=True,
            status="active",
        )
    )
    conn.settings = {connection_service.FAILOVER_DEDUP_ACCOUNTS_KEY: [str(acc.id)]}

    old_1 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-ep-1",
        description=desc_1,
        original_description=desc_1,
        notes="Terminal One note",
        amount=Decimal("18.00"),
        currency="BRL",
        date=date(2026, 10, 21),
        type="debit",
        source="sync",
        status="posted",
        created_at=t1,
    )
    old_2 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-ep-2",
        description=desc_2,
        original_description=desc_2,
        notes="Terminal Two note",
        amount=Decimal("18.00"),
        currency="BRL",
        date=date(2026, 10, 21),
        type="debit",
        source="sync",
        status="posted",
        created_at=t2,
    )
    session.add_all([old_1, old_2])
    await session.commit()

    # Incoming arrives newest-first: desc_2 before desc_1.
    inc_2 = TransactionData(
        external_id="new-ep-2",
        description=desc_2,
        amount=Decimal("18.00"),
        date=date(2026, 10, 21),
        type="debit",
        currency="BRL",
        status="posted",
    )
    inc_1 = TransactionData(
        external_id="new-ep-1",
        description=desc_1,
        amount=Decimal("18.00"),
        date=date(2026, 10, 21),
        type="debit",
        currency="BRL",
        status="posted",
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-ep",
                name="Joint Checking",
                type="checking",
                balance=Decimal("500.00"),
                currency="BRL",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=[inc_2, inc_1])
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn.id, ws_id, uid)

    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(rows) == 2
    by_id = {r.id: r for r in rows}
    assert by_id[old_1.id].external_id == "new-ep-1"
    assert by_id[old_1.id].notes == "Terminal One note"
    assert by_id[old_2.id].external_id == "new-ep-2"
    assert by_id[old_2.id].notes == "Terminal Two note"


@pytest.mark.asyncio
async def test_enable_banking_resolves_ref_bearing_before_refless_regardless_of_order(
    session: AsyncSession, test_user: User, test_workspace
):
    """In a complete Enable Banking batch containing both a reference-bearing
    and a reference-less rekeyed purchase with the same date/amount/description,
    the reference-bearing entry must resolve first even when the reference-less
    entry appears earlier in the payload."""
    ws_id = test_workspace.id
    uid = test_user.id
    t1 = datetime(2026, 10, 22, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 22, 10, 0, tzinfo=timezone.utc)

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-ref-order",
        institution_name="NordicBank",
        credentials={"session_id_enc": "enc-ref-order"},
        status="active",
        created_at=t1,
    )
    session.add(conn)
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id="eb-acc-ref-order",
        name="Euro Checking",
        type="checking",
        balance=Decimal("400.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn.id,
            external_id="eb-acc-ref-order",
            is_primary_feed=True,
            status="active",
        )
    )

    old_with_ref = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="eb-old-ref",
        description="Corner Bistro",
        original_description="Corner Bistro",
        notes="Ref row",
        amount=Decimal("10.00"),
        currency="EUR",
        date=date(2026, 10, 22),
        type="debit",
        source="sync",
        status="posted",
        raw_data={"entry_reference": "REF-777", "booking_date": "2026-10-22"},
        created_at=t1,
    )
    old_no_ref = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="eb-old-noref",
        description="Corner Bistro",
        original_description="Corner Bistro",
        notes="No-ref row",
        amount=Decimal("10.00"),
        currency="EUR",
        date=date(2026, 10, 22),
        type="debit",
        source="sync",
        status="posted",
        raw_data={"booking_date": "2026-10-22"},
        created_at=t2,
    )
    session.add_all([old_with_ref, old_no_ref])
    await session.commit()

    # Reference-less purchase appears BEFORE the reference-bearing purchase.
    inc_no_ref = TransactionData(
        external_id="eb-new-noref",
        description="Corner Bistro",
        amount=Decimal("10.00"),
        date=date(2026, 10, 22),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={"booking_date": "2026-10-22"},
    )
    inc_with_ref = TransactionData(
        external_id="eb-new-ref",
        description="Corner Bistro",
        amount=Decimal("10.00"),
        date=date(2026, 10, 22),
        type="debit",
        currency="EUR",
        status="posted",
        raw_data={"entry_reference": "REF-777", "booking_date": "2026-10-22"},
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="eb-acc-ref-order",
                name="Euro Checking",
                type="checking",
                balance=Decimal("400.00"),
                currency="EUR",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=[inc_no_ref, inc_with_ref])
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])
    mock_provider.incomplete_accounts = set()
    mock_provider.truncated_accounts = set()

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn.id, ws_id, uid)

    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(rows) == 2
    by_id = {r.id: r for r in rows}
    assert by_id[old_with_ref.id].external_id == "eb-new-ref"
    assert by_id[old_with_ref.id].notes == "Ref row"
    assert by_id[old_no_ref.id].external_id == "eb-new-noref"
    assert by_id[old_no_ref.id].notes == "No-ref row"


@pytest.mark.asyncio
@pytest.mark.parametrize("suspend_at", ["before_registration_commit", "during_get_transactions"])
async def test_sync_account_registration_respects_workspace_suspension(
    session: AsyncSession, test_user: User, test_workspace, suspend_at: str
):
    """ADR 0052: pre-import account registration holds the workspace before
    committing, and a suspension landing later during `get_transactions`
    removes any account, link, and institution committed by registration."""
    from sqlalchemy import update as sa_update
    from app.models.institution import Institution
    from app.models.workspace import Workspace

    ws_id = test_workspace.id
    uid = test_user.id

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id=f"pluggy-susp-{suspend_at}",
        institution_name="SuspendBank",
        credentials={"item_id": "item-1"},
        settings={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    conn_id = conn.id

    acc_data = AccountData(
        external_id="susp-acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
        institution_external_id="inst-ext-1",
        institution_name="SuspendBank",
    )
    tx_data = TransactionData(
        external_id="susp-tx-1",
        description="Coffee",
        amount=Decimal("5.00"),
        date=date(2026, 11, 20),
        type="debit",
        currency="BRL",
    )

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[acc_data])
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])
    mock_provider.rereads_by_date = False
    mock_provider.rate_limited_account_ids = set()
    mock_provider.rate_limit_retry_after = None
    mock_provider.presence_required_account_ids = set()
    mock_provider.action_required_warnings = []

    real_hold_active = connection_service.hold_active

    async def suspend_before_reg_hold(sess, workspace_ids):
        await sess.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return await real_hold_active(sess, workspace_ids)

    async def suspend_during_txns(*_args, **_kwargs):
        await session.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return [tx_data]

    if suspend_at == "during_get_transactions":
        mock_provider.get_transactions = AsyncMock(side_effect=suspend_during_txns)
    else:
        mock_provider.get_transactions = AsyncMock(return_value=[tx_data])

    p1, p2, p3 = _patch_sync_helpers()
    hold_patch = (
        patch(
            "app.services.connection_service.hold_active",
            side_effect=suspend_before_reg_hold,
        )
        if suspend_at == "before_registration_commit"
        else patch(
            "app.services.connection_service.hold_active",
            wraps=real_hold_active,
        )
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=mock_provider),
        hold_patch,
        p1,
        p2,
        p3,
    ):
        with pytest.raises(connection_service.WorkspaceSuspendedError):
            await connection_service.sync_connection(session, conn_id, ws_id, uid)

    if suspend_at == "before_registration_commit":
        mock_provider.get_transactions.assert_not_awaited()

    session.expunge_all()
    assert (
        await session.execute(select(Account).where(Account.workspace_id == ws_id))
    ).scalars().all() == []
    assert (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.workspace_id == ws_id
            )
        )
    ).scalars().all() == []
    assert (
        await session.execute(
            select(Institution).where(Institution.connection_id == conn_id)
        )
    ).scalars().all() == []
    assert (
        await session.execute(
            select(Transaction).where(Transaction.workspace_id == ws_id)
        )
    ).scalars().all() == []


@pytest.mark.asyncio
async def test_pending_feed_rekey_does_not_copy_fingerprint_onto_target_account(
    session: AsyncSession, test_user: User, test_workspace
):
    """Rekeying a pending feed link by fingerprint must update the pending link's
    own metadata without copying its fingerprint onto an unconfirmed target account."""
    ws_id = test_workspace.id
    uid = test_user.id
    fp = hash_account_identifier("pluggy", "1234567890", institution="connector:201")
    assert fp is not None

    conn_primary = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-pend-primary",
        institution_name="Banco Joint",
        credentials={"item_id": "item-pp", "connector_id": 201},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_pending = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-pend-secondary",
        institution_name="Banco Joint",
        credentials={"item_id": "item-ps", "connector_id": 201},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_primary, conn_pending])
    await session.flush()

    # Migrated target account has no account_fingerprint yet.
    target = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_primary.id,
        external_id="primary-ext-1",
        account_fingerprint=None,
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    session.add(target)
    await session.flush()

    primary_link = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=target.id,
        connection_id=conn_primary.id,
        external_id="primary-ext-1",
        is_primary_feed=True,
        status="active",
    )
    pending_link = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=target.id,
        connection_id=conn_pending.id,
        external_id="pending-ext-old",
        account_fingerprint=fp,
        is_primary_feed=False,
        status="pending",
    )
    session.add_all([primary_link, pending_link])
    await session.commit()

    rotated = AccountData(
        external_id="pending-ext-new",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
        account_fingerprint=fp,
    )
    matched_acc, matched_link, status = await connection_service._resolve_sync_account(
        session,
        conn_pending,
        rotated,
        None,
        {"pending-ext-new"},
        frozenset(),
        set(),
    )
    assert matched_acc is not None and matched_acc.id == target.id
    assert matched_link is not None and matched_link.id == pending_link.id
    assert status == "pending"
    assert matched_link.external_id == "pending-ext-new"
    assert matched_link.account_fingerprint == fp
    assert matched_acc.account_fingerprint is None


@pytest.mark.asyncio
async def test_booked_rekey_resolves_omitted_currency_to_account_currency(
    session: AsyncSession, test_user: User, test_workspace
):
    """On a EUR account, an incoming failover debit omitting currency must match
    as EUR (not wildcard-match a stored USD debit with the same amount/date/desc)."""
    ws_id = test_workspace.id
    uid = test_user.id
    t1 = datetime(2026, 10, 22, 9, 0, tzinfo=timezone.utc)

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-curr-failover",
        institution_name="Euro Bank",
        credentials={"item_id": "item-cf", "connector_id": 201},
        status="active",
        created_at=t1,
    )
    session.add(conn)
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id="acc-eur-1",
        name="Euro Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn.id,
            external_id="acc-eur-1",
            is_primary_feed=True,
            status="active",
        )
    )
    conn.settings = {connection_service.FAILOVER_DEDUP_ACCOUNTS_KEY: [str(acc.id)]}

    stored_usd = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-usd-1",
        description="Airport Shop",
        original_description="Airport Shop",
        amount=Decimal("50.00"),
        currency="USD",
        date=date(2026, 10, 22),
        type="debit",
        source="sync",
        status="posted",
        created_at=t1,
    )
    session.add(stored_usd)
    await session.commit()

    # Incoming debit omits currency -> resolves to account currency (EUR),
    # so it must NOT rekey the stored USD row and must insert as EUR.
    incoming_no_currency = TransactionData(
        external_id="new-eur-1",
        description="Airport Shop",
        amount=Decimal("50.00"),
        date=date(2026, 10, 22),
        type="debit",
        currency=None,
        status="posted",
    )
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-eur-1",
                name="Euro Checking",
                type="checking",
                balance=Decimal("500.00"),
                currency="EUR",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=[incoming_no_currency])
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn.id, ws_id, uid)

    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    by_ext = {r.external_id: r for r in rows}
    assert set(by_ext) == {"old-usd-1", "new-eur-1"}
    assert by_ext["old-usd-1"].currency == "USD"
    assert by_ext["new-eur-1"].currency == "EUR"


@pytest.mark.asyncio
async def test_booked_rekey_exact_matches_do_not_block_complete_assignment(
    session: AsyncSession, test_user: User, test_workspace
):
    """Exact-description edges must be chosen only among complete 1-to-1
    assignments: in a 6-cycle where X-A and Y-C are both exact but taking both
    leaves Z with no candidate, the resolver must still return a complete 1-to-1
    assignment without inserting duplicate rows."""
    ws_id = test_workspace.id
    uid = test_user.id
    t1 = datetime(2026, 10, 23, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 23, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 10, 23, 11, 0, tzinfo=timezone.utc)

    prefix = "one two three four five six seven eight"
    desc_a = f"{prefix} alpha x"
    desc_b = f"{prefix} alpha y"
    desc_c = f"{prefix} beta y"
    desc_z = f"{prefix} beta x"

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-cycle6",
        institution_name="Banco Joint",
        credentials={"item_id": "item-c6", "connector_id": 201},
        status="active",
        created_at=t1,
    )
    session.add(conn)
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id="acc-c6",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn.id,
            external_id="acc-c6",
            is_primary_feed=True,
            status="active",
        )
    )
    conn.settings = {connection_service.FAILOVER_DEDUP_ACCOUNTS_KEY: [str(acc.id)]}

    old_a = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-A",
        description=desc_a,
        original_description=desc_a,
        amount=Decimal("42.00"),
        currency="BRL",
        date=date(2026, 10, 23),
        type="debit",
        source="sync",
        status="posted",
        created_at=t1,
    )
    old_b = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-B",
        description=desc_b,
        original_description=desc_b,
        amount=Decimal("42.00"),
        currency="BRL",
        date=date(2026, 10, 23),
        type="debit",
        source="sync",
        status="posted",
        created_at=t2,
    )
    old_c = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="old-C",
        description=desc_c,
        original_description=desc_c,
        amount=Decimal("42.00"),
        currency="BRL",
        date=date(2026, 10, 23),
        type="debit",
        source="sync",
        status="posted",
        created_at=t3,
    )
    session.add_all([old_a, old_b, old_c])
    await session.commit()

    batch = [
        TransactionData(
            external_id="inc-X",
            description=desc_a,
            amount=Decimal("42.00"),
            date=date(2026, 10, 23),
            type="debit",
            currency="BRL",
            status="posted",
        ),
        TransactionData(
            external_id="inc-Y",
            description=desc_c,
            amount=Decimal("42.00"),
            date=date(2026, 10, 23),
            type="debit",
            currency="BRL",
            status="posted",
        ),
        TransactionData(
            external_id="inc-Z",
            description=desc_z,
            amount=Decimal("42.00"),
            date=date(2026, 10, 23),
            type="debit",
            currency="BRL",
            status="posted",
        ),
    ]
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-c6",
                name="Joint Checking",
                type="checking",
                balance=Decimal("500.00"),
                currency="BRL",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=batch)
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn.id, ws_id, uid)

    rows = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(rows) == 3
    by_id = {r.id: r.external_id for r in rows}
    assert set(by_id.values()) == {"inc-X", "inc-Y", "inc-Z"}
    # One of the two complete 1-exact-match solutions was chosen:
    assert by_id in (
        {old_a.id: "inc-X", old_b.id: "inc-Y", old_c.id: "inc-Z"},
        {old_a.id: "inc-Z", old_b.id: "inc-X", old_c.id: "inc-Y"},
    )


@pytest.mark.asyncio
async def test_registration_cleanup_preserves_confirmed_link_and_aborted_sync_keeps_existing_external_ids(
    session: AsyncSession, test_user: User, test_workspace
):
    """When workspace suspension aborts a sync after pre-import registration:
    1) A pending link that a user confirmed before cleanup must NOT be deleted.
    2) An existing primary link/account whose external_id rotated must retain
       its prior external_id on abort and still match via stable_external_id
       on the next sync after unsuspension."""
    from sqlalchemy import update as sa_update
    from app.models.workspace import Workspace

    ws_id = test_workspace.id
    uid = test_user.id

    # Other connection holds an account that will produce a Tier 3 pending candidate.
    conn_other = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-other-conn",
        institution_name="JointBank",
        credentials={"session_id_enc": "enc-other"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_main = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-main-conn",
        institution_name="JointBank",
        credentials={"session_id_enc": "enc-main"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_other, conn_main])
    await session.flush()

    other_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_other.id,
        external_id="other-ext-1",
        masked_number="4321",
        name="Household",
        type="checking",
        balance=Decimal("200.00"),
        currency="EUR",
    )
    existing_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_main.id,
        external_id="main-old-uid",
        stable_external_id="stable-main-1",
        name="Personal",
        type="checking",
        balance=Decimal("300.00"),
        currency="EUR",
    )
    session.add_all([other_acc, existing_acc])
    await session.flush()

    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=other_acc.id,
                connection_id=conn_other.id,
                external_id="other-ext-1",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=existing_acc.id,
                connection_id=conn_main.id,
                external_id="main-old-uid",
                stable_external_id="stable-main-1",
                is_primary_feed=True,
                status="active",
            ),
        ]
    )
    await session.commit()
    conn_main_id = conn_main.id
    existing_acc_id = existing_acc.id
    other_acc_id = other_acc.id

    accounts_payload = [
        # Rotates existing link/account external_id via stable_external_id.
        AccountData(
            external_id="main-new-uid",
            stable_external_id="stable-main-1",
            name="Personal",
            type="checking",
            balance=Decimal("300.00"),
            currency="EUR",
        ),
        # Matches other_acc via Tier 3 (masked_number + type + currency + institution) -> pending link.
        AccountData(
            external_id="main-pending-uid",
            masked_number="4321",
            name="Household",
            type="checking",
            balance=Decimal("200.00"),
            currency="EUR",
        ),
        # Brand-new account that should be removed on abort.
        AccountData(
            external_id="main-brand-new-uid",
            name="New Savings",
            type="savings",
            balance=Decimal("50.00"),
            currency="EUR",
        ),
    ]

    real_get_connection = connection_service.get_connection
    for_update_calls = 0

    async def confirm_pending_after_registration_commit(
        sess, conn_id, workspace_id, *, for_update: bool = False
    ):
        nonlocal for_update_calls
        if for_update and conn_id == conn_main_id:
            for_update_calls += 1
            if for_update_calls == 2:
                # Simulate a user confirming the newly registered pending link
                # in the window between the registration commit and sync's
                # main loop (commits in its own transaction before suspension).
                pending = (
                    await sess.execute(
                        select(AccountConnectionLink).where(
                            AccountConnectionLink.connection_id == conn_main_id,
                            AccountConnectionLink.account_id == other_acc_id,
                            AccountConnectionLink.status == "pending",
                        )
                    )
                ).scalar_one()
                await connection_service.resolve_account_link(
                    sess, ws_id, conn_main_id, pending.id, "confirm"
                )
        return await real_get_connection(sess, conn_id, workspace_id, for_update=for_update)

    async def suspend_during_txns(*_args, **_kwargs):
        await session.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return []

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id_enc": "enc-main"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=accounts_payload)
    mock_provider.get_transactions = AsyncMock(side_effect=suspend_during_txns)
    mock_provider.get_credit_card_bills = AsyncMock(return_value=[])
    mock_provider.rereads_by_date = False
    mock_provider.rate_limited_account_ids = set()
    mock_provider.rate_limit_retry_after = None
    mock_provider.presence_required_account_ids = set()
    mock_provider.action_required_warnings = []

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch("app.services.connection_service.get_provider", return_value=mock_provider),
        patch(
            "app.services.connection_service.get_connection",
            side_effect=confirm_pending_after_registration_commit,
        ),
        p1,
        p2,
        p3,
    ):
        with pytest.raises(connection_service.WorkspaceSuspendedError):
            await connection_service.sync_connection(session, conn_main_id, ws_id, uid)

    session.expunge_all()
    # 1. Confirmed link survived registration cleanup.
    confirmed = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == conn_main_id,
                AccountConnectionLink.account_id == other_acc_id,
            )
        )
    ).scalar_one_or_none()
    assert confirmed is not None and confirmed.status == "active"

    # 2. Brand-new account and its link were rolled back / cleaned up.
    assert (
        await session.execute(
            select(Account).where(Account.external_id == "main-brand-new-uid")
        )
    ).scalar_one_or_none() is None

    # 3. Existing primary account and link still hold their original external_id.
    acc_after_abort = await session.get(Account, existing_acc_id)
    assert acc_after_abort is not None and acc_after_abort.external_id == "main-old-uid"
    link_after_abort = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == conn_main_id,
                AccountConnectionLink.account_id == existing_acc_id,
            )
        )
    ).scalar_one()
    assert link_after_abort.external_id == "main-old-uid"

    # 4. After unsuspension, the next sync still matches via stable_external_id and rebinds cleanly.
    await session.execute(
        sa_update(Workspace).where(Workspace.id == ws_id).values(status="active")
    )
    await session.commit()
    mock_provider.get_transactions = AsyncMock(return_value=[])
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn_main_id, ws_id, uid)

    session.expunge_all()
    acc_after_retry = await session.get(Account, existing_acc_id)
    assert acc_after_retry is not None and acc_after_retry.external_id == "main-new-uid"
    link_after_retry = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == conn_main_id,
                AccountConnectionLink.account_id == existing_acc_id,
            )
        )
    ).scalar_one()
    assert link_after_retry.external_id == "main-new-uid"


@pytest.mark.asyncio
async def test_fingerprints_conflict_treats_current_and_fallback_stored_keys_as_known_for_cached_fallback_read(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """After SECRET_KEY rotation, a background Enable Banking read carrying only
    an old cached fallback fingerprint must still conflict with a different
    account stored under the current key (or another configured fallback key),
    while preserving the early return for an exact fallback match."""
    from app.core.config import get_settings
    from app.providers.base import fingerprints_conflict

    monkeypatch.setenv("SECRET_KEY", "eb-old-key-111")
    monkeypatch.delenv("SECRET_KEY_FALLBACKS", raising=False)
    get_settings.cache_clear()
    try:
        old_fp_a = hash_account_identifier(
            "enable_banking", "ES1100001111222233334444", institution="santander:es"
        )
        assert old_fp_a is not None
    finally:
        get_settings.cache_clear()

    monkeypatch.setenv("SECRET_KEY", "eb-other-old-key-222")
    get_settings.cache_clear()
    try:
        other_fb_fp_b = hash_account_identifier(
            "enable_banking", "ES9900009999888877774444", institution="santander:es"
        )
        assert other_fb_fp_b is not None
    finally:
        get_settings.cache_clear()

    monkeypatch.setenv("SECRET_KEY", "eb-unknown-key-333")
    get_settings.cache_clear()
    try:
        unknown_fp = hash_account_identifier(
            "enable_banking", "ES5500005555666677774444", institution="santander:es"
        )
        assert unknown_fp is not None
    finally:
        get_settings.cache_clear()

    monkeypatch.setenv("SECRET_KEY", "eb-current-key-444")
    get_settings.cache_clear()
    try:
        current_settings = get_settings()
        current_settings._secret_key_fallbacks = (
            "eb-old-key-111",
            "eb-other-old-key-222",
            *current_settings._secret_key_fallbacks,
        )
        current_fp_b = hash_account_identifier(
            "enable_banking", "ES9900009999888877774444", institution="santander:es"
        )
        assert current_fp_b is not None

        # Exact fallback match still returns False (no conflict).
        assert not fingerprints_conflict(
            old_fp_a, None, fallback_fps=(old_fp_a,)
        )
        # Current-key stored fingerprint for a different account must conflict.
        assert fingerprints_conflict(
            current_fp_b, None, fallback_fps=(old_fp_a,)
        )
        # Another configured fallback key for a different account must conflict.
        assert fingerprints_conflict(
            other_fb_fp_b, None, fallback_fps=(old_fp_a,)
        )
        # Truly unknown rotated key still returns False.
        assert not fingerprints_conflict(
            unknown_fp, None, fallback_fps=(old_fp_a,)
        )

        # End-to-end Tier 3 check: background cached read for account A does
        # NOT offer current-key account B (same last-4 4444) for confirmation.
        ws_id = test_workspace.id
        uid = test_user.id
        conn_b = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider="enable_banking",
            external_id="eb-conn-b",
            institution_name="Santander",
            credentials={"session_id_enc": "enc-b"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn_a = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider="enable_banking",
            external_id="eb-conn-a",
            institution_name="Santander",
            credentials={"session_id_enc": "enc-a"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        session.add_all([conn_b, conn_a])
        await session.flush()

        acc_b = Account(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            connection_id=conn_b.id,
            external_id="eb-uid-b",
            account_fingerprint=current_fp_b,
            masked_number="4444",
            name="Checking",
            type="checking",
            balance=Decimal("100.00"),
            currency="EUR",
        )
        session.add(acc_b)
        await session.flush()
        session.add(
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc_b.id,
                connection_id=conn_b.id,
                external_id="eb-uid-b",
                account_fingerprint=current_fp_b,
                is_primary_feed=True,
                status="active",
            )
        )
        await session.commit()

        incoming_a = AccountData(
            external_id="eb-uid-a",
            account_fingerprint=None,
            fallback_account_fingerprints=(old_fp_a,),
            masked_number="4444",
            name="Checking",
            type="checking",
            balance=Decimal("200.00"),
            currency="EUR",
        )
        match = await connection_service._find_cross_connection_match(
            session, conn_a, incoming_a, set(), set()
        )
        assert match is None
    finally:
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.delenv("SECRET_KEY_FALLBACKS", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_plugin_payload_provider_emits_fallback_fingerprints_for_tier1_rotation_match(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """Plugin feeds emit fallback digests in the plugin-specific HMAC domain so
    a second feed from the same plugin matches in Tier 1 across SECRET_KEY
    rotation even with no stable_external_id or masked_number."""
    from app.core.config import get_settings
    from app.models.institution import Institution
    from app.plugins.contract import Account as PluginAccount, Payload
    from app.plugins.provider import PluginPayloadProvider
    from app.providers.base import (
        hash_legacy_plugin_account_fingerprints,
        hash_plugin_account_fingerprint,
        hash_plugin_account_fingerprint_with_fallbacks,
    )

    plugin_provider = "plugin:acme/bank"
    raw_plugin_fp = "a1" * 32
    inst_acme = "inst-acme"
    inst_other = "inst-other"

    # Without institution_external_id, plugin fingerprints are excluded from Tier 1.
    assert hash_plugin_account_fingerprint(plugin_provider, raw_plugin_fp) is None
    assert hash_plugin_account_fingerprint_with_fallbacks(
        plugin_provider, raw_plugin_fp, institution=None
    ) == (None, ())

    monkeypatch.setenv("SECRET_KEY", "plugin-old-key-111")
    monkeypatch.delenv("SECRET_KEY_FALLBACKS", raising=False)
    get_settings.cache_clear()
    try:
        old_wrapped = hash_plugin_account_fingerprint(
            plugin_provider, raw_plugin_fp, institution=inst_acme
        )
        old_legacy_v1 = hash_legacy_plugin_account_fingerprints(
            plugin_provider, raw_plugin_fp
        )[0]
        assert old_wrapped is not None
        assert old_wrapped != hash_plugin_account_fingerprint(
            plugin_provider, raw_plugin_fp, institution=inst_other
        )
    finally:
        get_settings.cache_clear()

    monkeypatch.setenv("SECRET_KEY", "plugin-new-key-222")
    get_settings.cache_clear()
    try:
        current_settings = get_settings()
        current_settings._secret_key_fallbacks = (
            "plugin-old-key-111",
            *current_settings._secret_key_fallbacks,
        )
        new_wrapped, fallbacks = hash_plugin_account_fingerprint_with_fallbacks(
            plugin_provider, raw_plugin_fp, institution=inst_acme
        )
        assert new_wrapped == hash_plugin_account_fingerprint(
            plugin_provider, raw_plugin_fp, institution=inst_acme
        )
        assert new_wrapped != old_wrapped
        assert old_wrapped in fallbacks

        payload = Payload(
            contract=1,
            accounts=[
                PluginAccount(
                    external_id="pl-acc-2",
                    name="Joint Checking",
                    type="checking",
                    currency="USD",
                    balance=Decimal("400.00"),
                    institution_external_id=inst_acme,
                    institution_name="Acme",
                    account_fingerprint=raw_plugin_fp,
                    transactions=[],
                ),
                PluginAccount(
                    external_id="pl-acc-no-inst",
                    name="Unscoped Checking",
                    type="checking",
                    currency="USD",
                    balance=Decimal("50.00"),
                    account_fingerprint=raw_plugin_fp,
                    transactions=[],
                ),
            ]
        )
        adapter = PluginPayloadProvider(plugin_provider, payload)
        accounts_out = await adapter.get_accounts({})
        assert len(accounts_out) == 2
        assert accounts_out[0].account_fingerprint == new_wrapped
        assert old_wrapped in accounts_out[0].fallback_account_fingerprints
        assert old_legacy_v1 in accounts_out[0].legacy_plugin_fingerprints
        assert accounts_out[1].account_fingerprint is None
        assert accounts_out[1].fallback_account_fingerprints == ()

        ws_id = test_workspace.id
        uid = test_user.id
        conn1 = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider=plugin_provider,
            external_id="pl-conn-1",
            institution_name="Acme",
            credentials={"k": "1"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn2 = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider=plugin_provider,
            external_id="pl-conn-2",
            institution_name="Acme",
            credentials={"k": "2"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn3 = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider=plugin_provider,
            external_id="pl-conn-3",
            institution_name="Other Bank",
            credentials={"k": "3"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        session.add_all([conn1, conn2, conn3])
        await session.flush()

        inst_row_acme = Institution(
            id=uuid.uuid4(),
            connection_id=conn1.id,
            external_id=inst_acme,
            name="Acme",
        )
        session.add(inst_row_acme)
        await session.flush()

        # Store legacy v1 fingerprint on acc1 (with matching Institution.external_id)
        # to verify both v1->v2 upgrade AND key-rotation matching stay unbroken,
        # while a different institution with the same raw digest never auto-links.
        acc1 = Account(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            connection_id=conn1.id,
            institution_id=inst_row_acme.id,
            external_id="pl-acc-1",
            account_fingerprint=old_legacy_v1,
            name="Joint Checking",
            type="checking",
            balance=Decimal("400.00"),
            currency="USD",
        )
        session.add(acc1)
        await session.flush()
        session.add(
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc1.id,
                connection_id=conn1.id,
                external_id="pl-acc-1",
                account_fingerprint=old_legacy_v1,
                is_primary_feed=True,
                status="active",
            )
        )
        await session.commit()
        acc1_id = acc1.id

        # 1. Different institution reporting the same raw digest must NOT link to acc1.
        other_inst_adapter = PluginPayloadProvider(
            plugin_provider,
            Payload(
                contract=1,
                accounts=[
                    PluginAccount(
                        external_id="pl-other-acc",
                        name="Other Checking",
                        type="checking",
                        currency="USD",
                        balance=Decimal("400.00"),
                        institution_external_id=inst_other,
                        institution_name="Other Bank",
                        account_fingerprint=raw_plugin_fp,
                        transactions=[],
                    )
                ],
            ),
        )
        p1, p2, p3 = _patch_sync_helpers()
        with p1, p2, p3:
            await connection_service.sync_connection(
                session, conn3.id, ws_id, uid, provider=other_inst_adapter
            )

        session.expunge_all()
        accs_after_other = (
            await session.execute(
                select(Account).where(Account.workspace_id == ws_id)
            )
        ).scalars().all()
        assert len(accs_after_other) == 2

        # 2. Same institution matches acc1 (upgrading legacy v1 -> v2), while the
        # account without institution_external_id stays separate (not auto-linked).
        p1, p2, p3 = _patch_sync_helpers()
        with p1, p2, p3:
            await connection_service.sync_connection(
                session, conn2.id, ws_id, uid, provider=adapter
            )

        session.expunge_all()
        all_accs = (
            await session.execute(
                select(Account).where(Account.workspace_id == ws_id)
            )
        ).scalars().all()
        by_id = {a.id: a for a in all_accs}
        assert len(all_accs) == 3
        assert by_id[acc1_id].account_fingerprint == new_wrapped
        acc1_links = (
            await session.execute(
                select(AccountConnectionLink).where(
                    AccountConnectionLink.account_id == acc1_id
                )
            )
        ).scalars().all()
        assert {lk.connection_id for lk in acc1_links} == {conn1.id, conn2.id}
    finally:
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.delenv("SECRET_KEY_FALLBACKS", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_update_connection_settings_locks_connection_row_and_preserves_reconnect_generation(
    session: AsyncSession, test_user: User, test_workspace
):
    """update_connection_settings must acquire the same for_update row lock as
    reconnect before reading settings, preserving RECONNECT_GENERATION_KEY."""
    ws_id = test_workspace.id
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-lock-settings",
        institution_name="Itaú",
        credentials={"item_id": "item-lock"},
        settings={
            "payee_source": "auto",
            connection_service.RECONNECT_GENERATION_KEY: "gen-2",
            connection_service.SYNC_REVISION_KEY: 3,
        },
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    conn_id = conn.id

    real_get_connection = connection_service.get_connection
    seen_for_update: list[bool] = []

    async def spy_get_connection(sess, cid, wid, *, for_update: bool = False):
        if cid == conn_id:
            seen_for_update.append(for_update)
        return await real_get_connection(sess, cid, wid, for_update=for_update)

    with patch(
        "app.services.connection_service.get_connection",
        side_effect=spy_get_connection,
    ):
        updated = await connection_service.update_connection_settings(
            session,
            conn_id,
            ws_id,
            {"display_name": "Main Bank", "import_pending": False},
        )

    assert seen_for_update[0] is True
    assert updated is not None
    assert updated.display_name == "Main Bank"
    assert updated.settings is not None
    assert updated.settings["import_pending"] is False
    assert updated.settings[connection_service.RECONNECT_GENERATION_KEY] == "gen-2"
    assert updated.settings[connection_service.SYNC_REVISION_KEY] == 3


@pytest.mark.asyncio
async def test_oauth_callback_blocks_reconnect_and_first_import_when_suspended(
    session: AsyncSession, test_user: User, test_workspace
):
    """Suspension landing during provider I/O must abort BOTH reconnect and
    first-import commits with WorkspaceSuspendedError (never swallowed by
    _mark_initial_import_failed)."""
    from sqlalchemy import update as sa_update
    from app.models.workspace import Workspace

    ws_id = test_workspace.id
    uid = test_user.id

    # 1. Reconnect commit aborts on suspension without writing new credentials.
    existing = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-old-reconn",
        institution_name="Bank",
        credentials={"session_id_enc": "old"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    session.add(existing)
    await session.commit()
    existing_id = existing.id

    async def suspend_on_reconnect(_code: str):
        await session.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return ConnectionData(
            external_id="eb-new-reconn",
            institution_name="Bank",
            credentials={"session_id_enc": "new"},
            accounts=[],
        )

    reconn_provider = AsyncMock()
    reconn_provider.handle_oauth_callback = AsyncMock(side_effect=suspend_on_reconnect)
    with patch(
        "app.services.connection_service.get_provider", return_value=reconn_provider
    ):
        with pytest.raises(connection_service.WorkspaceSuspendedError):
            await connection_service.handle_oauth_callback(
                session,
                ws_id,
                uid,
                "code-reconn",
                provider_name="enable_banking",
                reconnect_connection_id=existing_id,
            )

    session.expunge_all()
    reloaded = await session.get(BankConnection, existing_id)
    assert reloaded is not None
    assert reloaded.status == "expired"
    assert reloaded.external_id == "eb-old-reconn"

    # 2. First-import commit aborts on suspension after registration commit:
    #    raises WorkspaceSuspendedError (does NOT mark connection failed or save txns).
    await session.execute(
        sa_update(Workspace).where(Workspace.id == ws_id).values(status="active")
    )
    await session.commit()

    async def suspend_during_first_import(_creds, _ext_id, since=None, payee_source="auto"):
        await session.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return [
            TransactionData(
                external_id="first-imp-tx",
                description="Coffee",
                amount=Decimal("5.00"),
                date=date(2026, 10, 5),
                type="debit",
                currency="EUR",
            )
        ]

    new_provider = AsyncMock()
    new_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="eb-fresh-1",
            institution_name="FreshBank",
            credentials={"session_id_enc": "fresh"},
            accounts=[
                AccountData(
                    external_id="eb-fresh-acc",
                    name="Fresh Checking",
                    type="checking",
                    balance=Decimal("100.00"),
                    currency="EUR",
                )
            ],
        )
    )
    new_provider.get_holdings = AsyncMock(return_value=None)
    new_provider.get_transactions = AsyncMock(side_effect=suspend_during_first_import)
    new_provider.get_bills = AsyncMock(return_value=[])
    new_provider.rereads_by_date = False

    with patch(
        "app.services.connection_service.get_provider", return_value=new_provider
    ):
        with pytest.raises(connection_service.WorkspaceSuspendedError):
            await connection_service.handle_oauth_callback(
                session, ws_id, uid, "code-fresh", provider_name="enable_banking"
            )

    session.expunge_all()
    fresh_conn = (
        await session.execute(
            select(BankConnection).where(BankConnection.external_id == "eb-fresh-1")
        )
    ).scalar_one()
    assert fresh_conn.status == "active"
    assert fresh_conn.last_sync_at is None
    txns = (
        await session.execute(
            select(Transaction).where(Transaction.workspace_id == ws_id)
        )
    ).scalars().all()
    assert txns == []


@pytest.mark.asyncio
@pytest.mark.parametrize("match_branch", ["fingerprint", "stable", "fallback"])
async def test_enable_banking_primary_link_rebind_rekeys_referenceless_holds_across_all_branches(
    session: AsyncSession, test_user: User, test_workspace, match_branch: str
):
    """Rebinding an Enable Banking primary link via fingerprint, stable_external_id,
    or disambiguated fallback must call _rebind_account so reference-less pending
    holds are rekeyed without inserting a duplicate debit; pre-registration and
    pending links must never edit stored transaction external_ids."""
    from app.providers.enable_banking import EnableBankingProvider

    ws_id = test_workspace.id
    uid = test_user.id
    old_uid = f"eb-uid-old-{match_branch}"
    new_uid = f"eb-uid-new-{match_branch}"
    fp = hash_account_identifier(
        "enable_banking", f"DE8937040044053201300{match_branch[:1]}", institution="bank:de"
    )
    assert fp is not None

    raw_hold = {
        "status": "PDNG",
        "booking_date": "2026-10-05",
        "credit_debit_indicator": "DBIT",
        "transaction_amount": {"amount": "12.50", "currency": "EUR"},
        "remittance_information": ["CAFE CORNER"],
    }
    eb = EnableBankingProvider.__new__(EnableBankingProvider)
    old_hold_tx_data = eb._build_transaction(old_uid, raw_hold, "pending", "auto")
    new_hold_tx_data = eb._build_transaction(new_uid, raw_hold, "pending", "auto")
    assert old_hold_tx_data is not None and new_hold_tx_data is not None
    assert old_hold_tx_data.external_id != new_hold_tx_data.external_id

    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id=f"eb-rebind-{match_branch}",
        institution_name="Bank",
        credentials={"session_id_enc": "enc"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()

    # Keep the fingerprint and stable_external_id on the link only (not Account)
    # for those branches, and give the stored Account a legacy-only
    # stable_external_id for the fallback branch so
    # `_find_existing_connected_account` skips it and `_resolve_sync_account`
    # reaches its link-specific rebind branches.
    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id=old_uid,
        stable_external_id=(
            "legacy-account-only-stable-id" if match_branch == "fallback" else None
        ),
        account_fingerprint=None,
        masked_number="3000" if match_branch == "fallback" else None,
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    session.add(
        AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn.id,
            external_id=old_uid,
            stable_external_id="stable-eb-1" if match_branch == "stable" else None,
            account_fingerprint=fp if match_branch == "fingerprint" else None,
            is_primary_feed=True,
            status="active",
        )
    )
    stored_hold = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id=old_hold_tx_data.external_id,
        description="CAFE CORNER",
        original_description="CAFE CORNER",
        amount=Decimal("12.50"),
        currency="EUR",
        date=date(2026, 10, 5),
        type="debit",
        source="sync",
        status="pending",
        raw_data=raw_hold,
        notes="my coffee note",
    )
    session.add(stored_hold)
    await session.commit()
    acc_id = acc.id
    hold_id = stored_hold.id

    incoming_acc = AccountData(
        external_id=new_uid,
        stable_external_id="stable-eb-1" if match_branch == "stable" else None,
        account_fingerprint=fp if match_branch == "fingerprint" else None,
        masked_number="3000" if match_branch == "fallback" else None,
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="EUR",
    )

    # Pre-registration (rebind_existing=False) must NOT mutate the stored hold.
    await connection_service._resolve_sync_account(
        session,
        conn,
        incoming_acc,
        None,
        {new_uid},
        frozenset(),
        set(),
        rebind_existing=False,
    )
    await session.refresh(stored_hold)
    assert stored_hold.external_id == old_hold_tx_data.external_id

    # Full sync rebinds the primary link and rekeys the €12.50 hold without duplicating it.
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id_enc": "enc"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=[incoming_acc])
    mock_provider.get_transactions = AsyncMock(return_value=[new_hold_tx_data])
    mock_provider.get_bills = AsyncMock(return_value=[])
    mock_provider.rereads_by_date = False
    mock_provider.rate_limited_account_ids = set()
    mock_provider.rate_limit_retry_after = None
    mock_provider.presence_required_account_ids = set()
    mock_provider.action_required_warnings = []

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn.id, ws_id, uid)

    session.expunge_all()
    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txns) == 1
    assert txns[0].id == hold_id
    assert txns[0].external_id == new_hold_tx_data.external_id
    assert txns[0].notes == "my coffee note"


@pytest.mark.asyncio
async def test_intervening_sync_during_registration_gap_discards_stale_snapshot(
    session: AsyncSession, test_user: User, test_workspace
):
    """If sync B completes at $150 while sync A briefly releases the connection
    lock after registering an account at $100, sync A detects the advanced sync
    revision and discards its stale $100 snapshot without overwriting $150."""
    ws_id = test_workspace.id
    uid = test_user.id
    conn_id = uuid.uuid4()
    conn = BankConnection(
        id=conn_id,
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-intervening-sync",
        institution_name="Itaú",
        credentials={"item_id": "item-gap", "connector_id": "201"},
        status="active",
        last_sync_at=None,
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()

    stale_acc = AccountData(
        external_id="gap-acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    fresh_acc = AccountData(
        external_id="gap-acc-1",
        name="Checking",
        type="checking",
        balance=Decimal("150.00"),
        currency="BRL",
    )

    provider_a = AsyncMock()
    provider_a.refresh_credentials = AsyncMock(return_value=dict(conn.credentials or {}))
    provider_a.get_institution_logo = AsyncMock(return_value=None)
    provider_a.get_holdings = AsyncMock(return_value=None)
    provider_a.get_accounts = AsyncMock(return_value=[stale_acc])
    provider_a.get_transactions = AsyncMock(return_value=[])
    provider_a.get_bills = AsyncMock(return_value=[])

    provider_b = AsyncMock()
    provider_b.refresh_credentials = AsyncMock(return_value=dict(conn.credentials or {}))
    provider_b.get_institution_logo = AsyncMock(return_value=None)
    provider_b.get_holdings = AsyncMock(return_value=None)
    provider_b.get_accounts = AsyncMock(return_value=[fresh_acc])
    provider_b.get_transactions = AsyncMock(return_value=[])
    provider_b.get_bills = AsyncMock(return_value=[])

    real_get_connection = connection_service.get_connection
    for_update_calls = 0

    async def run_sync_b_in_registration_gap(
        sess, cid, wid, *, for_update: bool = False
    ):
        nonlocal for_update_calls
        if for_update and cid == conn_id:
            for_update_calls += 1
            if for_update_calls == 2:
                # Sync B runs and commits balance=$150 + advances SYNC_REVISION_KEY.
                await connection_service.sync_connection(
                    sess, conn_id, ws_id, uid, provider=provider_b
                )
        return await real_get_connection(sess, cid, wid, for_update=for_update)

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch(
            "app.services.connection_service.get_connection",
            side_effect=run_sync_b_in_registration_gap,
        ),
        p1,
        p2,
        p3,
    ):
        _, _, outcome = await connection_service.sync_connection(
            session, conn_id, ws_id, uid, provider=provider_a
        )

    assert outcome == "refreshed"
    # Sync A discarded its stale snapshot instead of fetching/writing over Sync B.
    assert provider_a.get_transactions.call_count == 0
    assert provider_b.get_transactions.call_count == 1
    session.expunge_all()
    acc_after = (
        await session.execute(
            select(Account).where(Account.connection_id == conn_id)
        )
    ).scalar_one()
    assert acc_after.balance == Decimal("150.00")
    conn_after = await session.get(BankConnection, conn_id)
    assert conn_after is not None
    assert (conn_after.settings or {}).get(connection_service.SYNC_REVISION_KEY) == 1

    # A subsequent normal run with no intervening commit proceeds normally.
    provider_c = AsyncMock()
    provider_c.refresh_credentials = AsyncMock(return_value=dict(conn.credentials or {}))
    provider_c.get_institution_logo = AsyncMock(return_value=None)
    provider_c.get_holdings = AsyncMock(return_value=None)
    provider_c.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="gap-acc-1",
                name="Checking",
                type="checking",
                balance=Decimal("175.00"),
                currency="BRL",
            )
        ]
    )
    provider_c.get_transactions = AsyncMock(return_value=[])
    provider_c.get_bills = AsyncMock(return_value=[])
    p1, p2, p3 = _patch_sync_helpers()
    with p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_id, ws_id, uid, provider=provider_c
        )
    assert provider_c.get_transactions.call_count == 1
    session.expunge_all()
    acc_final = (
        await session.execute(
            select(Account).where(Account.connection_id == conn_id)
        )
    ).scalar_one()
    assert acc_final.balance == Decimal("175.00")


@pytest.mark.asyncio
async def test_registration_cleanup_preserves_user_edited_and_referenced_accounts_on_suspension(
    session: AsyncSession, test_user: User, test_workspace
):
    """When workspace suspension aborts a sync after registration, cleanup must
    preserve any newly registered account (and its primary link) that an editor
    renamed or referenced in a collection, while still deleting untouched ones."""
    from sqlalchemy import update as sa_update
    from app.models.collection import Collection, collection_accounts
    from app.models.workspace import Workspace

    ws_id = test_workspace.id
    uid = test_user.id
    conn_id = uuid.uuid4()
    conn = BankConnection(
        id=conn_id,
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-edit-preserve",
        institution_name="Itaú",
        credentials={"item_id": "item-edit", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    coll = Collection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        name="Household",
    )
    session.add(coll)
    await session.commit()
    coll_id = coll.id

    payload = [
        AccountData(
            external_id="ext-renamed",
            name="Checking",
            type="checking",
            balance=Decimal("0.00"),
            currency="BRL",
        ),
        AccountData(
            external_id="ext-in-coll",
            name="Savings",
            type="savings",
            balance=Decimal("0.00"),
            currency="BRL",
        ),
        AccountData(
            external_id="ext-untouched",
            name="Spare",
            type="checking",
            balance=Decimal("0.00"),
            currency="BRL",
        ),
    ]

    real_get_connection = connection_service.get_connection
    for_update_calls = 0

    async def editor_acts_after_registration(
        sess, cid, wid, *, for_update: bool = False
    ):
        nonlocal for_update_calls
        if for_update and cid == conn_id:
            for_update_calls += 1
            if for_update_calls == 2:
                renamed_acc = (
                    await sess.execute(
                        select(Account).where(Account.external_id == "ext-renamed")
                    )
                ).scalar_one()
                renamed_acc.display_name = "Joint Household Checking"
                coll_acc = (
                    await sess.execute(
                        select(Account).where(Account.external_id == "ext-in-coll")
                    )
                ).scalar_one()
                await sess.execute(
                    collection_accounts.insert().values(
                        collection_id=coll_id, account_id=coll_acc.id
                    )
                )
                await sess.commit()
        return await real_get_connection(sess, cid, wid, for_update=for_update)

    async def suspend_on_txns(*_args, **_kwargs):
        await session.execute(
            sa_update(Workspace).where(Workspace.id == ws_id).values(status="suspended")
        )
        return []

    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=dict(conn.credentials or {}))
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(return_value=payload)
    mock_provider.get_transactions = AsyncMock(side_effect=suspend_on_txns)
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch("app.services.connection_service.get_provider", return_value=mock_provider),
        patch(
            "app.services.connection_service.get_connection",
            side_effect=editor_acts_after_registration,
        ),
        p1,
        p2,
        p3,
    ):
        with pytest.raises(connection_service.WorkspaceSuspendedError):
            await connection_service.sync_connection(session, conn_id, ws_id, uid)

    session.expunge_all()
    remaining_accs = (
        await session.execute(
            select(Account).where(Account.connection_id == conn_id)
        )
    ).scalars().all()
    by_ext = {acc.external_id: acc for acc in remaining_accs}
    assert set(by_ext) == {"ext-renamed", "ext-in-coll"}
    assert by_ext["ext-renamed"].display_name == "Joint Household Checking"
    remaining_links = (
        await session.execute(
            select(AccountConnectionLink).where(
                AccountConnectionLink.connection_id == conn_id
            )
        )
    ).scalars().all()
    assert {link.external_id for link in remaining_links} == {
        "ext-renamed",
        "ext-in-coll",
    }


@pytest.mark.asyncio
async def test_repromoted_feed_clears_prior_checkpoint_until_complete_import(
    session: AsyncSession, test_user: User, test_workspace
):
    """A feed that imported on day 0, became secondary, and takes over again on
    day 60 must clear its old checkpoint on promotion, request full history
    (since=None), and keep the checkpoint unset until a complete import finishes."""
    ws_id = test_workspace.id
    uid = test_user.id

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="simplefin",
        external_id="sf-repromote-a",
        institution_name="Bank",
        credentials={"access_url": "https://a.example"},
        status="active",
        last_sync_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="simplefin",
        external_id="sf-repromote-b",
        institution_name="Bank",
        credentials={"access_url": "https://b.example"},
        status="expired",
        last_sync_at=datetime(2026, 11, 15, tzinfo=timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_b.id,
        external_id="sf-b-acc",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="USD",
    )
    session.add(joint)
    await session.flush()

    # Feed A imported on day 0, then became secondary while B was primary.
    link_a = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=joint.id,
        connection_id=conn_a.id,
        external_id="sf-a-acc",
        is_primary_feed=False,
        status="active",
        last_synced_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    link_b = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=joint.id,
        connection_id=conn_b.id,
        external_id="sf-b-acc",
        is_primary_feed=True,
        status="active",
        last_synced_at=datetime(2026, 11, 15, tzinfo=timezone.utc),
    )
    session.add_all([link_a, link_b])
    await session.commit()
    link_a_id = link_a.id

    seen_sinces: list[date | None] = []

    async def capture_since(_creds, _ext_id, since=None, payee_source="auto"):
        seen_sinces.append(since)
        return []

    # First takeover attempt is truncated: checkpoint must stay None.
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value=conn_a.credentials)
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="sf-a-acc",
                name="Joint Checking",
                type="checking",
                balance=Decimal("500.00"),
                currency="USD",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(side_effect=capture_since)
    mock_provider.get_bills = AsyncMock(return_value=[])
    mock_provider.truncated_account_ids = {"sf-a-acc"}

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn_a.id, ws_id, uid)

    assert seen_sinces == [None]
    session.expunge_all()
    link_after_trunc = await session.get(AccountConnectionLink, link_a_id)
    assert link_after_trunc is not None
    assert link_after_trunc.is_primary_feed is True
    assert link_after_trunc.last_synced_at is None

    # Next complete sync still requests since=None, then stamps last_synced_at.
    mock_provider.truncated_account_ids = set()
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn_a.id, ws_id, uid)

    assert seen_sinces == [None, None]
    session.expunge_all()
    link_after_complete = await session.get(AccountConnectionLink, link_a_id)
    assert link_after_complete is not None
    assert link_after_complete.last_synced_at is not None


def test_hash_account_identifier_rejects_xx_masks_with_six_or_more_visible_chars():
    """Recognizable `XX` mask prefixes/suffixes (such as Pluggy `XX 123456`)
    must be rejected regardless of visible length, while full identifiers and
    valid single-`X` check digits remain eligible."""
    for masked in ("XX 123456", "XX12345678", "123456 XX", "12XX3456", "XXX 987654"):
        assert (
            hash_account_identifier("pluggy", masked, institution="connector:201")
            is None
        ), f"Expected masked identifier {masked!r} to be rejected"

    for valid in ("123456-X", "X123456", "123X456", "000112345678"):
        assert (
            hash_account_identifier("pluggy", valid, institution="connector:201")
            is not None
        ), f"Expected valid identifier {valid!r} to be accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover_path", ["sync_failover", "delete_primary", "resolve_link"])
async def test_eb_to_eb_takeover_rekeys_reference_less_holds(
    session: AsyncSession, test_user, test_workspace, takeover_path: str
):
    """Every Enable Banking-to-Enable Banking takeover path must rekey existing
    reference-less holds from the old account UID to the promoted connection's
    UID so the promoted feed does not insert a duplicate debit."""
    from app.providers.enable_banking import EnableBankingProvider

    ws_id = test_workspace.id
    uid = test_user.id
    old_uid = f"eb-old-uid-{takeover_path}"
    new_uid = f"eb-new-uid-{takeover_path}"

    raw_hold = {
        "status": "PDNG",
        "booking_date": "2026-10-10",
        "credit_debit_indicator": "DBIT",
        "transaction_amount": {"amount": "12.50", "currency": "EUR"},
        "remittance_information": ["CAFE JOINT"],
    }
    eb = EnableBankingProvider.__new__(EnableBankingProvider)
    old_hold_data = eb._build_transaction(old_uid, raw_hold, "pending", "auto")
    new_hold_data = eb._build_transaction(new_uid, raw_hold, "pending", "auto")
    assert old_hold_data is not None and new_hold_data is not None
    assert old_hold_data.external_id != new_hold_data.external_id

    conn_old = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id=f"eb-old-{takeover_path}",
        institution_name="Bank",
        credentials={"session_id_enc": "old"},
        status="active" if takeover_path == "delete_primary" else "expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_new = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id=f"eb-new-{takeover_path}",
        institution_name="Bank",
        credentials={"session_id_enc": "new"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_old, conn_new])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_old.id,
        external_id=old_uid,
        name="Joint EUR",
        type="checking",
        balance=Decimal("200.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    link_old = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc.id,
        connection_id=conn_old.id,
        external_id=old_uid,
        is_primary_feed=True,
        status="active",
    )
    link_new = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc.id,
        connection_id=conn_new.id,
        external_id=new_uid,
        is_primary_feed=False,
        status="pending" if takeover_path == "resolve_link" else "active",
    )
    stored_hold = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id=old_hold_data.external_id,
        source_connection_id=conn_old.id,
        description="CAFE JOINT",
        original_description="CAFE JOINT",
        amount=Decimal("12.50"),
        currency="EUR",
        date=date(2026, 10, 10),
        type="debit",
        source="sync",
        status="pending",
        raw_data=raw_hold,
        notes="keep this hold note",
    )
    session.add_all([link_old, link_new, stored_hold])
    await session.commit()
    acc_id = acc.id
    hold_id = stored_hold.id
    link_new_id = link_new.id

    if takeover_path == "delete_primary":
        await connection_service.unlink_connection(session, conn_old.id, ws_id)
        await session.commit()
    elif takeover_path == "resolve_link":
        await connection_service.resolve_account_link(
            session, ws_id, conn_new.id, link_new_id, "confirm"
        )

    # Sync the promoted Enable Banking feed returning the same €12.50 hold under new_uid.
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"session_id_enc": "new"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id=new_uid,
                name="Joint EUR",
                type="checking",
                balance=Decimal("200.00"),
                currency="EUR",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(return_value=[new_hold_data])
    mock_provider.get_bills = AsyncMock(return_value=[])
    mock_provider.rereads_by_date = False
    mock_provider.rate_limited_account_ids = set()
    mock_provider.rate_limit_retry_after = None
    mock_provider.presence_required_account_ids = set()
    mock_provider.action_required_warnings = []

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), p1, p2, p3:
        await connection_service.sync_connection(session, conn_new.id, ws_id, uid)

    session.expunge_all()
    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txns) == 1
    assert txns[0].id == hold_id
    assert txns[0].external_id == new_hold_data.external_id
    assert txns[0].notes == "keep this hold note"


@pytest.mark.asyncio
async def test_cross_feed_reused_transaction_external_id_does_not_overwrite_or_drop_debit(
    session: AsyncSession, test_user, test_workspace
):
    """Transaction external IDs are feed-scoped: after a promoted plugin feed
    shares an account with an outgoing feed, a distinct debit reusing an old
    external_id must be inserted rather than overwriting or skipping the old
    row, while the genuinely matching transaction still deduplicates via
    cross-feed reconciliation."""
    ws_id = test_workspace.id
    uid = test_user.id

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="plugin:acme/feed-a",
        external_id="feed-a-1",
        institution_name="Bank",
        credentials={"k": "a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="plugin:other/feed-b",
        external_id="feed-b-1",
        institution_name="Bank",
        credentials={"k": "b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_a.id,
        external_id="acc-a",
        name="Joint Checking",
        type="checking",
        balance=Decimal("1000.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc.id,
                connection_id=conn_a.id,
                external_id="acc-a",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc.id,
                connection_id=conn_b.id,
                external_id="acc-b",
                is_primary_feed=False,
                status="active",
            ),
        ]
    )
    # Feed A wrote tx-1 ($10 Coffee) and historical tx-9 ($30 Book).
    tx_coffee = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="tx-1",
        source_connection_id=conn_a.id,
        description="CORNER COFFEE",
        original_description="CORNER COFFEE",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 10, 12),
        type="debit",
        source="sync",
        status="posted",
        notes="coffee note",
    )
    tx_hist = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=acc.id,
        external_id="tx-9",
        source_connection_id=conn_a.id,
        description="OLD BOOKSTORE",
        original_description="OLD BOOKSTORE",
        amount=Decimal("30.00"),
        currency="USD",
        date=date(2026, 6, 1),
        type="debit",
        source="sync",
        status="posted",
    )
    session.add_all([tx_coffee, tx_hist])
    await session.commit()
    acc_id = acc.id
    coffee_id = tx_coffee.id
    hist_id = tx_hist.id

    # Feed B takes over and emits:
    # - tx-1 = $500 Rent (DIFFERENT debit reusing Feed A's ID "tx-1")
    # - tx-2 = $10 Coffee (SAME debit as Feed A's "tx-1" under Feed B's ID "tx-2")
    mock_provider = AsyncMock()
    mock_provider.refresh_credentials = AsyncMock(return_value={"k": "b"})
    mock_provider.get_institution_logo = AsyncMock(return_value=None)
    mock_provider.get_holdings = AsyncMock(return_value=None)
    mock_provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-b",
                name="Joint Checking",
                type="checking",
                balance=Decimal("490.00"),
                currency="USD",
            )
        ]
    )
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="tx-1",
                description="MONTHLY RENT",
                amount=Decimal("500.00"),
                currency="USD",
                date=date(2026, 10, 13),
                type="debit",
                status="posted",
            ),
            TransactionData(
                external_id="tx-2",
                description="CORNER COFFEE",
                amount=Decimal("10.00"),
                currency="USD",
                date=date(2026, 10, 12),
                type="debit",
                status="posted",
            ),
        ]
    )
    mock_provider.get_bills = AsyncMock(return_value=[])
    p1, p2, p3 = _patch_sync_helpers()
    with p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, ws_id, uid, provider=mock_provider
        )

    session.expunge_all()
    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txns) == 3
    by_desc = {tx.description: tx for tx in txns}
    assert by_desc["CORNER COFFEE"].id == coffee_id
    assert by_desc["CORNER COFFEE"].external_id == "tx-2"
    assert by_desc["CORNER COFFEE"].source_connection_id == conn_b.id
    assert by_desc["CORNER COFFEE"].notes == "coffee note"
    assert by_desc["MONTHLY RENT"].external_id == "tx-1"
    assert by_desc["MONTHLY RENT"].amount == Decimal("500.00")
    assert by_desc["MONTHLY RENT"].source_connection_id == conn_b.id
    assert by_desc["OLD BOOKSTORE"].id == hist_id

    # Next regular sync (failover dedup already cleared): Feed B emits a new
    # debit with external_id="tx-9" (reusing Feed A's historical ID) -> inserted!
    mock_provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="tx-1",
                description="MONTHLY RENT",
                amount=Decimal("500.00"),
                currency="USD",
                date=date(2026, 10, 13),
                type="debit",
                status="posted",
            ),
            TransactionData(
                external_id="tx-9",
                description="ELECTRIC UTILITY",
                amount=Decimal("75.00"),
                currency="USD",
                date=date(2026, 10, 15),
                type="debit",
                status="posted",
            ),
        ]
    )
    p1, p2, p3 = _patch_sync_helpers()
    with p1, p2, p3:
        await connection_service.sync_connection(
            session, conn_b.id, ws_id, uid, provider=mock_provider
        )

    session.expunge_all()
    txns_after = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == acc_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txns_after) == 4
    by_desc_after = {tx.description: tx for tx in txns_after}
    assert by_desc_after["OLD BOOKSTORE"].id == hist_id
    assert by_desc_after["OLD BOOKSTORE"].amount == Decimal("30.00")
    assert by_desc_after["ELECTRIC UTILITY"].external_id == "tx-9"
    assert by_desc_after["ELECTRIC UTILITY"].amount == Decimal("75.00")
    assert by_desc_after["ELECTRIC UTILITY"].source_connection_id == conn_b.id


@pytest.mark.asyncio
async def test_removing_primary_pluggy_feed_keeps_known_compe_on_same_provider_fallback(
    session: AsyncSession, test_user, test_workspace
):
    """When removing an outgoing Pluggy primary feed that knows COMPE `348`
    and promoting a surviving Pluggy feed without COMPE, the known COMPE tag
    must be preserved on both the account and surviving link so a later COMPE
    `102` feed cannot auto-link."""
    ws_id = test_workspace.id
    uid = test_user.id

    fp_348 = hash_account_identifier(
        "pluggy", "0001-123456-7", institution="connector:201", sub_institution="348"
    )
    fp_unspec = hash_account_identifier(
        "pluggy", "0001-123456-7", institution="connector:201"
    )
    fp_102 = hash_account_identifier(
        "pluggy", "0001-123456-7", institution="connector:201", sub_institution="102"
    )
    assert fp_348 is not None and fp_unspec is not None and fp_102 is not None

    conn_348 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-348",
        institution_name="Connector",
        credentials={"item_id": "348"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_unspec = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-unspec",
        institution_name="Connector",
        credentials={"item_id": "unspec"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_102 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-102",
        institution_name="Connector",
        credentials={"item_id": "102"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_348, conn_unspec, conn_102])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_348.id,
        external_id="acc-348",
        account_fingerprint=fp_348,
        name="Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()
    link_348 = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc.id,
        connection_id=conn_348.id,
        external_id="acc-348",
        account_fingerprint=fp_348,
        is_primary_feed=True,
        status="active",
    )
    link_unspec = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc.id,
        connection_id=conn_unspec.id,
        external_id="acc-unspec",
        account_fingerprint=fp_unspec,
        is_primary_feed=False,
        status="active",
    )
    session.add_all([link_348, link_unspec])
    await session.commit()
    acc_id = acc.id
    link_unspec_id = link_unspec.id

    await connection_service.unlink_connection(session, conn_348.id, ws_id)
    await session.commit()

    session.expunge_all()
    promoted_acc = await session.get(Account, acc_id)
    promoted_link = await session.get(AccountConnectionLink, link_unspec_id)
    assert promoted_acc is not None and promoted_link is not None
    assert promoted_acc.connection_id == conn_unspec.id
    assert promoted_acc.account_fingerprint == fp_348
    assert promoted_link.account_fingerprint == fp_348

    # A later Pluggy feed for COMPE 102 must NOT auto-link to this account.
    mock_102 = AsyncMock()
    mock_102.refresh_credentials = AsyncMock(return_value={"item_id": "102"})
    mock_102.get_institution_logo = AsyncMock(return_value=None)
    mock_102.get_holdings = AsyncMock(return_value=None)
    mock_102.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-102",
                name="Checking",
                type="checking",
                balance=Decimal("200.00"),
                currency="BRL",
                account_fingerprint=fp_102,
            )
        ]
    )
    mock_102.get_transactions = AsyncMock(return_value=[])
    mock_102.get_bills = AsyncMock(return_value=[])
    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_102), p1, p2, p3:
        await connection_service.sync_connection(session, conn_102.id, ws_id, uid)

    session.expunge_all()
    all_accs = (
        await session.execute(select(Account).where(Account.workspace_id == ws_id))
    ).scalars().all()
    assert len(all_accs) == 2


@pytest.mark.asyncio
async def test_cross_feed_same_id_pending_posted_different_currency_keeps_both_rows(
    session: AsyncSession, test_user: User, test_workspace
):
    """Path 2 pending↔posted twin matching must require matching currency:
    when Feed A holds a pending USD 10.00 debit and Feed B reports a posted
    EUR 10.00 debit with the same external_id, date, amount, and description,
    both rows stay separate while a same-currency USD twin still settles."""
    ws_id = test_workspace.id
    uid = test_user.id

    fp = hash_account_identifier("pluggy", "555566667777", institution="connector:201")
    assert fp is not None

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-curr-a",
        institution_name="MultiBank",
        credentials={"item_id": "curr-a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-curr-b",
        institution_name="MultiBank",
        credentials={"item_id": "curr-b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_a.id,
        external_id="acc-curr-a",
        account_fingerprint=fp,
        name="Multi-Currency Card",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(joint)
    await session.flush()

    pending_diff_curr = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="shared-id-1",
        source_connection_id=conn_a.id,
        description="ACME STORE",
        original_description="ACME STORE",
        amount=Decimal("10.00"),
        currency="USD",
        date=date(2026, 10, 12),
        type="debit",
        source="sync",
        status="pending",
    )
    pending_same_curr = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="shared-id-2",
        source_connection_id=conn_a.id,
        description="CORNER BAKERY",
        original_description="CORNER BAKERY",
        amount=Decimal("15.00"),
        currency="USD",
        date=date(2026, 10, 12),
        type="debit",
        source="sync",
        status="pending",
    )
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=joint.id,
                connection_id=conn_a.id,
                external_id="acc-curr-a",
                account_fingerprint=fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=joint.id,
                connection_id=conn_b.id,
                external_id="acc-curr-b",
                account_fingerprint=fp,
                is_primary_feed=False,
                status="active",
            ),
            pending_diff_curr,
            pending_same_curr,
        ]
    )
    await session.commit()
    joint_id = joint.id
    pending_diff_id = pending_diff_curr.id
    pending_same_id = pending_same_curr.id

    mock_b = AsyncMock()
    mock_b.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_b.get_institution_logo = AsyncMock(return_value=None)
    mock_b.get_holdings = AsyncMock(return_value=None)
    mock_b.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-curr-b",
                account_fingerprint=fp,
                name="Multi-Currency Card",
                type="checking",
                balance=Decimal("75.00"),
                currency="USD",
            )
        ]
    )
    mock_b.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id="shared-id-1",
                description="ACME STORE",
                amount=Decimal("10.00"),
                currency="EUR",
                date=date(2026, 10, 12),
                type="debit",
                status="posted",
            ),
            TransactionData(
                external_id="shared-id-2",
                description="CORNER BAKERY",
                amount=Decimal("15.00"),
                currency="USD",
                date=date(2026, 10, 12),
                type="debit",
                status="posted",
            ),
        ]
    )
    mock_b.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_b), p1, p2, p3:
        await connection_service.sync_connection(session, conn_b.id, ws_id, uid)

    session.expunge_all()
    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert len(txns) == 3

    acme_rows = [tx for tx in txns if tx.description == "ACME STORE"]
    assert len(acme_rows) == 2
    acme_by_curr = {tx.currency: tx for tx in acme_rows}
    assert acme_by_curr["USD"].id == pending_diff_id
    assert acme_by_curr["USD"].status == "pending"
    assert acme_by_curr["USD"].source_connection_id == conn_a.id
    assert acme_by_curr["EUR"].id != pending_diff_id
    assert acme_by_curr["EUR"].status == "posted"
    assert acme_by_curr["EUR"].source_connection_id == conn_b.id

    bakery_rows = [tx for tx in txns if tx.description == "CORNER BAKERY"]
    assert len(bakery_rows) == 1
    assert bakery_rows[0].id == pending_same_id
    assert bakery_rows[0].status == "posted"
    assert bakery_rows[0].source_connection_id == conn_b.id


@pytest.mark.asyncio
async def test_failover_booked_rekey_reuses_component_assignment_and_invalidates_on_outside_match(
    session: AsyncSession, test_user: User, test_workspace
):
    """Path 4b booked-rekey matching must solve a connected component once and
    consume cached pairs across remaining batch rows, while invalidating the
    cache and failing closed if an outside path (e.g. Path 1 installment match)
    claims an item mid-component."""
    ws_id = test_workspace.id
    uid = test_user.id

    fp = hash_account_identifier("pluggy", "444455556666", institution="connector:201")
    assert fp is not None

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-batch-a",
        institution_name="TransitBank",
        credentials={"item_id": "batch-a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-batch-b",
        institution_name="TransitBank",
        credentials={"item_id": "batch-b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    joint = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_a.id,
        external_id="acc-batch-a",
        account_fingerprint=fp,
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="USD",
    )
    session.add(joint)
    await session.flush()

    batch_size = 25
    base_time = datetime(2026, 10, 12, 8, 0, tzinfo=timezone.utc)
    stored_rides = [
        Transaction(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            account_id=joint.id,
            external_id=f"a-ride-{idx}",
            source_connection_id=conn_a.id,
            description="SUBWAY RIDE",
            original_description="SUBWAY RIDE",
            amount=Decimal("2.75"),
            currency="USD",
            date=date(2026, 10, 12),
            type="debit",
            source="sync",
            status="posted",
            notes=f"ride-{idx}",
            created_at=base_time + timedelta(minutes=idx),
        )
        for idx in range(batch_size)
    ]

    # Second group: 3 stored "CAFE CENTRAL" rows + 1 separate installment row.
    # Incoming has 3 "CAFE CENTRAL" rows where the 2nd carries the installment
    # fingerprint, so item 1 solves the 3x3 component, item 2 matches Path 1
    # (invalidating the cached 3x3 component), and item 3 must re-solve 1 vs 2
    # and fail closed instead of picking an arbitrary remaining stored cafe row.
    cafe_1 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="a-cafe-1",
        source_connection_id=conn_a.id,
        description="CAFE CENTRAL",
        original_description="CAFE CENTRAL",
        amount=Decimal("9.00"),
        currency="USD",
        date=date(2026, 10, 13),
        type="debit",
        source="sync",
        status="posted",
        created_at=base_time,
    )
    cafe_2 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="a-cafe-2",
        source_connection_id=conn_a.id,
        description="CAFE CENTRAL",
        original_description="CAFE CENTRAL",
        amount=Decimal("9.00"),
        currency="USD",
        date=date(2026, 10, 13),
        type="debit",
        source="sync",
        status="posted",
        created_at=base_time + timedelta(minutes=1),
    )
    cafe_3 = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="a-cafe-3",
        source_connection_id=conn_a.id,
        description="CAFE CENTRAL",
        original_description="CAFE CENTRAL",
        amount=Decimal("9.00"),
        currency="USD",
        date=date(2026, 10, 13),
        type="debit",
        source="sync",
        status="posted",
        created_at=base_time + timedelta(minutes=2),
    )
    inst_stored = Transaction(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        account_id=joint.id,
        external_id="a-inst-1",
        source_connection_id=conn_a.id,
        description="INSTALLMENT PLAN",
        original_description="INSTALLMENT PLAN",
        amount=Decimal("9.00"),
        currency="USD",
        date=date(2026, 10, 13),
        type="debit",
        source="sync",
        status="posted",
        installment_purchase_date=date(2026, 10, 1),
        installment_number=1,
        total_installments=3,
        created_at=base_time + timedelta(minutes=3),
    )
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=joint.id,
                connection_id=conn_a.id,
                external_id="acc-batch-a",
                account_fingerprint=fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=joint.id,
                connection_id=conn_b.id,
                external_id="acc-batch-b",
                account_fingerprint=fp,
                is_primary_feed=False,
                status="active",
            ),
            *stored_rides,
            cafe_1,
            cafe_2,
            cafe_3,
            inst_stored,
        ]
    )
    await session.commit()
    joint_id = joint.id
    stored_ride_ids = [tx.id for tx in stored_rides]
    cafe_1_id = cafe_1.id
    inst_stored_id = inst_stored.id

    incoming_txns = [
        TransactionData(
            external_id=f"b-ride-{idx}",
            description="SUBWAY RIDE",
            amount=Decimal("2.75"),
            currency="USD",
            date=date(2026, 10, 12),
            type="debit",
            status="posted",
        )
        for idx in range(batch_size)
    ] + [
        TransactionData(
            external_id="b-cafe-1",
            description="CAFE CENTRAL",
            amount=Decimal("9.00"),
            currency="USD",
            date=date(2026, 10, 13),
            type="debit",
            status="posted",
        ),
        TransactionData(
            external_id="b-cafe-2",
            description="CAFE CENTRAL",
            amount=Decimal("9.00"),
            currency="USD",
            date=date(2026, 10, 13),
            type="debit",
            status="posted",
            installment_purchase_date=date(2026, 10, 1),
            installment_number=1,
            total_installments=3,
        ),
        TransactionData(
            external_id="b-cafe-3",
            description="CAFE CENTRAL",
            amount=Decimal("9.00"),
            currency="USD",
            date=date(2026, 10, 13),
            type="debit",
            status="posted",
        ),
    ]

    mock_b = AsyncMock()
    mock_b.refresh_credentials = AsyncMock(return_value=conn_b.credentials)
    mock_b.get_institution_logo = AsyncMock(return_value=None)
    mock_b.get_holdings = AsyncMock(return_value=None)
    mock_b.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-batch-b",
                account_fingerprint=fp,
                name="Joint Checking",
                type="checking",
                balance=Decimal("400.00"),
                currency="USD",
            )
        ]
    )
    mock_b.get_transactions = AsyncMock(return_value=incoming_txns)
    mock_b.get_bills = AsyncMock(return_value=[])

    resolve_calls = 0
    matching_calls = 0
    orig_resolve = connection_service._resolve_booked_rekey_component
    orig_matching = connection_service._min_cost_perfect_matching

    async def counting_resolve(*args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return await orig_resolve(*args, **kwargs)

    def counting_matching(*args, **kwargs):
        nonlocal matching_calls
        matching_calls += 1
        return orig_matching(*args, **kwargs)

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch("app.services.connection_service.get_provider", return_value=mock_b),
        patch(
            "app.services.connection_service._resolve_booked_rekey_component",
            side_effect=counting_resolve,
        ),
        patch(
            "app.services.connection_service._min_cost_perfect_matching",
            side_effect=counting_matching,
        ),
        p1,
        p2,
        p3,
    ):
        await connection_service.sync_connection(session, conn_b.id, ws_id, uid)

    # 1 solve for the 25-row SUBWAY RIDE component + 2 calls for CAFE CENTRAL
    # (initial 3x3 solve for b-cafe-1, then 1 re-check for b-cafe-3 after b-cafe-2
    # matched Path 1 and invalidated the cache).
    assert resolve_calls == 3
    # 1 matching call for the 25-row ride component + 1 for the initial 3x3 cafe
    # component (the 1-vs-2 cafe re-check fails closed before matching).
    assert matching_calls == 2

    session.expunge_all()
    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    ride_rows = [tx for tx in txns if tx.description == "SUBWAY RIDE"]
    assert len(ride_rows) == batch_size
    ride_by_id = {tx.id: tx for tx in ride_rows}
    assert set(ride_by_id) == set(stored_ride_ids)
    for idx, rid in enumerate(stored_ride_ids):
        assert ride_by_id[rid].external_id == f"b-ride-{idx}"
        assert ride_by_id[rid].source_connection_id == conn_b.id
        assert ride_by_id[rid].notes == f"ride-{idx}"

    # b-cafe-1 adopted cafe_1, b-cafe-2 adopted inst_stored via Path 1 (taking
    # incoming description "CAFE CENTRAL"), and b-cafe-3 failed closed (inserted
    # separately alongside unclaimed cafe_2 & cafe_3).
    cafe_rows = [tx for tx in txns if tx.description == "CAFE CENTRAL"]
    assert len(cafe_rows) == 5
    cafe_by_ext = {tx.external_id: tx for tx in cafe_rows}
    assert cafe_by_ext["b-cafe-1"].id == cafe_1_id
    assert cafe_by_ext["b-cafe-2"].id == inst_stored_id
    assert "a-cafe-2" in cafe_by_ext and "a-cafe-3" in cafe_by_ext
    assert "b-cafe-3" in cafe_by_ext
    inst_row = await session.get(Transaction, inst_stored_id)
    assert inst_row is not None and inst_row.external_id == "b-cafe-2"


@pytest.mark.asyncio
async def test_plugin_takeover_under_covered_window_defers_checkpoint_and_requests_full_history(
    session: AsyncSession, test_user: User, test_workspace
):
    """A plugin secondary takeover must request full history when the primary is
    unhealthy, and if an incremental payload arrives anyway (e.g. primary failed
    mid-sync), sync_connection must not checkpoint active_link.last_synced_at or
    clear failover_dedup_accounts until a full-history payload arrives."""
    from types import SimpleNamespace

    from app.models.plugin_connection import PluginConnection
    from app.plugins import connections as plugin_connections
    from app.providers.base import hash_plugin_account_fingerprint

    ws_id = test_workspace.id
    uid = test_user.id
    plugin_provider = "plugin:acme/bank"
    raw_plugin_fp = "b2" * 32
    inst_id = "inst-acme"
    wrapped_fp = hash_plugin_account_fingerprint(
        plugin_provider, raw_plugin_fp, institution=inst_id
    )
    assert wrapped_fp is not None

    day_29 = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider=plugin_provider,
        external_id="pl-conn-a",
        institution_name="Acme",
        credentials={},
        status="active",
        last_sync_at=day_29,
        created_at=day_29,
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider=plugin_provider,
        external_id="pl-conn-b",
        institution_name="Acme",
        credentials={},
        status="active",
        last_sync_at=day_29,
        created_at=day_29,
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    plugin_conn_b = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        plugin_id="acme/bank",
        integration="bank",
        name="Partner Acme",
        status="active",
        bank_connection_id=conn_b.id,
        last_sync_at=day_29,
    )
    session.add(plugin_conn_b)

    joint = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_a.id,
        external_id="pl-acc-a",
        account_fingerprint=wrapped_fp,
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="USD",
    )
    session.add(joint)
    await session.flush()

    link_a = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=joint.id,
        connection_id=conn_a.id,
        external_id="pl-acc-a",
        account_fingerprint=wrapped_fp,
        is_primary_feed=True,
        status="active",
        last_synced_at=day_29,
    )
    link_b = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=joint.id,
        connection_id=conn_b.id,
        external_id="pl-acc-b",
        account_fingerprint=wrapped_fp,
        is_primary_feed=False,
        status="active",
        last_synced_at=None,
    )
    session.add_all([link_a, link_b])
    await session.commit()
    joint_id = joint.id
    link_b_id = link_b.id

    # While primary conn_a is healthy, _since requests an incremental window.
    assert await plugin_connections._since(session, plugin_conn_b) == "2026-10-15"

    # Pre-promotion case: when the primary is already unhealthy before any
    # promotion or failover marker exists, _since must request full history.
    conn_a.status = "error"
    await session.commit()
    assert await plugin_connections._since(session, plugin_conn_b) is None
    conn_a.status = "active"
    await session.commit()
    assert await plugin_connections._since(session, plugin_conn_b) == "2026-10-15"

    # Run through `plugin_connections.sync`: `_since` passes "2026-10-15" to the
    # plugin, and while the plugin call is in flight `conn_a` becomes unhealthy.
    # Because `plugin_connections.sync` forwards `requested_since=2026-10-15` to
    # `PluginPayloadProvider`, `sync_connection` promotes `link_b` WITHOUT
    # checkpointing `last_synced_at` or clearing `failover_dedup_account_ids`.
    fake_record = SimpleNamespace(commit="deadbeef")
    fake_manifest = SimpleNamespace(
        id="acme/bank",
        network=[],
        contributes=SimpleNamespace(
            integrations=[
                SimpleNamespace(
                    key="bank",
                    provides=["accounts", "transactions"],
                    complete_feed=False,
                    cursor_keys=None,
                )
            ]
        ),
    )

    incremental_reply = {
        "data": {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "pl-acc-b",
                    "name": "Joint Checking",
                    "type": "checking",
                    "currency": "USD",
                    "balance": "480.00",
                    "institution_external_id": inst_id,
                    "institution_name": "Acme",
                    "account_fingerprint": raw_plugin_fp,
                    "transactions": [
                        {
                            "external_id": "pl-b-day20",
                            "date": "2026-10-20",
                            "amount": "20.00",
                            "type": "debit",
                            "currency": "USD",
                            "description": "DAY TWENTY GROCERY",
                            "status": "posted",
                        }
                    ],
                }
            ],
        }
    }
    full_reply = {
        "data": {
            "contract": 1,
            "accounts": [
                {
                    "external_id": "pl-acc-b",
                    "name": "Joint Checking",
                    "type": "checking",
                    "currency": "USD",
                    "balance": "430.00",
                    "institution_external_id": inst_id,
                    "institution_name": "Acme",
                    "account_fingerprint": raw_plugin_fp,
                    "transactions": [
                        {
                            "external_id": "pl-b-day05",
                            "date": "2026-10-05",
                            "amount": "50.00",
                            "type": "debit",
                            "currency": "USD",
                            "description": "DAY FIVE ELECTRIC",
                            "status": "posted",
                        },
                        {
                            "external_id": "pl-b-day20",
                            "date": "2026-10-20",
                            "amount": "20.00",
                            "type": "debit",
                            "currency": "USD",
                            "description": "DAY TWENTY GROCERY",
                            "status": "posted",
                        },
                    ],
                }
            ],
        }
    }

    seen_since: list[str | None] = []
    conn_a_id = conn_a.id

    async def fake_plugin_call(sess, conn, method, params, rec):
        assert method == "sync"
        seen_since.append(params.get("since"))
        if len(seen_since) == 1:
            primary = await sess.get(BankConnection, conn_a_id)
            assert primary is not None
            primary.status = "error"
            await sess.commit()
            return incremental_reply, {}
        return full_reply, {}

    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch.object(
            plugin_connections,
            "_installed",
            new=AsyncMock(return_value=(fake_record, fake_manifest)),
        ),
        patch.object(plugin_connections, "_call", side_effect=fake_plugin_call),
        patch.object(plugin_connections.logos, "urls", new=AsyncMock(return_value={})),
        p1,
        p2,
        p3,
    ):
        await plugin_connections.sync(session, plugin_conn_b)

    assert seen_since == ["2026-10-15"]
    session.expunge_all()
    link_b_after_inc = await session.get(AccountConnectionLink, link_b_id)
    conn_b_after_inc = await session.get(BankConnection, conn_b.id)
    plugin_conn_b_ref = await session.get(PluginConnection, plugin_conn_b.id)
    assert link_b_after_inc is not None and conn_b_after_inc is not None
    assert plugin_conn_b_ref is not None
    assert link_b_after_inc.is_primary_feed is True
    assert link_b_after_inc.last_synced_at is None
    assert str(joint_id) in (conn_b_after_inc.settings or {}).get(
        connection_service.FAILOVER_DEDUP_ACCOUNTS_KEY, []
    )
    # Unambiguous debit from the incremental window must already be stored
    # before the full-history retry runs.
    tx_after_inc = (
        await session.scalars(
            select(Transaction.external_id).where(
                Transaction.account_id == joint_id,
                Transaction.source == "sync",
            )
        )
    ).all()
    assert "pl-b-day20" in tx_after_inc
    # Next plugin sync still asks for full history (since=None).
    assert await plugin_connections._since(session, plugin_conn_b_ref) is None

    # Next sync delivers full history (since=None) including day 5.
    p1, p2, p3 = _patch_sync_helpers()
    with (
        patch.object(
            plugin_connections,
            "_installed",
            new=AsyncMock(return_value=(fake_record, fake_manifest)),
        ),
        patch.object(plugin_connections, "_call", side_effect=fake_plugin_call),
        patch.object(plugin_connections.logos, "urls", new=AsyncMock(return_value={})),
        p1,
        p2,
        p3,
    ):
        await plugin_connections.sync(session, plugin_conn_b_ref)

    assert seen_since == ["2026-10-15", None]
    session.expunge_all()
    link_b_after_full = await session.get(AccountConnectionLink, link_b_id)
    conn_b_after_full = await session.get(BankConnection, conn_b.id)
    plugin_conn_b_full = await session.get(PluginConnection, plugin_conn_b.id)
    assert link_b_after_full is not None and conn_b_after_full is not None
    assert plugin_conn_b_full is not None
    assert link_b_after_full.last_synced_at is not None
    assert not (conn_b_after_full.settings or {}).get(
        connection_service.FAILOVER_DEDUP_ACCOUNTS_KEY
    )
    assert await plugin_connections._since(session, plugin_conn_b_full) is not None

    txns = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == joint_id,
                Transaction.source == "sync",
            )
        )
    ).scalars().all()
    assert {tx.external_id for tx in txns} == {"pl-b-day05", "pl-b-day20"}


@pytest.mark.asyncio
async def test_plugin_since_ignores_failover_marker_of_a_closed_account(
    session: AsyncSession, test_user: User, test_workspace
):
    """A promoted account closed before its first complete import keeps its
    failover marker (sync skips closed accounts, so nothing clears it). The
    marker must not hold the connection's other open accounts on full history
    forever; it still asks for full history once the account is reopened."""
    from app.models.plugin_connection import PluginConnection
    from app.plugins import connections as plugin_connections
    from app.services.connection_service import FAILOVER_DEDUP_ACCOUNTS_KEY

    ws_id = test_workspace.id
    uid = test_user.id
    day_29 = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="plugin:acme/bank",
        external_id="pl-conn",
        institution_name="Acme",
        credentials={},
        status="active",
        last_sync_at=day_29,
        created_at=day_29,
    )
    session.add(conn)
    await session.flush()
    plugin_conn = PluginConnection(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        plugin_id="acme/bank",
        integration="bank",
        name="Acme",
        status="active",
        bank_connection_id=conn.id,
        last_sync_at=day_29,
    )
    open_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id="pl-open",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    closed_acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn.id,
        external_id="pl-closed",
        name="Joint Savings",
        type="savings",
        balance=Decimal("0.00"),
        currency="USD",
        is_closed=True,
    )
    session.add_all([plugin_conn, open_acc, closed_acc])
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=open_acc.id,
                connection_id=conn.id,
                external_id="pl-open",
                is_primary_feed=True,
                status="active",
                last_synced_at=day_29,
            ),
            # Promoted, then closed before its first complete import.
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=closed_acc.id,
                connection_id=conn.id,
                external_id="pl-closed",
                is_primary_feed=True,
                status="active",
                last_synced_at=None,
            ),
        ]
    )
    conn.settings = {FAILOVER_DEDUP_ACCOUNTS_KEY: [str(closed_acc.id)]}
    await session.commit()

    assert await plugin_connections._since(session, plugin_conn) == "2026-10-15"

    # Reopening the account brings back the full-history backfill it still owes.
    closed_acc.is_closed = False
    await session.commit()
    assert await plugin_connections._since(session, plugin_conn) is None


@pytest.mark.asyncio
async def test_removing_primary_pluggy_feed_keeps_known_compe_after_key_rotation(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """After SECRET_KEY rotation (K1 -> K2 with K1 in fallbacks), removing an
    outgoing Pluggy primary that carries COMPE `348` under K1 and promoting a
    secondary link that holds an untagged K2 digest must preserve K1 COMPE `348`
    on both the account and surviving link so a later COMPE `102` feed conflicts
    and never auto-links."""
    from app.core.config import get_settings
    from app.providers.base import hash_account_identifier_with_fallbacks

    ws_id = test_workspace.id
    uid = test_user.id

    monkeypatch.setenv("SECRET_KEY", "compe-rot-old-k1")
    monkeypatch.delenv("SECRET_KEY_FALLBACKS", raising=False)
    get_settings.cache_clear()
    try:
        fp_348_k1 = hash_account_identifier(
            "pluggy",
            "0001-987654-3",
            institution="connector:201",
            sub_institution="348",
        )
        assert fp_348_k1 is not None
    finally:
        get_settings.cache_clear()

    monkeypatch.setenv("SECRET_KEY", "compe-rot-new-k2")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        settings._secret_key_fallbacks = (
            "compe-rot-old-k1",
            *settings._secret_key_fallbacks,
        )
        fp_unspec_k2, _ = hash_account_identifier_with_fallbacks(
            "pluggy",
            "0001-987654-3",
            institution="connector:201",
        )
        fp_102_k2, fp_102_fbs = hash_account_identifier_with_fallbacks(
            "pluggy",
            "0001-987654-3",
            institution="connector:201",
            sub_institution="102",
        )
        assert fp_unspec_k2 is not None and fp_102_k2 is not None

        conn_348 = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider="pluggy",
            external_id="pluggy-rot-348",
            institution_name="Connector",
            credentials={"item_id": "rot-348"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn_unspec = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider="pluggy",
            external_id="pluggy-rot-unspec",
            institution_name="Connector",
            credentials={"item_id": "rot-unspec"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        conn_102 = BankConnection(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            provider="pluggy",
            external_id="pluggy-rot-102",
            institution_name="Connector",
            credentials={"item_id": "rot-102"},
            status="active",
            created_at=datetime.now(timezone.utc),
        )
        session.add_all([conn_348, conn_unspec, conn_102])
        await session.flush()

        acc = Account(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            connection_id=conn_348.id,
            external_id="acc-rot-348",
            account_fingerprint=fp_348_k1,
            name="Checking",
            type="checking",
            balance=Decimal("500.00"),
            currency="BRL",
        )
        session.add(acc)
        await session.flush()

        link_348 = AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn_348.id,
            external_id="acc-rot-348",
            account_fingerprint=fp_348_k1,
            is_primary_feed=True,
            status="active",
        )
        link_unspec = AccountConnectionLink(
            workspace_id=ws_id,
            account_id=acc.id,
            connection_id=conn_unspec.id,
            external_id="acc-rot-unspec",
            account_fingerprint=fp_unspec_k2,
            is_primary_feed=False,
            status="active",
        )
        session.add_all([link_348, link_unspec])
        await session.commit()
        acc_id = acc.id
        link_unspec_id = link_unspec.id

        await connection_service.unlink_connection(session, conn_348.id, ws_id)
        await session.commit()

        session.expunge_all()
        promoted_acc = await session.get(Account, acc_id)
        promoted_link = await session.get(AccountConnectionLink, link_unspec_id)
        assert promoted_acc is not None and promoted_link is not None
        assert promoted_acc.connection_id == conn_unspec.id
        assert promoted_acc.account_fingerprint == fp_348_k1
        assert promoted_link.account_fingerprint == fp_348_k1

        # Later COMPE 102 feed under K2 (with K1 fallback) must NOT auto-link.
        mock_102 = AsyncMock()
        mock_102.refresh_credentials = AsyncMock(return_value={"item_id": "rot-102"})
        mock_102.get_institution_logo = AsyncMock(return_value=None)
        mock_102.get_holdings = AsyncMock(return_value=None)
        mock_102.get_accounts = AsyncMock(
            return_value=[
                AccountData(
                    external_id="acc-rot-102",
                    name="Checking",
                    type="checking",
                    balance=Decimal("200.00"),
                    currency="BRL",
                    account_fingerprint=fp_102_k2,
                    fallback_account_fingerprints=fp_102_fbs,
                )
            ]
        )
        mock_102.get_transactions = AsyncMock(return_value=[])
        mock_102.get_bills = AsyncMock(return_value=[])
        p1, p2, p3 = _patch_sync_helpers()
        with patch("app.services.connection_service.get_provider", return_value=mock_102), p1, p2, p3:
            await connection_service.sync_connection(session, conn_102.id, ws_id, uid)

        session.expunge_all()
        all_accs = (
            await session.execute(select(Account).where(Account.workspace_id == ws_id))
        ).scalars().all()
        assert len(all_accs) == 2
    finally:
        monkeypatch.delenv("SECRET_KEY", raising=False)
        monkeypatch.delenv("SECRET_KEY_FALLBACKS", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_cross_provider_secondary_feed_does_not_stamp_fingerprint_on_account(
    session: AsyncSession, test_user: User, test_workspace
):
    """When an Enable Banking primary account has no stored fingerprint, an
    active secondary feed from a different provider (e.g. Pluggy) must not
    copy its provider digest onto `Account.account_fingerprint`, so a later
    Enable Banking feed for the same account still matches instead of hitting a
    false `fingerprints_conflict`."""
    ws_id = test_workspace.id
    uid = test_user.id

    pluggy_fp = hash_account_identifier(
        "pluggy", "0001-123456-7", institution="connector:201"
    )
    eb_fp = hash_account_identifier(
        "enable_banking", "ES12004900015000004321", institution="santander:es"
    )
    assert pluggy_fp is not None and eb_fp is not None

    conn_eb_primary = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-primary-nofp",
        institution_name="Santander",
        credentials={"session_id": "s1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_pluggy_sec = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pluggy-sec-fp",
        institution_name="Santander",
        credentials={"item_id": "p1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_eb_second = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-second-fp",
        institution_name="Santander",
        credentials={"session_id": "s2"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_eb_primary, conn_pluggy_sec, conn_eb_second])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=conn_eb_primary.id,
        external_id="eb-acc-1",
        account_fingerprint=None,
        masked_number="4321",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()

    link_eb = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc.id,
        connection_id=conn_eb_primary.id,
        external_id="eb-acc-1",
        account_fingerprint=None,
        is_primary_feed=True,
        status="active",
    )
    link_pluggy = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc.id,
        connection_id=conn_pluggy_sec.id,
        external_id="pluggy-acc-1",
        account_fingerprint=pluggy_fp,
        is_primary_feed=False,
        status="active",
    )
    session.add_all([link_eb, link_pluggy])
    await session.commit()
    acc_id = acc.id

    # Secondary Pluggy sync refreshes the account (including fingerprint
    # rebinding): Account.account_fingerprint must remain None.
    mock_pluggy = AsyncMock()
    mock_pluggy.refresh_credentials = AsyncMock(return_value={"item_id": "p1"})
    mock_pluggy.get_institution_logo = AsyncMock(return_value=None)
    mock_pluggy.get_holdings = AsyncMock(return_value=None)
    mock_pluggy.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="pluggy-acc-1-rebound",
                name="Joint Checking",
                type="checking",
                balance=Decimal("510.00"),
                currency="EUR",
                masked_number="4321",
                account_fingerprint=pluggy_fp,
            )
        ]
    )
    mock_pluggy.get_transactions = AsyncMock(return_value=[])
    mock_pluggy.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_pluggy), p1, p2, p3:
        await connection_service.sync_connection(session, conn_pluggy_sec.id, ws_id, uid)

    session.expunge_all()
    acc_after_pluggy = await session.get(Account, acc_id)
    assert acc_after_pluggy is not None
    assert acc_after_pluggy.account_fingerprint is None

    # A second Enable Banking connection arriving with a real EB fingerprint
    # must match via Tier 3 (pending confirmation) rather than being blocked by
    # a false conflict against Pluggy's digest.
    eb_second_acc = AccountData(
        external_id="eb-acc-2",
        name="Joint Checking",
        type="checking",
        balance=Decimal("510.00"),
        currency="EUR",
        masked_number="4321",
        institution_name="Santander",
        account_fingerprint=eb_fp,
    )
    conn_eb_second_ref = await session.get(BankConnection, conn_eb_second.id)
    assert conn_eb_second_ref is not None
    matched = await connection_service._find_cross_connection_match(
        session, conn_eb_second_ref, eb_second_acc, set(), set()
    )
    assert matched is not None
    assert matched[0].id == acc_id
    assert matched[1] == "pending"


@pytest.mark.asyncio
async def test_promoting_different_provider_without_fingerprint_clears_outgoing_fingerprint(
    session: AsyncSession, test_user: User, test_workspace
):
    """Promoting a link from a different provider whose `account_fingerprint`
    is None must clear the outgoing primary provider's fingerprint across all
    three promotion paths (`resolve_account_link`, `_maybe_promote_secondary_link`,
    and primary removal), so a later feed from the new primary's provider never
    hits a false `fingerprints_conflict` against the stale provider digest."""
    ws_id = test_workspace.id
    uid = test_user.id

    eb_fp = hash_account_identifier(
        "enable_banking", "ES12004900015000007777", institution="santander:es"
    )
    pluggy_fp = hash_account_identifier(
        "pluggy", "0001-998877-6", institution="connector:201"
    )
    assert eb_fp is not None and pluggy_fp is not None

    # 1. `resolve_account_link(..., "confirm")` promoting a fingerprintless Pluggy link
    #    over an unhealthy Enable Banking primary clears the stale EB fingerprint.
    eb_1 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-clear-1",
        institution_name="Santander",
        credentials={"session_id": "s1"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    pl_1 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pl-clear-1",
        institution_name="Santander",
        credentials={"item_id": "p1"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    pl_1_second = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pl-clear-1b",
        institution_name="Santander",
        credentials={"item_id": "p1b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([eb_1, pl_1, pl_1_second])
    await session.flush()

    acc_1 = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=eb_1.id,
        external_id="eb-acc-clear-1",
        account_fingerprint=eb_fp,
        masked_number="7777",
        name="Joint Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="EUR",
    )
    session.add(acc_1)
    await session.flush()

    eb_1_link = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc_1.id,
        connection_id=eb_1.id,
        external_id="eb-acc-clear-1",
        account_fingerprint=eb_fp,
        is_primary_feed=True,
        status="active",
    )
    pl_1_pending = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc_1.id,
        connection_id=pl_1.id,
        external_id="pl-acc-clear-1",
        account_fingerprint=None,
        is_primary_feed=False,
        status="pending",
    )
    session.add_all([eb_1_link, pl_1_pending])
    await session.commit()
    acc_1_id = acc_1.id

    await connection_service.resolve_account_link(
        session, ws_id, pl_1.id, pl_1_pending.id, "confirm"
    )
    session.expunge_all()
    acc_1_after = await session.get(Account, acc_1_id)
    assert acc_1_after is not None
    assert acc_1_after.connection_id == pl_1.id
    assert acc_1_after.account_fingerprint is None

    # A later Pluggy feed with a real Pluggy fingerprint matches via Tier 3
    # instead of conflicting against the old Enable Banking digest.
    pl_1_second_ref = await session.get(BankConnection, pl_1_second.id)
    assert pl_1_second_ref is not None
    matched = await connection_service._find_cross_connection_match(
        session,
        pl_1_second_ref,
        AccountData(
            external_id="pl-acc-clear-1b",
            name="Joint Checking",
            type="checking",
            balance=Decimal("500.00"),
            currency="EUR",
            masked_number="7777",
            institution_name="Santander",
            account_fingerprint=pluggy_fp,
        ),
        set(),
        set(),
    )
    assert matched is not None
    assert matched[0].id == acc_1_id
    assert matched[1] == "pending"

    # 2. `_maybe_promote_secondary_link` promoting a fingerprintless Pluggy link
    #    over an unhealthy Enable Banking primary clears the stale EB fingerprint.
    eb_2 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-clear-2",
        institution_name="Santander",
        credentials={"session_id": "s2"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    pl_2 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pl-clear-2",
        institution_name="Santander",
        credentials={"item_id": "p2"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([eb_2, pl_2])
    await session.flush()

    acc_2 = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=eb_2.id,
        external_id="eb-acc-clear-2",
        account_fingerprint=eb_fp,
        masked_number="8888",
        name="Joint Savings",
        type="savings",
        balance=Decimal("300.00"),
        currency="EUR",
    )
    session.add(acc_2)
    await session.flush()

    eb_2_link = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc_2.id,
        connection_id=eb_2.id,
        external_id="eb-acc-clear-2",
        account_fingerprint=eb_fp,
        is_primary_feed=True,
        status="active",
    )
    pl_2_link = AccountConnectionLink(
        workspace_id=ws_id,
        account_id=acc_2.id,
        connection_id=pl_2.id,
        external_id="pl-acc-clear-2",
        account_fingerprint=None,
        is_primary_feed=False,
        status="active",
    )
    session.add_all([eb_2_link, pl_2_link])
    await session.commit()
    acc_2_id = acc_2.id

    promoted = await connection_service._maybe_promote_secondary_link(
        session,
        acc_2,
        pl_2_link,
        pl_2,
        AccountData(
            external_id="pl-acc-clear-2",
            name="Joint Savings",
            type="savings",
            balance=Decimal("300.00"),
            currency="EUR",
            account_fingerprint=None,
        ),
        uid,
    )
    await session.commit()
    assert promoted is True
    session.expunge_all()
    acc_2_after = await session.get(Account, acc_2_id)
    assert acc_2_after is not None
    assert acc_2_after.connection_id == pl_2.id
    assert acc_2_after.account_fingerprint is None

    # 3. Removing the outgoing Enable Banking primary clears the stale EB
    #    fingerprint when promoting a fingerprintless Pluggy fallback.
    eb_3 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-clear-3",
        institution_name="Santander",
        credentials={"session_id": "s3"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    pl_3 = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pl-clear-3",
        institution_name="Santander",
        credentials={"item_id": "p3"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([eb_3, pl_3])
    await session.flush()

    acc_3 = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=eb_3.id,
        external_id="eb-acc-clear-3",
        account_fingerprint=eb_fp,
        masked_number="9999",
        name="Joint Card",
        type="checking",
        balance=Decimal("200.00"),
        currency="EUR",
    )
    session.add(acc_3)
    await session.flush()

    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc_3.id,
                connection_id=eb_3.id,
                external_id="eb-acc-clear-3",
                account_fingerprint=eb_fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc_3.id,
                connection_id=pl_3.id,
                external_id="pl-acc-clear-3",
                account_fingerprint=None,
                is_primary_feed=False,
                status="active",
            ),
        ]
    )
    await session.commit()
    acc_3_id = acc_3.id

    await connection_service.unlink_connection(session, eb_3.id, ws_id)
    await session.commit()
    session.expunge_all()
    acc_3_after = await session.get(Account, acc_3_id)
    assert acc_3_after is not None
    assert acc_3_after.connection_id == pl_3.id
    assert acc_3_after.account_fingerprint is None


@pytest.mark.asyncio
async def test_oauth_takeover_by_different_provider_without_fingerprint_clears_outgoing_fingerprint(
    session: AsyncSession, test_user: User, test_workspace
):
    """An OAuth takeover by a different provider that supplies no fingerprint
    must not keep the outgoing primary provider's digest: a later feed from the
    new primary's provider would otherwise hit a false `fingerprints_conflict`
    and create a duplicate account."""
    ws_id = test_workspace.id
    uid = test_user.id
    # The new consent comes from the partner, so it is not read as the first
    # member re-authorising their own Enable Banking connection (#1224).
    partner = User(
        id=uuid.uuid4(),
        email=f"oauth-clear-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="x",
        is_active=True,
    )
    session.add(partner)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=ws_id, user_id=partner.id, role="editor"))

    pluggy_fp = hash_account_identifier(
        "pluggy", "0001-445566-7", institution="connector:201"
    )
    eb_fp = hash_account_identifier(
        "enable_banking", "ES12004900015000004455", institution="santander:es"
    )
    assert pluggy_fp is not None and eb_fp is not None

    pluggy_conn = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="pluggy",
        external_id="pl-oauth-clear",
        institution_name="Santander",
        credentials={"item_id": "p"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    eb_secondary = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-oauth-secondary",
        institution_name="Santander",
        credentials={"session_id": "s-old"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([pluggy_conn, eb_secondary])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        connection_id=pluggy_conn.id,
        external_id="pl-acc-oauth",
        account_fingerprint=pluggy_fp,
        masked_number="4455",
        name="Joint Checking",
        type="checking",
        balance=Decimal("300.00"),
        currency="EUR",
    )
    session.add(acc)
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc.id,
                connection_id=pluggy_conn.id,
                external_id="pl-acc-oauth",
                account_fingerprint=pluggy_fp,
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=ws_id,
                account_id=acc.id,
                connection_id=eb_secondary.id,
                external_id="eb-acc-oauth-old",
                stable_external_id="eb-stable-oauth",
                account_fingerprint=None,
                is_primary_feed=False,
                status="active",
            ),
        ]
    )
    await session.commit()
    acc_id = acc.id

    mock_provider = AsyncMock()
    mock_provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="eb-oauth-new",
            institution_name="Santander",
            credentials={"session_id": "s-new"},
            accounts=[
                AccountData(
                    external_id="eb-acc-oauth-new",
                    stable_external_id="eb-stable-oauth",
                    masked_number="4455",
                    name="Joint Checking",
                    type="checking",
                    balance=Decimal("300.00"),
                    currency="EUR",
                    institution_name="Santander",
                )
            ],
        )
    )
    mock_provider.get_transactions = AsyncMock(return_value=[])
    mock_provider.get_bills = AsyncMock(return_value=[])

    p1, p2, p3 = _patch_sync_helpers()
    with patch("app.services.connection_service.get_provider", return_value=mock_provider), \
         p1, p2, p3:
        new_conn = await connection_service.handle_oauth_callback(
            session,
            ws_id,
            partner.id,
            "code-oauth-clear",
            provider_name="enable_banking",
        )
    new_conn_id = new_conn.id

    session.expunge_all()
    acc_after = await session.get(Account, acc_id)
    assert acc_after is not None
    assert acc_after.connection_id == new_conn_id
    assert acc_after.account_fingerprint is None

    # A later Enable Banking consent with a fingerprint but no stable ID still
    # finds the account instead of conflicting with the old Pluggy digest.
    eb_later = BankConnection(
        id=uuid.uuid4(),
        user_id=uid,
        workspace_id=ws_id,
        provider="enable_banking",
        external_id="eb-oauth-later",
        institution_name="Santander",
        credentials={"session_id": "s-later"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(eb_later)
    await session.commit()
    matched = await connection_service._find_cross_connection_match(
        session,
        eb_later,
        AccountData(
            external_id="eb-acc-oauth-later",
            masked_number="4455",
            name="Joint Checking",
            type="checking",
            balance=Decimal("300.00"),
            currency="EUR",
            institution_name="Santander",
            account_fingerprint=eb_fp,
        ),
        set(),
        set(),
    )
    assert matched is not None
    assert matched[0].id == acc_id


@pytest.mark.asyncio
async def test_path1_installment_dedup_checks_currency_across_feeds(
    session: AsyncSession, test_user: User, test_workspace
):
    """Cross-feed Path 1 installment matching must require matching currency:
    a EUR 10 installment from a promoted feed must not reuse feed A's USD 10
    installment even with identical installment metadata, while a same-currency
    USD 10 installment still deduplicates cleanly."""
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-inst-cur-a",
        institution_name="Global Bank",
        credentials={"item_id": "pluggy-inst-cur-a"},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-inst-cur-b",
        institution_name="Global Bank",
        credentials={"item_id": "pluggy-inst-cur-b"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_b.id,
        external_id="ext-card-b",
        name="Multi-currency Card",
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()

    existing_usd = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        source="sync",
        source_connection_id=conn_a.id,
        external_id="inst-1",
        date=date(2026, 10, 15),
        amount=Decimal("10.00"),
        type="expense",
        currency="USD",
        description="Shop USD",
        original_description="Shop USD",
        status="posted",
        installment_purchase_date=date(2026, 10, 1),
        installment_number=1,
        total_installments=3,
    )
    session.add(existing_usd)
    await session.commit()

    eur_incoming = TransactionData(
        external_id="inst-1",
        date=date(2026, 10, 15),
        amount=Decimal("10.00"),
        type="expense",
        currency="EUR",
        description="Shop EUR",
        status="posted",
        installment_purchase_date=date(2026, 10, 1),
        installment_number=1,
        total_installments=3,
    )
    usd_incoming = TransactionData(
        external_id="inst-1",
        date=date(2026, 10, 15),
        amount=Decimal("10.00"),
        type="expense",
        currency="USD",
        description="Shop USD",
        status="posted",
        installment_purchase_date=date(2026, 10, 1),
        installment_number=1,
        total_installments=3,
    )

    eur_match = await connection_service._find_synced_duplicate(
        session,
        account.id,
        eur_incoming,
        incoming_external_ids={"inst-1"},
        source_connection_id=conn_b.id,
        default_currency="BRL",
    )
    assert eur_match is None

    usd_match = await connection_service._find_synced_duplicate(
        session,
        account.id,
        usd_incoming,
        incoming_external_ids={"inst-1"},
        source_connection_id=conn_b.id,
        default_currency="BRL",
    )
    assert usd_match is not None
    assert usd_match.id == existing_usd.id


@pytest.mark.asyncio
async def test_promotion_clears_stale_fingerprint_when_old_primary_is_gone(
    session: AsyncSession, test_user: User, test_workspace
):
    """When the old primary connection is already gone (connection_id is None),
    both resolve_account_link and _maybe_promote_secondary_link must replace
    the account's fingerprint with the promoted link's fingerprint (including None)."""
    stale_plugin_fp = hash_account_identifier(
        "plugin:old-bank", "999900001111", institution="old-bank"
    )
    assert stale_plugin_fp is not None

    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-gone-primary-b",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-gone-primary-b", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn_b)
    await session.flush()

    # Path A: resolve_account_link confirms a pending fingerprintless link
    # after the old primary plugin connection was removed (connection_id=None).
    acc_resolve = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=None,
        external_id="old-plugin-ext-1",
        account_fingerprint=stale_plugin_fp,
        name="Joint Checking Resolve",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    # Path B: _maybe_promote_secondary_link promotes an active secondary link
    # (e.g. confirmed while closed, then reopened) after the old primary is gone.
    acc_sync = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=None,
        external_id="old-plugin-ext-2",
        account_fingerprint=stale_plugin_fp,
        name="Joint Checking Sync",
        type="checking",
        balance=Decimal("200.00"),
        currency="BRL",
    )
    session.add_all([acc_resolve, acc_sync])
    await session.flush()

    pending_link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc_resolve.id,
        connection_id=conn_b.id,
        external_id="pluggy-acc-resolve",
        account_fingerprint=None,
        is_primary_feed=False,
        status="pending",
    )
    active_secondary = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc_sync.id,
        connection_id=conn_b.id,
        external_id="pluggy-acc-sync",
        account_fingerprint=None,
        is_primary_feed=False,
        status="active",
    )
    session.add_all([pending_link, active_secondary])
    await session.commit()

    await connection_service.resolve_account_link(
        session,
        test_workspace.id,
        conn_b.id,
        pending_link.id,
        "confirm",
    )
    await session.refresh(acc_resolve)
    assert acc_resolve.connection_id == conn_b.id
    assert acc_resolve.account_fingerprint is None

    promoted = await connection_service._maybe_promote_secondary_link(
        session,
        acc_sync,
        active_secondary,
        conn_b,
        AccountData(
            external_id="pluggy-acc-sync",
            masked_number="1111",
            name="Joint Checking Sync",
            type="checking",
            balance=Decimal("200.00"),
            currency="BRL",
            account_fingerprint=None,
        ),
        test_user.id,
        institution=None,
    )
    assert promoted is True
    await session.refresh(acc_sync)
    assert acc_sync.connection_id == conn_b.id
    assert acc_sync.account_fingerprint is None


def test_pluggy_usable_connector_id_rejects_non_string_non_int():
    """Malformed non-str/non-int connector IDs must return None so Pluggy
    falls back to connector name instead of hashing '{}' or '[]'."""
    from app.providers.pluggy import _usable_connector_id

    assert _usable_connector_id(201) == "201"
    assert _usable_connector_id(" 201 ") == "201"
    assert _usable_connector_id("") is None
    assert _usable_connector_id("   ") is None
    assert _usable_connector_id(None) is None
    assert _usable_connector_id(True) is None
    assert _usable_connector_id(False) is None
    assert _usable_connector_id({}) is None
    assert _usable_connector_id({"id": 201}) is None
    assert _usable_connector_id([]) is None
    assert _usable_connector_id(201.5) is None


@pytest.mark.asyncio
async def test_pluggy_compe_only_account_matches_connector_plus_same_compe_without_weakening_conflicts(
    session: AsyncSession, test_user: User, test_workspace
):
    """A Pluggy account stored with only COMPE 260 must match (and not conflict
    with) a partner's Pluggy feed carrying connector 201 + COMPE 260, while
    conflicting known connector IDs (201 vs 202) and conflicting COMPE codes
    (260 vs 341) still conflict."""
    from app.providers.base import fingerprints_conflict
    from app.providers.pluggy import _build_account_data

    raw_acc = {
        "id": "pluggy-compe-1",
        "name": "Joint Checking",
        "type": "BANK",
        "subtype": "CHECKING_ACCOUNT",
        "balance": 100.0,
        "currencyCode": "BRL",
        "number": "1234-56789",
        "bankData": {"transferNumber": "260/1234/56789"},
    }
    def _t(_a, _b):
        return "checking"

    compe_only = _build_account_data(raw_acc, _t, connector_id=None, connector_name=None)
    conn_201_260 = _build_account_data(raw_acc, _t, connector_id=201, connector_name="Nubank")
    conn_202_260 = _build_account_data(raw_acc, _t, connector_id=202, connector_name="Other Bank")
    conn_201_341 = _build_account_data(
        {**raw_acc, "bankData": {"transferNumber": "341/1234/56789"}},
        _t,
        connector_id=201,
        connector_name="Nubank",
    )

    assert compe_only.account_fingerprint is not None
    assert conn_201_260.account_fingerprint is not None
    # Matching COMPE-only stored fingerprint + connector+COMPE incoming -> compatible!
    assert not fingerprints_conflict(
        compe_only.account_fingerprint,
        conn_201_260.account_fingerprint,
        fallback_fps=conn_201_260.fallback_account_fingerprints,
    )
    # Different known connector IDs still conflict!
    assert fingerprints_conflict(
        conn_201_260.account_fingerprint,
        conn_202_260.account_fingerprint,
        fallback_fps=conn_202_260.fallback_account_fingerprints,
    )
    # Different known COMPE codes still conflict (both vs COMPE-only and vs connector+COMPE)!
    assert fingerprints_conflict(
        compe_only.account_fingerprint,
        conn_201_341.account_fingerprint,
        fallback_fps=conn_201_341.fallback_account_fingerprints,
    )
    assert fingerprints_conflict(
        conn_201_260.account_fingerprint,
        conn_201_341.account_fingerprint,
        fallback_fps=conn_201_341.fallback_account_fingerprints,
    )

    # End-to-end Tier 1 check: storing the COMPE-only fingerprint on an existing
    # Pluggy account must produce an "active" cross-connection match when the
    # partner's connector 201 + COMPE 260 feed arrives.
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-compe-only-a",
        institution_name="Unknown Bank",
        credentials={"item_id": "pluggy-compe-only-a"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-compe-201-b",
        institution_name="Nubank",
        credentials={"item_id": "pluggy-compe-201-b", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()
    stored_compe_acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="pluggy-compe-1",
        account_fingerprint=compe_only.account_fingerprint,
        masked_number=compe_only.masked_number,
        name=compe_only.name,
        type=compe_only.type,
        balance=compe_only.balance,
        currency=compe_only.currency,
    )
    session.add(stored_compe_acc)
    await session.commit()

    matched = await connection_service._find_cross_connection_match(
        session, conn_b, conn_201_260, set(), set()
    )
    assert matched is not None
    assert matched[0].id == stored_compe_acc.id
    assert matched[1] == "active"


@pytest.mark.asyncio
async def test_plugin_institution_id_preserves_case_in_fingerprints_and_legacy_fallback(
    session: AsyncSession, test_user: User, test_workspace
):
    """Arbitrary plugin institution external IDs are case-sensitive: `OrgA` and
    `orga` sharing a bank-local fingerprint must not hash to the same digest,
    must not auto-link in Tier 1, and must not share legacy v1 fallback matches,
    while exact-case `OrgA` vs `OrgA` still matches."""
    from app.models.institution import Institution
    from app.providers.base import (
        hash_legacy_plugin_account_fingerprints,
        hash_plugin_account_fingerprint_with_fallbacks,
    )

    raw_plugin_fp = "a" * 64
    fp_upper, fb_upper = hash_plugin_account_fingerprint_with_fallbacks(
        "plugin:case-bank", raw_plugin_fp, institution="OrgA"
    )
    fp_lower, fb_lower = hash_plugin_account_fingerprint_with_fallbacks(
        "plugin:case-bank", raw_plugin_fp, institution="orga"
    )
    assert fp_upper is not None and fp_lower is not None
    assert fp_upper != fp_lower

    legacy_fps = hash_legacy_plugin_account_fingerprints("plugin:case-bank", raw_plugin_fp)
    assert legacy_fps

    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="plugin:case-bank",
        external_id="case-conn-a",
        institution_name="OrgA",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="plugin:case-bank",
        external_id="case-conn-b",
        institution_name="OrgA",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    inst_upper = Institution(
        id=uuid.uuid4(),
        connection_id=conn_a.id,
        external_id="OrgA",
        name="OrgA",
    )
    session.add(inst_upper)
    await session.flush()

    # 1. V2 scoped account under `OrgA` must NOT match `orga`, MUST match `OrgA`.
    acc_v2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        institution_id=inst_upper.id,
        external_id="case-acc-v2",
        account_fingerprint=fp_upper,
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    # 2. Legacy v1 account under `OrgA` must NOT match `orga` via legacy fallback,
    #    MUST match `OrgA`.
    acc_v1 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        institution_id=inst_upper.id,
        external_id="case-acc-v1",
        account_fingerprint=legacy_fps[0],
        name="Savings",
        type="savings",
        balance=Decimal("200.00"),
        currency="USD",
    )
    session.add_all([acc_v2, acc_v1])
    await session.commit()

    incoming_lower_v2 = AccountData(
        external_id="case-b-v2-lower",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
        institution_external_id="orga",
        account_fingerprint=fp_lower,
        fallback_account_fingerprints=fb_lower,
        legacy_plugin_fingerprints=legacy_fps,
    )
    incoming_upper_v2 = AccountData(
        external_id="case-b-v2-upper",
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
        institution_external_id="OrgA",
        account_fingerprint=fp_upper,
        fallback_account_fingerprints=fb_upper,
        legacy_plugin_fingerprints=legacy_fps,
    )
    assert (
        await connection_service._find_cross_connection_match(
            session, conn_b, incoming_lower_v2, set(), set()
        )
        is None
    )
    matched_v2 = await connection_service._find_cross_connection_match(
        session, conn_b, incoming_upper_v2, set(), set()
    )
    assert matched_v2 is not None
    assert matched_v2[0].id == acc_v2.id
    assert matched_v2[1] == "active"

    incoming_lower_v1 = AccountData(
        external_id="case-b-v1-lower",
        name="Savings",
        type="savings",
        balance=Decimal("200.00"),
        currency="USD",
        institution_external_id="orga",
        account_fingerprint=fp_lower,
        fallback_account_fingerprints=fb_lower,
        legacy_plugin_fingerprints=legacy_fps,
    )
    incoming_upper_v1 = AccountData(
        external_id="case-b-v1-upper",
        name="Savings",
        type="savings",
        balance=Decimal("200.00"),
        currency="USD",
        institution_external_id="OrgA",
        account_fingerprint=fp_upper,
        fallback_account_fingerprints=fb_upper,
        legacy_plugin_fingerprints=legacy_fps,
    )
    assert (
        await connection_service._find_cross_connection_match(
            session, conn_b, incoming_lower_v1, set(), set()
        )
        is None
    )
    matched_v1 = await connection_service._find_cross_connection_match(
        session, conn_b, incoming_upper_v1, set(), set()
    )
    assert matched_v1 is not None
    assert matched_v1[0].id == acc_v1.id
    assert matched_v1[1] == "active"


@pytest.mark.asyncio
async def test_under_covered_plugin_failover_defers_ambiguous_booked_rows_until_complete_fetch(
    session: AsyncSession, test_user: User, test_workspace
):
    """When a promoted plugin feed is under-covered (its incremental window
    fetched only one of two identical $10 debits), Path 4b must neither rekey
    nor insert a duplicate; the first complete retry then reconciles both
    rows 1-to-1."""
    conn_a = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="plugin:demo-bank",
        external_id="plug-uc-a",
        institution_name="Demo Bank",
        credentials={},
        status="expired",
        created_at=datetime.now(timezone.utc),
    )
    conn_b = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="plugin:demo-bank",
        external_id="plug-uc-b",
        institution_name="Demo Bank",
        credentials={},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_a, conn_b])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_a.id,
        external_id="plug-acc-a",
        name="Joint Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    session.add(acc)
    await session.flush()
    session.add_all(
        [
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_a.id,
                external_id="plug-acc-a",
                is_primary_feed=True,
                status="active",
            ),
            AccountConnectionLink(
                workspace_id=test_workspace.id,
                account_id=acc.id,
                connection_id=conn_b.id,
                external_id="plug-acc-b",
                is_primary_feed=False,
                status="active",
            ),
        ]
    )
    tx1 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        source="sync",
        source_connection_id=conn_a.id,
        external_id="old-tx-1",
        date=date(2026, 10, 10),
        amount=Decimal("10.00"),
        type="expense",
        currency="USD",
        description="Coffee Shop",
        original_description="Coffee Shop",
        status="posted",
        notes="first coffee",
    )
    tx2 = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=acc.id,
        source="sync",
        source_connection_id=conn_a.id,
        external_id="old-tx-2",
        date=date(2026, 10, 10),
        amount=Decimal("10.00"),
        type="expense",
        currency="USD",
        description="Coffee Shop",
        original_description="Coffee Shop",
        status="posted",
        notes="second coffee",
    )
    session.add_all([tx1, tx2])
    await session.commit()
    tx1_id, tx2_id = tx1.id, tx2.id

    acc_b_data = AccountData(
        external_id="plug-acc-b",
        name="Joint Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="USD",
    )
    new_tx1 = TransactionData(
        external_id="new-tx-1",
        date=date(2026, 10, 10),
        amount=Decimal("10.00"),
        type="expense",
        currency="USD",
        description="Coffee Shop",
        status="posted",
    )
    new_tx2 = TransactionData(
        external_id="new-tx-2",
        date=date(2026, 10, 10),
        amount=Decimal("10.00"),
        type="expense",
        currency="USD",
        description="Coffee Shop",
        status="posted",
    )

    # First sync: under-covered payload only includes new_tx1 (missing new_tx2).
    # Must defer new_tx1 rather than rekeying tx1 or inserting a 3rd row.
    partial_provider = AsyncMock()
    partial_provider.refresh_credentials = AsyncMock(return_value={})
    partial_provider.get_institution_logo = AsyncMock(return_value=None)
    partial_provider.get_accounts = AsyncMock(return_value=[acc_b_data])
    partial_provider.get_transactions = AsyncMock(return_value=[new_tx1])
    partial_provider.get_bills = AsyncMock(return_value=[])
    partial_provider.get_holdings = AsyncMock(return_value=[])
    partial_provider.under_covered_account_ids = {"plug-acc-b"}
    partial_provider.incomplete_account_ids = set()
    partial_provider.truncated_account_ids = set()
    p1, p2, p3 = _patch_sync_helpers()
    with p1, p2, p3:
        await connection_service.sync_connection(
            session,
            conn_b.id,
            test_workspace.id,
            test_user.id,
            provider=partial_provider,
        )

    rows_after_partial = (
        await session.scalars(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).all()
    assert len(rows_after_partial) == 2
    by_id_partial = {r.id: r for r in rows_after_partial}
    assert by_id_partial[tx1_id].external_id == "old-tx-1"
    assert by_id_partial[tx1_id].source_connection_id == conn_a.id
    assert by_id_partial[tx2_id].external_id == "old-tx-2"
    assert by_id_partial[tx2_id].source_connection_id == conn_a.id

    # Second sync: complete payload includes both new_tx1 and new_tx2 -> reconciles 1-to-1.
    full_provider = AsyncMock()
    full_provider.refresh_credentials = AsyncMock(return_value={})
    full_provider.get_institution_logo = AsyncMock(return_value=None)
    full_provider.get_accounts = AsyncMock(return_value=[acc_b_data])
    full_provider.get_transactions = AsyncMock(return_value=[new_tx1, new_tx2])
    full_provider.get_bills = AsyncMock(return_value=[])
    full_provider.get_holdings = AsyncMock(return_value=[])
    full_provider.under_covered_account_ids = set()
    full_provider.incomplete_account_ids = set()
    full_provider.truncated_account_ids = set()
    p1, p2, p3 = _patch_sync_helpers()
    with p1, p2, p3:
        await connection_service.sync_connection(
            session,
            conn_b.id,
            test_workspace.id,
            test_user.id,
            provider=full_provider,
        )

    rows_after_full = (
        await session.scalars(
            select(Transaction).where(
                Transaction.account_id == acc.id,
                Transaction.source == "sync",
            )
        )
    ).all()
    assert len(rows_after_full) == 2
    by_id_full = {r.id: r for r in rows_after_full}
    assert {by_id_full[tx1_id].external_id, by_id_full[tx2_id].external_id} == {
        "new-tx-1",
        "new-tx-2",
    }
    assert by_id_full[tx1_id].source_connection_id == conn_b.id
    assert by_id_full[tx2_id].source_connection_id == conn_b.id


@pytest.mark.asyncio
async def test_resolve_account_link_guards_disconnected_and_conflicting_fingerprints(
    session: AsyncSession, test_user: User, test_workspace
):
    """resolve_account_link must:
    1. Refuse confirmation on a disconnected connection (leaving link pending)
       while still allowing rejection.
    2. Refuse confirmation (409 / ValueError) when the target account has since
       learned a conflicting same-provider fingerprint.
    """
    fp_a = hash_account_identifier("pluggy", "1111-22222", institution="connector:201")
    fp_b = hash_account_identifier("pluggy", "3333-44444", institution="connector:201")
    assert fp_a is not None and fp_b is not None

    conn_primary = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-guard-primary",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-guard-primary", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    conn_disconnected = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-guard-disc",
        institution_name="Itaú",
        credentials={},
        status="disconnected",
        created_at=datetime.now(timezone.utc),
    )
    conn_conflict = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="pluggy",
        external_id="pluggy-guard-conflict",
        institution_name="Itaú",
        credentials={"item_id": "pluggy-guard-conflict", "connector_id": "201"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([conn_primary, conn_disconnected, conn_conflict])
    await session.flush()

    acc = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn_primary.id,
        external_id="pluggy-acc-guard-1",
        account_fingerprint=fp_a,
        masked_number="2222",
        name="Checking",
        type="checking",
        balance=Decimal("500.00"),
        currency="BRL",
    )
    session.add(acc)
    await session.flush()

    link_disc = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn_disconnected.id,
        external_id="pluggy-acc-disc",
        account_fingerprint=None,
        is_primary_feed=False,
        status="pending",
    )
    link_conflict = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=acc.id,
        connection_id=conn_conflict.id,
        external_id="pluggy-acc-conf",
        account_fingerprint=fp_b,
        is_primary_feed=False,
        status="pending",
    )
    session.add_all([link_disc, link_conflict])
    await session.commit()

    # 1. Disconnected feed cannot be confirmed, stays pending, and can still be rejected.
    with pytest.raises(ValueError, match="disconnected"):
        await connection_service.resolve_account_link(
            session, test_workspace.id, conn_disconnected.id, link_disc.id, "confirm"
        )
    await session.refresh(link_disc)
    assert link_disc.status == "pending"

    rejected = await connection_service.resolve_account_link(
        session, test_workspace.id, conn_disconnected.id, link_disc.id, "reject"
    )
    assert rejected.status == "rejected"

    # 2. Pending link whose fingerprint conflicts with target account's current
    #    same-provider fingerprint cannot be confirmed and stays pending.
    with pytest.raises(ValueError, match="conflicts"):
        await connection_service.resolve_account_link(
            session, test_workspace.id, conn_conflict.id, link_conflict.id, "confirm"
        )
    await session.refresh(link_conflict)
    assert link_conflict.status == "pending"
