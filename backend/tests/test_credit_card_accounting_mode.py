"""Tests for the cash vs accrual accounting mode feature.

Covers:
    1. compute_effective_date cycle math (edge cases, month-end clamping, wraparound).
    2. apply_effective_date dispatch (CC vs non-CC, missing metadata).
    3. Event-listener safety net (defaults effective_date to date when unset).
    4. Aggregation services in both modes — dashboard, budgets, reports.
    5. Global setting getter + default fallback.
    6. Account-level balance queries are NOT affected by mode (ledger invariant).
    7. Transaction updates refresh effective_date when date or account_id changes.
    8. Editing statement_close_day on an account recomputes historical txs.

The tests exercise the in-memory SQLite test DB from conftest. They use the
standard `session`, `test_user`, `test_categories`, `test_connection` fixtures.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.services import (
    account_service,
    admin_service,
    budget_service,
    dashboard_service,
)
from app.services.credit_card_service import (
    apply_effective_date,
    compute_effective_date,
)


# ---------------------------------------------------------------------------
# Unit tests: compute_effective_date — pure cycle math, no DB needed.
# ---------------------------------------------------------------------------


class TestComputeEffectiveDate:
    """Cycle math: given a purchase date + close day + due day, return the
    due date of the bill the purchase belongs to."""

    def test_purchase_before_close_day_same_month(self):
        # Gold card: close 11, due 16. Purchase Apr 3 → bill closes Apr 11 → due Apr 16.
        assert compute_effective_date(date(2026, 4, 3), 11, 16) == date(2026, 4, 16)

    def test_purchase_on_close_day_rolls_to_next_cycle(self):
        # Brazilian convention (Nubank, Itaú, etc.): a purchase ON the close
        # day belongs to the NEXT invoice. Apr 11 close → next cycle closes
        # May 11 → due May 16.
        assert compute_effective_date(date(2026, 4, 11), 11, 16) == date(2026, 5, 16)

    def test_purchase_day_after_close_rolls_to_next_cycle(self):
        # Apr 12 is after Apr 11 close → next cycle closes May 11 → due May 16.
        assert compute_effective_date(date(2026, 4, 12), 11, 16) == date(2026, 5, 16)

    def test_cycle_spanning_month_boundary(self):
        # Tassio card: close 28, due 5 (of next month).
        # Mar 15 → cycle closes Mar 28 → bill due Apr 5.
        assert compute_effective_date(date(2026, 3, 15), 28, 5) == date(2026, 4, 5)

    def test_purchase_after_close_day_crosses_two_months(self):
        # Mar 29 (after the Mar 28 close) → next close Apr 28 → due May 5.
        assert compute_effective_date(date(2026, 3, 29), 28, 5) == date(2026, 5, 5)

    def test_close_day_clamps_to_month_end(self):
        # close_day=31 with a 30-day month should clamp to the last day.
        # Apr has 30 days. Apr 30 is the effective close day. Due 10 of May.
        assert compute_effective_date(date(2026, 4, 15), 31, 10) == date(2026, 5, 10)

    def test_due_day_clamps_to_month_end(self):
        # due_day=31 with Feb (28 days in 2026) clamps to 28.
        # close=10 → Feb cycle closes Feb 10 → due clamps to Feb 28.
        assert compute_effective_date(date(2026, 2, 5), 10, 31) == date(2026, 2, 28)

    def test_year_wraparound(self):
        # Dec purchase on CC with close day in December → cycle closes Dec, due Jan.
        assert compute_effective_date(date(2026, 12, 20), 28, 5) == date(2027, 1, 5)

    def test_december_purchase_after_close(self):
        # Dec 29, close=28 → next cycle closes Jan 28 → due Feb 5.
        assert compute_effective_date(date(2026, 12, 29), 28, 5) == date(2027, 2, 5)

    def test_passthrough_when_close_day_missing(self):
        # Without a close day, we can't compute the cycle — return tx_date.
        assert compute_effective_date(date(2026, 4, 3), None, 16) == date(2026, 4, 3)

    def test_passthrough_when_due_day_missing(self):
        assert compute_effective_date(date(2026, 4, 3), 11, None) == date(2026, 4, 3)

    def test_passthrough_when_both_missing(self):
        assert compute_effective_date(date(2026, 4, 3), None, None) == date(2026, 4, 3)

    def test_close_and_due_same_day(self):
        # Edge: close and due are the same calendar day. A cycle where the
        # bill is due on the close day itself (uncommon but legal).
        # Close=15, due=15. Mar 10 purchase → cycle closes Mar 15 → due Mar 15.
        # Wait — due > close required. With close=15 and due=15, "due day
        # strictly after close" wraps to next month. So Mar 10 → Apr 15.
        assert compute_effective_date(date(2026, 3, 10), 15, 15) == date(2026, 4, 15)


# ---------------------------------------------------------------------------
# Unit tests: apply_effective_date — dispatch on account type.
# ---------------------------------------------------------------------------


class TestApplyEffectiveDate:
    """Helper that sets transaction.effective_date based on account."""

    def test_non_cc_account_uses_purchase_date(self):
        tx = Transaction(
            user_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            description="x",
            amount=Decimal("10"),
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
        )
        account = Account(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            name="checking",
            type="checking",
            balance=Decimal("0"),
        )
        apply_effective_date(tx, account)
        assert tx.effective_date == date(2026, 4, 3)

    def test_cc_account_with_full_metadata(self):
        tx = Transaction(
            user_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            description="x",
            amount=Decimal("10"),
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
        )
        account = Account(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            name="gold",
            type="credit_card",
            balance=Decimal("0"),
            statement_close_day=11,
            payment_due_day=16,
        )
        apply_effective_date(tx, account)
        assert tx.effective_date == date(2026, 4, 16)

    def test_manual_effective_bill_date_override_wins(self):
        """User-set effective_bill_date beats both Pluggy bill_due_date and
        cycle math (issue #92, LucasFidelis manual override)."""
        tx = Transaction(
            user_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            description="x",
            amount=Decimal("10"),
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
        )
        tx.effective_bill_date = date(2026, 6, 16)  # user explicitly says June
        account = Account(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            name="gold",
            type="credit_card",
            balance=Decimal("0"),
            statement_close_day=11,
            payment_due_day=16,
        )
        # Even when sync passes a Pluggy bill_due_date, override still wins.
        apply_effective_date(tx, account, bill_due_date=date(2026, 5, 16))
        assert tx.effective_date == date(2026, 6, 16)

    def test_manual_effective_bill_date_works_for_non_cc_too(self):
        """The override is mainly for CC accounts but the helper applies it
        regardless — useful if a future feature lets users override on other
        accounts; today the schema only exposes it for CC."""
        tx = Transaction(
            user_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            description="x",
            amount=Decimal("10"),
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
        )
        tx.effective_bill_date = date(2026, 5, 1)
        account = Account(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            name="checking",
            type="checking",
            balance=Decimal("0"),
        )
        apply_effective_date(tx, account)
        assert tx.effective_date == date(2026, 5, 1)

    def test_cc_account_without_cycle_metadata_falls_back_to_purchase_date(self):
        tx = Transaction(
            user_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            description="x",
            amount=Decimal("10"),
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
        )
        account = Account(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            name="nubank",
            type="credit_card",
            balance=Decimal("0"),
            statement_close_day=None,
            payment_due_day=None,
        )
        apply_effective_date(tx, account)
        assert tx.effective_date == date(2026, 4, 3)

    def test_none_account_falls_back_to_purchase_date(self):
        tx = Transaction(
            user_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            description="x",
            amount=Decimal("10"),
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
        )
        apply_effective_date(tx, None)
        assert tx.effective_date == date(2026, 4, 3)


# ---------------------------------------------------------------------------
# Integration helpers and fixtures.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def cc_account(session, test_user, test_connection):
    """A credit card account with close=11, due=16 (gold-like)."""
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=test_connection.id,
        external_id="cc-ext",
        name="gold",
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
        statement_close_day=11,
        payment_due_day=16,
        credit_limit=Decimal("5000"),
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


async def _make_tx(
    session,
    user_id,
    account_id,
    tx_date: date,
    amount: Decimal,
    tx_type: str = "debit",
    source: str = "sync",
    effective_date: date | None = None,
    category_id=None,
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user_id,
        account_id=account_id,
        description="test",
        amount=amount,
        currency="BRL",
        date=tx_date,
        effective_date=effective_date if effective_date is not None else tx_date,
        type=tx_type,
        source=source,
        status="posted",
        category_id=category_id,
        amount_primary=amount,
        created_at=datetime.now(timezone.utc),
    )
    session.add(tx)
    await session.flush()
    return tx


async def _set_mode(session, mode: str) -> None:
    await admin_service.set_app_setting(session, "credit_card_accounting_mode", mode)


# ---------------------------------------------------------------------------
# Safety net: the before_insert event listener defaults effective_date to date.
# ---------------------------------------------------------------------------


class TestEventListenerSafetyNet:
    @pytest.mark.asyncio
    async def test_effective_date_defaults_to_date_when_unset(
        self, session, test_user, test_account
    ):
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            account_id=test_account.id,
            description="auto",
            amount=Decimal("5"),
            currency="BRL",
            date=date(2026, 4, 3),
            type="debit",
            source="manual",
            status="posted",
            amount_primary=Decimal("5"),
            created_at=datetime.now(timezone.utc),
        )
        session.add(tx)
        await session.commit()
        await session.refresh(tx)
        assert tx.effective_date == date(2026, 4, 3)


# ---------------------------------------------------------------------------
# Global setting getter.
# ---------------------------------------------------------------------------


class TestGlobalSetting:
    @pytest.mark.asyncio
    async def test_default_is_cash_when_unset(self, session, clean_db):
        mode = await admin_service.get_credit_card_accounting_mode(session)
        assert mode == "cash"

    @pytest.mark.asyncio
    async def test_returns_stored_cash(self, session, clean_db):
        await admin_service.set_app_setting(session, "credit_card_accounting_mode", "cash")
        mode = await admin_service.get_credit_card_accounting_mode(session)
        assert mode == "cash"

    @pytest.mark.asyncio
    async def test_returns_stored_accrual(self, session, clean_db):
        await admin_service.set_app_setting(session, "credit_card_accounting_mode", "accrual")
        mode = await admin_service.get_credit_card_accounting_mode(session)
        assert mode == "accrual"

    @pytest.mark.asyncio
    async def test_ignores_invalid_value(self, session, clean_db):
        await admin_service.set_app_setting(session, "credit_card_accounting_mode", "bogus")
        mode = await admin_service.get_credit_card_accounting_mode(session)
        assert mode == "cash"  # falls back to default


# ---------------------------------------------------------------------------
# Aggregation queries: dashboard summary — the showcase case.
#
# Scenario: gold card with close=11, due=16.
#   • Mar 30 charge R$100  → effective_date Apr 16 (bill paid in Apr)
#   • Apr 5  charge R$ 50  → effective_date Apr 16 (same bill)
#   • Apr 12 charge R$ 30  → effective_date May 16 (next cycle)
#   • Apr 20 charge R$ 20  → effective_date May 16
#
# Expected monthly totals for April:
#   cash    = R$50 + R$30 + R$20 = R$100 (Apr 5, 12, 20 fall in April)
#   accrual = R$100 + R$50       = R$150 (txs whose bill is due in Apr)
# ---------------------------------------------------------------------------


class TestDashboardSummary:
    @pytest_asyncio.fixture
    async def seeded(self, session, test_user, cc_account, test_categories):
        # food category for category aggregation tests
        food_cat = test_categories[0]
        # Mar 30: R$100 debit, effective Apr 16 (bills paid in April)
        await _make_tx(
            session,
            test_user.id,
            cc_account.id,
            date(2026, 3, 30),
            Decimal("100"),
            effective_date=date(2026, 4, 16),
            category_id=food_cat.id,
        )
        # Apr 5: R$50 debit, effective Apr 16
        await _make_tx(
            session,
            test_user.id,
            cc_account.id,
            date(2026, 4, 5),
            Decimal("50"),
            effective_date=date(2026, 4, 16),
            category_id=food_cat.id,
        )
        # Apr 12: R$30 debit, effective May 16 (next cycle)
        await _make_tx(
            session,
            test_user.id,
            cc_account.id,
            date(2026, 4, 12),
            Decimal("30"),
            effective_date=date(2026, 5, 16),
            category_id=food_cat.id,
        )
        # Apr 20: R$20 debit, effective May 16
        await _make_tx(
            session,
            test_user.id,
            cc_account.id,
            date(2026, 4, 20),
            Decimal("20"),
            effective_date=date(2026, 5, 16),
            category_id=food_cat.id,
        )
        await session.commit()

    @pytest.mark.asyncio
    async def test_cash_mode_april_totals(self, session, test_user, test_workspace, seeded):
        await _set_mode(session, "cash")
        summary = await dashboard_service.get_summary(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        # Cash: Apr 5 (50) + Apr 12 (30) + Apr 20 (20) = 100
        assert summary.monthly_expenses == 100.0

    @pytest.mark.asyncio
    async def test_accrual_mode_april_totals(self, session, test_user, test_workspace, seeded):
        await _set_mode(session, "accrual")
        summary = await dashboard_service.get_summary(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        # Accrual: Mar 30 (100) + Apr 5 (50) = 150
        # (both bills hit Apr 16, land in the April month bucket)
        assert summary.monthly_expenses == 150.0

    @pytest.mark.asyncio
    async def test_cash_mode_may_totals(self, session, test_user, test_workspace, seeded):
        await _set_mode(session, "cash")
        summary = await dashboard_service.get_summary(
            session, test_workspace.id, test_user.id, month=date(2026, 5, 1)
        )
        # Cash: no May purchases
        assert summary.monthly_expenses == 0.0

    @pytest.mark.asyncio
    async def test_accrual_mode_may_totals(self, session, test_user, test_workspace, seeded):
        await _set_mode(session, "accrual")
        summary = await dashboard_service.get_summary(
            session, test_workspace.id, test_user.id, month=date(2026, 5, 1)
        )
        # Accrual: Apr 12 (30) + Apr 20 (20) = 50 — bills due May 16
        assert summary.monthly_expenses == 50.0

    @pytest.mark.asyncio
    async def test_total_conserved_across_modes(self, session, test_user, test_workspace, seeded):
        """The grand total across enough months must match regardless of mode."""
        await _set_mode(session, "cash")
        cash_total = 0.0
        for m in [date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1), date(2026, 6, 1)]:
            s = await dashboard_service.get_summary(session, test_workspace.id, test_user.id, month=m)
            cash_total += s.monthly_expenses
        await _set_mode(session, "accrual")
        accrual_total = 0.0
        for m in [date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1), date(2026, 6, 1)]:
            s = await dashboard_service.get_summary(session, test_workspace.id, test_user.id, month=m)
            accrual_total += s.monthly_expenses
        # All 4 charges account for R$200 total regardless of which month buckets them.
        assert cash_total == 200.0
        assert accrual_total == 200.0


# ---------------------------------------------------------------------------
# Aggregation: spending by category (dashboard pie).
# ---------------------------------------------------------------------------


class TestSpendingByCategory:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["cash", "accrual"])
    async def test_pending_credit_card_spend_is_available_in_projected_total(
        self, session, test_user, test_workspace, cc_account, test_categories, mode
    ):
        """The dashboard category widget can include pending card spend.

        ``total`` remains the settled-only value used by the actual/forecast
        split, while ``projected_total`` is the all-in value that must match
        the dashboard drill-down.
        """
        food = test_categories[0]
        today = date.today()
        pending = await _make_tx(
            session, test_user.id, cc_account.id, today,
            Decimal("100"), effective_date=today, category_id=food.id,
        )
        pending.status = "pending"
        await session.commit()
        await _set_mode(session, mode)

        spending = await dashboard_service.get_spending_by_category(
            session, test_workspace.id, test_user.id, month=today.replace(day=1)
        )
        food_row = next(row for row in spending if row.category_id == str(food.id))

        assert food_row.total == 0.0
        assert food_row.projected_total == 100.0

    @pytest.mark.asyncio
    async def test_category_breakdown_follows_mode(
        self, session, test_user, test_workspace, cc_account, test_categories
    ):
        food = test_categories[0]
        transport = test_categories[1]
        # Mar 30: R$100 food, bill Apr 16
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 3, 30),
            Decimal("100"), effective_date=date(2026, 4, 16), category_id=food.id,
        )
        # Apr 12: R$40 transport, bill May 16
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 4, 12),
            Decimal("40"), effective_date=date(2026, 5, 16), category_id=transport.id,
        )
        await session.commit()

        await _set_mode(session, "cash")
        cash = await dashboard_service.get_spending_by_category(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        cash_map = {c.category_name: c.total for c in cash}
        # Cash April: only Apr 12 transport R$40 counts
        assert cash_map.get("Transporte", 0) == 40.0
        assert cash_map.get("Alimentação", 0) == 0.0

        await _set_mode(session, "accrual")
        accrual = await dashboard_service.get_spending_by_category(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        accrual_map = {c.category_name: c.total for c in accrual}
        # Accrual April: Mar 30 food R$100 bills Apr 16
        assert accrual_map.get("Alimentação", 0) == 100.0
        assert accrual_map.get("Transporte", 0) == 0.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["cash", "accrual"])
    async def test_category_breakdown_honors_effective_bill_date_override(
        self, session, test_user, test_workspace, cc_account, test_categories, mode
    ):
        """Issue #232: when the user manually moves a credit-card purchase to
        a different invoice via effective_bill_date, the dashboard category
        panel must aggregate it under the invoice month — not the purchase
        month — in BOTH cash and accrual modes. The override beats whichever
        date column the mode would otherwise bucket by, matching the
        transaction list and the bill view."""
        food = test_categories[0]
        # Purchased May 27. effective_date deliberately left in May (the stale
        # purchase month) so the only thing that can move it to June is the
        # override — proving the override wins over both report columns.
        tx = await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 5, 27),
            Decimal("100"), effective_date=date(2026, 5, 27), category_id=food.id,
        )
        tx.effective_bill_date = date(2026, 6, 1)  # user moved it to the June invoice
        await session.commit()

        await _set_mode(session, mode)

        # May must NOT include the purchase anymore.
        may = await dashboard_service.get_spending_by_category(
            session, test_workspace.id, test_user.id, month=date(2026, 5, 1)
        )
        may_map = {c.category_name: c.total for c in may}
        assert may_map.get("Alimentação", 0) == 0.0, (
            f"{mode}: override'd tx must leave its purchase month"
        )

        # June (the invoice month) must include it.
        june = await dashboard_service.get_spending_by_category(
            session, test_workspace.id, test_user.id, month=date(2026, 6, 1)
        )
        june_map = {c.category_name: c.total for c in june}
        assert june_map.get("Alimentação", 0) == 100.0, (
            f"{mode}: override'd tx must land in the invoice month"
        )

    @pytest.mark.asyncio
    async def test_summary_honors_effective_bill_date_override_in_cash_mode(
        self, session, test_user, test_workspace, cc_account, test_categories
    ):
        """Companion to the category test: the dashboard summary totals must
        also follow the manual invoice override (issue #232)."""
        food = test_categories[0]
        tx = await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 5, 27),
            Decimal("100"), effective_date=date(2026, 5, 27), category_id=food.id,
        )
        tx.effective_bill_date = date(2026, 6, 1)
        await session.commit()

        await _set_mode(session, "cash")
        may = await dashboard_service.get_summary(
            session, test_workspace.id, test_user.id, month=date(2026, 5, 1)
        )
        june = await dashboard_service.get_summary(
            session, test_workspace.id, test_user.id, month=date(2026, 6, 1)
        )
        assert may.monthly_expenses == 0.0
        assert june.monthly_expenses == 100.0


# ---------------------------------------------------------------------------
# Budget vs actual.
# ---------------------------------------------------------------------------


class TestBudgetVsActual:
    @pytest.mark.asyncio
    async def test_budget_spending_follows_mode(
        self, session, test_user, test_workspace, cc_account, test_categories
    ):
        from app.models.budget import Budget
        food = test_categories[0]
        # Budget R$200/month for food
        budget = Budget(
            id=uuid.uuid4(),
            user_id=test_user.id,
            category_id=food.id,
            amount=Decimal("200"),
            currency="BRL",
            month=date(2026, 4, 1),
        )
        session.add(budget)

        # Mar 30 R$150 food (effective Apr 16)
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 3, 30),
            Decimal("150"), effective_date=date(2026, 4, 16), category_id=food.id,
        )
        # Apr 5 R$30 food (effective Apr 16)
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 4, 5),
            Decimal("30"), effective_date=date(2026, 4, 16), category_id=food.id,
        )
        # Apr 15 R$20 food (effective May 16 — next cycle)
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 4, 15),
            Decimal("20"), effective_date=date(2026, 5, 16), category_id=food.id,
        )
        await session.commit()

        await _set_mode(session, "cash")
        cash = await budget_service.get_budget_vs_actual(
            session, test_workspace.id, test_user.id, date(2026, 4, 1)
        )
        cash_food = next((c for c in cash if c.category_id == food.id), None)
        # Cash April: Apr 5 (30) + Apr 15 (20) = 50
        assert cash_food is not None
        assert float(cash_food.actual_amount) == 50.0

        await _set_mode(session, "accrual")
        accrual = await budget_service.get_budget_vs_actual(
            session, test_workspace.id, test_user.id, date(2026, 4, 1)
        )
        accrual_food = next((c for c in accrual if c.category_id == food.id), None)
        # Accrual April: Mar 30 (150) + Apr 5 (30) = 180
        assert accrual_food is not None
        assert float(accrual_food.actual_amount) == 180.0


# ---------------------------------------------------------------------------
# Reports: income/expenses monthly report.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Invariant: account balance queries are NOT affected by mode.
# ---------------------------------------------------------------------------


class TestAccountBalanceInvariant:
    """The physical balance of an account is independent of reporting mode.
    The CC account detail page's cycle navigation also uses Transaction.date
    deliberately, so get_account_summary should return the same numbers
    regardless of the global accounting mode."""

    @pytest.mark.asyncio
    async def test_account_balance_history_unchanged_by_mode(
        self, session, test_user, test_workspace, test_account
    ):
        """Non-CC account: effective_date == date so both modes are identical."""
        await _make_tx(
            session, test_user.id, test_account.id, date(2026, 4, 3),
            Decimal("100"), tx_type="debit",
        )
        await session.commit()

        await _set_mode(session, "cash")
        cash = await account_service.get_account_balance_history(
            session, test_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )
        await _set_mode(session, "accrual")
        accrual = await account_service.get_account_balance_history(
            session, test_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )
        assert cash == accrual


# ---------------------------------------------------------------------------
# Transaction update: changing date refreshes effective_date.
# ---------------------------------------------------------------------------


class TestTransactionUpdateRefreshesEffectiveDate:
    @pytest.mark.asyncio
    async def test_changing_date_on_cc_tx_refreshes_effective_date(
        self, session, test_user, test_workspace, cc_account
    ):
        from app.schemas.transaction import TransactionUpdate
        from app.services.transaction_service import create_transaction, update_transaction
        from app.schemas.transaction import TransactionCreate

        created = await create_transaction(
            session, test_workspace.id, test_user.id,
            TransactionCreate(
                account_id=cc_account.id,
                description="test",
                amount=Decimal("50"),
                currency="BRL",
                date=date(2026, 4, 3),  # Apr 3 → effective Apr 16
                type="debit",
            )
        )
        assert created.effective_date == date(2026, 4, 16)

        updated = await update_transaction(
            session, created.id, test_workspace.id, test_user.id,
            TransactionUpdate(date=date(2026, 4, 12))  # Apr 12 → effective May 16
        )
        assert updated is not None
        assert updated.effective_date == date(2026, 5, 16)


# ---------------------------------------------------------------------------
# Account update: changing close/due days recomputes historical effective_dates.
# ---------------------------------------------------------------------------


class TestAccountCycleEditRecomputesEffectiveDates:
    @pytest.mark.asyncio
    async def test_changing_close_day_rebuckets_historical_txs(
        self, session, test_user, test_workspace, cc_account
    ):
        from app.schemas.account import AccountUpdate

        # Create 2 historical txs.
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 3, 5),
            Decimal("10"), effective_date=date(2026, 3, 16),
        )
        await _make_tx(
            session, test_user.id, cc_account.id, date(2026, 3, 20),
            Decimal("20"), effective_date=date(2026, 4, 16),
        )
        await session.commit()

        # Now admin changes the close day from 11 to 25.
        # With close=25 and due=16:
        #   Mar 5  → cycle Feb 26..Mar 25 → bill due Apr 16
        #   Mar 20 → cycle Feb 26..Mar 25 → bill due Apr 16
        await account_service.update_account(
            session, cc_account.id, test_workspace.id,
            AccountUpdate(statement_close_day=25)
        )
        result = await session.execute(
            select(Transaction).where(Transaction.account_id == cc_account.id)
            .order_by(Transaction.date)
        )
        txs = result.scalars().all()
        assert all(t.effective_date == date(2026, 4, 16) for t in txs)


# ---------------------------------------------------------------------------
# Manual cycle override (effective_bill_date) — tx list filter must respect
# the override regardless of accounting mode (issue #92, LucasFidelis).
# ---------------------------------------------------------------------------


class TestEffectiveBillDateFiltersList:
    @pytest.mark.asyncio
    async def test_override_moves_tx_between_cycles_in_cash_mode(
        self, session, test_user, test_workspace, cc_account
    ):
        """A tx whose natural date falls in May, but with an effective_bill_date
        in March, must be returned for a March-window query AND excluded from
        a May-window query — even in cash mode (where the default filter is
        Transaction.date)."""
        from app.services.transaction_service import get_transactions
        await _set_mode(session, "cash")
        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 18), Decimal("55.90"),
            effective_date=date(2026, 5, 22),
        )
        tx.effective_bill_date = date(2026, 3, 1)
        await session.commit()

        # March window: should include the override'd tx.
        march_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 2, 16), to_date=date(2026, 3, 15),
            accounting_mode="cash",
        )
        assert any(t.id == tx.id for t in march_txs)

        # May window: should NOT include it anymore.
        may_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 16), to_date=date(2026, 5, 15),
            accounting_mode="cash",
        )
        assert not any(t.id == tx.id for t in may_txs)

    @pytest.mark.asyncio
    async def test_override_moves_tx_between_cycles_in_accrual_mode(
        self, session, test_user, test_workspace, cc_account
    ):
        """Same behavior in accrual mode — override must beat both modes'
        default columns."""
        from app.services.transaction_service import get_transactions
        await _set_mode(session, "accrual")
        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 18), Decimal("55.90"),
            effective_date=date(2026, 5, 22),  # accrual would put this in May
        )
        tx.effective_bill_date = date(2026, 3, 1)
        await session.commit()

        march_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 2, 16), to_date=date(2026, 3, 15),
            accounting_mode="accrual",
        )
        assert any(t.id == tx.id for t in march_txs)

    @pytest.mark.asyncio
    async def test_bill_id_filter_includes_unlinked_txs_in_cycle_window(
        self, session, test_user, test_workspace, cc_account
    ):
        """When a tx is NOT linked to the bill via bill_id (e.g. a manual
        recurring entry the user added to compensate for a tx Pluggy failed
        to fetch — abdalanervoso's Wellhub on Bradesco case), it should
        still count toward the bill's cycle if its date falls in the
        cycle window."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        # Pluggy bill due Apr 16
        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-x", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        # Linked tx (the real one Pluggy returned)
        linked = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 5), Decimal("50"),
            effective_date=date(2026, 4, 16),
        )
        linked.bill_id = bill.id

        # Unlinked manual recurring (the workaround tx)
        unlinked = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 6), Decimal("50"),
            effective_date=date(2026, 4, 16),
        )
        await session.commit()

        # Cycle window for this bill = [Mar 17, Apr 16]
        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=bill.id,
            from_date=date(2026, 3, 17), to_date=date(2026, 4, 16),
            accounting_mode="cash",
        )
        ids = {t.id for t in txs}
        assert linked.id in ids
        assert unlinked.id in ids, (
            "manual unlinked tx in cycle window must still count when filtering "
            "by bill_id (issue #92, abdalanervoso's recurring-payment workaround)"
        )

    @pytest.mark.asyncio
    async def test_pending_sync_included_when_effective_date_matches_active_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """Pending sync tx with bill_id NULL but effective_date == active
        bill's due_date IS included — cycle math pre-classified it to this
        bill, even though the provider hasn't tagged a billId yet. This is
        abdalanervoso's empty-May case: late-April pending charges with
        effective_date=2026-05-10 must show up in May."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        may_bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="may", due_date=date(2026, 5, 10),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(may_bill)
        await session.flush()

        # Pending sync tx, no billId, effective_date matches May's due_date
        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 17), Decimal("44.90"),
            effective_date=date(2026, 5, 10),  # cycle-math pre-classified to May
            source="sync",
        )
        pending.status = "pending"
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=may_bill.id,
            from_date=date(2026, 4, 11), to_date=date(2026, 5, 10),
            accounting_mode="cash",
        )
        assert pending.id in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_inprogress_cycle_includes_prev_close_day_tx_per_brazilian_convention(
        self, session, test_user, test_workspace, cc_account
    ):
        """Brazilian convention: a tx ON the previous close day belongs to the
        NEXT cycle. Cycle math sets effective_date accordingly, but the
        in-progress cycle window must also START at prev_close (not
        prev_close+1) so the date filter picks it up. abdalanervoso's
        SUPERMERCADO MERCOCENTR dated 2026-04-30 with effective_date
        2026-06-10 must show in the in-progress June cycle."""
        from app.services.transaction_service import get_transactions

        # Pending sync, no billId, dated on the close day (April 30 with close=30)
        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 30), Decimal("91.51"),
            effective_date=date(2026, 6, 10),  # cycle-math classified to June
            source="sync",
        )
        pending.status = "pending"
        await session.commit()

        # In-progress June cycle (cycle-math fallback, no bill_id passed)
        # range = [April 30, May 29] — the start INCLUDES the prev close day.
        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 30), to_date=date(2026, 5, 29),
            accounting_mode="cash",
        )
        assert pending.id in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_inprogress_cycle_excludes_already_billed_txs(
        self, session, test_user, test_workspace, cc_account
    ):
        """When the user views the in-progress cycle (no bill_id passed) but
        the date window overlaps a closed bill's range, txs already linked
        to that closed bill must NOT appear — otherwise they'd double-count
        in the bar/total against their bill's view."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        prior_bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="may", due_date=date(2026, 5, 10),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(prior_bill)
        await session.flush()

        # Tx already linked to the May bill, dated within the in-progress
        # June cycle window
        billed = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 5, 5), Decimal("50"),
            effective_date=date(2026, 5, 10),
        )
        billed.bill_id = prior_bill.id
        await session.commit()

        # In-progress cycle window happens to include May 5. With the
        # `unbilled_only` flag set (which account-detail uses for the
        # in-progress cycle), the prior-bill tx must NOT appear.
        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 30), to_date=date(2026, 5, 29),
            accounting_mode="cash",
            unbilled_only=True,
        )
        assert billed.id not in {t.id for t in txs}

        # Without unbilled_only (e.g., the global /transactions list page),
        # the same tx IS visible — the flag is opt-in.
        txs_unfiltered, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 30), to_date=date(2026, 5, 29),
            accounting_mode="cash",
        )
        assert billed.id in {t.id for t in txs_unfiltered}

    @pytest.mark.asyncio
    async def test_bill_view_filter_is_mode_independent(
        self, session, test_user, test_workspace, cc_account
    ):
        """Bill view = bank-truth: a 4/30 charge with effective_date 6/10
        must show in the in-progress June cycle in BOTH cash and accrual
        modes. The cycle is the bank's bill, not the user's report; the
        accounting mode only affects balance/reports, not what's in a bill.

        Without this carve-out, accrual mode filtered the in-progress
        cycle by effective_date against a close-day window, hiding the
        tx (issue #92, abdalanervoso's accrual report).
        """
        from app.services.transaction_service import get_transactions

        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 30), Decimal("91.51"),
            effective_date=date(2026, 6, 10),
            source="sync",
        )
        pending.status = "pending"
        await session.commit()

        for mode in ("cash", "accrual"):
            txs, _, _ = await get_transactions(
                session, test_workspace.id, test_user.id, account_id=cc_account.id,
                from_date=date(2026, 4, 30), to_date=date(2026, 5, 29),
                accounting_mode=mode,
                unbilled_only=True,
            )
            assert pending.id in {t.id for t in txs}, (
                f"in-progress bill view must include the tx in {mode} mode"
            )

    @pytest.mark.asyncio
    async def test_global_list_still_mode_aware_outside_bill_view(
        self, session, test_user, test_workspace, cc_account
    ):
        """Regression guard: outside the bill view (no bill_id, no
        unbilled_only), the global list MUST still respect accounting
        mode. Accrual users on /transactions filter by effective_date so
        a 4/30 charge effective 6/10 appears in the JUNE date window
        (when cash hits), not the April one.
        """
        from app.services.transaction_service import get_transactions

        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 30), Decimal("91.51"),
            effective_date=date(2026, 6, 10),
            source="sync",
        )
        await session.commit()

        # Cash mode: filtered by purchase date → in April window
        txs_cash_apr, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 1), to_date=date(2026, 4, 30),
            accounting_mode="cash",
        )
        assert tx.id in {t.id for t in txs_cash_apr}

        # Accrual mode: filtered by effective_date → NOT in April window,
        # but IS in June window. This is the existing mode-aware semantic
        # callers outside the bill view rely on.
        txs_accrual_apr, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 1), to_date=date(2026, 4, 30),
            accounting_mode="accrual",
        )
        assert tx.id not in {t.id for t in txs_accrual_apr}

        txs_accrual_jun, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 6, 1), to_date=date(2026, 6, 30),
            accounting_mode="accrual",
        )
        assert tx.id in {t.id for t in txs_accrual_jun}

    @pytest.mark.asyncio
    async def test_pending_sync_excluded_from_past_bill_when_effective_date_points_elsewhere(
        self, session, test_user, test_workspace, cc_account
    ):
        """Reverse case: pending sync tx whose effective_date points to a
        FUTURE bill must NOT show in a past closed bill. Keeps ingrid's
        fix intact — pending charges don't pollute closed statements."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        april_bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="apr", due_date=date(2026, 4, 10),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(april_bill)
        await session.flush()

        # Pending tx whose cycle math classified it to a DIFFERENT bill (May)
        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("99"),
            effective_date=date(2026, 5, 10),  # NOT April's due_date
            source="sync",
        )
        pending.status = "pending"
        await session.commit()

        # Viewing April bill — must NOT include this pending tx
        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=april_bill.id,
            from_date=date(2026, 3, 11), to_date=date(2026, 4, 10),
            accounting_mode="cash",
        )
        assert pending.id not in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_bill_id_filter_excludes_pending_sync_pointing_to_other_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """Pending sync txs whose effective_date points to a DIFFERENT bill
        (cycle math classified them elsewhere) must NOT auto-bucket into
        this bill by date. Posted sync / manual entries with date in window
        still count regardless of effective_date (they're definitive)."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        # Active bill (April), plus an existing future bill (May) the
        # pending tx will be cycle-math-classified to.
        april = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-z", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(april)
        await session.flush()

        # Pending sync tx with effective_date pointing to a DIFFERENT bill
        # (May) — cycle math classified it elsewhere, must NOT show in April
        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("99"),
            effective_date=date(2026, 5, 16),  # ≠ April's due_date
            source="sync",
        )
        pending.status = "pending"

        # Posted sync tx in window without billId — SHOULD count (provider
        # returned but didn't tag, reasonable to fill in by date)
        posted_synced = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 9), Decimal("50"),
            effective_date=date(2026, 4, 16),
            source="sync",
        )
        posted_synced.status = "posted"

        # Manual user entry in window — SHOULD count (explicit intent)
        manual = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 10), Decimal("75"),
            effective_date=date(2026, 4, 16),
            source="manual",
        )
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=april.id,
            from_date=date(2026, 3, 17), to_date=date(2026, 4, 16),
            accounting_mode="cash",
        )
        ids = {t.id for t in txs}
        assert pending.id not in ids, (
            "pending sync pointing to a different bill must NOT be counted "
            "in this bill"
        )
        assert posted_synced.id in ids
        assert manual.id in ids

    @pytest.mark.asyncio
    async def test_bill_id_filter_excludes_unlinked_txs_outside_window(
        self, session, test_user, test_workspace, cc_account
    ):
        """An unlinked tx with a date outside the cycle window must NOT be
        counted — otherwise we'd pick up unrelated manual entries."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-y", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        # Unlinked tx in a totally different month — should NOT be in cycle
        outside = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 1, 5), Decimal("99"),
            effective_date=date(2026, 1, 16),
        )
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=bill.id,
            from_date=date(2026, 3, 17), to_date=date(2026, 4, 16),
            accounting_mode="cash",
        )
        assert outside.id not in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_bill_id_filter_includes_pending_tx_with_bill_id_set(
        self, session, test_user, test_workspace, cc_account
    ):
        """The pending-sync exclusion only applies when bill_id IS NULL.
        A pending tx that Pluggy already tagged with a billId is still
        bank-truth and must count — otherwise we'd lose pending charges
        that the bank has already classified."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-pending-tagged", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        # Pluggy tagged a pending tx — bill_id is set even though status is pending
        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("50"),
            effective_date=date(2026, 4, 16),
            source="sync",
        )
        tx.bill_id = bill.id
        tx.status = "pending"
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=bill.id,
            from_date=date(2026, 3, 17), to_date=date(2026, 4, 16),
            accounting_mode="cash",
        )
        assert tx.id in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_bill_id_filter_includes_posted_sync_unlinked_in_window(
        self, session, test_user, test_workspace, cc_account
    ):
        """Posted sync tx without billId is the rare case where the provider
        returned the tx but didn't tag a bill. Date-window inclusion is
        reasonable — the user wants to see their charges, and the tx is
        definitively settled. Only pending sync without billId is excluded."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-posted-untagged", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("50"),
            effective_date=date(2026, 4, 16),
            source="sync",
        )
        tx.status = "posted"
        # bill_id stays None
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=bill.id,
            from_date=date(2026, 3, 17), to_date=date(2026, 4, 16),
            accounting_mode="cash",
        )
        assert tx.id in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_bill_id_filter_includes_ofx_imported_in_window(
        self, session, test_user, test_workspace, cc_account
    ):
        """An OFX import is a definitive user intent — must count toward the
        bill cycle whose window contains its date. Confirms the pending-sync
        exclusion is narrow (sync+pending only), not blanket source-based."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-ofx", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("50"),
            effective_date=date(2026, 4, 16),
            source="ofx",
        )
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=bill.id,
            from_date=date(2026, 3, 17), to_date=date(2026, 4, 16),
            accounting_mode="cash",
        )
        assert tx.id in {t.id for t in txs}

    @pytest.mark.asyncio
    async def test_override_to_date_with_no_matching_bill_keeps_bill_id_null(
        self, session, test_user, test_workspace, cc_account
    ):
        """The user can pick any date as effective_bill_date — including one
        that doesn't correspond to a known bill (e.g. a far-future statement
        that hasn't been issued yet). bill_id stays null, effective_date
        follows the override, and the tx is bucketed by override only."""
        from app.services.transaction_service import update_transaction
        from app.schemas.transaction import TransactionUpdate

        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 18), Decimal("55.90"),
            effective_date=date(2026, 5, 16),
            source="manual",
        )
        await session.commit()

        # No bill exists for 2099-01-01 — override still takes effect
        await update_transaction(
            session, tx.id, test_workspace.id, test_user.id,
            TransactionUpdate(effective_bill_date=date(2099, 1, 1)),
        )
        await session.commit()
        await session.refresh(tx)

        assert tx.effective_bill_date == date(2099, 1, 1)
        assert tx.effective_date == date(2099, 1, 1)
        assert tx.bill_id is None

    @pytest.mark.asyncio
    async def test_credit_tx_with_bill_id_counts_as_income(
        self, session, test_user, test_workspace, cc_account
    ):
        """Refund/return txs are type=credit. Per-bill summary must include
        them in monthly_income when their bill_id matches — otherwise CC
        refunds show up as 0 for the cycle."""
        from app.services.account_service import get_account_summary
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-refund", due_date=date(2026, 4, 16),
            total_amount=Decimal("0"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        refund = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("80"),
            effective_date=date(2026, 4, 16),
            tx_type="credit",
        )
        refund.bill_id = bill.id
        await session.commit()

        summary = await get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 3, 17), date_to=date(2026, 4, 16),
            bill_id=bill.id,
        )

        assert summary is not None
        assert summary["monthly_income"] == 80.0

    @pytest.mark.asyncio
    async def test_cc_refund_credit_nets_against_debits_in_bill_total(
        self, session, test_user, test_workspace, cc_account
    ):
        """For CC accounts, refund credits must subtract from the cycle's
        monthly_expenses so 'Total da fatura' matches the bank's bill (which
        is net of refunds, e.g. R$50 charge + R$50 refund = R$0 owed).
        abdalanervoso reported this on Bradesco — refunds on the same day
        as the original charge should zero out the cycle."""
        from app.services.account_service import get_account_summary
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-net", due_date=date(2026, 4, 16),
            total_amount=Decimal("0"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        # Original charge (debit)
        charge = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 17), Decimal("44.90"),
            effective_date=date(2026, 4, 16),
        )
        charge.bill_id = bill.id

        # Same-day refund (credit) — fully reverses the charge
        refund = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 17), Decimal("44.90"),
            effective_date=date(2026, 4, 16),
            tx_type="credit",
        )
        refund.bill_id = bill.id

        # An unrelated charge that should still appear in the bill
        other = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 18), Decimal("32.50"),
            effective_date=date(2026, 4, 16),
        )
        other.bill_id = bill.id
        await session.commit()

        summary = await get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 3, 17), date_to=date(2026, 4, 16),
            bill_id=bill.id,
        )
        # 44.90 (charge) - 44.90 (refund) + 32.50 (other) = 32.50

        assert summary is not None
        assert summary["monthly_expenses"] == 32.50

    @pytest.mark.asyncio
    async def test_non_cc_account_keeps_debit_only_expenses(
        self, session, test_user, test_workspace, test_connection
    ):
        """For non-CC accounts (checking, etc.), monthly_expenses must STAY
        as sum-of-debits — credits there are income, not refunds. Confirms
        the CC netting fix doesn't leak into other account types."""
        from app.services.account_service import get_account_summary

        checking = Account(
            id=uuid.uuid4(), user_id=test_user.id,
            connection_id=test_connection.id,
            name="Checking", type="checking",
            balance=Decimal("100"), currency="BRL",
        )
        session.add(checking)
        await session.flush()

        await _make_tx(
            session, test_user.id, checking.id,
            date(2026, 4, 5), Decimal("50"),
            effective_date=date(2026, 4, 5),
        )
        # Salary credit — must NOT subtract from expenses
        await _make_tx(
            session, test_user.id, checking.id,
            date(2026, 4, 10), Decimal("3000"),
            effective_date=date(2026, 4, 10),
            tx_type="credit",
        )
        await session.commit()

        summary = await get_account_summary(
            session, checking.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 50.0
        assert summary["monthly_income"] == 3000.0

    @pytest.mark.asyncio
    async def test_year_boundary_cycle_buckets_correctly(
        self, session, test_user, test_workspace, cc_account
    ):
        """December → January cycle: a tx dated 27/12 with override 5/1 must
        bucket into the January cycle, not December. Catches off-by-month
        bugs in the COALESCE/OR logic at year boundaries."""
        from app.services.transaction_service import get_transactions

        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2025, 12, 27), Decimal("100"),
            effective_date=date(2025, 12, 27),
            source="manual",
        )
        tx.effective_bill_date = date(2026, 1, 5)
        await session.commit()

        # December window: tx must NOT appear (override moved it to Jan)
        dec_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2025, 12, 1), to_date=date(2025, 12, 31),
            accounting_mode="cash",
        )
        assert tx.id not in {t.id for t in dec_txs}

        # January window: tx must appear
        jan_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 1, 1), to_date=date(2026, 1, 31),
            accounting_mode="cash",
        )
        assert tx.id in {t.id for t in jan_txs}

    @pytest.mark.asyncio
    async def test_summary_excludes_pending_sync_pointing_to_other_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """get_account_summary applies the same effective_date-aware pending
        rule as get_transactions — pending sync pointing to a DIFFERENT bill
        must NOT pollute this bill's total. Otherwise the totals card and
        bar chart would sum a tx the transactions list omits."""
        from app.services.account_service import get_account_summary
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        bill = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-summary", due_date=date(2026, 4, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(bill)
        await session.flush()

        # Pending sync, no billId, effective_date points to a different bill
        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("99"),
            effective_date=date(2026, 5, 16),  # NOT this bill's due_date
            source="sync",
        )
        pending.status = "pending"

        # Manual entry in the same window — must be included
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 9), Decimal("50"),
            effective_date=date(2026, 4, 16),
            source="manual",
        )
        await session.commit()

        summary = await get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 3, 17), date_to=date(2026, 4, 16),
            bill_id=bill.id,
        )
        # Manual 50 counted, pending 99 excluded

        assert summary is not None
        assert summary["monthly_expenses"] == 50.0

    @pytest.mark.asyncio
    async def test_override_unset_falls_back_to_mode_column(
        self, session, test_user, test_workspace, cc_account
    ):
        """Without an override, the configured accounting mode's column
        (date for cash, effective_date for accrual) drives bucketing."""
        from app.services.transaction_service import get_transactions
        await _set_mode(session, "cash")
        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 18), Decimal("55.90"),
            effective_date=date(2026, 5, 22),
        )
        await session.commit()

        # April window: cash mode uses date (Apr 18), should include
        apr_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 1), to_date=date(2026, 4, 30),
            accounting_mode="cash",
        )
        assert any(t.id == tx.id for t in apr_txs)

    @pytest.mark.asyncio
    async def test_override_on_pending_sync_tx_shows_in_target_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """A pending sync tx with a manual `effective_bill_date` whose value
        does NOT exactly match any bill's due_date (so `bill_id` stays null)
        must still appear in the bill view whose cycle window contains the
        override. The sync-pending exclusion clause exists to keep auto-
        classified pending charges out of the wrong bill — but a manual
        override is the user's explicit correction and beats that caution
        (issue #162: txs disappearing after setting effective_bill_date)."""
        from app.services.transaction_service import get_transactions
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        may = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-may", due_date=date(2026, 5, 16),
            total_amount=Decimal("100"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(may)
        await session.flush()

        # Pending sync tx, override 2026-05-10 (within May's [Apr 17, May 16]
        # window but NOT equal to May's due_date 2026-05-16, so the
        # auto-relink leaves bill_id null).
        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 5, 11), Decimal("105"),
            effective_date=date(2026, 5, 10),
            source="sync",
        )
        tx.status = "pending"
        tx.effective_bill_date = date(2026, 5, 10)
        await session.commit()

        may_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            bill_id=may.id,
            from_date=date(2026, 4, 17), to_date=date(2026, 5, 16),
            accounting_mode="cash",
        )
        assert any(t.id == tx.id for t in may_txs), (
            "pending sync tx with manual override in window must be "
            "visible in the target bill view"
        )

    @pytest.mark.asyncio
    async def test_summary_forecast_includes_pending_sync_with_override(
        self, session, test_user, test_workspace, cc_account
    ):
        """get_account_summary mirrors get_transactions: a pending sync tx
        with `effective_bill_date` in the cycle window must contribute to
        the projected totals even when the override doesn't snap to a bill's
        due_date (so bill_id stays null). Actual totals remain posted-only.
        Without this the projected bill total diverges from the tx list
        (issue #162)."""
        from app.services.account_service import get_account_summary
        from app.models.credit_card_bill import CreditCardBill
        from datetime import datetime, timezone

        may = CreditCardBill(
            user_id=test_user.id, account_id=cc_account.id,
            external_id="bill-may-sum", due_date=date(2026, 5, 16),
            total_amount=Decimal("0"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(may)
        await session.flush()

        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 5, 11), Decimal("105"),
            effective_date=date(2026, 5, 10),
            source="sync",
        )
        tx.status = "pending"
        tx.effective_bill_date = date(2026, 5, 10)
        await session.commit()

        summary = await get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 17), date_to=date(2026, 5, 16),
            bill_id=may.id,
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 0.0
        assert summary["projected_expenses"] == 105.0

    @pytest.mark.asyncio
    async def test_override_past_in_progress_window_lands_in_in_progress(
        self, session, test_user, test_workspace, cc_account, monkeypatch
    ):
        """User sets `effective_bill_date` to a date past the in-progress
        cycle's right edge — typically because they want the tx on a future
        bill that doesn't exist yet. Closed bill windows can't host such
        forward-pointing overrides (they're by definition past), so the
        in-progress cycle catches them as the only forward-looking bucket.
        Otherwise the tx vanishes (issue #162)."""
        from app.services.transaction_service import get_transactions
        from app.services.account_service import get_account_summary

        # The window below is the cycle still open on this day; only that
        # cycle catches overrides past it (#806).
        _freeze_today(monkeypatch, date(2026, 5, 4))

        # Tx with override well past the in-progress cycle's right edge
        tx = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 3, 22), Decimal("59.90"),
            effective_date=date(2026, 6, 11),
            source="sync",
        )
        tx.status = "posted"
        tx.effective_bill_date = date(2026, 6, 11)
        await session.commit()

        # In-progress cycle window for close=11/due=16 around early May:
        # cycle = [Apr 12, May 11]. Override 6/11 lies past 5/11.
        in_prog_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=cc_account.id,
            from_date=date(2026, 4, 12), to_date=date(2026, 5, 11),
            unbilled_only=True,
            accounting_mode="cash",
        )
        assert any(t.id == tx.id for t in in_prog_txs), (
            "tx with override past the in-progress cycle must be visible "
            "in the in-progress view as the catch-all bucket"
        )

        summary = await get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 12), date_to=date(2026, 5, 11),
            unbilled_only=True,
        )

        assert summary is not None
        # With today inside the window, the 06-11 override is still ahead,
        # so it counts as a forecast on this cycle.
        assert summary["projected_expenses"] == 59.90


def _freeze_today(monkeypatch, day: date) -> None:
    """Pin "today" for the cycle list and the card summary."""
    monkeypatch.setattr("app.services.transaction_service.app_today", lambda: day)
    monkeypatch.setattr("app.services.account_service.app_today", lambda: day)


# ---------------------------------------------------------------------------
# A manual override on a card cycle without a published bill (#806).
#
# Close 25 / due 5, newest published bill due 2026-11-05, today 2026-12-05.
# The strip shows two bars without a bill after it: the cycle that closed
# 11-24 (due 12-05) and the one still open (due 2027-01-05). A purchase
# overridden onto the 12-05 bill used to show on both: in the first through
# the "override past the window" catch, and in the second because its
# override date sits in that window.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def cc_account_close25_due5(session, test_user, test_connection):
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=test_connection.id,
        external_id="cc-806",
        name="close 25 card",
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
        statement_close_day=25,
        payment_due_day=5,
        credit_limit=Decimal("5000"),
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


class TestOverrideOnCycleWithoutPublishedBill:
    CLOSED = (date(2026, 10, 25), date(2026, 11, 24))  # bill due 2026-12-05
    OPEN = (date(2026, 11, 25), date(2026, 12, 24))    # bill due 2027-01-05

    async def _setup(self, session, test_user, account, override: date):
        from app.models.credit_card_bill import CreditCardBill

        session.add(CreditCardBill(
            user_id=test_user.id, account_id=account.id,
            external_id="nov", due_date=date(2026, 11, 5),
            total_amount=Decimal("0"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        ))
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 10, 15), Decimal("55.55"), source="manual",
        )
        moved.effective_bill_date = override
        apply_effective_date(moved, account)
        closed_row = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 11, 10), Decimal("100.00"), source="manual",
        )
        open_row = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 12, 1), Decimal("200.00"), source="manual",
        )
        await session.commit()
        return moved, closed_row, open_row

    async def _bar(self, session, test_user, test_workspace, account, window):
        from app.services.account_service import get_account_summary
        from app.services.transaction_service import get_transactions

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=window[0], to_date=window[1],
            unbilled_only=True, statement_view=True, accounting_mode="cash",
        )
        summary = await get_account_summary(
            session, account.id, test_workspace.id,
            date_from=window[0], date_to=window[1], unbilled_only=True,
        )
        assert summary is not None
        return {t.id for t in txs}, summary["projected_expenses"]

    @pytest.mark.asyncio
    async def test_override_lands_only_on_the_bar_it_names(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch,
    ):
        account = cc_account_close25_due5
        _freeze_today(monkeypatch, date(2026, 12, 5))
        moved, closed_row, open_row = await self._setup(
            session, test_user, account, override=date(2026, 12, 5),
        )

        closed_ids, closed_total = await self._bar(
            session, test_user, test_workspace, account, self.CLOSED,
        )
        open_ids, open_total = await self._bar(
            session, test_user, test_workspace, account, self.OPEN,
        )

        assert closed_ids == {moved.id, closed_row.id}
        assert open_ids == {open_row.id}
        assert closed_total == pytest.approx(155.55)
        assert open_total == pytest.approx(200.00)
        # Nothing counted twice across the bars without a bill.
        assert closed_total + open_total == pytest.approx(355.55)

    @pytest.mark.asyncio
    async def test_override_past_every_bar_stays_on_the_open_one(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch,
    ):
        """An override on a bill with no bar yet (issue #162) is caught by
        the cycle still open today, and only by it."""
        account = cc_account_close25_due5
        _freeze_today(monkeypatch, date(2026, 12, 5))
        moved, closed_row, open_row = await self._setup(
            session, test_user, account, override=date(2027, 2, 5),
        )

        closed_ids, closed_total = await self._bar(
            session, test_user, test_workspace, account, self.CLOSED,
        )
        open_ids, open_total = await self._bar(
            session, test_user, test_workspace, account, self.OPEN,
        )

        assert closed_ids == {closed_row.id}
        assert open_ids == {moved.id, open_row.id}
        assert closed_total == pytest.approx(100.00)
        assert open_total == pytest.approx(255.55)

    @pytest.mark.asyncio
    async def test_override_on_the_open_bill_stays_on_the_open_bar(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch,
    ):
        account = cc_account_close25_due5
        _freeze_today(monkeypatch, date(2026, 12, 5))
        moved, closed_row, open_row = await self._setup(
            session, test_user, account, override=date(2027, 1, 5),
        )

        closed_ids, closed_total = await self._bar(
            session, test_user, test_workspace, account, self.CLOSED,
        )
        open_ids, open_total = await self._bar(
            session, test_user, test_workspace, account, self.OPEN,
        )

        assert closed_ids == {closed_row.id}
        assert open_ids == {moved.id, open_row.id}
        assert closed_total == pytest.approx(100.00)
        assert open_total == pytest.approx(255.55)

    @pytest.mark.asyncio
    async def test_override_made_before_its_bill_lands_on_it_once_published(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch,
    ):
        """The override names the 12-05 bill while it does not exist yet;
        the bill is then published and the manual row keeps no bill link.
        The published bill must take it, and the open bar must not."""
        from app.models.credit_card_bill import CreditCardBill
        from app.services.account_service import get_account_summary
        from app.services.transaction_service import get_transactions

        account = cc_account_close25_due5
        _freeze_today(monkeypatch, date(2026, 12, 5))
        moved, closed_row, open_row = await self._setup(
            session, test_user, account, override=date(2026, 12, 5),
        )
        dec = CreditCardBill(
            user_id=test_user.id, account_id=account.id,
            external_id="dec", due_date=date(2026, 12, 5),
            total_amount=Decimal("0"), currency="BRL",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(dec)
        await session.commit()
        await session.refresh(moved)
        assert moved.bill_id is None

        bill_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=self.CLOSED[0], to_date=self.CLOSED[1], bill_id=dec.id,
            statement_view=True, accounting_mode="cash",
        )
        bill_summary = await get_account_summary(
            session, account.id, test_workspace.id,
            date_from=self.CLOSED[0], date_to=self.CLOSED[1], bill_id=dec.id,
        )
        assert bill_summary is not None
        open_ids, open_total = await self._bar(
            session, test_user, test_workspace, account, self.OPEN,
        )

        assert {t.id for t in bill_txs} == {moved.id, closed_row.id}
        assert open_ids == {open_row.id}
        assert bill_summary["projected_expenses"] == pytest.approx(155.55)
        assert open_total == pytest.approx(200.00)

    @pytest.mark.asyncio
    async def test_bill_window_read_as_a_later_cycle_keeps_its_rows(
        self, session, test_user, test_workspace, test_connection, monkeypatch,
    ):
        """Close 6 / due 5: the bill view sends the due-to-due window
        [11-06, 12-05], which is also the purchase cycle of the bill due
        2027-01-05. An unlinked override on 12-05 still belongs to the
        bill due 12-05, not to the later cycle's rule, and a purchase made
        after that bill's close stays off it (internal QA task 801)."""
        from app.models.credit_card_bill import CreditCardBill
        from app.services.account_service import get_account_summary
        from app.services.transaction_service import get_transactions

        account = Account(
            id=uuid.uuid4(), user_id=test_user.id,
            connection_id=test_connection.id, external_id="cc-806-close6",
            name="close 6 card", type="credit_card", balance=Decimal("0"),
            currency="BRL", statement_close_day=6, payment_due_day=5,
            credit_limit=Decimal("5000"),
        )
        session.add(account)
        await session.commit()
        _freeze_today(monkeypatch, date(2026, 12, 10))
        now = datetime.now(timezone.utc)
        for ext, due in (("nov", date(2026, 11, 5)), ("dec", date(2026, 12, 5))):
            session.add(CreditCardBill(
                user_id=test_user.id, account_id=account.id, external_id=ext,
                due_date=due, total_amount=Decimal("0"), currency="BRL",
                created_at=now, updated_at=now,
            ))
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 10, 20), Decimal("55.55"), source="manual",
        )
        moved.effective_bill_date = date(2026, 12, 5)
        apply_effective_date(moved, account)
        plain = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 10, 25), Decimal("100.00"), source="manual",
        )
        # Made after the 11-06 close: the next bill's, not this one's.
        late = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 11, 20), Decimal("40.00"), source="manual",
        )
        await session.commit()
        dec = await session.scalar(
            select(CreditCardBill).where(
                CreditCardBill.account_id == account.id,
                CreditCardBill.external_id == "dec",
            )
        )
        await session.refresh(moved)
        assert moved.bill_id is None

        window = (date(2026, 11, 6), date(2026, 12, 5))
        bill_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=window[0], to_date=window[1], bill_id=dec.id,
            statement_view=True, accounting_mode="cash",
        )
        summary = await get_account_summary(
            session, account.id, test_workspace.id,
            date_from=window[0], date_to=window[1], bill_id=dec.id,
        )
        assert summary is not None

        assert {t.id for t in bill_txs} == {moved.id, plain.id}
        assert late.id not in {t.id for t in bill_txs}
        assert summary["projected_expenses"] == pytest.approx(155.55)

    @pytest.mark.asyncio
    async def test_override_after_a_moved_due_date_stays_on_one_bar(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch,
    ):
        """The newest bill was published due 12-03, and the card's due day
        then changed to 5. The open bar's cycle math puts the previous due
        date on 12-05, so an override on 12-04 fell after the published
        bill and before the open bar's range, and showed on no bar. The
        first bar after a published bill starts where that bill ends."""
        from app.models.credit_card_bill import CreditCardBill
        from app.services.account_service import get_account_summary
        from app.services.transaction_service import get_transactions

        account = cc_account_close25_due5
        _freeze_today(monkeypatch, date(2026, 12, 10))
        now = datetime.now(timezone.utc)
        dec = CreditCardBill(
            user_id=test_user.id, account_id=account.id, external_id="dec",
            due_date=date(2026, 12, 3), total_amount=Decimal("0"),
            currency="BRL", created_at=now, updated_at=now,
        )
        session.add(dec)
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 11, 1), Decimal("55.55"), source="manual",
        )
        moved.effective_bill_date = date(2026, 12, 4)
        apply_effective_date(moved, account)
        open_row = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 12, 1), Decimal("200.00"), source="manual",
        )
        await session.commit()
        await session.refresh(moved)
        assert moved.bill_id is None

        bill_window = (date(2026, 11, 4), date(2026, 12, 3))
        bill_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=bill_window[0], to_date=bill_window[1], bill_id=dec.id,
            statement_view=True, accounting_mode="cash",
        )
        bill_summary = await get_account_summary(
            session, account.id, test_workspace.id,
            date_from=bill_window[0], date_to=bill_window[1], bill_id=dec.id,
        )
        assert bill_summary is not None
        open_ids, open_total = await self._bar(
            session, test_user, test_workspace, account, self.OPEN,
        )

        assert moved.id not in {t.id for t in bill_txs}
        assert open_ids == {moved.id, open_row.id}
        assert open_total == pytest.approx(255.55)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bill_due, today", [
        (date(2026, 11, 20), date(2026, 11, 28)),
        (date(2026, 11, 20), date(2026, 12, 1)),
        # Due on the close day itself: the bill still closed 10-25, a month
        # before, as the account page's strip reads it too.
        (date(2026, 11, 25), date(2026, 12, 5)),
    ])
    async def test_override_after_an_earlier_due_day_stays_on_one_bar(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch, bill_due, today,
    ):
        """The newest bill closed 10-25 and was published due 11-20 (or
        11-25), and the card's due day then moved earlier, to 5. Only the bar
        whose cycle opens on that bill's close starts at its due date. The
        bar after it keeps its own previous due date (12-05), so an override
        on 11-28 shows on the first bar and not on both."""
        from app.models.credit_card_bill import CreditCardBill

        account = cc_account_close25_due5
        _freeze_today(monkeypatch, today)
        now = datetime.now(timezone.utc)
        session.add(CreditCardBill(
            user_id=test_user.id, account_id=account.id, external_id="nov",
            due_date=bill_due, total_amount=Decimal("0"),
            currency="BRL", created_at=now, updated_at=now,
        ))
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 10, 15), Decimal("55.55"), source="manual",
        )
        moved.effective_bill_date = date(2026, 11, 28)
        apply_effective_date(moved, account)
        await session.commit()

        closed_ids, closed_total = await self._bar(
            session, test_user, test_workspace, account, self.CLOSED,
        )
        open_ids, open_total = await self._bar(
            session, test_user, test_workspace, account, self.OPEN,
        )

        assert moved.id in closed_ids
        assert closed_total == pytest.approx(55.55)
        assert moved.id not in open_ids
        assert open_total == pytest.approx(0)

    @pytest.mark.asyncio
    async def test_cycle_follows_the_account_list_over_account_id(
        self, session, test_user, test_workspace, test_connection,
        cc_account_close25_due5, monkeypatch,
    ):
        """`account_ids` decides which rows are listed, so it also decides
        whose cycle calendar applies. The window is a closed cycle of the
        close 25 card, not of the close 11 card whose row is listed, so the
        close 11 card's override past the window stays caught."""
        from app.services.transaction_service import get_transactions

        other = Account(
            id=uuid.uuid4(), user_id=test_user.id,
            connection_id=test_connection.id, external_id="cc-806-close11",
            name="close 11 card", type="credit_card", balance=Decimal("0"),
            currency="BRL", statement_close_day=11, payment_due_day=16,
            credit_limit=Decimal("5000"),
        )
        session.add(other)
        await session.commit()
        _freeze_today(monkeypatch, date(2026, 12, 5))
        moved = await _make_tx(
            session, test_user.id, other.id,
            date(2026, 10, 30), Decimal("55.55"), source="manual",
        )
        moved.effective_bill_date = date(2026, 12, 16)
        apply_effective_date(moved, other)
        await session.commit()

        txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id,
            account_id=cc_account_close25_due5.id, account_ids=[other.id],
            from_date=self.CLOSED[0], to_date=self.CLOSED[1],
            unbilled_only=True, statement_view=True, accounting_mode="cash",
        )

        assert {t.id for t in txs} == {moved.id}

    @pytest.mark.asyncio
    async def test_payment_settles_a_charge_moved_onto_the_previous_bill(
        self, session, test_user, test_workspace, cc_account_close25_due5,
        monkeypatch,
    ):
        """On a selected bill whose window is one of the card's cycles, a
        charge made in that window but moved onto the previous bill is
        older debt, so a payment of it inside the window does not shrink
        this bill's own charges."""
        from app.models.credit_card_bill import CreditCardBill
        from app.services.account_service import get_account_summary

        account = cc_account_close25_due5
        _freeze_today(monkeypatch, date(2026, 12, 10))
        now = datetime.now(timezone.utc)
        for ext, due in (("nov", date(2026, 11, 5)), ("dec", date(2026, 12, 5))):
            session.add(CreditCardBill(
                user_id=test_user.id, account_id=account.id, external_id=ext,
                due_date=due, total_amount=Decimal("0"), currency="BRL",
                created_at=now, updated_at=now,
            ))
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 10, 28), Decimal("55.55"), source="manual",
        )
        moved.effective_bill_date = date(2026, 11, 5)
        apply_effective_date(moved, account)
        payment = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 11, 3), Decimal("55.55"), tx_type="credit",
            source="manual",
        )
        payment.transfer_pair_id = uuid.uuid4()
        await _make_tx(
            session, test_user.id, account.id,
            date(2026, 11, 10), Decimal("100.00"), source="manual",
        )
        await session.commit()
        dec = await session.scalar(
            select(CreditCardBill).where(
                CreditCardBill.account_id == account.id,
                CreditCardBill.external_id == "dec",
            )
        )

        summary = await get_account_summary(
            session, account.id, test_workspace.id,
            date_from=self.CLOSED[0], date_to=self.CLOSED[1], bill_id=dec.id,
        )

        assert summary is not None
        assert summary["projected_expenses"] == pytest.approx(100.00)


# ---------------------------------------------------------------------------
# Bill totals answer to the bank, not to the reporting filters.
# ---------------------------------------------------------------------------


class TestBillTotalIgnoresReportingExclusions:
    """A credit-card bill total is an amount *owed*, so it does not inherit
    the judgments `counts_as_pnl` makes about what counts as spending.

    The card's own numbers used to disagree: a purchase in a
    `treat_as_transfer` category (Investimentos ships as one) dropped out
    of the cycle total while still moving the card's balance, so the bill
    card matched neither the bank's statement nor the running balance
    rendered beside it.
    """

    @pytest_asyncio.fixture
    async def transfer_category(self, session, test_user):
        cat = Category(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name="Investimentos",
            icon="trending-up",
            color="#0EA5E9",
            treat_as_transfer=True,
        )
        session.add(cat)
        await session.commit()
        await session.refresh(cat)
        return cat

    @pytest.mark.asyncio
    async def test_treat_as_transfer_purchase_stays_on_the_bill(
        self, session, test_user, test_workspace, cc_account, transfer_category
    ):
        """The bank billed for it, so the cycle total has to show it."""
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 3), Decimal("100"), tx_type="debit",
        )
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("200"), tx_type="debit",
            category_id=transfer_category.id,
        )
        await session.commit()

        summary = await account_service.get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 300.0

    @pytest.mark.asyncio
    async def test_treat_as_transfer_still_leaves_pnl_on_a_regular_account(
        self, session, test_user, test_workspace, test_account, transfer_category
    ):
        """The contrast that makes the rule readable: the same category on a
        checking account is still a transfer-like flow, not spending."""
        await _make_tx(
            session, test_user.id, test_account.id,
            date(2026, 4, 3), Decimal("100"), tx_type="debit",
        )
        await _make_tx(
            session, test_user.id, test_account.id,
            date(2026, 4, 8), Decimal("200"), tx_type="debit",
            category_id=transfer_category.id,
        )
        await session.commit()

        summary = await account_service.get_account_summary(
            session, test_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 100.0

    @pytest.mark.asyncio
    async def test_treat_as_transfer_purchase_stays_in_the_forecast_total(
        self, session, test_user, test_workspace, cc_account, transfer_category
    ):
        """The payable shown on the bill card follows the same rule."""
        pending = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("200"), tx_type="debit",
            category_id=transfer_category.id,
        )
        pending.status = "pending"
        await session.commit()

        summary = await account_service.get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["projected_expenses"] == 200.0

    @pytest.mark.asyncio
    async def test_ignored_purchase_still_leaves_the_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """Regression guard on the clause that must NOT change: `is_ignored`
        leaves the account balance too, so dropping it from the bill keeps
        the card's two numbers telling one story."""
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 3), Decimal("100"), tx_type="debit",
        )
        ignored = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("200"), tx_type="debit",
        )
        ignored.is_ignored = True
        await session.commit()

        summary = await account_service.get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 100.0

    @pytest.mark.asyncio
    async def test_transfer_like_credit_does_not_shrink_the_bill(
        self, session, test_user, test_workspace, cc_account, transfer_category
    ):
        """An unpaired card payment (no matching transfer leg) is normally
        filed under a transfer-like category. Unlike a debit in that same
        category, the credit must not net against the bill or an ordinary
        repayment would read as new debt shrinking, cycle after cycle."""
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 3), Decimal("100"), tx_type="debit",
        )
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("50"), tx_type="credit",
            category_id=transfer_category.id,
        )
        await session.commit()

        summary = await account_service.get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_income"] == 0.0
        assert summary["monthly_expenses"] == 100.0

    @pytest.mark.asyncio
    async def test_ignored_category_purchase_also_leaves_the_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """The ignore signal counts from either side. A category the user
        ignored leaves the account balance exactly like a row-level ignore,
        so the bill has to drop it too or the card's numbers split apart."""
        ignored_category = Category(
            id=uuid.uuid4(),
            user_id=test_user.id,
            name="Reembolsáveis",
            icon="receipt",
            color="#94A3B8",
            is_ignored=True,
        )
        session.add(ignored_category)
        await session.flush()

        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 3), Decimal("100"), tx_type="debit",
        )
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("200"), tx_type="debit",
            category_id=ignored_category.id,
        )
        await session.commit()

        summary = await account_service.get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 100.0

    @pytest.mark.asyncio
    async def test_exclude_from_pnl_purchase_stays_on_the_bill(
        self, session, test_user, test_workspace, cc_account
    ):
        """`exclude_from_pnl` says "do not report this as spending", not
        "the bank did not bill me". Its canonical use — a work expense on a
        personal card, reimbursed later — is a card case, so the bill total
        has to stay whole or the card's own numbers split apart."""
        await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 3), Decimal("100"), tx_type="debit",
        )
        reimbursed = await _make_tx(
            session, test_user.id, cc_account.id,
            date(2026, 4, 8), Decimal("200"), tx_type="debit",
        )
        reimbursed.exclude_from_pnl = True
        await session.commit()

        summary = await account_service.get_account_summary(
            session, cc_account.id, test_workspace.id,
            date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
        )

        assert summary is not None
        assert summary["monthly_expenses"] == 300.0


# ---------------------------------------------------------------------------
# Bill-based membership for single-cycle windows (issue #563).
#
# A manual effective_bill_date names a bill by that bill's DUE date, but the
# cycle view used to bucket by the purchase window containing the date. With
# close=24 / due=18 the Aug bill is due 08-18, which sits inside the Sep
# cycle's purchase window 07-24..08-23, so a tx overridden onto the Aug bill
# showed up in the Sep bill and left the Aug bill empty.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def cc_account_due_before_close(session, test_user, test_connection):
    """A credit card account with close=24, due=18: the previous bill's due
    date (the 18th) falls INSIDE the next cycle's purchase window."""
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        connection_id=test_connection.id,
        external_id="cc-563",
        name="late due card",
        type="credit_card",
        balance=Decimal("0"),
        currency="BRL",
        statement_close_day=24,
        payment_due_day=18,
        credit_limit=Decimal("5000"),
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


class TestCycleBillDueDates:
    """Unit tests for cc_cycle_bill_due_dates, the pure window-shape check."""

    def test_detects_cycle_window_and_returns_due_dates(self):
        from app.services.credit_card_service import cc_cycle_bill_due_dates
        r = cc_cycle_bill_due_dates(date(2026, 7, 24), date(2026, 8, 23), 24, 18)
        assert r == {
            "this": date(2026, 9, 18),
            "prev": date(2026, 8, 18),
            "next": date(2026, 10, 18),
            "degenerate": False,
        }

    def test_rejects_non_cycle_windows(self):
        from app.services.credit_card_service import cc_cycle_bill_due_dates
        # Calendar month, not a cycle of this account:
        assert cc_cycle_bill_due_dates(date(2026, 7, 1), date(2026, 7, 31), 24, 18) is None
        # Half-window (one bound missing):
        assert cc_cycle_bill_due_dates(date(2026, 7, 24), None, 24, 18) is None
        # Account without both cycle days set:
        assert cc_cycle_bill_due_dates(date(2026, 7, 24), date(2026, 8, 23), None, 18) is None

    def test_clamped_close_day_across_months(self):
        from app.services.credit_card_service import cc_cycle_bill_due_dates
        # close=31 clamps to 01-31 then 02-28 (2026 is not a leap year).
        r = cc_cycle_bill_due_dates(date(2026, 1, 31), date(2026, 2, 27), 31, 30)
        assert r is not None
        assert r["this"] == date(2026, 3, 30)
        assert r["prev"] == date(2026, 2, 28)
        assert r["degenerate"] is False

    def test_degenerate_shared_due_date_is_flagged(self):
        from app.services.credit_card_service import cc_cycle_bill_due_dates
        # close=29 / due=30: the bill closing 02-28 and the bill closing
        # 03-28 both clamp to a 03-30 due date, so an override of 03-30
        # cannot name exactly one bill. Callers keep the historical window
        # behavior when this flag is set.
        r = cc_cycle_bill_due_dates(date(2026, 2, 28), date(2026, 3, 28), 29, 30)
        assert r is not None
        assert r["this"] == date(2026, 3, 30)
        assert r["prev"] == date(2026, 3, 30)
        assert r["degenerate"] is True


class TestCycleWindowBillMembership:
    """Integration tests: the cycle view must group by the bill an override
    names, not by the purchase window that contains the due date."""

    @pytest.mark.asyncio
    async def test_override_to_previous_bill_lands_in_previous_cycle_list(
        self, session, test_user, test_workspace, cc_account_due_before_close
    ):
        """The issue scenario: a tx overridden onto the previous bill (due
        08-18) must show in the Aug cycle (window 06-24..07-23) and leave
        the Sep cycle (window 07-24..08-23) alone."""
        from app.services.transaction_service import get_transactions
        account = cc_account_due_before_close
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 7, 25), Decimal("100.00"),
        )
        moved.effective_bill_date = date(2026, 8, 18)  # Aug bill's due date
        natural = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 7, 1), Decimal("10.00"),
        )
        await session.commit()

        aug_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=date(2026, 6, 24), to_date=date(2026, 7, 23),
            accounting_mode="cash",
        )
        aug_ids = {t.id for t in aug_txs}
        assert moved.id in aug_ids       # override names the Aug bill
        assert natural.id in aug_ids     # non-overridden txs are untouched

        sep_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=date(2026, 7, 24), to_date=date(2026, 8, 23),
            accounting_mode="cash",
        )
        sep_ids = {t.id for t in sep_txs}
        assert moved.id not in sep_ids   # no longer shown in the Sep bill
        assert natural.id not in sep_ids

    @pytest.mark.asyncio
    async def test_override_to_own_bill_due_date_stays_in_own_cycle_list(
        self, session, test_user, test_workspace, cc_account_due_before_close
    ):
        """Forward case: a tx in the Sep cycle (window 07-24..08-23) whose
        override points at its own bill's due date (09-18, after the window)
        must stay on the Sep bill instead of vanishing from it, and must not
        leak into the Oct cycle (window 08-24..09-23)."""
        from app.services.transaction_service import get_transactions
        account = cc_account_due_before_close
        tx = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 8, 1), Decimal("42.00"),
        )
        tx.effective_bill_date = date(2026, 9, 18)
        await session.commit()

        sep_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=date(2026, 7, 24), to_date=date(2026, 8, 23),
            accounting_mode="cash",
        )
        assert any(t.id == tx.id for t in sep_txs)

        oct_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_id=account.id,
            from_date=date(2026, 8, 24), to_date=date(2026, 9, 23),
            accounting_mode="cash",
        )
        assert not any(t.id == tx.id for t in oct_txs)

    @pytest.mark.asyncio
    async def test_summary_totals_follow_override_into_named_bill(
        self, session, test_user, test_workspace, cc_account_due_before_close
    ):
        """The totals card (get_account_summary plain path) must agree with
        the list: the Aug bill shows the overridden charge, the Sep bill
        shows nothing for it."""
        account = cc_account_due_before_close
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 7, 25), Decimal("100.00"),
        )
        moved.effective_bill_date = date(2026, 8, 18)
        await session.commit()

        aug = await account_service.get_account_summary(
            session, account.id, test_workspace.id,
            date_from=date(2026, 6, 24), date_to=date(2026, 7, 23),
        )
        assert aug is not None
        assert aug["monthly_expenses"] == 100.0

        sep = await account_service.get_account_summary(
            session, account.id, test_workspace.id,
            date_from=date(2026, 7, 24), date_to=date(2026, 8, 23),
        )
        assert sep is not None
        assert sep["monthly_expenses"] == 0.0

    @pytest.mark.asyncio
    async def test_override_rule_applies_to_endpoint_account_ids_shape(
        self, session, test_user, test_workspace, cc_account_due_before_close
    ):
        """The list endpoint (api/transactions) funnels its single
        account_id param into account_ids, leaving account_id None. The
        bill-based rule must fire for that shape too, or the cycle list
        silently falls back to window bucketing while the totals follow
        the override."""
        from app.services.transaction_service import get_transactions
        account = cc_account_due_before_close
        moved = await _make_tx(
            session, test_user.id, account.id,
            date(2026, 7, 25), Decimal("100.00"),
        )
        moved.effective_bill_date = date(2026, 8, 18)
        await session.commit()

        aug_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_ids=[account.id],
            from_date=date(2026, 6, 24), to_date=date(2026, 7, 23),
            accounting_mode="cash",
        )
        assert any(t.id == moved.id for t in aug_txs)

        sep_txs, _, _ = await get_transactions(
            session, test_workspace.id, test_user.id, account_ids=[account.id],
            from_date=date(2026, 7, 24), to_date=date(2026, 8, 23),
            accounting_mode="cash",
        )
        assert not any(t.id == moved.id for t in sep_txs)


# Bills of the close=24 / due=18 card in 2025, keyed by name:
# (cycle window start, cycle window end, due date). Each bill owns the
# overrides in (previous due date, its due date].
_CYCLES_2025 = {
    "aug": (date(2025, 6, 24), date(2025, 7, 23)),   # due 08-18, owns (07-18, 08-18]
    "sep": (date(2025, 7, 24), date(2025, 8, 23)),   # due 09-18, owns (08-18, 09-18]
    "oct": (date(2025, 8, 24), date(2025, 9, 23)),   # due 10-18, owns (09-18, 10-18]
}


class TestOverrideRangeRule:
    """An override belongs to the bill whose (previous due date, due date]
    range contains it, whether or not it is an exact due date. It must show
    in that bill's list and totals and in no other bill."""

    @pytest.mark.parametrize(
        "purchase, override, expected",
        [
            # Exact due dates: the bill with that due date.
            (date(2025, 7, 25), date(2025, 8, 18), "aug"),
            (date(2025, 8, 1), date(2025, 9, 18), "sep"),
            # Inside (previous due, due] but not a due date.
            (date(2025, 8, 1), date(2025, 8, 20), "sep"),
            (date(2025, 8, 1), date(2025, 9, 1), "sep"),
            (date(2025, 9, 1), date(2025, 10, 1), "oct"),
            # Right after a due date: the next bill.
            (date(2025, 7, 10), date(2025, 7, 19), "aug"),
            (date(2025, 8, 1), date(2025, 8, 19), "sep"),
            # Inside the Sep purchase window but within (07-18, 08-18],
            # so it belongs to the Aug bill.
            (date(2025, 7, 25), date(2025, 7, 25), "aug"),
        ],
    )
    @pytest.mark.asyncio
    async def test_override_shows_in_exactly_one_bill(
        self, session, test_user, test_workspace, cc_account_due_before_close,
        purchase, override, expected,
    ):
        from app.services.transaction_service import get_transactions
        account = cc_account_due_before_close
        tx = await _make_tx(
            session, test_user.id, account.id, purchase, Decimal("25.00"),
        )
        tx.effective_bill_date = override
        await session.commit()

        for name, (start, end) in _CYCLES_2025.items():
            txs, _, _ = await get_transactions(
                session, test_workspace.id, test_user.id, account_id=account.id,
                from_date=start, to_date=end, accounting_mode="cash",
            )
            summary = await account_service.get_account_summary(
                session, account.id, test_workspace.id,
                date_from=start, date_to=end,
            )
            assert summary is not None
            listed = any(t.id == tx.id for t in txs)
            if name == expected:
                assert listed, f"missing from the {name} bill list"
                assert summary["monthly_expenses"] == 25.0, name
            else:
                assert not listed, f"leaked into the {name} bill list"
                assert summary["monthly_expenses"] == 0.0, name


@pytest.mark.asyncio
async def test_charge_moved_to_previous_bill_counts_as_prior_debt(
    session, test_user, test_workspace, cc_account_due_before_close
):
    """A charge whose override moves it onto the previous bill must count
    as older debt for that bill's payment inside this window. Otherwise the
    payment settles less older debt than it really does, and the excess is
    netted against this cycle's own charges."""
    account = cc_account_due_before_close
    # Aug bill (window 06-24 to 07-23, due 08-18): 200 in its window plus a
    # 100 charge from the Sep window overridden onto it.
    await _make_tx(session, test_user.id, account.id, date(2025, 7, 1), Decimal("200.00"))
    moved = await _make_tx(
        session, test_user.id, account.id, date(2025, 7, 25), Decimal("100.00"),
    )
    moved.effective_bill_date = date(2025, 8, 18)
    # The Aug bill paid in full on its due date, inside the Sep window.
    payment = await _make_tx(
        session, test_user.id, account.id, date(2025, 8, 18), Decimal("300.00"),
        tx_type="credit",
    )
    payment.transfer_pair_id = uuid.uuid4()
    # The Sep cycle's own charges.
    await _make_tx(session, test_user.id, account.id, date(2025, 8, 1), Decimal("50.00"))
    await session.commit()

    aug = await account_service.get_account_summary(
        session, account.id, test_workspace.id,
        date_from=date(2025, 6, 24), date_to=date(2025, 7, 23),
    )
    sep = await account_service.get_account_summary(
        session, account.id, test_workspace.id,
        date_from=date(2025, 7, 24), date_to=date(2025, 8, 23),
    )
    assert aug is not None and sep is not None
    assert aug["monthly_expenses"] == pytest.approx(300.0)
    assert sep["monthly_expenses"] == pytest.approx(50.0)


class TestBalanceEvolutionAccrual:
    @pytest.mark.asyncio
    async def test_balance_history_accrual_shifts_cc_spend_and_future_cutoff(
        self, session, test_user, test_workspace, monkeypatch
    ):
        checking = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Checking",
            type="checking",
            balance=Decimal("0"),
            currency="BRL",
        )
        cc = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Manual CC",
            type="credit_card",
            balance=Decimal("0"),
            currency="BRL",
            statement_close_day=31,
            payment_due_day=10,
        )
        session.add_all([checking, cc])
        await session.flush()

        session.add_all([
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=checking.id,
                description="Opening",
                amount=Decimal("1000.00"),
                amount_primary=Decimal("1000.00"),
                currency="BRL",
                date=date(2026, 2, 28),
                effective_date=date(2026, 2, 28),
                type="credit",
                source="opening_balance",
                status="posted",
                created_at=datetime.now(timezone.utc),
            ),
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=cc.id,
                description="Mar CC Purchase",
                amount=Decimal("200.00"),
                amount_primary=Decimal("200.00"),
                currency="BRL",
                date=date(2026, 3, 28),
                effective_date=date(2026, 4, 10),
                type="debit",
                source="manual",
                status="posted",
                created_at=datetime.now(timezone.utc),
            ),
        ])
        await session.commit()

        await _set_mode(session, "accrual")

        # Past/current view: today = 2026-04-20
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 4, 20))
        mar_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 3, 1)
        )
        assert mar_hist.current[-1].balance == pytest.approx(1000.0)

        apr_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert apr_hist.opening_balance == pytest.approx(1000.0)
        assert apr_hist.current[8].balance == pytest.approx(1000.0)  # Apr 9
        assert apr_hist.current[9].balance == pytest.approx(800.0)   # Apr 10

        months = await dashboard_service.get_balance_history_months(
            session, test_workspace.id
        )
        assert months == ["2026-04"]

        # Current-month straddle (today = 2026-04-05 < effective_date = 2026-04-10)
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 4, 5))
        apr_mid = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert apr_mid.opening_balance == pytest.approx(1000.0)
        assert apr_mid.current[4].balance == pytest.approx(1000.0)  # Apr 5 (cutoff day)

        # Future-month view (today = 2026-03-30, viewing April): no double-count!
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 3, 30))
        apr_future = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert apr_future.opening_balance == pytest.approx(1000.0)
        assert apr_future.current[8].balance == pytest.approx(1000.0)
        assert apr_future.current[9].balance == pytest.approx(800.0)

    @pytest.mark.asyncio
    async def test_balance_history_accrual_keeps_connected_posted_cc_future_bill(
        self, session, test_user, test_workspace, test_connection, monkeypatch
    ):
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 3, 30))

        checking = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name="Checking",
            type="checking",
            balance=Decimal("0"),
            currency="BRL",
        )
        connected_cc = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=test_connection.id,
            external_id="cc-conn-1",
            name="Connected CC",
            type="credit_card",
            balance=Decimal("200.00"),
            currency="BRL",
            statement_close_day=31,
            payment_due_day=10,
        )
        session.add_all([checking, connected_cc])
        await session.flush()
        session.add_all([
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=checking.id,
                description="Opening",
                amount=Decimal("1000.00"),
                amount_primary=Decimal("1000.00"),
                currency="BRL",
                date=date(2026, 3, 1),
                effective_date=date(2026, 3, 1),
                type="credit",
                source="opening_balance",
                status="posted",
                created_at=datetime.now(timezone.utc),
            ),
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=connected_cc.id,
                description="Connected CC Charge",
                amount=Decimal("200.00"),
                amount_primary=Decimal("200.00"),
                currency="BRL",
                date=date(2026, 3, 28),
                effective_date=date(2026, 4, 10),
                type="debit",
                source="sync",
                status="posted",
                created_at=datetime.now(timezone.utc),
            ),
        ])
        await session.commit()

        await _set_mode(session, "accrual")
        apr_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert apr_hist.opening_balance == pytest.approx(1000.0)
        assert apr_hist.current[8].balance == pytest.approx(1000.0)
        assert apr_hist.current[9].balance == pytest.approx(800.0)

    @pytest.mark.asyncio
    async def test_balance_history_accrual_defers_connected_pending_cc_future_bill(
        self, session, test_user, test_workspace, test_connection, monkeypatch
    ):
        """A connected credit card's pending purchase dated <= today with a bill
        due date after today must land on the bill date rather than being
        deducted from day 1 of a future month."""
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 3, 30))

        checking = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=test_connection.id,
            external_id="chk-conn-pending",
            name="Connected Checking",
            type="checking",
            balance=Decimal("950.00"),
            currency="BRL",
        )
        connected_cc = Account(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            connection_id=test_connection.id,
            external_id="cc-conn-pending",
            name="Connected CC",
            type="credit_card",
            balance=Decimal("200.00"),
            currency="BRL",
            statement_close_day=31,
            payment_due_day=10,
        )
        session.add_all([checking, connected_cc])
        await session.flush()
        session.add_all([
            # Connected checking pending debit dated <= today (effective_date == date):
            # already reflected in checking.balance (950), must NOT double-count.
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=checking.id,
                description="Checking Pending Coffee",
                amount=Decimal("50.00"),
                amount_primary=Decimal("50.00"),
                currency="BRL",
                date=date(2026, 3, 29),
                effective_date=date(2026, 3, 29),
                type="debit",
                source="sync",
                status="pending",
                created_at=datetime.now(timezone.utc),
            ),
            # Connected CC pending charge dated <= today with bill due April 10:
            # already reflected in connected_cc.balance (200), should land on April 10.
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=connected_cc.id,
                description="Connected CC Pending Charge",
                amount=Decimal("200.00"),
                amount_primary=Decimal("200.00"),
                currency="BRL",
                date=date(2026, 3, 28),
                effective_date=date(2026, 4, 10),
                type="debit",
                source="sync",
                status="pending",
                created_at=datetime.now(timezone.utc),
            ),
        ])
        await session.commit()

        await _set_mode(session, "accrual")

        apr_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert apr_hist.opening_balance == pytest.approx(950.0)
        assert apr_hist.current[8].balance == pytest.approx(950.0)  # Apr 9
        assert apr_hist.current[9].balance == pytest.approx(750.0)  # Apr 10 (bill due)

        may_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 5, 1)
        )
        assert may_hist.opening_balance == pytest.approx(750.0)
        assert may_hist.current[0].balance == pytest.approx(750.0)

    @pytest.mark.asyncio
    async def test_balance_history_accrual_keeps_transfers_and_repayments_on_tx_date(
        self, session, test_user, test_workspace, monkeypatch
    ):
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 5, 20))

        checking = Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Checking", type="checking", balance=Decimal("0"), currency="BRL",
        )
        cc = Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
            statement_close_day=31, payment_due_day=10,
        )
        transfer_cat = Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="CC Payment", icon="arrow-left-right", color="#64748b",
            treat_as_transfer=True,
        )
        session.add_all([checking, cc, transfer_cat])
        await session.flush()

        pair_id = uuid.uuid4()
        session.add_all([
            Transaction(
                id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                account_id=checking.id, description="Opening",
                amount=Decimal("1000.00"), amount_primary=Decimal("1000.00"),
                currency="BRL", date=date(2026, 3, 31), effective_date=date(2026, 3, 31),
                type="credit", source="opening_balance", status="posted",
                created_at=datetime.now(timezone.utc),
            ),
            Transaction(
                id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                account_id=checking.id, description="Pay CC",
                amount=Decimal("500.00"), amount_primary=Decimal("500.00"),
                currency="BRL", date=date(2026, 4, 5), effective_date=date(2026, 4, 5),
                type="debit", source="transfer", transfer_pair_id=pair_id, status="posted",
                created_at=datetime.now(timezone.utc),
            ),
            Transaction(
                id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                account_id=cc.id, description="Pay CC",
                amount=Decimal("500.00"), amount_primary=Decimal("500.00"),
                currency="BRL", date=date(2026, 4, 5), effective_date=date(2026, 5, 10),
                type="credit", source="transfer", transfer_pair_id=pair_id, status="posted",
                created_at=datetime.now(timezone.utc),
            ),
            Transaction(
                id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                account_id=cc.id, category_id=transfer_cat.id, description="Card Bill Credit",
                amount=Decimal("100.00"), amount_primary=Decimal("100.00"),
                currency="BRL", date=date(2026, 4, 5), effective_date=date(2026, 5, 10),
                type="credit", source="manual", status="posted",
                created_at=datetime.now(timezone.utc),
            ),
        ])
        await session.commit()

        await _set_mode(session, "accrual")
        apr_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert apr_hist.current[4].balance == pytest.approx(1100.0)
        assert apr_hist.current[-1].balance == pytest.approx(1100.0)

        may_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 5, 1)
        )
        assert may_hist.opening_balance == pytest.approx(1100.0)
        assert may_hist.current[9].balance == pytest.approx(1100.0)

    @pytest.mark.asyncio
    async def test_balance_history_accrual_backward_override_continuous(
        self, session, test_user, test_workspace, monkeypatch
    ):
        monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: date(2026, 4, 20))

        checking = Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Checking", type="checking", balance=Decimal("0"), currency="BRL",
        )
        session.add(checking)
        await session.flush()
        session.add_all([
            Transaction(
                id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                account_id=checking.id, description="Opening",
                amount=Decimal("1000.00"), amount_primary=Decimal("1000.00"),
                currency="BRL", date=date(2026, 2, 28), effective_date=date(2026, 2, 28),
                type="credit", source="opening_balance", status="posted",
                created_at=datetime.now(timezone.utc),
            ),
            Transaction(
                id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                account_id=checking.id, description="Backdated override",
                amount=Decimal("100.00"), amount_primary=Decimal("100.00"),
                currency="BRL", date=date(2026, 4, 2), effective_date=date(2026, 4, 2),
                reporting_date_override=date(2026, 3, 30),
                type="debit", source="manual", status="posted",
                created_at=datetime.now(timezone.utc),
            ),
        ])
        await session.commit()

        await _set_mode(session, "accrual")
        mar_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 3, 1)
        )
        apr_hist = await dashboard_service.get_balance_history(
            session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
        )
        assert mar_hist.current[29].balance == pytest.approx(900.0)
        assert mar_hist.current[-1].balance == pytest.approx(900.0)
        assert apr_hist.opening_balance == pytest.approx(900.0)
        assert apr_hist.current[1].balance == pytest.approx(900.0)
