"""PostgreSQL regression tests for rule-race Pocket safety and recurring reconciliation."""

import asyncio
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.goal import Goal, GoalAllocation
from app.models.recurring_transaction import RecurringTransaction
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.schemas.account import AccountUpdate
from app.schemas.goal import GoalAllocationInput, GoalCreate
from app.services import (
    account_service,
    goal_service,
    reconciliation_service,
    rule_service,
)
from app.services.goal_allocation_service import replace_transaction_allocations
from app.services.goal_service import _pocket_current_amount

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Reuse the shared data fixtures in a fresh PostgreSQL schema."""


async def _backend_pid(db: AsyncSession) -> int:
    pid = await db.scalar(text("SELECT pg_backend_pid()"))
    assert pid is not None
    return int(pid)


async def _wait_for_lock(observer: AsyncSession, pid: int) -> None:
    """Wait until ``pid`` is blocked on a PostgreSQL lock."""
    async with asyncio.timeout(10):
        while not await observer.scalar(
            text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
        ):
            await observer.rollback()
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("rule_mode", ["apply_all", "apply_single"])
@pytest.mark.parametrize("with_spending", [False, True], ids=["unspent", "spent"])
async def test_rule_ignore_rechecks_when_card_converts_and_gets_pocket_assignment(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
    monkeypatch,
    rule_mode: str,
    with_spending: bool,
):
    """A concurrent card -> checking conversion + Pocket assignment must never leave an ignored row assigned."""
    card = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Convertible Card",
        type="credit_card",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(card)
    await session.flush()

    baseline = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="Opening funding",
        amount=Decimal("200"),
        currency="EUR",
        date=app_today(),
        type="credit",
        status="posted",
        source="manual",
    )
    credit = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="IGNORE ME CREDIT",
        amount=Decimal("100"),
        currency="EUR",
        date=app_today(),
        type="credit",
        status="posted",
        source="manual",
    )
    debit = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="Pocket spending",
        amount=Decimal("60"),
        currency="EUR",
        date=app_today(),
        type="debit",
        status="posted",
        source="manual",
    )
    rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ignore card credit",
        priority=1,
        is_active=True,
        conditions_op="and",
        conditions=[{"field": "description", "op": "contains", "value": "IGNORE ME CREDIT"}],
        actions=[{"op": "ignore", "value": True}],
    )
    session.add_all([baseline, credit, debit, rule])
    await session.commit()
    card_id, credit_id, debit_id, rule_id = card.id, credit.id, debit.id, rule.id

    loaded_once = asyncio.Event()
    conversion_done = asyncio.Event()
    orig_loader = rule_service._transactions_for_rule_update
    load_calls = 0

    async def pausing_loader(db, workspace_id):
        nonlocal load_calls
        result = await orig_loader(db, workspace_id)
        load_calls += 1
        if load_calls == 1:
            loaded_once.set()
            await conversion_done.wait()
        return result

    monkeypatch.setattr(rule_service, "_transactions_for_rule_update", pausing_loader)

    async def convert_and_assign(db: AsyncSession) -> uuid.UUID:
        await loaded_once.wait()
        updated = await account_service.update_account(
            db, card_id, test_workspace.id, AccountUpdate(type="checking")
        )
        assert updated is not None and updated.type == "checking"
        created_goal = await goal_service.create_goal(
            db,
            test_workspace.id,
            test_user.id,
            GoalCreate(
                name="Converted Pocket",
                target_amount=Decimal("500"),
                currency="EUR",
                tracking_type="pocket",
                account_id=card_id,
                initial_allocation=Decimal("0"),
            ),
        )
        credit_row = await db.get(Transaction, credit_id)
        assert credit_row is not None
        await replace_transaction_allocations(
            db,
            test_workspace.id,
            test_user.id,
            credit_row,
            [GoalAllocationInput(goal_id=created_goal.id, amount=Decimal("100"))],
        )
        if with_spending:
            debit_row = await db.get(Transaction, debit_id)
            assert debit_row is not None
            await replace_transaction_allocations(
                db,
                test_workspace.id,
                test_user.id,
                debit_row,
                [GoalAllocationInput(goal_id=created_goal.id, amount=Decimal("60"))],
            )
        await db.commit()
        conversion_done.set()
        return created_goal.id

    async def run_rules(db: AsyncSession) -> str | None:
        try:
            if rule_mode == "apply_all":
                await rule_service.apply_all_rules(db, test_workspace.id)
            else:
                rule_row = await db.get(Rule, rule_id)
                assert rule_row is not None
                await rule_service.apply_single_rule(db, test_workspace.id, rule_row)
            return None
        except ValueError as exc:
            await db.rollback()
            return str(exc)

    async with postgres_sessions() as rules_runner, postgres_sessions() as converter:
        async with asyncio.timeout(20):
            async with asyncio.TaskGroup() as tasks:
                rules_task = tasks.create_task(run_rules(rules_runner))
                convert_task = tasks.create_task(convert_and_assign(converter))

        error_msg = rules_task.result()
        goal_id = convert_task.result()

    assert load_calls == 2
    async with postgres_sessions() as fresh:
        credit_row = await fresh.get(Transaction, credit_id)
        assert credit_row is not None
        allocs = list(
            (
                await fresh.scalars(
                    select(GoalAllocation).where(GoalAllocation.transaction_id == credit_id)
                )
            ).all()
        )
        if with_spending:
            assert error_msg == (
                "Remove pocket spending assignments before reducing its allocated deposits"
            )
            assert credit_row.is_ignored is False
            assert len(allocs) == 1
            assert allocs[0].amount == Decimal("100")
            assert await _pocket_current_amount(fresh, goal_id) == Decimal("40")
        else:
            assert error_msg is None
            assert credit_row.is_ignored is True
            assert allocs == []
            assert await _pocket_current_amount(fresh, goal_id) == Decimal("0")


async def test_rule_ignore_retries_when_card_assigned_between_account_lock_and_tx_load(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
):
    """If a card converts and gets assigned between account lock and tx load, the initial guard retries."""
    card = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Mid-Load Card",
        type="credit_card",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(card)
    await session.flush()
    baseline = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="Opening funding",
        amount=Decimal("200"),
        currency="EUR",
        date=app_today(),
        type="credit",
        status="posted",
        source="manual",
    )
    credit = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="IGNORE MID-LOAD CREDIT",
        amount=Decimal("100"),
        currency="EUR",
        date=app_today(),
        type="credit",
        status="posted",
        source="manual",
    )
    rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ignore mid-load credit",
        priority=1,
        is_active=True,
        conditions_op="and",
        conditions=[{"field": "description", "op": "contains", "value": "IGNORE MID-LOAD CREDIT"}],
        actions=[{"op": "ignore", "value": True}],
    )
    session.add_all([baseline, credit, rule])
    await session.commit()
    card_id, credit_id = card.id, credit.id

    after_account_lock = asyncio.Event()
    conversion_done = asyncio.Event()
    account_lock_calls = 0

    class PauseAfterAccountLockSession(AsyncSession):
        async def scalars(self, statement, *args, **kwargs):
            nonlocal account_lock_calls
            result = await super().scalars(statement, *args, **kwargs)
            for_update = getattr(statement, "_for_update_arg", None)
            if for_update is not None and for_update.key_share:
                account_lock_calls += 1
                if account_lock_calls == 1:
                    after_account_lock.set()
                    await conversion_done.wait()
            return result

    paused_maker = async_sessionmaker(
        postgres_sessions.kw["bind"],
        class_=PauseAfterAccountLockSession,
        expire_on_commit=False,
    )

    async def convert_and_assign(db: AsyncSession) -> uuid.UUID:
        await after_account_lock.wait()
        await account_service.update_account(
            db, card_id, test_workspace.id, AccountUpdate(type="checking")
        )
        created_goal = await goal_service.create_goal(
            db,
            test_workspace.id,
            test_user.id,
            GoalCreate(
                name="Mid-Load Pocket",
                target_amount=Decimal("500"),
                currency="EUR",
                tracking_type="pocket",
                account_id=card_id,
                initial_allocation=Decimal("0"),
            ),
        )
        credit_row = await db.get(Transaction, credit_id)
        assert credit_row is not None
        await replace_transaction_allocations(
            db,
            test_workspace.id,
            test_user.id,
            credit_row,
            [GoalAllocationInput(goal_id=created_goal.id, amount=Decimal("100"))],
        )
        await db.commit()
        conversion_done.set()
        return created_goal.id

    async with paused_maker() as rules_runner, postgres_sessions() as converter:
        async with asyncio.timeout(20):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(rule_service.apply_all_rules(rules_runner, test_workspace.id))
                convert_task = tasks.create_task(convert_and_assign(converter))
        goal_id = convert_task.result()

    # The initial unlocked-assignment guard must have triggered a second attempt.
    assert account_lock_calls >= 2
    async with postgres_sessions() as fresh:
        credit_row = await fresh.get(Transaction, credit_id)
        assert credit_row is not None and credit_row.is_ignored is True
        allocs = list(
            (
                await fresh.scalars(
                    select(GoalAllocation).where(GoalAllocation.transaction_id == credit_id)
                )
            ).all()
        )
        assert allocs == []
        assert await _pocket_current_amount(fresh, goal_id) == Decimal("0")


async def test_rule_ignore_waits_for_in_flight_assignment_and_retries(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
    monkeypatch,
):
    """When an assignment holds the row lock uncommitted, rule flush waits, detects it, and retries."""
    card = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="In-Flight Card",
        type="credit_card",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(card)
    await session.flush()
    baseline = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="Opening funding",
        amount=Decimal("200"),
        currency="EUR",
        date=app_today(),
        type="credit",
        status="posted",
        source="manual",
    )
    credit = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="IGNORE IN-FLIGHT CREDIT",
        amount=Decimal("100"),
        currency="EUR",
        date=app_today(),
        type="credit",
        status="posted",
        source="manual",
    )
    rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ignore in-flight credit",
        priority=1,
        is_active=True,
        conditions_op="and",
        conditions=[{"field": "description", "op": "contains", "value": "IGNORE IN-FLIGHT CREDIT"}],
        actions=[{"op": "ignore", "value": True}],
    )
    session.add_all([baseline, credit, rule])
    await session.commit()
    card_id, credit_id = card.id, credit.id

    loaded_once = asyncio.Event()
    assignment_holding = asyncio.Event()
    orig_loader = rule_service._transactions_for_rule_update
    load_calls = 0

    async def pausing_loader(db, workspace_id):
        nonlocal load_calls
        result = await orig_loader(db, workspace_id)
        load_calls += 1
        if load_calls == 1:
            loaded_once.set()
            await assignment_holding.wait()
        return result

    monkeypatch.setattr(rule_service, "_transactions_for_rule_update", pausing_loader)

    async with (
        postgres_sessions() as rules_runner,
        postgres_sessions() as converter,
        postgres_sessions() as assigner,
        postgres_sessions() as observer,
    ):
        runner_pid = await _backend_pid(rules_runner)

        async def setup_and_hold() -> uuid.UUID:
            await loaded_once.wait()
            await account_service.update_account(
                converter, card_id, test_workspace.id, AccountUpdate(type="checking")
            )
            created_goal = await goal_service.create_goal(
                converter,
                test_workspace.id,
                test_user.id,
                GoalCreate(
                    name="In-Flight Pocket",
                    target_amount=Decimal("500"),
                    currency="EUR",
                    tracking_type="pocket",
                    account_id=card_id,
                    initial_allocation=Decimal("0"),
                ),
            )
            await converter.commit()

            # Acquire the row lock and insert the allocation, then hold uncommitted
            # so apply_all_rules's UPDATE transactions must block on us.
            credit_row = await assigner.get(Transaction, credit_id)
            assert credit_row is not None
            await replace_transaction_allocations(
                assigner,
                test_workspace.id,
                test_user.id,
                credit_row,
                [GoalAllocationInput(goal_id=created_goal.id, amount=Decimal("100"))],
            )
            assignment_holding.set()
            await _wait_for_lock(observer, runner_pid)
            await assigner.commit()
            return created_goal.id

        async with asyncio.timeout(20):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(rule_service.apply_all_rules(rules_runner, test_workspace.id))
                assign_task = tasks.create_task(setup_and_hold())
        goal_id = assign_task.result()

    assert load_calls == 2
    async with postgres_sessions() as fresh:
        credit_row = await fresh.get(Transaction, credit_id)
        assert credit_row is not None and credit_row.is_ignored is True
        allocs = list(
            (
                await fresh.scalars(
                    select(GoalAllocation).where(GoalAllocation.transaction_id == credit_id)
                )
            ).all()
        )
        assert allocs == []
        assert await _pocket_current_amount(fresh, goal_id) == Decimal("0")


async def _setup_recurring_pocket_fixture(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    tx_type: str,
    amount: Decimal,
    initial_pocket_deposit: Decimal = Decimal("0"),
    extra_pocket_spend: Decimal = Decimal("0"),
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Create a checking account, pocket, recurring bill, placeholder, and real charge."""
    today = app_today()
    account = Account(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Recurring Checking",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(account)
    await session.flush()

    baseline = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        description="Opening funding",
        amount=Decimal("500"),
        currency="EUR",
        date=today,
        type="credit",
        status="posted",
        source="manual",
    )
    session.add(baseline)
    await session.flush()

    pocket = Goal(
        user_id=user_id,
        workspace_id=workspace_id,
        name="Recurring Pocket",
        target_amount=Decimal("1000"),
        currency="EUR",
        tracking_type="pocket",
        account_id=account.id,
    )
    session.add(pocket)
    await session.flush()

    if initial_pocket_deposit > 0:
        await replace_transaction_allocations(
            session,
            workspace_id,
            user_id,
            baseline,
            [GoalAllocationInput(goal_id=pocket.id, amount=initial_pocket_deposit)],
        )

    bill = RecurringTransaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        description="Monthly Recurring",
        amount=amount,
        currency="EUR",
        type=tx_type,
        frequency="monthly",
        day_of_month=today.day,
        start_date=today,
        next_occurrence=today,
        is_active=True,
        auto_generate=True,
    )
    session.add(bill)
    await session.flush()

    placeholder = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        recurring_transaction_id=bill.id,
        description="Monthly Recurring",
        amount=amount,
        currency="EUR",
        date=today,
        type=tx_type,
        status="posted",
        source="recurring",
    )
    real_charge = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        description="Monthly Recurring Bank",
        amount=amount,
        currency="EUR",
        date=today,
        type=tx_type,
        status="posted",
        source="sync",
    )
    session.add_all([placeholder, real_charge])
    await session.flush()

    await replace_transaction_allocations(
        session,
        workspace_id,
        user_id,
        placeholder,
        [GoalAllocationInput(goal_id=pocket.id, amount=amount)],
    )

    if extra_pocket_spend > 0:
        spending = Transaction(
            user_id=user_id,
            workspace_id=workspace_id,
            account_id=account.id,
            description="Pocket spending",
            amount=extra_pocket_spend,
            currency="EUR",
            date=today,
            type="debit",
            status="posted",
            source="manual",
        )
        session.add(spending)
        await session.flush()
        await replace_transaction_allocations(
            session,
            workspace_id,
            user_id,
            spending,
            [GoalAllocationInput(goal_id=pocket.id, amount=extra_pocket_spend)],
        )

    await session.commit()
    return account.id, pocket.id, bill.id, placeholder.id, real_charge.id


async def test_accept_recurring_clears_pocket_withdrawal_on_placeholder(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
):
    """Accepting a recurring debit clears the placeholder's Pocket withdrawal and ignores it."""
    _, pocket_id, bill_id, placeholder_id, charge_id = await _setup_recurring_pocket_fixture(
        session,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        tx_type="debit",
        amount=Decimal("80"),
        initial_pocket_deposit=Decimal("200"),
    )

    async with postgres_sessions() as worker:
        await reconciliation_service.accept_recurring(
            worker, test_workspace.id, bill_id, charge_id
        )
        await worker.commit()

    async with postgres_sessions() as fresh:
        placeholder = await fresh.get(Transaction, placeholder_id)
        charge = await fresh.get(Transaction, charge_id)
        assert placeholder is not None and placeholder.is_ignored is True
        assert charge is not None and charge.recurring_transaction_id == bill_id
        allocs = list(
            (
                await fresh.scalars(
                    select(GoalAllocation).where(GoalAllocation.transaction_id == placeholder_id)
                )
            ).all()
        )
        assert allocs == []
        assert await _pocket_current_amount(fresh, pocket_id) == Decimal("200")


async def test_accept_recurring_clears_unspent_pocket_deposit_on_placeholder(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
):
    """Accepting a recurring credit with an unspent Pocket deposit clears the deposit and ignores it."""
    _, pocket_id, bill_id, placeholder_id, charge_id = await _setup_recurring_pocket_fixture(
        session,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        tx_type="credit",
        amount=Decimal("100"),
    )

    async with postgres_sessions() as worker:
        await reconciliation_service.accept_recurring(
            worker, test_workspace.id, bill_id, charge_id
        )
        await worker.commit()

    async with postgres_sessions() as fresh:
        placeholder = await fresh.get(Transaction, placeholder_id)
        charge = await fresh.get(Transaction, charge_id)
        assert placeholder is not None and placeholder.is_ignored is True
        assert charge is not None and charge.recurring_transaction_id == bill_id
        allocs = list(
            (
                await fresh.scalars(
                    select(GoalAllocation).where(GoalAllocation.transaction_id == placeholder_id)
                )
            ).all()
        )
        assert allocs == []
        assert await _pocket_current_amount(fresh, pocket_id) == Decimal("0")


async def test_accept_recurring_refuses_spent_pocket_deposit_on_placeholder(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
):
    """Accepting a recurring credit whose placeholder deposit funded Pocket spending must refuse cleanly."""
    _, pocket_id, bill_id, placeholder_id, charge_id = await _setup_recurring_pocket_fixture(
        session,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        tx_type="credit",
        amount=Decimal("100"),
        extra_pocket_spend=Decimal("60"),
    )

    async with postgres_sessions() as worker:
        with pytest.raises(
            ValueError,
            match="Remove pocket spending assignments before reducing its allocated deposits",
        ):
            await reconciliation_service.accept_recurring(
                worker, test_workspace.id, bill_id, charge_id
            )
        await worker.rollback()

    async with postgres_sessions() as fresh:
        placeholder = await fresh.get(Transaction, placeholder_id)
        charge = await fresh.get(Transaction, charge_id)
        assert placeholder is not None and placeholder.is_ignored is False
        assert charge is not None and charge.recurring_transaction_id is None
        allocs = list(
            (
                await fresh.scalars(
                    select(GoalAllocation).where(GoalAllocation.transaction_id == placeholder_id)
                )
            ).all()
        )
        assert len(allocs) == 1
        assert allocs[0].amount == Decimal("100")
        assert await _pocket_current_amount(fresh, pocket_id) == Decimal("40")


async def test_accept_recurring_serializes_with_concurrent_pocket_assignment_without_deadlock(
    session,
    postgres_sessions,
    test_user,
    test_workspace,
):
    """accept_recurring locks the non-card account before transactions, avoiding AB-BA deadlocks with Pocket writes."""
    today = app_today()
    account = Account(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Concurrent Recurring Checking",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(account)
    await session.flush()

    pocket = Goal(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Concurrent Pocket",
        target_amount=Decimal("1000"),
        currency="EUR",
        tracking_type="pocket",
        account_id=account.id,
    )
    bill = RecurringTransaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Salary",
        amount=Decimal("100"),
        currency="EUR",
        type="credit",
        frequency="monthly",
        day_of_month=today.day,
        start_date=today,
        next_occurrence=today,
        is_active=True,
        auto_generate=True,
    )
    session.add_all([pocket, bill])
    await session.flush()

    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        recurring_transaction_id=bill.id,
        description="Salary",
        amount=Decimal("100"),
        currency="EUR",
        date=today,
        type="credit",
        status="posted",
        source="recurring",
    )
    real_charge = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Salary Bank",
        amount=Decimal("100"),
        currency="EUR",
        date=today,
        type="credit",
        status="posted",
        source="sync",
    )
    session.add_all([placeholder, real_charge])
    await session.commit()
    account_id, pocket_id, bill_id, placeholder_id, charge_id = (
        account.id,
        pocket.id,
        bill.id,
        placeholder.id,
        real_charge.id,
    )

    async with (
        postgres_sessions() as accepter,
        postgres_sessions() as assigner,
        postgres_sessions() as observer,
    ):
        accepter_pid = await _backend_pid(accepter)
        # Hold the placeholder's Pocket deposit uncommitted while accept_recurring
        # starts; accept_recurring must block on the account lock first rather
        # than taking transaction locks in the opposite order.
        placeholder_row = await assigner.get(Transaction, placeholder_id)
        assert placeholder_row is not None
        await replace_transaction_allocations(
            assigner,
            test_workspace.id,
            test_user.id,
            placeholder_row,
            [GoalAllocationInput(goal_id=pocket_id, amount=Decimal("100"))],
        )

        async def run_accept() -> None:
            await reconciliation_service.accept_recurring(
                accepter, test_workspace.id, bill_id, charge_id
            )
            await accepter.commit()

        async with asyncio.timeout(20):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(run_accept())
                await _wait_for_lock(observer, accepter_pid)
                await assigner.commit()

    async with postgres_sessions() as fresh:
        placeholder_after = await fresh.get(Transaction, placeholder_id)
        charge_after = await fresh.get(Transaction, charge_id)
        assert placeholder_after is not None and placeholder_after.is_ignored is True
        assert charge_after is not None and charge_after.recurring_transaction_id == bill_id
        assert (
            await fresh.scalar(
                select(GoalAllocation.id).where(GoalAllocation.transaction_id == placeholder_id)
            )
            is None
        )
        assert await _pocket_current_amount(fresh, pocket_id) == Decimal("0")
        assert await fresh.get(Account, account_id) is not None
