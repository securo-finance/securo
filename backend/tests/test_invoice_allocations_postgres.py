"""Invoice allocation row-locking and reconciliation on real PostgreSQL.

`InvoiceAllocation.transaction` is defined with ``lazy="joined"``, which makes
PostgreSQL emit a ``LEFT OUTER JOIN`` on selects of ``InvoiceAllocation``. A
bare ``.with_for_update()`` fails on PostgreSQL ("FOR UPDATE cannot be applied
to the nullable side of an outer join"), whereas ``.with_for_update(of=InvoiceAllocation)``
locks only the allocation rows cleanly. SQLite ignores ``FOR UPDATE``, so this
file verifies both ``reconcile_transaction_allocations`` and ``transfer_allocations``
against a real PostgreSQL instance.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.invoice import Invoice, InvoiceAllocation
from app.models.transaction import Transaction
from app.services import invoice_service

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


async def _open_invoice(session, user, workspace, *, number: int, total: Decimal) -> Invoice:
    today = app_today()
    invoice = Invoice(
        workspace_id=workspace.id,
        user_id=user.id,
        status="open",
        direction="receivable",
        origin="local",
        number=number,
        series="PG",
        issue_date=today,
        due_date=today + timedelta(days=30),
        currency="USD",
        subtotal=total,
        total=total,
    )
    session.add(invoice)
    await session.flush()
    return invoice


async def test_reconcile_transaction_allocations_locks_only_allocations_on_postgres(
    session, test_user, test_workspace
):
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="USD",
    )
    session.add(account)
    await session.flush()

    on = date(2026, 11, 14)
    tx = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Pending Client Wire",
        amount=Decimal("100.00"),
        currency="USD",
        date=on,
        effective_date=on,
        type="credit",
        source="sync",
        status="pending",
    )
    session.add(tx)
    await session.flush()

    invoice = await _open_invoice(
        session, test_user, test_workspace, number=1, total=Decimal("100.00")
    )
    await invoice_service.allocate(session, invoice, tx.id, Decimal("100.00"))

    # Settlement lowers the payment from $100 -> $60.
    tx.amount = Decimal("60.00")
    tx.status = "posted"
    await session.flush()

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        await invoice_service.reconcile_transaction_allocations(session, tx)
    finally:
        event.remove(Engine, "before_cursor_execute", capture)

    assert any("FOR UPDATE OF invoice_allocations" in sql for sql in statements), statements

    allocs = (
        await session.execute(
            select(InvoiceAllocation).where(InvoiceAllocation.transaction_id == tx.id)
        )
    ).scalars().all()
    assert [(a.invoice_id, a.amount) for a in allocs] == [(invoice.id, Decimal("60.00"))]
    await session.refresh(invoice, ["allocations", "deductions", "installments"])
    assert invoice_service.allocated_total(invoice) == Decimal("60.00")
    assert invoice_service.balance(invoice) == Decimal("40.00")
    assert invoice_service.derive_state(invoice) == "partial"


async def test_transfer_allocations_locks_only_allocations_on_postgres(
    session, test_user, test_workspace
):
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0.00"),
        currency="USD",
    )
    session.add(account)
    await session.flush()

    on = date(2026, 11, 14)
    hold = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Pending Client Wire",
        amount=Decimal("100.00"),
        currency="USD",
        date=on,
        effective_date=on,
        type="credit",
        source="sync",
        status="pending",
    )
    posted = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Posted Client Wire",
        amount=Decimal("60.00"),
        currency="USD",
        date=on,
        effective_date=on,
        type="credit",
        source="sync",
        status="posted",
    )
    session.add_all([hold, posted])
    await session.flush()

    invoice = await _open_invoice(
        session, test_user, test_workspace, number=2, total=Decimal("100.00")
    )
    await invoice_service.allocate(session, invoice, hold.id, Decimal("100.00"))

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        await invoice_service.transfer_allocations(session, hold, posted)
    finally:
        event.remove(Engine, "before_cursor_execute", capture)

    assert any("FOR UPDATE OF invoice_allocations" in sql for sql in statements), statements

    hold_allocs = (
        await session.execute(
            select(InvoiceAllocation).where(InvoiceAllocation.transaction_id == hold.id)
        )
    ).scalars().all()
    posted_allocs = (
        await session.execute(
            select(InvoiceAllocation).where(InvoiceAllocation.transaction_id == posted.id)
        )
    ).scalars().all()
    assert hold_allocs == []
    assert [(a.invoice_id, a.amount) for a in posted_allocs] == [(invoice.id, Decimal("60.00"))]
    await session.refresh(invoice, ["allocations", "deductions", "installments"])
    assert invoice_service.allocated_total(invoice) == Decimal("60.00")
    assert invoice_service.derive_state(invoice) == "partial"
