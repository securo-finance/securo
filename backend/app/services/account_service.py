import logging
import uuid
from dataclasses import asdict
from datetime import date as _Date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, TypeGuard

from sqlalchemy import (
    and_,
    case,
    delete,
    exists,
    func,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import contains_eager

from app.core import row_security
from app.core.app_clock import app_today
from app.core.money import (
    MAX_MONEY_AMOUNT,
    MoneyOutOfRange,
    bounded_conversion,
    bounded_money,
    quantize_bounded_conversion,
)
from app.models.account import Account, account_shown_name
from app.models.account_card import AccountCard
from app.models.account_connection_link import AccountConnectionLink
from app.models.asset import LOAN_COLLATERAL_TYPES, Asset
from app.models.bank_connection import BankConnection
from app.models.credit_card_bill import CreditCardBill
from app.models.mortgage_payment_allocation import (
    LOAN_GENERATED_OPENING_KEY,
    LOAN_GENERATED_PAYMENT_SOURCE,
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.transaction import Transaction
from app.schemas.account import (
    AccountBalanceUpdate,
    AccountCardLabelUpdate,
    AccountCreate,
    AccountUpdate,
    BillSettlementRead,
    CreditCardBillRead,
    LoanBalanceUpdate,
    LoanPastPaymentCandidate,
    LoanPastPaymentResolution,
    LoanPastPaymentsMatchedPayment,
    LoanPastPaymentsPreviewRead,
    LoanPastPaymentsPreviewRequest,
)
from app.services._query_filters import (
    account_totals_aggregate_first,
    amount_in_account_currency,
    counts_as_pnl,
    counts_in_current_balance,
    counts_on_bill,
    filed_on_a_bill,
    in_bill_window,
    is_card_repayment,
    is_confirmed,
    is_inside_provider_snapshot,
    is_not_future,
    is_not_ignored,
    is_paired_card_payment,
    line_amount,
    line_category_id,
    line_account_or_amount,
    reporting_date_col,
    signed_amount_expr,
    with_category_lines,
)
from app.services import loan_payment_text, loan_schedule, mortgage_service
from app.services.category_defaults import (
    default_category_key_for_name,
    default_category_source_keys,
)
from app.services.card_bill_status_service import (
    RECENT_BILL_DAYS,
    Settlement,
    get_bill_settlements,
    get_current_settlements,
    get_shared_line_bills,
)
from app.services.credit_card_service import (
    apply_effective_date,
    bill_purchase_window,
    cc_cycle_bill_due_dates,
    close_date_for_bill,
    compute_available_credit,
    get_cycle_dates,
    start_after_published_bill,
)
from app.services.fx_rate_service import (
    _resolve_rate,
    convert_or_none,
    rates_in_callers_transaction,
    stamp_primary_amount,
)
from app.services.dashboard_service import (
    _held_installment_clause,
    _holds_future_installments,
    _installment_purchased_on,
)
from app.models.category import Category

# Loan accounts only: contract terms the payment schedule is computed from.
LOAN_TERM_FIELDS = (
    "loan_kind",
    "loan_original_amount",
    "loan_interest_rate",
    "loan_rate_period",
    "loan_term_months",
    "loan_first_payment_date",
    "loan_amortization",
    "loan_readjustments",
)

logger = logging.getLogger(__name__)


class AccountConnectionBusyError(Exception):
    """The account or one of its connections is locked by another operation."""


class DuplicateLoanTermsError(Exception):
    """An active loan with identical contract terms already exists in the workspace."""

    def __init__(self, existing_loan: Account) -> None:
        self.existing_loan_id = existing_loan.id
        self.existing_loan_name = existing_loan.shown_name
        super().__init__(
            f"An active loan ({existing_loan.shown_name}) with the exact same contract terms "
            "already exists. Confirm creation to add a duplicate loan."
        )


def _loan_term_value(field: str, value):
    """A contract term as the account stores it.

    Readjustments go in a JSON column, so their dates and percents are kept
    as text, the percent exact, oldest first.
    """
    if field != "loan_readjustments" or value is None:
        return value
    rows = [row.model_dump() if hasattr(row, "model_dump") else row for row in value]
    return [
        {"date": row["date"].isoformat(), "percent": str(row["percent"])}
        for row in sorted(rows, key=lambda row: row["date"])
    ]


def _loan_readjustments(stored: Optional[list]) -> list[loan_schedule.Readjustment]:
    return [
        loan_schedule.Readjustment(date=_Date.fromisoformat(row["date"]), percent=Decimal(row["percent"]))
        for row in stored or []
    ]


def get_account_name(account: Account) -> str:
    return account.shown_name


async def get_linked_cards(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[list[AccountCard]]:
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None
    result = await session.execute(
        select(AccountCard)
        .where(
            AccountCard.account_id == account_id,
            AccountCard.workspace_id == workspace_id,
        )
        .order_by(AccountCard.masked_number)
    )
    return list(result.scalars())


async def get_workspace_linked_cards(
    session: AsyncSession, workspace_id: uuid.UUID
) -> list[AccountCard]:
    """Return every provider-discovered card available in a workspace."""
    result = await session.execute(
        select(AccountCard)
        .join(Account, Account.id == AccountCard.account_id)
        .where(
            AccountCard.workspace_id == workspace_id,
            Account.type == "credit_card",
            Account.is_closed == False,
        )
        .order_by(AccountCard.account_id, AccountCard.masked_number)
    )
    return list(result.scalars())


async def update_linked_card_labels(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    cards: list[AccountCardLabelUpdate],
) -> Optional[list[AccountCard]]:
    """Update only user-owned labels for provider-discovered account cards."""
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None
    if account.type != "credit_card":
        raise ValueError("Linked cards are only available for credit card accounts")

    card_ids = [card.id for card in cards]
    if len(card_ids) != len(set(card_ids)):
        raise ValueError("Duplicate linked card")

    if card_ids:
        result = await session.execute(
            select(AccountCard).where(
                AccountCard.account_id == account_id,
                AccountCard.workspace_id == workspace_id,
                AccountCard.id.in_(card_ids),
            )
        )
        by_id = {card.id: card for card in result.scalars()}
        if len(by_id) != len(card_ids):
            raise ValueError("Linked card not found")
        for data in cards:
            by_id[data.id].label = data.label.strip() or None
        await session.commit()

    refreshed = await get_linked_cards(session, account_id, workspace_id)
    return refreshed


LIABILITY_ACCOUNT_TYPES = frozenset({"credit_card", "loan"})


def _provider_to_internal_balance(
    provider: str,
    account_type: str,
    balance: Decimal,
    *,
    available_credit: Optional[Decimal] = None,
    credit_limit: Optional[Decimal] = None,
) -> Decimal:
    """Normalize provider balances to positive-for-debt for liabilities.

    A loan's balance is always debt, whichever type the provider reported and
    whatever sign it used, so the magnitude is the whole answer. SimpleFIN
    reports credit card debt as a negative value and exposes no account type,
    so only that combination needs a sign flip.

    A card whose provider reports the credit still free instead of the debt
    (Enable Banking, issue #624) owes what is missing from the limit. The limit
    is the provider's when it sends one, else the one already stored on the
    account; with neither, the provider's own reading is kept.
    """
    if account_type == "loan":
        return abs(balance)
    if (
        account_type == "credit_card"
        and available_credit is not None
        and credit_limit is not None
    ):
        return credit_limit - available_credit
    if provider == "simplefin" and account_type == "credit_card":
        return -balance
    return balance


def _opening_balance_values(account_type: str, balance: Decimal) -> tuple[Decimal, str]:
    amount = abs(balance)
    # A loan is entered as the amount owed, like a card, and is debt in the ledger.
    is_credit = (balance > 0) == (account_type not in {"credit_card", "loan"})
    return amount, "credit" if is_credit else "debit"


async def _account_ids_in_scope(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    include_closed: bool = True,
    account_id: Optional[uuid.UUID] = None,
) -> list[uuid.UUID]:
    """Ids of the accounts a workspace sees: its own, plus the ones fed by its connections.

    Read before the balances, as two plain lookups. Written as an OR over the
    outer join to bank_connections, the rule left the planner guessing how many
    accounts match, and on a large instance it guessed high enough to scan
    every transaction on it. With the ids in hand it estimates per account.
    """
    owned = select(Account.id).where(Account.workspace_id == workspace_id)
    linked = (
        select(Account.id)
        .join(BankConnection, Account.connection_id == BankConnection.id)
        .where(BankConnection.workspace_id == workspace_id)
    )
    if not include_closed:
        owned = owned.where(Account.is_closed == False)
        linked = linked.where(Account.is_closed == False)
    if account_id is not None:
        owned = owned.where(Account.id == account_id)
        linked = linked.where(Account.id == account_id)
    return list((await session.execute(owned.union(linked))).scalars())


def _balance_subqueries(today: _Date, account_ids: list[uuid.UUID]):
    """Per-account current and previous balances, as two subqueries.

    Each one reads only the accounts the caller will return, or its cost grows
    with every other workspace on the instance. The filter is on the account,
    not on the row's own workspace: a balance counts every row of its account.

    Shared by the list and the single-account read so both report the same
    number for the same account: the detail endpoint used to serialize with no
    balance at all, which made available_credit fall back to the full limit.
    """
    if row_security.enabled():
        return _balance_subqueries_aggregate_first(today, account_ids)

    # Subquery: compute current_balance per account from transactions in one pass.
    # A foreign row counts only once amount_primary was stamped, so the manual
    # account's current balance does not disagree with its history (#1263).
    effective_amount = amount_in_account_currency(Account.currency)
    signed_amount = signed_amount_expr(Account.currency)

    balance_sq = (
        select(
            Transaction.account_id,
            func.coalesce(func.sum(signed_amount), 0).label("current_balance"),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(account_ids),
            counts_in_current_balance(today),
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
        .group_by(Transaction.account_id)
        .subquery()
    )

    # Subquery: compute previous_balance (balance at end of previous month)
    first_of_month = today.replace(day=1)
    prev_month_end = first_of_month - timedelta(days=1)

    prev_balance_sq = (
        select(
            Transaction.account_id,
            func.coalesce(func.sum(signed_amount), 0).label("previous_balance"),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(account_ids),
            Transaction.date <= prev_month_end,
            Transaction.status == "posted",
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
        .group_by(Transaction.account_id)
        .subquery()
    )

    # Subquery: charges dated after today (future installments, scheduled
    # purchases). They are not owed yet, so the balance leaves them out, but a
    # card's limit is already held for them (issue #1185).
    future_charges_sq = (
        select(
            Transaction.account_id,
            func.coalesce(func.sum(effective_amount), 0).label("future_charges"),
        )
        .join(Account, Transaction.account_id == Account.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id.in_(account_ids),
            Account.type == "credit_card",
            Transaction.type == "debit",
            Transaction.date > today,
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
        .group_by(Transaction.account_id)
        .subquery()
    )

    return balance_sq, prev_balance_sq, future_charges_sq, _open_bill_subquery(today, account_ids)


def _open_bill_subquery(today: _Date, account_ids: list[uuid.UUID]):
    # The open bill of each card on a shared credit line (earliest due_date on
    # or after today; one row per account via rn = 1). Every card on one
    # consolidated line repeats the contract-wide balance, so the sidebar
    # shows the card's own bill instead (issue #684).
    return (
        select(
            CreditCardBill.account_id,
            CreditCardBill.total_amount,
            func.row_number()
            .over(
                partition_by=CreditCardBill.account_id,
                order_by=CreditCardBill.due_date,
            )
            .label("rn"),
        )
        .join(Account, CreditCardBill.account_id == Account.id)
        .where(
            CreditCardBill.account_id.in_(account_ids),
            Account.type == "credit_card",
            Account.shared_balance_group.isnot(None),
            CreditCardBill.due_date >= today,
        )
        .subquery()
    )


def cycle_bill_total(summary: dict) -> Decimal:
    """The bill total the page of a card without bills from the bank shows
    for a cycle: its spending less the credit earlier cycles left on the card
    (#2345). Below zero, the card is in credit. Older debt is never added: it
    is paid on its own bill. Rounded to cents, so every path converts the
    same amount and a half cent can't round two ways."""
    net = Decimal(str(summary["projected_expenses"])) - Decimal(str(summary["carried_credit"]))
    return net.quantize(Decimal("0.01"))


def _settlement_covered(settlement: Settlement) -> bool:
    """Nothing left to pay: as `isBillCovered` on the card's page."""
    return settlement.status == "paid" or (
        settlement.pending_amount > 0
        and settlement.pending_amount >= settlement.remaining_amount
    )


def _cycle_to_pay(
    card: Account, current_bill: Optional[Settlement], today: _Date
) -> Optional[tuple[_Date, _Date]]:
    """The purchase window of the cycle the card pays next, when its newest
    closed bill is not that one: the window the card's page opens on for the
    bill due at the next due date (`defaultCycleForCreditCard`). A covered
    bill is skipped, like `dueDateToPay` does, with room for a bank moving
    its due date some days off the card's due day."""
    close_day = card.statement_close_day
    if not close_day or not card.payment_due_day:
        return None
    reference = today
    if current_bill is not None:
        reference = max(today, current_bill.due_date + timedelta(days=16))
    close = get_cycle_dates(close_day, card.payment_due_day, reference)["next_close_date"]
    if close is None:
        return None
    return close_date_for_bill(close, close_day), close - timedelta(days=1)


async def _single_card_lines_without_open_bill(
    session: AsyncSession, workspace_id: uuid.UUID, cards: list[Account], today: _Date,
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Return cycle-fallback and overdue-recovery eligible card IDs.

    Both require one active card and no published upcoming bill. Recovering
    an overdue statement also requires no closed sibling: its payment may
    have landed on that sibling. Count across the workspace, not just the
    requested cards (ADR 0002).
    """
    shared = [
        card for card in cards
        if card.type == "credit_card" and not card.is_closed and card.shared_balance_group
    ]
    if not shared:
        return set(), set()
    in_scope = await _account_ids_in_scope(session, workspace_id, include_closed=True)
    single_groups = {
        group: count
        for group, count in await session.execute(
            select(Account.shared_balance_group, func.count(Account.id))
            .where(
                Account.id.in_(in_scope),
                Account.type == "credit_card",
                Account.shared_balance_group.in_([card.shared_balance_group for card in shared]),
            )
            .group_by(Account.shared_balance_group)
            .having(func.count(Account.id).filter(Account.is_closed.is_(False)) == 1)
        )
    }
    single_ids = {card.id for card in shared if card.shared_balance_group in single_groups}
    if not single_ids:
        return set(), set()
    published = set(await session.scalars(
        select(CreditCardBill.account_id).where(
            CreditCardBill.account_id.in_(single_ids),
            CreditCardBill.due_date >= today,
        )
    ))
    fallback_ids = single_ids - published
    overdue_ids = {
        card.id for card in shared
        if card.id in fallback_ids and single_groups[card.shared_balance_group] == 1
    }
    return fallback_ids, overdue_ids


async def _latest_overdue_settlement(
    session: AsyncSession, card: Account, today: _Date,
) -> Optional[Settlement]:
    """Recover a singleton line's newest overdue statement.

    get_current_settlements intentionally hides unpaid overdue statements on
    shared lines, since payment may land on another card. A singleton has no
    other card, so consult the published bill before forecasting a new cycle.
    """
    latest_due = (
        select(func.max(CreditCardBill.due_date))
        .where(
            CreditCardBill.account_id == card.id,
            CreditCardBill.due_date >= today - timedelta(days=RECENT_BILL_DAYS),
            CreditCardBill.due_date < today,
        )
        .correlate(None)
        .scalar_subquery()
    )
    bills = (await session.scalars(
        select(CreditCardBill).where(
            CreditCardBill.account_id == card.id,
            CreditCardBill.due_date == latest_due,
        )
    )).all()
    settlements = await get_bill_settlements(session, card, bills)
    return max(
        settlements.values(),
        key=lambda settlement: (
            settlement.due_date, settlement.currency.upper() == card.currency.upper(),
        ),
        default=None,
    )


async def _open_bill_totals(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    cards: list[Account],
    current_bills: dict[uuid.UUID, Settlement],
) -> dict[uuid.UUID, Decimal]:
    """What each card pays on its next due date (issue #2519), by account id,
    in the card's currency, unless the shared-line bill calculation owns it.

    The newest closed bill while it is still to pay: what is left of it. Then
    the cycle due next, as the card's page totals it (`get_account_summary`
    on that cycle's window, less the credit carried into it when the card has
    no bills from the bank). A card without cycle days has neither.
    A consolidated line with only one card can use this same fallback when
    no upcoming bill has been published. Recover overdue statements only
    when there is no other card, active or closed, on the line.
    When a hidden overdue settlement is recovered, record it in current_bills
    too, so the serialized amount and due date describe the same statement."""
    today = app_today()
    single_cards, overdue_cards = await _single_card_lines_without_open_bill(
        session, workspace_id, cards, today,
    )
    totals: dict[uuid.UUID, Decimal] = {}
    pending: list[tuple[Account, tuple[_Date, _Date], int]] = []
    for card in cards:
        if card.type != "credit_card" or card.is_closed:
            continue
        if card.shared_balance_group and card.id not in single_cards:
            continue
        bill = current_bills.get(card.id)
        if bill is None and card.id in overdue_cards:
            overdue = await _latest_overdue_settlement(session, card, today)
            if overdue is not None and not _settlement_covered(overdue):
                bill = overdue
                current_bills[card.id] = overdue
        if bill is not None and not _settlement_covered(bill):
            # A bill in another currency than the card's, in the card's: the
            # API converts this figure from the card's currency. With no
            # stored rate the bill stays unknown.
            left, _ = await convert_or_none(
                session, bill.remaining_amount, bill.currency, card.currency,
                allow_fetch=False,
            )
            if left is not None:
                totals[card.id] = left
            continue
        window = _cycle_to_pay(card, bill, today)
        if window is not None and card.statement_close_day:
            pending.append((card, window, card.statement_close_day))
    if not pending:
        return totals
    newest_due: dict[uuid.UUID, _Date] = {
        account_id: due
        for account_id, due in await session.execute(
            select(CreditCardBill.account_id, func.max(CreditCardBill.due_date))
            .where(CreditCardBill.account_id.in_([card.id for card, *_ in pending]))
            .group_by(CreditCardBill.account_id)
        )
    }
    for card, (start, end), close_day in pending:
        newest = newest_due.get(card.id)
        # As the page: a cycle after the newest bill leaves out what is billed.
        unbilled_only = newest is not None and start >= close_date_for_bill(newest, close_day)
        # One card's bill failing to total leaves that bill unknown, not the
        # whole list down: the savepoint keeps the session usable after it.
        try:
            async with session.begin_nested():
                summary = await get_account_summary(
                    session, card.id, workspace_id, start, end, unbilled_only=unbilled_only,
                )
        except Exception:
            logger.exception("open bill of card %s could not be totaled", card.id)
            continue
        if summary is None:
            continue
        # As the page: a card without bills from the bank takes off the credit
        # earlier cycles left on it (#2603); bills the bank published don't.
        spent = cycle_bill_total(summary) if newest is None else Decimal(
            str(summary["projected_expenses"])
        )
        owed = spent.quantize(Decimal("0.01"))
        totals[card.id] = max(Decimal("0"), owed)
    return totals


def _balance_subqueries_aggregate_first(today: _Date, account_ids: list[uuid.UUID]):
    """`_balance_subqueries` with row security on: the same four totals, with
    the transactions summed per account before they meet `accounts`
    (`account_totals_aggregate_first`, issue #2055)."""
    prev_month_end = today.replace(day=1) - timedelta(days=1)
    balance_sq = account_totals_aggregate_first(
        account_ids,
        is_not_future(today),
        label="current_balance",
        # `counts_in_current_balance`, read on the grouped rows.
        account_filter=lambda rows, account: or_(
            rows.c.status == "posted", account.type == "credit_card"
        ),
    ).subquery()
    prev_balance_sq = account_totals_aggregate_first(
        account_ids,
        Transaction.date <= prev_month_end,
        Transaction.status == "posted",
        label="previous_balance",
    ).subquery()
    future_charges_sq = account_totals_aggregate_first(
        account_ids,
        Transaction.type == "debit",
        Transaction.date > today,
        label="future_charges",
        signed=False,
        account_filter=lambda _rows, account: account.type == "credit_card",
    ).subquery()
    return balance_sq, prev_balance_sq, future_charges_sq, _open_bill_subquery(today, account_ids)


def _accounts_with_balances_query(
    workspace_id: uuid.UUID, account_ids: list[uuid.UUID], today: _Date
):
    """The accounts with their balances, still checked against the workspace.

    The ids come from an earlier statement, and a sync can move an account to
    another workspace in between: keeping the workspace rule here means the
    workspace that lost it stops seeing it in this same request.
    """
    balance_sq, prev_balance_sq, future_charges_sq, open_bill_sq = _balance_subqueries(
        today, account_ids
    )
    return (
        select(
            Account,
            BankConnection,
            func.coalesce(balance_sq.c.current_balance, 0).label("current_balance"),
            func.coalesce(prev_balance_sq.c.previous_balance, 0).label("previous_balance"),
            func.coalesce(future_charges_sq.c.future_charges, 0).label("future_charges"),
            open_bill_sq.c.total_amount.label("open_bill_total"),
            # The opening balance's date, so the edit form can show it and
            # leave it alone (issue #1204). Upper-cased on both sides here
            # and at the other four sites that match the account currency:
            # a sync stores the provider's code as it comes, so a row and
            # its account can name one currency in two cases. Comparing
            # them exactly would miss the opening and the update path would
            # add a second one. Same rule as `amount_in_account_currency`.
            select(func.min(Transaction.date))
            .where(
                Transaction.account_id == Account.id,
                Transaction.source == "opening_balance",
                func.upper(Transaction.currency) == func.upper(Account.currency),
            )
            .correlate(Account)
            .scalar_subquery()
            .label("balance_date"),
        )
        .outerjoin(BankConnection)
        .outerjoin(balance_sq, Account.id == balance_sq.c.account_id)
        .outerjoin(prev_balance_sq, Account.id == prev_balance_sq.c.account_id)
        .outerjoin(future_charges_sq, Account.id == future_charges_sq.c.account_id)
        .outerjoin(
            open_bill_sq,
            and_(Account.id == open_bill_sq.c.account_id, open_bill_sq.c.rn == 1),
        )
        .where(
            Account.id.in_(account_ids),
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )


async def _load_active_connection_links(
    session: AsyncSession, workspace_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[dict]]:
    if not account_ids:
        return {}
    rows = (
        await session.execute(
            select(AccountConnectionLink, BankConnection, Account)
            .join(Account, Account.id == AccountConnectionLink.account_id)
            .outerjoin(
                BankConnection,
                BankConnection.id == AccountConnectionLink.connection_id,
            )
            .where(
                AccountConnectionLink.workspace_id == workspace_id,
                AccountConnectionLink.account_id.in_(account_ids),
                AccountConnectionLink.status == "active",
            )
            .order_by(
                AccountConnectionLink.is_primary_feed.desc(),
                AccountConnectionLink.created_at.asc(),
            )
        )
    ).all()
    by_account: dict[uuid.UUID, list[dict]] = {}
    for link, conn, acc in rows:
        by_account.setdefault(link.account_id, []).append(
            {
                "id": link.id,
                "account_id": link.account_id,
                "connection_id": link.connection_id,
                "external_id": link.external_id,
                "is_primary_feed": link.is_primary_feed,
                "status": link.status,
                "last_synced_at": link.last_synced_at,
                "created_at": link.created_at,
                "account_name": acc.display_name or acc.name,
                "account_masked_number": acc.masked_number,
                "account_currency": acc.currency,
                "connection_name": (
                    (conn.display_name or conn.institution_name) if conn else None
                ),
                "institution_name": conn.institution_name if conn else None,
                "provider": conn.provider if conn else None,
                "connection_status": conn.status if conn else None,
            }
        )
    return by_account


def _live_loan_allocations_query(workspace_id: uuid.UUID, loan_ids: list[uuid.UUID]):
    """Live breakdowns for `loan_ids` whose payment transaction and paying account still exist."""
    return (
        select(
            MortgagePaymentAllocation.loan_account_id,
            MortgagePaymentAllocation.id,
            MortgagePaymentAllocation.payment_transaction_id,
            MortgagePaymentAllocation.is_generated,
            Transaction.source,
        )
        .join(Transaction, Transaction.id == MortgagePaymentAllocation.payment_transaction_id)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            MortgagePaymentAllocation.workspace_id == workspace_id,
            MortgagePaymentAllocation.loan_account_id.in_(loan_ids),
            Transaction.workspace_id == workspace_id,
            Account.workspace_id == workspace_id,
        )
    )


async def _generated_past_payment_status(
    session: AsyncSession, workspace_id: uuid.UUID, accounts: list[Account]
) -> dict[uuid.UUID, tuple[int, bool, int, bool]]:
    """Return `(payer_count, can_undo, standalone_count, can_regenerate)` per loan.

    `payer_count` and `can_undo` only count live generated breakdowns on paying
    accounts (for the delete-loan undo switch). `standalone_count` counts
    `loan_generated` rows posted directly on the loan (principal-only credits
    and readjustments), and `can_regenerate` is True when either exists and
    no hand-entered breakdown blocks regeneration.
    """
    loan_ids = [acc.id for acc in accounts if acc.type == "loan"]
    if not loan_ids:
        return {}
    rows = (
        await session.execute(
            _live_loan_allocations_query(workspace_id, loan_ids)
        )
    ).all()
    generated: dict[uuid.UUID, int] = {}
    linked_generated: dict[uuid.UUID, int] = {}
    has_hand_entered: set[uuid.UUID] = set()
    for loan_id, _alloc_id, _payment_id, is_generated, source in rows:
        if not is_generated:
            has_hand_entered.add(loan_id)
        elif source == LOAN_GENERATED_PAYMENT_SOURCE:
            generated[loan_id] = generated.get(loan_id, 0) + 1
        else:
            linked_generated[loan_id] = linked_generated.get(loan_id, 0) + 1

    standalone_rows = (
        await session.execute(
            select(Transaction.account_id, func.count(Transaction.id))
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.account_id.in_(loan_ids),
                Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
            )
            .group_by(Transaction.account_id)
        )
    ).all()
    standalone: dict[uuid.UUID, int] = {
        loan_id: int(count) for loan_id, count in standalone_rows
    }

    result: dict[uuid.UUID, tuple[int, bool, int, bool]] = {}
    for loan_id in set(generated) | set(linked_generated) | set(standalone):
        payer_count = generated.get(loan_id, 0)
        linked_count = linked_generated.get(loan_id, 0)
        standalone_count = standalone.get(loan_id, 0)
        no_hand_entered = loan_id not in has_hand_entered
        result[loan_id] = (
            payer_count,
            payer_count > 0 and no_hand_entered,
            standalone_count,
            (payer_count > 0 or linked_count > 0 or standalone_count > 0) and no_hand_entered,
        )
    return result


def _line_bill_total(
    card: Account,
    line_bills: dict[str, Optional[Decimal]],
    computed_bills: dict[uuid.UUID, Decimal],
) -> Optional[Decimal]:
    if not card.shared_balance_group:
        return None
    settled = line_bills.get(card.shared_balance_group)
    # A computed shared bill is only available for an otherwise unknown
    # single-card line. Preserve a known settlement, including zero.
    return settled if settled is not None else computed_bills.get(card.id)


async def get_accounts(session: AsyncSession, workspace_id: uuid.UUID, include_closed: bool = False) -> list[dict]:
    account_ids = await _account_ids_in_scope(
        session, workspace_id, include_closed=include_closed
    )
    if not account_ids:
        return []
    query = _accounts_with_balances_query(
        workspace_id, account_ids, app_today()
    ).order_by(account_shown_name())
    rows = (await session.execute(query)).all()
    links_by_account = await _load_active_connection_links(
        session, workspace_id, [acc.id for acc, *_ in rows]
    )
    current_bills = await get_current_settlements(session, [row[0] for row in rows])
    open_bills = await _open_bill_totals(
        session, workspace_id, [row[0] for row in rows], current_bills
    )
    line_bills = await get_shared_line_bills(session, [row[0] for row in rows])
    generated_status = await _generated_past_payment_status(
        session, workspace_id, [row[0] for row in rows]
    )
    return [
        serialize_account(
            acc,
            current_balance,
            previous_balance,
            connection,
            future_charges=future_charges,
            open_bill_total=open_bills.get(acc.id, open_bill_total),
            line_open_bill_total=_line_bill_total(acc, line_bills, open_bills),
            balance_date=balance_date,
            connection_links=links_by_account.get(acc.id, []),
            current_bill=current_bills.get(acc.id),
            generated_past_payments_count=generated_status.get(acc.id, (0, False, 0, False))[0],
            can_undo_generated_past_payments=generated_status.get(acc.id, (0, False, 0, False))[1],
            generated_standalone_payments_count=generated_status.get(acc.id, (0, False, 0, False))[2],
            can_regenerate_past_payments=generated_status.get(acc.id, (0, False, 0, False))[3],
        )
        for (
            acc,
            connection,
            current_balance,
            previous_balance,
            future_charges,
            open_bill_total,
            balance_date,
        ) in rows
    ]


async def get_account_with_balances(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[dict]:
    """One account, serialized with the same balances the list reports."""
    account_ids = await _account_ids_in_scope(session, workspace_id, account_id=account_id)
    if not account_ids:
        return None
    query = _accounts_with_balances_query(workspace_id, account_ids, app_today())
    row = (await session.execute(query)).first()
    if row is None:
        return None
    acc, connection, current_balance, previous_balance, future_charges, open_bill_total, balance_date = row
    links_by_account = await _load_active_connection_links(session, workspace_id, [acc.id])
    current_bills = await get_current_settlements(session, [acc])
    open_bills = await _open_bill_totals(session, workspace_id, [acc], current_bills)
    line_bills: dict[str, Optional[Decimal]] = {}
    if acc.type == "credit_card" and acc.shared_balance_group:
        # The line is settled with every card on it the workspace sees.
        in_scope = await _account_ids_in_scope(session, workspace_id)
        line = await session.scalars(
            select(Account).where(
                Account.id.in_(in_scope),
                Account.shared_balance_group == acc.shared_balance_group,
            )
        )
        line_bills = await get_shared_line_bills(session, list(line))
    (
        generated_count,
        can_undo_generated,
        standalone_count,
        can_regenerate,
    ) = (
        await _generated_past_payment_status(session, workspace_id, [acc])
    ).get(acc.id, (0, False, 0, False))
    return serialize_account(
        acc,
        current_balance,
        previous_balance,
        connection,
        future_charges=future_charges,
        open_bill_total=open_bills.get(acc.id, open_bill_total),
        line_open_bill_total=_line_bill_total(acc, line_bills, open_bills),
        balance_date=balance_date,
        connection_links=links_by_account.get(acc.id, []),
        current_bill=current_bills.get(acc.id),
        generated_past_payments_count=generated_count,
        can_undo_generated_past_payments=can_undo_generated,
        generated_standalone_payments_count=standalone_count,
        can_regenerate_past_payments=can_regenerate,
    )


def _institution(
    acc: Account, connection: Optional[BankConnection]
) -> tuple[Optional[str], Optional[str]]:
    # (name, logo) resolved as a pair so both always describe the same
    # institution. The account's own institution (SimpleFIN — issue #345)
    # only outranks a connection rename when the link actually spans several
    # institutions — on a single-bank link the rename keeps working. The logo
    # falls back to the connection's only on single-institution links, where
    # it belongs to the same bank; on multi links a missing favicon beats
    # another bank's.
    if acc.institution is None:
        if not connection:
            return None, None
        return connection.display_name or connection.institution_name, connection.logo_url
    if connection is None:
        return acc.institution.name, acc.institution.logo_url
    if len(connection.institutions) > 1:
        return acc.institution.name, acc.institution.logo_url
    name = connection.display_name or acc.institution.name
    return name, acc.institution.logo_url or connection.logo_url


def serialize_account(
    acc: Account,
    current_balance: Optional[Decimal],
    previous_balance: Optional[Decimal],
    connection: Optional[BankConnection] = None,
    *,
    future_charges: Optional[Decimal] = None,
    open_bill_total: Optional[Decimal] = None,
    line_open_bill_total: Optional[Decimal] = None,
    balance_date: Optional[_Date] = None,
    connection_links: Optional[list[dict]] = None,
    current_bill: Optional[Settlement] = None,
    generated_past_payments_count: int = 0,
    can_undo_generated_past_payments: bool = False,
    generated_standalone_payments_count: int = 0,
    can_regenerate_past_payments: bool = False,
) -> dict:
    # Connected credit cards and loans store positive for debt → negate.
    # Manual accounts: transaction math already gives correct sign.
    if acc.connection_id:
        resolved_balance = float(acc.balance) * (-1 if acc.type in LIABILITY_ACCOUNT_TYPES else 1)
    else:
        resolved_balance = float(current_balance or 0)

    institution_name, institution_logo_url = _institution(acc, connection)
    payload = {
        "id": acc.id,
        "user_id": acc.user_id,
        "connection_id": acc.connection_id,
        "external_id": acc.external_id,
        "name": acc.name,
        "display_name": acc.display_name,
        "masked_number": acc.masked_number,
        "type": acc.type,
        "secured_asset_id": acc.secured_asset_id,
        "balance": acc.balance,
        "currency": acc.currency,
        # Provider balance as reported. Reserves are shown separately and never
        # added to account totals (ADR 0022).
        "current_balance": resolved_balance,
        "previous_balance": float(previous_balance or 0),
        "reserved_balances": [
            {
                "id": row.id,
                "external_id": row.external_id,
                "name": row.name,
                "currency": row.currency,
                "amount": float(row.amount),
            }
            for row in acc.reserved_balances
        ],
        # Sum of the same-currency reservations, in the account's currency.
        "reserved_total": float(
            sum(
                (r.amount for r in acc.reserved_balances if r.currency == acc.currency),
                Decimal(0),
            )
        ),
        "is_closed": acc.is_closed,
        "closed_at": acc.closed_at,
        "credit_limit": float(acc.credit_limit) if acc.credit_limit is not None else None,
        "statement_close_day": acc.statement_close_day,
        "payment_due_day": acc.payment_due_day,
        "minimum_payment": float(acc.minimum_payment) if acc.minimum_payment is not None else None,
        "card_brand": acc.card_brand,
        "card_level": acc.card_level,
        "loan_kind": acc.loan_kind,
        "loan_original_amount": float(acc.loan_original_amount) if acc.loan_original_amount is not None else None,
        "loan_interest_rate": float(acc.loan_interest_rate) if acc.loan_interest_rate is not None else None,
        "loan_rate_period": acc.loan_rate_period,
        "loan_term_months": acc.loan_term_months,
        "loan_first_payment_date": acc.loan_first_payment_date,
        "loan_amortization": acc.loan_amortization,
        "loan_readjustments": (
            [
                {"date": readjustment.date, "percent": float(readjustment.percent)}
                for readjustment in _loan_readjustments(acc.loan_readjustments)
            ]
            if acc.loan_readjustments is not None
            else None
        ),
        "generated_past_payments_count": generated_past_payments_count,
        "can_undo_generated_past_payments": can_undo_generated_past_payments,
        "generated_standalone_payments_count": generated_standalone_payments_count,
        "can_regenerate_past_payments": can_regenerate_past_payments,
        "shared_balance_group": acc.shared_balance_group,
        # What the card pays on its next due date (`_open_bill_totals`), or
        # on a shared credit line the card's own open bill. Null for every
        # other account and for cards without either.
        "open_bill_total": float(open_bill_total) if open_bill_total is not None else None,
        "open_bill_total_primary": None,
        # On a shared credit line, what the line still owes on its cards'
        # open bills once its payments are counted (`get_shared_line_bills`).
        "line_open_bill_total": (
            float(line_open_bill_total) if line_open_bill_total is not None else None
        ),
        "line_open_bill_total_primary": None,
        "institution_name": institution_name,
        "institution_logo_url": institution_logo_url,
        "balance_date": balance_date,
        "available_credit": None,
        "next_close_date": None,
        "next_due_date": None,
        "connection_links": list(connection_links or []),
        "current_bill": asdict(current_bill) if current_bill else None,
    }

    if acc.type == "credit_card":
        # A manual card's limit also covers charges dated after today, such as
        # the remaining installments of a purchase. A connected card's
        # provider balance is used as-is.
        held = Decimal("0") if acc.connection_id else Decimal(str(future_charges or 0))
        available = compute_available_credit(
            acc.credit_limit, Decimal(str(resolved_balance)) - held
        )
        payload["available_credit"] = float(available) if available is not None else None
        cycle = get_cycle_dates(acc.statement_close_day, acc.payment_due_day)
        payload["next_close_date"] = cycle["next_close_date"]
        payload["next_due_date"] = cycle["next_due_date"]

    return payload


async def get_credit_card_bills(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    limit: int = 24,
) -> Optional[list[CreditCardBillRead]]:
    """Return bills for a CC account, newest due_date first, with what was paid.

    Returns None when the account doesn't exist or isn't owned by the user
    (the caller maps that to a 404). Returns [] for non-CC accounts and CC
    accounts with no synced bills — the read path then keeps using the
    cycle-math fallback.
    """
    account = await get_account(session, account_id, workspace_id)
    if account is None:
        return None
    if account.type != "credit_card":
        return []
    result = await session.execute(
        select(CreditCardBill)
        .where(CreditCardBill.account_id == account_id)
        .order_by(CreditCardBill.due_date.desc())
        .limit(limit)
    )
    bills = result.scalars().all()
    settlements = await get_bill_settlements(session, account, bills)
    reads = []
    for bill in bills:
        read = CreditCardBillRead.model_validate(bill)
        if bill.id in settlements:
            read.settlement = BillSettlementRead.model_validate(settlements[bill.id])
        reads.append(read)
    return reads


async def get_account(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID,
    *, for_update_nowait: bool = False,
) -> Optional[Account]:
    statement = (
        select(Account)
        .outerjoin(BankConnection)
        .options(contains_eager(Account.connection))
        .where(
            Account.id == account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    if for_update_nowait:
        statement = statement.with_for_update(of=Account, nowait=True).execution_options(
            populate_existing=True
        )
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def _default_housing_category_id(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> Optional[uuid.UUID]:
    """Return the workspace's default Housing category id when available."""
    rows = (
        await session.execute(
            select(
                Category.id,
                Category.name,
                Category.source,
                Category.source_key,
                Category.is_system,
                Category.is_hidden,
            ).where(
                Category.workspace_id == workspace_id,
                Category.is_ignored.is_(False),
                Category.is_hidden.is_(False),
                Category.is_income.is_(False),
                Category.treat_as_transfer.is_(False),
            )
        )
    ).all()
    if not rows:
        return None
    by_source = default_category_source_keys(
        (cid, source, source_key, is_system, is_hidden)
        for cid, _name, source, source_key, is_system, is_hidden in rows
    )
    if "housing" in by_source:
        return uuid.UUID(by_source["housing"])
    matches = [
        (bool(is_hidden), not bool(is_system), str(cid), cid)
        for cid, name, _source, _source_key, is_system, is_hidden in rows
        if default_category_key_for_name(name) == "housing"
    ]
    if not matches:
        return None
    matches.sort()
    return matches[0][3]


async def _validate_past_payment_targets(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    data: AccountCreate,
) -> tuple[Optional[Account], Optional[uuid.UUID]]:
    if data.type != "loan" or not data.generate_past_payments:
        return None, None

    if data.create_past_payments_account and data.past_payments_account_id is not None:
        raise ValueError("Cannot both select an existing paying account and create a new one")

    paying_account: Optional[Account] = None
    if data.past_payments_account_id is not None:
        paying_account = await session.scalar(
            select(Account).where(
                Account.id == data.past_payments_account_id,
                Account.workspace_id == workspace_id,
            )
        )
        if paying_account is None:
            raise ValueError("Paying account not found")
        if paying_account.type in {"loan", "credit_card"}:
            raise ValueError("Paying account cannot be a loan or credit card")
        if paying_account.connection_id is not None:
            raise ValueError("Paying account cannot be a bank-connected account")
        if paying_account.is_closed:
            raise ValueError("Paying account is closed")
        if paying_account.currency.upper() != data.currency.upper():
            raise ValueError("Paying account must use the same currency as the loan")

    category_explicit = "past_payments_category_id" in data.model_fields_set
    category_id = data.past_payments_category_id
    if category_id is not None:
        category = await session.scalar(
            select(Category).where(
                Category.id == category_id,
                Category.workspace_id == workspace_id,
            )
        )
        if category is None:
            raise ValueError("Category not found")
        if category.is_ignored:
            raise ValueError("A payment in an ignored category cannot have a mortgage breakdown")
    elif not category_explicit and (paying_account is not None or data.create_past_payments_account):
        category_id = await _default_housing_category_id(session, workspace_id)

    return paying_account, category_id


_MATCH_DATE_TOLERANCE_DAYS = 3
# Rounding tolerance for matching slightly below scheduled P&I and for ranking
# exact-amount candidates ahead of bundled payments.
_MATCH_AMOUNT_TOLERANCE = Decimal("0.05")
# Higher bank debits (e.g. installment bundled with mandatory insurance, admin
# fees, or escrow) are suggested up to +20% above scheduled P&I; when linked,
# the extra amount is recorded in `MortgagePaymentAllocation.fees_amount` so
# insurance and fees are never misclassified as mortgage interest.
_MATCH_MAX_OVERPAYMENT_RATIO = Decimal("0.20")


def _match_upper_amount(scheduled_payment: Decimal) -> Decimal:
    return min(
        MAX_MONEY_AMOUNT,
        max(
            scheduled_payment + _MATCH_AMOUNT_TOLERANCE,
            (scheduled_payment * (Decimal("1") + _MATCH_MAX_OVERPAYMENT_RATIO)).quantize(
                Decimal("0.01")
            ),
        ),
    )


# Date tolerance (half a month) when re-pairing previously linked or skipped
# user payments to regenerated installments after a loan edit changes amounts.
_PRESERVED_MATCH_DATE_TOLERANCE_DAYS = 14
#: Key stored in `Transaction.raw_data` on a standalone `loan_generated`
#: principal-only credit on the loan when an existing user debit on the paying
#: account could not take an allocation (for example, split by category, paired
#: as a transfer, pending, or in an ignored category) and was skipped. Reading
#: it back during preview/regeneration keeps that installment marked paid even
#: when a new rate or term moves the scheduled installment outside the window.
LOAN_MATCHED_PAYMENT_ID_KEY = "securo_matched_payment_id"


def _is_eligible_payer_account(
    candidate: Optional[Account], loan_currency: str
) -> TypeGuard[Account]:
    return (
        candidate is not None
        and not candidate.is_closed
        and candidate.connection_id is None
        and candidate.type not in {"loan", "credit_card"}
        and candidate.currency.upper() == loan_currency.upper()
    )


async def _detect_dedicated_payer_opening(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    paying_account: Account,
    loan_id: uuid.UUID,
    generated_payment_ids: list[uuid.UUID],
) -> tuple[bool, Optional[Transaction]]:
    """Return `(is_dedicated_payer, payer_opening_tx)` for `paying_account`."""
    payer_openings = list(
        (
            await session.scalars(
                select(Transaction).where(
                    Transaction.workspace_id == workspace_id,
                    Transaction.account_id == paying_account.id,
                    Transaction.source == "opening_balance",
                    func.upper(Transaction.currency) == func.upper(paying_account.currency),
                )
            )
        ).all()
    )
    other_payer_tx_id = await session.scalar(
        select(Transaction.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.account_id == paying_account.id,
            Transaction.source != "opening_balance",
            Transaction.id.not_in(generated_payment_ids),
        )
        .limit(1)
    )
    payer_opening_tx = payer_openings[0] if len(payer_openings) == 1 else None
    is_dedicated = (
        other_payer_tx_id is None
        and _is_marked_generated_opening(payer_opening_tx, loan_id)
    )
    return is_dedicated, payer_opening_tx


async def _resolve_effective_fees(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    loan_id: Optional[uuid.UUID],
    fees: Optional[Decimal],
    generated_payment_ids: list[uuid.UUID],
) -> Optional[Decimal]:
    """Return explicit `fees`, or preserve the loan's previously generated fee."""
    if fees is not None:
        return fees.quantize(Decimal("0.01"))
    if loan_id is None or not generated_payment_ids:
        return None
    prev_fees = await session.scalar(
        select(MortgagePaymentAllocation.fees_amount)
        .where(
            MortgagePaymentAllocation.workspace_id == workspace_id,
            MortgagePaymentAllocation.loan_account_id == loan_id,
            MortgagePaymentAllocation.payment_transaction_id.in_(generated_payment_ids),
            MortgagePaymentAllocation.fees_amount.is_not(None),
            MortgagePaymentAllocation.fees_amount > 0,
        )
        .limit(1)
    )
    return Decimal(str(prev_fees)).quantize(Decimal("0.01")) if prev_fees is not None else None


def _is_marked_generated_opening(
    opening_tx: Optional[Transaction], loan_id: uuid.UUID
) -> bool:
    return (
        opening_tx is not None
        and isinstance(opening_tx.raw_data, dict)
        and opening_tx.raw_data.get(LOAN_GENERATED_OPENING_KEY) == str(loan_id)
    )


def _clear_generated_opening_marker(opening_tx: Transaction) -> None:
    if (
        isinstance(opening_tx.raw_data, dict)
        and LOAN_GENERATED_OPENING_KEY in opening_tx.raw_data
    ):
        updated_raw = dict(opening_tx.raw_data)
        updated_raw.pop(LOAN_GENERATED_OPENING_KEY, None)
        opening_tx.raw_data = updated_raw or None


def _split_payment_for_installment(
    tx_amount: Decimal,
    installment: loan_schedule.Installment,
) -> tuple[Decimal, Decimal, Decimal]:
    """Split an existing payment into `(principal, interest, fees)` summing to `tx_amount`.

    Scheduled principal is applied first, then scheduled interest, and any
    remaining amount (bundled insurance, escrow, or lender fees) goes to
    `fees` so extra charges are never misclassified as mortgage interest.
    """
    amount = Decimal(str(tx_amount)).quantize(Decimal("0.01"))
    scheduled_principal = Decimal(str(installment.principal)).quantize(Decimal("0.01"))
    scheduled_interest = Decimal(str(installment.interest)).quantize(Decimal("0.01"))
    principal = min(scheduled_principal, amount)
    remainder = amount - principal
    interest = min(scheduled_interest, remainder)
    fees = remainder - interest
    return principal, interest, fees


async def _match_preserved_payer_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    loan: Account,
    candidates: list[loan_schedule.Installment],
    preserved_linked: list[Transaction],
    preserved_skipped: list[Transaction],
    *,
    loan_opening_date: Optional[_Date] = None,
    today: Optional[_Date] = None,
    exclude_loan_id: Optional[uuid.UUID] = None,
) -> dict[int, tuple[Transaction, bool]]:
    """Pair previously linked or skipped user payments with regenerated installments.

    When a loan's terms change (for example, a new interest rate or term) and
    past payments are regenerated, installments that already had a linked or
    matched-and-skipped user payment stay paid regardless of the new scheduled
    amount. Any structurally eligible debit can be linked (recording extra
    bundled insurance/escrow/fees in `MortgagePaymentAllocation.fees_amount`);
    structurally non-linkable rows (category-split, transfer, pending, ignored
    category) stay skipped without linking.
    """
    if not candidates or (not preserved_linked and not preserved_skipped):
        return {}

    combined: list[Transaction] = []
    seen_ids: set[uuid.UUID] = set()
    for tx in (*preserved_linked, *preserved_skipped):
        if tx.id in seen_ids:
            continue
        seen_ids.add(tx.id)
        combined.append(tx)

    eligible = [
        tx
        for tx in combined
        if tx.type == "debit"
        and not tx.is_ignored
        and Decimal(str(tx.amount)).quantize(Decimal("0.01")) > Decimal("0.00")
        and (loan_opening_date is None or tx.date > loan_opening_date)
    ]
    if not eligible:
        return {}

    tx_ids = [tx.id for tx in eligible]
    alloc_stmt = select(MortgagePaymentAllocation.payment_transaction_id).where(
        MortgagePaymentAllocation.workspace_id == workspace_id,
        MortgagePaymentAllocation.payment_transaction_id.in_(tx_ids),
    )
    if exclude_loan_id is not None:
        alloc_stmt = alloc_stmt.where(MortgagePaymentAllocation.loan_account_id != exclude_loan_id)
    allocated_tx_ids = set((await session.scalars(alloc_stmt)).all())
    category_ids = {tx.category_id for tx in eligible if tx.category_id is not None}
    ignored_category_ids: set[uuid.UUID] = set()
    if category_ids:
        ignored_category_ids = set(
            (
                await session.scalars(
                    select(Category.id).where(
                        Category.workspace_id == workspace_id,
                        Category.id.in_(category_ids),
                        Category.is_ignored.is_(True),
                    )
                )
            ).all()
        )
    account_ids = {tx.account_id for tx in eligible}
    loan_account_ids = set(
        (
            await session.scalars(
                select(Account.id).where(
                    Account.workspace_id == workspace_id,
                    Account.id.in_(account_ids),
                    Account.type == "loan",
                )
            )
        ).all()
    )

    effective_today = today or app_today()
    loan_currency = loan.currency.upper()
    pairs: list[tuple[int, int, int, int, loan_schedule.Installment, Transaction, bool]] = []
    for row in candidates:
        for tx_idx, tx in enumerate(eligible):
            days_diff = abs((tx.date - row.due_date).days)
            same_month = (
                tx.date.year == row.due_date.year and tx.date.month == row.due_date.month
            )
            if days_diff <= _PRESERVED_MATCH_DATE_TOLERANCE_DAYS:
                tier = 0
            elif same_month:
                tier = 1
            else:
                continue
            can_link = (
                tx.id not in allocated_tx_ids
                and tx.account_id not in loan_account_ids
                and tx.currency.upper() == loan_currency
                and tx.status == "posted"
                and not tx.is_ignored
                and tx.transfer_pair_id is None
                and not tx.has_category_lines
                and (tx.category_id is None or tx.category_id not in ignored_category_ids)
                and tx.date <= effective_today
            )
            pairs.append((tier, days_diff, row.number, tx_idx, row, tx, can_link))

    if not pairs:
        return {}
    pairs.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    result: dict[int, tuple[Transaction, bool]] = {}
    used_tx_ids: set[uuid.UUID] = set()
    for _tier, _days, _num, _idx, row, tx, can_link in pairs:
        if row.number in result or tx.id in used_tx_ids:
            continue
        result[row.number] = (tx, can_link)
        used_tx_ids.add(tx.id)
    return result


def _projected_loan_payments_by_date(
    account: Account,
    opening_date: Optional[_Date],
    starting_balance: Decimal,
    today: _Date,
) -> dict[_Date, Decimal]:
    """Return `{due_date: scheduled_payment}` for `account`'s saved contract terms."""
    if (
        opening_date is None
        or opening_date >= today
        or starting_balance <= Decimal("0.00")
        or account.loan_original_amount is None
        or account.loan_interest_rate is None
        or account.loan_rate_period is None
        or account.loan_term_months is None
        or account.loan_first_payment_date is None
        or account.loan_amortization is None
    ):
        return {}
    try:
        schedule = loan_schedule.build_schedule(
            principal=Decimal(str(account.loan_original_amount)),
            rate_percent=Decimal(str(account.loan_interest_rate)),
            rate_period=account.loan_rate_period,
            term_months=account.loan_term_months,
            first_payment_date=account.loan_first_payment_date,
            method=account.loan_amortization,
            readjustments=_loan_readjustments(account.loan_readjustments),
        )
        projected, _reason = loan_schedule.project_payments_between_with_reason(
            schedule,
            starting_balance=starting_balance,
            balance_date=opening_date,
            today=today,
            method=account.loan_amortization,
            rate=loan_schedule.monthly_rate(
                Decimal(str(account.loan_interest_rate)), account.loan_rate_period
            ),
        )
    except MoneyOutOfRange:
        return {}
    return {
        row.due_date: Decimal(str(row.payment)).quantize(Decimal("0.01"))
        for row in projected
        if row.payment > 0
    }


async def _find_matching_payer_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    paying_account: Account,
    installments: list[loan_schedule.Installment],
    *,
    fees: Optional[Decimal] = None,
    loan_opening_date: Optional[_Date] = None,
    today: Optional[_Date] = None,
    exclude_tx_ids: Optional[set[uuid.UUID]] = None,
    exclude_loan_id: Optional[uuid.UUID] = None,
    previous_amounts_by_date: Optional[dict[_Date, Decimal]] = None,
    candidates_out: Optional[dict[int, list[tuple[Transaction, bool]]]] = None,
) -> dict[int, tuple[Transaction, bool]]:
    """Match projected installments to existing debits on `paying_account`.

    Matches non-opening, non-ignored debits within ±3 days and within
    `[payment - 0.05, max(payment + 0.05, payment * 1.20)]` of the scheduled
    due date and amount — including rows that are split by category, paired as
    a transfer, pending, in an ignored category, or bundled with insurance/fees
    — so they are suggested in the preview and linked or skipped rather than
    duplicated. Never matches a debit generated for, or already linked via
    `MortgagePaymentAllocation` to, another loan.

    Returns `{installment.number: (tx, can_link)}` where `can_link` is True when
    `tx` satisfies every structural invariant required for a
    `MortgagePaymentAllocation` for this loan (amounts above scheduled P&I go
    into `fees_amount`). Each existing transaction is recommended for at most
    one installment, preferring exact/rounding matches, then closest date and
    amount. When `candidates_out` is provided, also populates all ranked
    candidate debits per installment for the suggest-and-link UI picker.
    """
    candidates = [row for row in installments if row.payment > 0]
    if not candidates:
        return {}
    fees_amount = (fees or Decimal("0.00")).quantize(Decimal("0.01")) if fees else Decimal("0.00")
    min_date = min(row.due_date for row in candidates) - timedelta(days=_MATCH_DATE_TOLERANCE_DAYS)
    max_date = max(row.due_date for row in candidates) + timedelta(days=_MATCH_DATE_TOLERANCE_DAYS)
    all_reference_amounts = [row.payment for row in candidates]
    if previous_amounts_by_date:
        all_reference_amounts.extend(
            previous_amounts_by_date[row.due_date]
            for row in candidates
            if row.due_date in previous_amounts_by_date
        )
    min_amount = max(
        Decimal("0.00"),
        min(all_reference_amounts) - _MATCH_AMOUNT_TOLERANCE,
    )
    max_amount = _match_upper_amount(max(all_reference_amounts) + fees_amount)
    alloc_exists_cond = [
        MortgagePaymentAllocation.payment_transaction_id == Transaction.id,
        MortgagePaymentAllocation.workspace_id == workspace_id,
    ]
    if exclude_loan_id is not None:
        alloc_exists_cond.append(MortgagePaymentAllocation.loan_account_id != exclude_loan_id)
    stmt = select(Transaction).where(
        Transaction.workspace_id == workspace_id,
        Transaction.account_id == paying_account.id,
        Transaction.type == "debit",
        func.upper(Transaction.currency) == paying_account.currency.upper(),
        Transaction.source != "opening_balance",
        Transaction.source != LOAN_GENERATED_PAYMENT_SOURCE,
        Transaction.is_ignored.is_(False),
        ~exists(select(1).where(*alloc_exists_cond)),
        Transaction.date >= min_date,
        Transaction.date <= max_date,
        Transaction.amount >= min_amount,
        Transaction.amount <= max_amount,
    )
    if exclude_tx_ids:
        stmt = stmt.where(Transaction.id.not_in(exclude_tx_ids))
    existing = list(
        (
            await session.scalars(
                stmt.order_by(Transaction.date, Transaction.created_at, Transaction.id)
            )
        ).all()
    )
    if not existing:
        return {}

    category_ids = {tx.category_id for tx in existing if tx.category_id is not None}
    ignored_category_ids: set[uuid.UUID] = set()
    if category_ids:
        ignored_category_ids = set(
            (
                await session.scalars(
                    select(Category.id).where(
                        Category.workspace_id == workspace_id,
                        Category.id.in_(category_ids),
                        Category.is_ignored.is_(True),
                    )
                )
            ).all()
        )

    effective_today = today or app_today()
    tx_amounts = [
        Decimal(str(tx.amount)).quantize(Decimal("0.01")) for tx in existing
    ]
    pairs: list[tuple[int, int, Decimal, int, int, int, loan_schedule.Installment, Transaction, bool]] = []
    for row in candidates:
        row_amount = Decimal(str(row.payment)).quantize(Decimal("0.01"))
        target_amount = row_amount + fees_amount
        lower_amount = row_amount - _MATCH_AMOUNT_TOLERANCE
        upper_amount = max(_match_upper_amount(row_amount), _match_upper_amount(target_amount))
        prev_amount = (
            previous_amounts_by_date.get(row.due_date)
            if previous_amounts_by_date
            else None
        )
        prev_lower = (prev_amount - _MATCH_AMOUNT_TOLERANCE) if prev_amount is not None else None
        prev_upper = (
            max(_match_upper_amount(prev_amount), _match_upper_amount(prev_amount + fees_amount))
            if prev_amount is not None
            else None
        )
        for tx_idx, tx in enumerate(existing):
            days_diff = abs((tx.date - row.due_date).days)
            if days_diff > _MATCH_DATE_TOLERANCE_DAYS:
                continue
            tx_amount = tx_amounts[tx_idx]
            matches_current = lower_amount <= tx_amount <= upper_amount
            matches_previous = (
                prev_lower is not None
                and prev_upper is not None
                and prev_lower <= tx_amount <= prev_upper
            )
            if not matches_current and not matches_previous:
                continue
            target_diff = abs(tx_amount - target_amount)
            base_diff = abs(tx_amount - row_amount)
            prev_diff = abs(tx_amount - prev_amount) if prev_amount is not None else None
            amount_diff = (
                min(target_diff, prev_diff) if prev_diff is not None else target_diff
            )
            within_exact_tolerance = (
                target_diff <= _MATCH_AMOUNT_TOLERANCE
                or base_diff <= _MATCH_AMOUNT_TOLERANCE
                or (prev_diff is not None and prev_diff <= _MATCH_AMOUNT_TOLERANCE)
            )
            can_link = (
                tx.status == "posted"
                and tx.transfer_pair_id is None
                and not tx.has_category_lines
                and (tx.category_id is None or tx.category_id not in ignored_category_ids)
                and tx_amount > Decimal("0.00")
                and (loan_opening_date is None or tx.date > loan_opening_date)
                and tx.date <= effective_today
            )
            pairs.append(
                (
                    0 if within_exact_tolerance else 1,
                    days_diff,
                    amount_diff,
                    0 if can_link else 1,
                    row.number,
                    tx_idx,
                    row,
                    tx,
                    can_link,
                )
            )

    if not pairs:
        return {}
    pairs.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4], item[5]))

    if candidates_out is not None:
        seen_per_row: dict[int, set[uuid.UUID]] = {}
        for _tier, _days, _amt, _link_rank, _num, _idx, row, tx, can_link in pairs:
            seen = seen_per_row.setdefault(row.number, set())
            if tx.id in seen or len(seen) >= 5:
                continue
            seen.add(tx.id)
            candidates_out.setdefault(row.number, []).append((tx, can_link))

    result: dict[int, tuple[Transaction, bool]] = {}
    used_tx_ids: set[uuid.UUID] = set()
    for _tier, _days, _amt, _link_rank, _num, _idx, row, tx, can_link in pairs:
        if row.number in result or tx.id in used_tx_ids:
            continue
        result[row.number] = (tx, can_link)
        used_tx_ids.add(tx.id)
    return result


async def _load_existing_loan_preserved_payments(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    loan_id: uuid.UUID,
    *,
    generated_payment_ids: list[uuid.UUID],
    preserved_linked_ids: list[uuid.UUID],
) -> tuple[list[Transaction], list[Transaction]]:
    """Load currently linked and matched-and-skipped user payments for a loan."""
    preserved_linked_txs: list[Transaction] = []
    if preserved_linked_ids:
        preserved_linked_txs = list(
            (
                await session.scalars(
                    select(Transaction)
                    .where(
                        Transaction.workspace_id == workspace_id,
                        Transaction.id.in_(preserved_linked_ids),
                    )
                    .order_by(Transaction.date, Transaction.id)
                )
            ).all()
        )
    standalone_rows = list(
        (
            await session.scalars(
                select(Transaction).where(
                    Transaction.account_id == loan_id,
                    Transaction.workspace_id == workspace_id,
                    Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                    Transaction.type == "credit",
                    Transaction.raw_data.is_not(None),
                )
            )
        ).all()
    )
    generated_payment_set = set(generated_payment_ids)
    preserved_linked_set = set(preserved_linked_ids)
    preserved_skipped_ids_set: set[uuid.UUID] = set()
    for row in standalone_rows:
        if not isinstance(row.raw_data, dict):
            continue
        raw_pid = row.raw_data.get(LOAN_MATCHED_PAYMENT_ID_KEY)
        if not isinstance(raw_pid, str):
            continue
        try:
            pid = uuid.UUID(raw_pid)
        except ValueError:
            continue
        if pid not in preserved_linked_set and pid not in generated_payment_set:
            preserved_skipped_ids_set.add(pid)
    preserved_skipped_txs: list[Transaction] = []
    if preserved_skipped_ids_set:
        preserved_skipped_txs = list(
            (
                await session.scalars(
                    select(Transaction)
                    .where(
                        Transaction.workspace_id == workspace_id,
                        Transaction.id.in_(sorted(preserved_skipped_ids_set)),
                    )
                    .order_by(Transaction.date, Transaction.id)
                )
            ).all()
        )
    return preserved_linked_txs, preserved_skipped_txs


async def _resolve_explicit_past_payment_resolutions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    loan: Account,
    resolutions: list[LoanPastPaymentResolution],
    *,
    installments: list[loan_schedule.Installment],
    loan_opening_date: _Date,
    today: _Date,
    preserved_tx_ids: Optional[set[uuid.UUID]] = None,
) -> tuple[dict[int, tuple[Transaction, bool]], set[int], set[int]]:
    """Validate and resolve explicit per-installment link/generate/skip choices.

    Returns `(explicit_matches, explicit_generate_numbers, explicit_skip_only_numbers)`.
    """
    explicit_matches: dict[int, tuple[Transaction, bool]] = {}
    explicit_generate: set[int] = set()
    explicit_skip_only: set[int] = set()
    if not resolutions:
        return explicit_matches, explicit_generate, explicit_skip_only

    installments_by_number = {row.number: row for row in installments}
    preserved_ids = preserved_tx_ids or set()

    tx_ids = sorted(
        {
            row.transaction_id
            for row in resolutions
            if row.transaction_id is not None and row.action in {"link", "skip"}
        }
    )
    tx_by_id: dict[uuid.UUID, Transaction] = {}
    if tx_ids:
        tx_rows = (
            await session.scalars(
                select(Transaction).where(
                    Transaction.workspace_id == workspace_id,
                    Transaction.id.in_(tx_ids),
                )
            )
        ).all()
        tx_by_id = {tx.id: tx for tx in tx_rows}

    link_tx_ids = [
        row.transaction_id
        for row in resolutions
        if row.action == "link" and row.transaction_id is not None
    ]
    allocated_tx_ids: set[uuid.UUID] = set()
    ignored_category_ids: set[uuid.UUID] = set()
    loan_account_ids: set[uuid.UUID] = set()
    if link_tx_ids:
        allocated_tx_ids = set(
            (
                await session.scalars(
                    select(MortgagePaymentAllocation.payment_transaction_id).where(
                        MortgagePaymentAllocation.workspace_id == workspace_id,
                        MortgagePaymentAllocation.payment_transaction_id.in_(link_tx_ids),
                    )
                )
            ).all()
        )
        cat_ids = {
            tx_by_id[tid].category_id
            for tid in link_tx_ids
            if tid in tx_by_id and tx_by_id[tid].category_id is not None
        }
        if cat_ids:
            ignored_category_ids = set(
                (
                    await session.scalars(
                        select(Category.id).where(
                            Category.workspace_id == workspace_id,
                            Category.id.in_(cat_ids),
                            Category.is_ignored.is_(True),
                        )
                    )
                ).all()
            )
        acc_ids = {tx_by_id[tid].account_id for tid in link_tx_ids if tid in tx_by_id}
        if acc_ids:
            loan_account_ids = set(
                (
                    await session.scalars(
                        select(Account.id).where(
                            Account.workspace_id == workspace_id,
                            Account.id.in_(acc_ids),
                            Account.type == "loan",
                        )
                    )
                ).all()
            )

    loan_currency = loan.currency.upper()
    for row in resolutions:
        if row.action == "generate":
            explicit_generate.add(row.number)
            continue
        if row.action == "skip" and row.transaction_id is None:
            explicit_skip_only.add(row.number)
            continue

        assert row.transaction_id is not None
        installment = installments_by_number.get(row.number)
        if installment is None:
            raise ValueError("Selected installment is not in the payment schedule")
        tx = tx_by_id.get(row.transaction_id)
        if tx is None:
            raise ValueError("Selected existing payment was not found")
        days_diff = abs((tx.date - installment.due_date).days)
        same_month = (
            tx.date.year == installment.due_date.year
            and tx.date.month == installment.due_date.month
        )
        date_ok = (
            (days_diff <= _PRESERVED_MATCH_DATE_TOLERANCE_DAYS or same_month)
            if tx.id in preserved_ids
            else days_diff <= _MATCH_DATE_TOLERANCE_DAYS
        )
        if not date_ok:
            raise ValueError("Selected payment date does not match the installment due date")

        if row.action == "skip":
            explicit_matches[row.number] = (tx, False)
            continue
        if (
            tx.type != "debit"
            or tx.account_id in loan_account_ids
            or Decimal(str(tx.amount)).quantize(Decimal("0.01")) <= Decimal("0.00")
            or tx.currency.upper() != loan_currency
            or tx.status != "posted"
            or tx.is_ignored
            or tx.transfer_pair_id is not None
            or tx.has_category_lines
            or (tx.category_id is not None and tx.category_id in ignored_category_ids)
            or tx.id in allocated_tx_ids
            or tx.date <= loan_opening_date
            or tx.date > today
        ):
            raise ValueError("Selected transaction cannot be linked as a mortgage payment")
        explicit_matches[row.number] = (tx, True)
    return explicit_matches, explicit_generate, explicit_skip_only


def _normalized_readjustments_key(
    raw: Optional[list[loan_schedule.Readjustment]],
) -> tuple[tuple[_Date, Decimal], ...]:
    if not raw:
        return ()
    return tuple(
        sorted((r.date, Decimal(str(r.percent)).normalize()) for r in raw)
    )


async def _find_duplicate_loan_by_terms(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    currency: Optional[str],
    loan_original_amount: Optional[Decimal],
    loan_interest_rate: Optional[Decimal],
    loan_rate_period: Optional[str],
    loan_term_months: Optional[int],
    loan_first_payment_date: Optional[_Date],
    loan_amortization: Optional[str],
    loan_readjustments: Optional[list[loan_schedule.Readjustment]],
    exclude_account_id: Optional[uuid.UUID] = None,
) -> Optional[Account]:
    """Return an active loan in `workspace_id` with identical contract terms, if any."""
    if (
        loan_original_amount is None
        or loan_interest_rate is None
        or loan_rate_period is None
        or loan_term_months is None
        or loan_first_payment_date is None
        or loan_amortization is None
    ):
        return None
    stmt = (
        select(Account)
        .where(
            Account.workspace_id == workspace_id,
            Account.type == "loan",
            Account.is_closed.is_(False),
            Account.loan_original_amount.is_not(None),
            Account.loan_interest_rate.is_not(None),
            Account.loan_rate_period == loan_rate_period,
            Account.loan_term_months == loan_term_months,
            Account.loan_first_payment_date == loan_first_payment_date,
            Account.loan_amortization == loan_amortization,
        )
        .order_by(account_shown_name(), Account.id)
    )
    if exclude_account_id is not None:
        stmt = stmt.where(Account.id != exclude_account_id)
    if currency is not None:
        stmt = stmt.where(func.upper(Account.currency) == currency.upper())
    candidates = (await session.scalars(stmt)).all()
    target_amount = Decimal(str(loan_original_amount)).quantize(Decimal("0.01"))
    target_rate = Decimal(str(loan_interest_rate)).normalize()
    target_readjustments = _normalized_readjustments_key(loan_readjustments)
    for candidate in candidates:
        if (
            Decimal(str(candidate.loan_original_amount)).quantize(Decimal("0.01")) == target_amount
            and Decimal(str(candidate.loan_interest_rate)).normalize() == target_rate
            and _normalized_readjustments_key(_loan_readjustments(candidate.loan_readjustments))
            == target_readjustments
        ):
            return candidate
    return None


async def preview_past_loan_payments(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    data: LoanPastPaymentsPreviewRequest,
) -> LoanPastPaymentsPreviewRead:
    """Preview past installments that `_generate_past_loan_payments` would post.

    Also flags installments that already have matching debits (within ±3 days
    and from -0.05 to +20%, or previously linked/skipped when editing an
    existing loan) on the paying account, returning ranked candidates so the
    user can choose per installment whether to link, generate, or skip.
    """
    if data.create_past_payments_account and data.past_payments_account_id is not None:
        raise ValueError("Cannot both select an existing paying account and create a new one")

    paying_account: Optional[Account] = None
    payer_opening_date: Optional[_Date] = None
    existing_loan: Optional[Account] = None
    existing_gen_ids: list[uuid.UUID] = []
    preserved_linked_txs: list[Transaction] = []
    preserved_skipped_txs: list[Transaction] = []
    is_dedicated_payer = False

    if data.account_id is not None:
        existing_loan = await get_account(session, data.account_id, workspace_id)
        if existing_loan is None or existing_loan.type != "loan":
            raise ValueError("Loan account not found")
        alloc_rows = (
            await session.execute(_live_loan_allocations_query(workspace_id, [existing_loan.id]))
        ).all()
        existing_gen_ids = sorted(
            {
                pid
                for _lid, _aid, pid, is_generated, source in alloc_rows
                if is_generated and source == LOAN_GENERATED_PAYMENT_SOURCE
            }
        )
        existing_linked_ids = sorted(
            {
                pid
                for _lid, _aid, pid, is_generated, source in alloc_rows
                if is_generated and source != LOAN_GENERATED_PAYMENT_SOURCE
            }
        )
        preserved_linked_txs, preserved_skipped_txs = await _load_existing_loan_preserved_payments(
            session,
            workspace_id,
            existing_loan.id,
            generated_payment_ids=existing_gen_ids,
            preserved_linked_ids=existing_linked_ids,
        )
        if data.past_payments_account_id is None and existing_gen_ids:
            gen_txs = list(
                (
                    await session.scalars(
                        select(Transaction).where(
                            Transaction.workspace_id == workspace_id,
                            Transaction.id.in_(existing_gen_ids),
                            Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                        )
                    )
                ).all()
            )
            payer_account_ids = {tx.account_id for tx in gen_txs}
            if len(payer_account_ids) == 1:
                paying_account = await get_account(
                    session, next(iter(payer_account_ids)), workspace_id
                )
                if paying_account is not None:
                    is_dedicated_payer, _ = await _detect_dedicated_payer_opening(
                        session, workspace_id, paying_account, existing_loan.id, existing_gen_ids
                    )
                    if not is_dedicated_payer:
                        payer_opening_date = await mortgage_service.opening_balance_date(
                            session, paying_account
                        )
        elif data.past_payments_account_id is None and preserved_linked_txs:
            payer_account_ids = {tx.account_id for tx in preserved_linked_txs}
            if len(payer_account_ids) == 1:
                candidate_payer = await get_account(
                    session, next(iter(payer_account_ids)), workspace_id
                )
                if _is_eligible_payer_account(candidate_payer, existing_loan.currency):
                    paying_account = candidate_payer
                    payer_opening_date = await mortgage_service.opening_balance_date(
                        session, paying_account
                    )

    if data.past_payments_account_id is not None:
        paying_account = await session.scalar(
            select(Account).where(
                Account.id == data.past_payments_account_id,
                Account.workspace_id == workspace_id,
            )
        )
        if paying_account is None:
            raise ValueError("Paying account not found")
        if data.currency and paying_account.currency.upper() != data.currency.upper():
            raise ValueError("Paying account must use the same currency as the loan")
        payer_opening_date = await mortgage_service.opening_balance_date(session, paying_account)

    readjustments = [
        loan_schedule.Readjustment(date=row.date, percent=Decimal(str(row.percent)))
        for row in (data.loan_readjustments or [])
    ]
    schedule = loan_schedule.build_schedule(
        principal=data.loan_original_amount,
        rate_percent=data.loan_interest_rate,
        rate_period=data.loan_rate_period,
        term_months=data.loan_term_months,
        first_payment_date=data.loan_first_payment_date,
        method=data.loan_amortization,
        readjustments=readjustments,
    )
    projected, stop_reason = loan_schedule.project_payments_between_with_reason(
        schedule,
        starting_balance=data.balance,
        balance_date=data.balance_date,
        today=app_today(),
        method=data.loan_amortization,
        rate=loan_schedule.monthly_rate(data.loan_interest_rate, data.loan_rate_period),
    )

    effective_fees = await _resolve_effective_fees(
        session,
        workspace_id,
        existing_loan.id if existing_loan is not None else None,
        data.past_payments_fees,
        existing_gen_ids,
    )
    fees_amount = effective_fees or Decimal("0.00")

    payer_candidates: list[loan_schedule.Installment] = []
    expense_count = 0
    expense_total = Decimal("0.00")
    principal_only_count = 0
    principal_only_total = Decimal("0.00")
    for installment in projected:
        posts_to_payer = data.create_past_payments_account or (
            paying_account is not None
            and (payer_opening_date is None or installment.due_date > payer_opening_date)
        )
        if posts_to_payer:
            if installment.payment <= 0:
                continue
            row_total = installment.payment + fees_amount
            bounded_conversion(row_total, "amount")
            expense_count += 1
            expense_total += row_total
            if paying_account is not None:
                payer_candidates.append(installment)
        else:
            if installment.principal <= 0:
                continue
            bounded_conversion(installment.principal, "amount")
            principal_only_count += 1
            principal_only_total += installment.principal

    if (data.create_past_payments_account or is_dedicated_payer) and expense_total > Decimal("0.00"):
        bounded_conversion(expense_total, "balance")

    matched_payments: list[LoanPastPaymentsMatchedPayment] = []
    matched_total = Decimal("0.00")
    matched_scheduled_total = Decimal("0.00")
    if paying_account is not None and payer_candidates and not is_dedicated_payer:
        today = app_today()
        matches: dict[int, tuple[Transaction, bool]] = {}
        preserved_ids: set[uuid.UUID] = set()
        previous_amounts_by_date: Optional[dict[_Date, Decimal]] = None
        if existing_loan is not None:
            existing_opening_date = await mortgage_service.opening_balance_date(
                session, existing_loan
            )
            previous_amounts_by_date = _projected_loan_payments_by_date(
                existing_loan,
                existing_opening_date,
                Decimal(str(existing_loan.balance)),
                today,
            ) or None
        if existing_loan is not None and (preserved_linked_txs or preserved_skipped_txs):
            matches = await _match_preserved_payer_transactions(
                session,
                workspace_id,
                existing_loan,
                payer_candidates,
                preserved_linked_txs,
                preserved_skipped_txs,
                loan_opening_date=data.balance_date,
                today=today,
                exclude_loan_id=existing_loan.id,
            )
            preserved_ids = {tx.id for tx, _can_link in matches.values()}

        candidates_by_number: dict[int, list[tuple[Transaction, bool]]] = {}
        auto_matches = await _find_matching_payer_transactions(
            session,
            workspace_id,
            paying_account,
            payer_candidates,
            fees=fees_amount,
            loan_opening_date=data.balance_date,
            today=today,
            exclude_tx_ids=preserved_ids or None,
            exclude_loan_id=existing_loan.id if existing_loan is not None else None,
            previous_amounts_by_date=previous_amounts_by_date,
            candidates_out=candidates_by_number,
        )
        for num, match in auto_matches.items():
            if num not in matches:
                matches[num] = match

        for installment in payer_candidates:
            match = matches.get(installment.number)
            if match is None:
                continue
            existing_tx, can_link = match
            real_amount = Decimal(str(existing_tx.amount)).quantize(Decimal("0.01"))
            matched_total += real_amount
            matched_scheduled_total += installment.payment + fees_amount
            currently_linked = existing_tx.id in preserved_ids

            ordered_cands: list[LoanPastPaymentCandidate] = [
                LoanPastPaymentCandidate(
                    transaction_id=existing_tx.id,
                    date=existing_tx.date,
                    amount=float(real_amount),
                    description=existing_tx.description or "",
                    can_link=can_link,
                    currently_linked=currently_linked,
                )
            ]
            seen_cand_ids = {existing_tx.id}
            for cand_tx, cand_linkable in candidates_by_number.get(installment.number, []):
                if cand_tx.id in seen_cand_ids or len(ordered_cands) >= 5:
                    continue
                seen_cand_ids.add(cand_tx.id)
                ordered_cands.append(
                    LoanPastPaymentCandidate(
                        transaction_id=cand_tx.id,
                        date=cand_tx.date,
                        amount=float(Decimal(str(cand_tx.amount)).quantize(Decimal("0.01"))),
                        description=cand_tx.description or "",
                        can_link=cand_linkable,
                        currently_linked=False,
                    )
                )

            matched_payments.append(
                LoanPastPaymentsMatchedPayment(
                    number=installment.number,
                    due_date=installment.due_date,
                    scheduled_amount=float(installment.payment),
                    fees_amount=float(fees_amount),
                    recommended_action="link" if can_link else "skip",
                    candidates=ordered_cands,
                )
            )

    duplicate_loan = await _find_duplicate_loan_by_terms(
        session,
        workspace_id,
        currency=data.currency or (paying_account.currency if paying_account is not None else None),
        loan_original_amount=data.loan_original_amount,
        loan_interest_rate=data.loan_interest_rate,
        loan_rate_period=data.loan_rate_period,
        loan_term_months=data.loan_term_months,
        loan_first_payment_date=data.loan_first_payment_date,
        loan_amortization=data.loan_amortization,
        loan_readjustments=readjustments,
        exclude_account_id=existing_loan.id if existing_loan is not None else None,
    )

    total_count = expense_count + principal_only_count
    effective_reason = (
        stop_reason
        if stop_reason == "payment_below_interest"
        else ("no_due_dates" if total_count == 0 else None)
    )
    return LoanPastPaymentsPreviewRead(
        total_count=total_count,
        expense_count=expense_count,
        expense_total=float(expense_total),
        principal_only_count=principal_only_count,
        principal_only_total=float(principal_only_total),
        matched_count=len(matched_payments),
        matched_total=float(matched_total),
        unmatched_expense_total=float(max(Decimal("0.00"), expense_total - matched_scheduled_total)),
        matched_payments=matched_payments,
        duplicate_loan_detected=duplicate_loan is not None,
        duplicate_loan_name=duplicate_loan.shown_name if duplicate_loan is not None else None,
        stop_reason=effective_reason,
    )


async def create_account(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AccountCreate,
    *,
    language: Optional[str] = None,
) -> Account:
    await _validate_secured_asset(session, workspace_id, data.type, data.secured_asset_id)
    if data.type == "loan" and not data.confirm_duplicate_loan:
        duplicate_loan = await _find_duplicate_loan_by_terms(
            session,
            workspace_id,
            currency=data.currency,
            loan_original_amount=data.loan_original_amount,
            loan_interest_rate=data.loan_interest_rate,
            loan_rate_period=data.loan_rate_period,
            loan_term_months=data.loan_term_months,
            loan_first_payment_date=data.loan_first_payment_date,
            loan_amortization=data.loan_amortization,
            loan_readjustments=[
                loan_schedule.Readjustment(date=row.date, percent=Decimal(str(row.percent)))
                for row in (data.loan_readjustments or [])
            ],
        )
        if duplicate_loan is not None:
            raise DuplicateLoanTermsError(duplicate_loan)
    paying_account, payment_category_id = await _validate_past_payment_targets(
        session, workspace_id, data
    )
    is_cc = data.type == "credit_card"
    account = Account(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        type=data.type,
        balance=data.balance,
        currency=data.currency,
        secured_asset_id=data.secured_asset_id,
        credit_limit=data.credit_limit if is_cc else None,
        statement_close_day=data.statement_close_day if is_cc else None,
        payment_due_day=data.payment_due_day if is_cc else None,
        minimum_payment=data.minimum_payment if is_cc else None,
        card_brand=data.card_brand if is_cc else None,
        card_level=data.card_level if is_cc else None,
        **{
            field: _loan_term_value(field, getattr(data, field)) if data.type == "loan" else None
            for field in LOAN_TERM_FIELDS
        },
    )
    session.add(account)
    await session.flush()  # get account.id without committing

    if data.balance != Decimal("0.00"):
        amount, opening_type = _opening_balance_values(data.type, data.balance)
        opening_date = data.balance_date or app_today()
        opening_tx = Transaction(
            user_id=user_id,
            workspace_id=workspace_id,
            account_id=account.id,
            description="Saldo inicial",
            amount=amount,
            currency=data.currency,
            date=opening_date,
            type=opening_type,
            source="opening_balance",
        )
        apply_effective_date(opening_tx, account)
        session.add(opening_tx)

        if data.type == "loan" and data.generate_past_payments and data.balance > Decimal("0.00"):
            await _generate_past_loan_payments(
                session,
                account,
                user_id,
                opening_date,
                data.balance,
                paying_account=paying_account,
                create_paying_account=data.create_past_payments_account,
                paying_account_name=data.past_payments_account_name,
                category_id=payment_category_id,
                fees=data.past_payments_fees,
                skip_existing_payments=data.skip_existing_past_payments,
                resolutions=data.past_payments_resolutions,
                language=language,
            )

    await session.commit()
    await session.refresh(account)
    return account


async def _generate_past_loan_payments(
    session: AsyncSession,
    account: Account,
    user_id: uuid.UUID,
    opening_date: _Date,
    starting_balance: Decimal,
    *,
    paying_account: Optional[Account] = None,
    create_paying_account: bool = False,
    paying_account_name: Optional[str] = None,
    category_id: Optional[uuid.UUID] = None,
    fees: Optional[Decimal] = None,
    skip_existing_payments: bool = True,
    preserved_linked_payments: Optional[list[Transaction]] = None,
    preserved_skipped_payments: Optional[list[Transaction]] = None,
    previous_amounts_by_date: Optional[dict[_Date, Decimal]] = None,
    resolutions: Optional[list[LoanPastPaymentResolution]] = None,
    language: Optional[str] = None,
) -> None:
    """Post scheduled past installments in (opening_date, today].

    When `paying_account` is given (or `create_paying_account` is True), posts
    each full installment (principal + interest) after the paying account's own
    opening balance date as an expense debit on that account with a linked
    `MortgagePaymentAllocation` and principal repayment on the loan. Installments
    on or before an existing paying account's opening balance date, or when no
    paying account is used, post principal-only credits directly on the loan
    (excluded from P&L).
    """
    today = app_today()
    if opening_date >= today:
        return
    if (
        account.loan_original_amount is None
        or account.loan_interest_rate is None
        or account.loan_rate_period is None
        or account.loan_term_months is None
        or account.loan_first_payment_date is None
        or account.loan_amortization is None
    ):
        return

    schedule = loan_schedule.build_schedule(
        principal=Decimal(str(account.loan_original_amount)),
        rate_percent=Decimal(str(account.loan_interest_rate)),
        rate_period=account.loan_rate_period,
        term_months=account.loan_term_months,
        first_payment_date=account.loan_first_payment_date,
        method=account.loan_amortization,
        readjustments=_loan_readjustments(account.loan_readjustments),
    )
    projected, stop_reason = loan_schedule.project_payments_between_with_reason(
        schedule,
        starting_balance=starting_balance,
        balance_date=opening_date,
        today=today,
        method=account.loan_amortization,
        rate=loan_schedule.monthly_rate(
            Decimal(str(account.loan_interest_rate)), account.loan_rate_period
        ),
    )

    async def _post_readjustment(
        delta: Decimal,
        adj_date: _Date,
        description: str,
    ) -> None:
        if delta == Decimal("0.00"):
            return
        bounded_conversion(abs(delta), "amount")
        grew = delta > 0
        # Keep generated past readjustments out of P&L: they keep the loan's
        # ledger balance aligned with the indexed schedule without double-
        # counting the debt increase alongside full installment expenses.
        adj_tx = Transaction(
            user_id=user_id,
            workspace_id=account.workspace_id,
            account_id=account.id,
            category_id=None,
            description=description,
            amount=abs(delta),
            currency=account.currency,
            date=adj_date,
            type="debit" if grew else "credit",
            status="posted",
            source=LOAN_GENERATED_PAYMENT_SOURCE,
            is_paid=True,
            exclude_from_pnl=True,
        )
        apply_effective_date(adj_tx, account)
        await stamp_primary_amount(session, user_id, adj_tx, allow_fetch=False)
        session.add(adj_tx)

    configured_fees = (
        (fees or Decimal("0.00")).quantize(Decimal("0.01")) if fees else Decimal("0.00")
    )

    payer_opening_date: Optional[_Date] = None
    if projected and paying_account is None and create_paying_account:
        generated_total = sum(
            ((row.payment + configured_fees) for row in projected if row.payment > 0),
            Decimal("0.00"),
        )
        if generated_total > Decimal("0.00"):
            bounded_conversion(generated_total, "balance")
            payer_name = (
                (paying_account_name or "").strip()[:255]
                or loan_payment_text.default_payments_account_name(account.shown_name, language)
            )
            paying_account = Account(
                user_id=user_id,
                workspace_id=account.workspace_id,
                name=payer_name,
                type="checking",
                balance=generated_total,
                currency=account.currency,
            )
            session.add(paying_account)
            await session.flush()
            payer_opening_tx = Transaction(
                user_id=user_id,
                workspace_id=account.workspace_id,
                account_id=paying_account.id,
                description="Saldo inicial",
                amount=generated_total,
                currency=account.currency,
                date=opening_date,
                type="credit",
                source="opening_balance",
                raw_data={LOAN_GENERATED_OPENING_KEY: str(account.id)},
            )
            apply_effective_date(payer_opening_tx, paying_account)
            session.add(payer_opening_tx)
    elif paying_account is not None:
        payer_opening_date = await mortgage_service.opening_balance_date(session, paying_account)

    matched_existing: dict[int, tuple[Transaction, bool]] = {}
    explicit_generate: set[int] = set()
    explicit_skip_only: set[int] = set()
    if paying_account is not None and not create_paying_account:
        payer_candidates = [
            row
            for row in projected
            if row.payment > 0
            and (payer_opening_date is None or row.due_date > payer_opening_date)
        ]
        if payer_candidates:
            claimed_tx_ids: set[uuid.UUID] = set()
            if resolutions:
                preserved_tx_ids = {
                    tx.id
                    for tx in (
                        *(preserved_linked_payments or ()),
                        *(preserved_skipped_payments or ()),
                    )
                }
                (
                    explicit_matches,
                    explicit_generate,
                    explicit_skip_only,
                ) = await _resolve_explicit_past_payment_resolutions(
                    session,
                    account.workspace_id,
                    account,
                    resolutions,
                    installments=payer_candidates,
                    loan_opening_date=opening_date,
                    today=today,
                    preserved_tx_ids=preserved_tx_ids,
                )
                matched_existing.update(explicit_matches)
                claimed_tx_ids.update(tx.id for tx, _can_link in explicit_matches.values())

            handled_numbers = set(matched_existing) | explicit_generate | explicit_skip_only
            remaining_for_preserved = [
                row for row in payer_candidates if row.number not in handled_numbers
            ]
            if remaining_for_preserved and (
                preserved_linked_payments or preserved_skipped_payments
            ):
                preserved_matches = await _match_preserved_payer_transactions(
                    session,
                    account.workspace_id,
                    account,
                    remaining_for_preserved,
                    [tx for tx in (preserved_linked_payments or []) if tx.id not in claimed_tx_ids],
                    [tx for tx in (preserved_skipped_payments or []) if tx.id not in claimed_tx_ids],
                    loan_opening_date=opening_date,
                    today=today,
                )
                matched_existing.update(preserved_matches)
                claimed_tx_ids.update(tx.id for tx, _can_link in preserved_matches.values())
            if skip_existing_payments:
                handled_numbers = set(matched_existing) | explicit_generate | explicit_skip_only
                remaining_candidates = [
                    row for row in payer_candidates if row.number not in handled_numbers
                ]
                if remaining_candidates:
                    auto_matched = await _find_matching_payer_transactions(
                        session,
                        account.workspace_id,
                        paying_account,
                        remaining_candidates,
                        fees=configured_fees,
                        loan_opening_date=opening_date,
                        today=today,
                        exclude_tx_ids=claimed_tx_ids or None,
                        previous_amounts_by_date=previous_amounts_by_date,
                    )
                    matched_existing.update(auto_matched)

    for installment in projected:
        for adj_date, adj_delta in loan_schedule.readjustment_deltas(
            installment.balance_before, installment.readjustments
        ):
            await _post_readjustment(
                adj_delta,
                adj_date,
                loan_payment_text.readjustment_description(installment.number, language),
            )

        match = matched_existing.get(installment.number)
        matched_tx, can_link_matched = match if match is not None else (None, False)
        posts_to_payer = (
            paying_account is not None
            and (payer_opening_date is None or installment.due_date > payer_opening_date)
        )
        if matched_tx is not None and can_link_matched:
            if installment.payment <= 0:
                continue
            principal_amount, interest_amount, matched_fees_amount = _split_payment_for_installment(
                Decimal(str(matched_tx.amount)), installment
            )
            loan_tx_id = None
            if principal_amount > 0:
                principal_tx = await mortgage_service.create_principal_entry(
                    session,
                    account,
                    user_id,
                    matched_tx,
                    principal_amount,
                    allow_fetch=False,
                )
                loan_tx_id = principal_tx.id
            session.add(
                MortgagePaymentAllocation(
                    workspace_id=account.workspace_id,
                    payment_transaction_id=matched_tx.id,
                    loan_account_id=account.id,
                    principal_amount=principal_amount,
                    interest_amount=interest_amount,
                    fees_amount=matched_fees_amount,
                    loan_transaction_id=loan_tx_id,
                    is_generated=True,
                )
            )
        elif (
            matched_tx is None
            and installment.number not in explicit_skip_only
            and posts_to_payer
        ):
            assert paying_account is not None
            if installment.payment <= 0:
                continue
            total_payment = installment.payment + configured_fees
            bounded_conversion(total_payment, "amount")
            bounded_conversion(installment.principal, "amount")
            bounded_conversion(installment.interest, "amount")
            payment_tx = Transaction(
                user_id=user_id,
                workspace_id=account.workspace_id,
                account_id=paying_account.id,
                category_id=category_id,
                description=loan_payment_text.installment_description(
                    account.shown_name, installment.number, language
                ),
                amount=total_payment,
                currency=account.currency,
                date=installment.due_date,
                type="debit",
                status="posted",
                source=LOAN_GENERATED_PAYMENT_SOURCE,
                is_paid=True,
                exclude_from_pnl=False,
            )
            apply_effective_date(payment_tx, paying_account)
            await stamp_primary_amount(session, user_id, payment_tx, allow_fetch=False)
            session.add(payment_tx)
            await session.flush()

            loan_tx_id = None
            if installment.principal > 0:
                principal_tx = await mortgage_service.create_principal_entry(
                    session,
                    account,
                    user_id,
                    payment_tx,
                    installment.principal,
                    allow_fetch=False,
                )
                loan_tx_id = principal_tx.id

            session.add(
                MortgagePaymentAllocation(
                    workspace_id=account.workspace_id,
                    payment_transaction_id=payment_tx.id,
                    loan_account_id=account.id,
                    principal_amount=installment.principal,
                    interest_amount=installment.interest,
                    fees_amount=configured_fees,
                    loan_transaction_id=loan_tx_id,
                    is_generated=True,
                )
            )
        else:
            if installment.principal <= 0:
                continue
            bounded_conversion(installment.principal, "amount")
            tx = Transaction(
                user_id=user_id,
                workspace_id=account.workspace_id,
                account_id=account.id,
                description=loan_payment_text.installment_principal_description(
                    installment.number, language
                ),
                amount=installment.principal,
                currency=account.currency,
                date=installment.due_date,
                type="credit",
                status="posted",
                source=LOAN_GENERATED_PAYMENT_SOURCE,
                is_paid=True,
                exclude_from_pnl=True,
                raw_data=(
                    {LOAN_MATCHED_PAYMENT_ID_KEY: str(matched_tx.id)}
                    if matched_tx is not None
                    else None
                ),
            )
            apply_effective_date(tx, account)
            await stamp_primary_amount(session, user_id, tx, allow_fetch=False)
            session.add(tx)

    # Apply any readjustment already in force by `today` that was not already
    # posted with a projected installment. A payment-below-interest coverage
    # halt leaves debt outstanding, so preserve every effective readjustment
    # after the last projected installment; early payoff (remaining_balance == 0)
    # and hitting the projection cap do not.
    remaining_balance = projected[-1].balance if projected else starting_balance
    if remaining_balance > 0 and stop_reason != "projection_limit":
        after_due_date = (
            (projected[-1].due_date if projected else opening_date)
            if stop_reason == "payment_below_interest"
            else None
        )
        for adj_date, adj_delta in loan_schedule.in_force_readjustments(
            schedule,
            balance=remaining_balance,
            balance_date=opening_date,
            today=today,
            after_due_date=after_due_date,
        ):
            await _post_readjustment(
                adj_delta,
                adj_date,
                loan_payment_text.readjustment_description(None, language),
            )


async def _regenerate_past_loan_payments(
    session: AsyncSession,
    account: Account,
    workspace_id: uuid.UUID,
    *,
    new_opening_date: Optional[_Date],
    previous_amounts_by_date: Optional[dict[_Date, Decimal]] = None,
    fees: Optional[Decimal] = None,
    resolutions: Optional[list[LoanPastPaymentResolution]] = None,
    language: Optional[str] = None,
) -> list[str]:
    """Replace auto-generated past payments for `account` after its terms/balance changed.

    Refuses if any hand-entered (`is_generated=False`) or shared-loan breakdown
    exists, so manual user payments and breakdowns stay untouched. When the
    paying account is a dedicated zero-net-worth checking account created solely
    for this loan's generated payments, keeps its opening balance synced to the
    new generated total.

    Returns attachment storage keys for removed rows so the caller deletes files
    only after `session.commit()` succeeds.
    """
    from app.services.attachment_service import attachment_storage_keys

    if account.type != "loan" or account.connection_id is not None:
        raise ValueError("Only manual loan accounts can regenerate past payments")
    if account.is_closed:
        raise ValueError("Closed loan accounts cannot regenerate past payments")

    alloc_rows = (
        await session.execute(_live_loan_allocations_query(workspace_id, [account.id]))
    ).all()
    if any(not is_generated for _lid, _aid, _pid, is_generated, _source in alloc_rows):
        raise ValueError(
            "Remove this loan's mortgage payment breakdowns before regenerating past payments"
        )
    generated_payment_ids = sorted(
        {
            pid
            for _lid, _aid, pid, is_generated, source in alloc_rows
            if is_generated and source == LOAN_GENERATED_PAYMENT_SOURCE
        }
    )
    linked_generated_ids = sorted(
        {
            pid
            for _lid, _aid, pid, is_generated, source in alloc_rows
            if is_generated and source != LOAN_GENERATED_PAYMENT_SOURCE
        }
    )
    has_standalone_generated = (
        await session.scalar(
            select(Transaction.id)
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.account_id == account.id,
                Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
            )
            .limit(1)
        )
        is not None
    )
    if not generated_payment_ids and not linked_generated_ids and not has_standalone_generated:
        raise ValueError("This loan has no generated past payments to regenerate")

    # Lock all candidate payer transactions in deterministic order before inspecting
    # shared allocations or removing rows.
    resolution_tx_ids = [
        row.transaction_id
        for row in (resolutions or [])
        if row.transaction_id is not None and row.action in {"link", "skip"}
    ]
    all_payment_tx_ids = sorted(
        {pid for _lid, _aid, pid, _gen, _source in alloc_rows} | set(resolution_tx_ids)
    )
    locked_ids: set[uuid.UUID] = set()
    if all_payment_tx_ids:
        locked_ids = set(
            (
                await session.scalars(
                    _lock_payment_transactions_query(workspace_id, all_payment_tx_ids)
                )
            ).all()
        )
    alloc_rows = (
        await session.execute(_live_loan_allocations_query(workspace_id, [account.id]))
    ).all()
    if any(not is_generated for _lid, _aid, _pid, is_generated, _source in alloc_rows):
        raise ValueError(
            "Remove this loan's mortgage payment breakdowns before regenerating past payments"
        )
    generated_payment_ids = sorted(
        {
            pid
            for _lid, _aid, pid, is_generated, source in alloc_rows
            if is_generated and source == LOAN_GENERATED_PAYMENT_SOURCE and pid in locked_ids
        }
    )
    preserved_linked_ids = sorted(
        {
            pid
            for _lid, _aid, pid, is_generated, source in alloc_rows
            if is_generated and source != LOAN_GENERATED_PAYMENT_SOURCE and pid in locked_ids
        }
    )
    has_standalone_generated = (
        await session.scalar(
            select(Transaction.id)
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.account_id == account.id,
                Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
            )
            .limit(1)
        )
        is not None
    )
    if not generated_payment_ids and not preserved_linked_ids and not has_standalone_generated:
        raise ValueError("This loan has no generated past payments to regenerate")

    if generated_payment_ids:
        shared_payment_ids = set(
            (
                await session.scalars(
                    select(MortgagePaymentAllocation.payment_transaction_id).where(
                        MortgagePaymentAllocation.workspace_id == workspace_id,
                        MortgagePaymentAllocation.payment_transaction_id.in_(
                            generated_payment_ids
                        ),
                        MortgagePaymentAllocation.loan_account_id != account.id,
                    )
                )
            ).all()
        )
        if shared_payment_ids:
            raise ValueError(
                "Remove shared mortgage payment breakdowns before regenerating past payments"
            )

    gen_txs: list[Transaction] = []
    if generated_payment_ids:
        gen_txs = list(
            (
                await session.scalars(
                    select(Transaction)
                    .where(
                        Transaction.workspace_id == workspace_id,
                        Transaction.id.in_(generated_payment_ids),
                        Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                    )
                    .order_by(Transaction.date, Transaction.id)
                )
            ).all()
        )
    preserved_linked_txs, preserved_skipped_txs = await _load_existing_loan_preserved_payments(
        session,
        workspace_id,
        account.id,
        generated_payment_ids=generated_payment_ids,
        preserved_linked_ids=preserved_linked_ids,
    )

    paying_account: Optional[Account] = None
    preserved_category_id: Optional[uuid.UUID] = None
    is_dedicated_payer = False
    payer_opening_tx: Optional[Transaction] = None

    if gen_txs:
        payer_account_ids = {tx.account_id for tx in gen_txs}
        if len(payer_account_ids) != 1:
            raise ValueError("Cannot regenerate past payments across multiple paying accounts")
        paying_account = await get_account(session, next(iter(payer_account_ids)), workspace_id)
        if not _is_eligible_payer_account(paying_account, account.currency):
            raise ValueError("Cannot regenerate past payments on this paying account")

        for tx in gen_txs:
            if tx.category_id is not None:
                cat = await session.scalar(
                    select(Category).where(
                        Category.id == tx.category_id,
                        Category.workspace_id == workspace_id,
                        Category.is_ignored.is_(False),
                    )
                )
                if cat is not None:
                    preserved_category_id = cat.id
                    break

        # Detect whether `paying_account` is a dedicated zero-net-worth account
        # auto-created solely for this loan's generated payments.
        is_dedicated_payer, payer_opening_tx = await _detect_dedicated_payer_opening(
            session, workspace_id, paying_account, account.id, generated_payment_ids
        )
    elif preserved_linked_txs:
        payer_account_ids = {tx.account_id for tx in preserved_linked_txs}
        if len(payer_account_ids) == 1:
            candidate_payer = await get_account(
                session, next(iter(payer_account_ids)), workspace_id
            )
            if _is_eligible_payer_account(candidate_payer, account.currency):
                paying_account = candidate_payer

    effective_fees = await _resolve_effective_fees(
        session, workspace_id, account.id, fees, generated_payment_ids
    )

    # Remove all generated allocations, their principal entries on the loan,
    # the loan's standalone generated rows, and the old generated payer debits.
    alloc_ids = [aid for _lid, aid, _pid, _gen, _source in alloc_rows]
    if alloc_ids:
        loan_principal_ids = [
            tx_id
            for tx_id in (
                await session.scalars(
                    select(MortgagePaymentAllocation.loan_transaction_id).where(
                        MortgagePaymentAllocation.id.in_(alloc_ids),
                        MortgagePaymentAllocation.workspace_id == workspace_id,
                    )
                )
            ).all()
            if tx_id is not None
        ]
        await session.execute(
            delete(MortgagePaymentAllocation).where(
                MortgagePaymentAllocation.id.in_(alloc_ids),
                MortgagePaymentAllocation.workspace_id == workspace_id,
            )
        )
        if loan_principal_ids:
            await session.execute(
                delete(Transaction).where(
                    Transaction.id.in_(loan_principal_ids),
                    Transaction.workspace_id == workspace_id,
                    Transaction.source == MORTGAGE_PRINCIPAL_SOURCE,
                )
            )
    await session.execute(
        delete(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.workspace_id == workspace_id,
            Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
        )
    )
    loan_opening_tx = await session.scalar(
        select(Transaction)
        .where(
            Transaction.account_id == account.id,
            Transaction.workspace_id == workspace_id,
            Transaction.source == "opening_balance",
        )
        .order_by(Transaction.date.desc())
        .limit(1)
    )
    if (
        loan_opening_tx is not None
        and isinstance(loan_opening_tx.raw_data, dict)
        and mortgage_service.SUPPRESSED_LOAN_ROWS_KEY in loan_opening_tx.raw_data
    ):
        updated_raw = dict(loan_opening_tx.raw_data)
        updated_raw.pop(mortgage_service.SUPPRESSED_LOAN_ROWS_KEY, None)
        loan_opening_tx.raw_data = updated_raw or None
    pending_storage_keys: list[str] = []
    if generated_payment_ids:
        pending_storage_keys = await attachment_storage_keys(session, generated_payment_ids)
        await session.execute(
            delete(Transaction).where(
                Transaction.id.in_(generated_payment_ids),
                Transaction.workspace_id == workspace_id,
                Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
            )
        )
    await session.flush()

    today = app_today()
    can_generate = (
        account.balance > Decimal("0.00")
        and new_opening_date is not None
        and new_opening_date < today
    )
    if is_dedicated_payer and payer_opening_tx is not None and paying_account is not None:
        if can_generate and new_opening_date is not None:
            # Align the dedicated opening date before regeneration so every new
            # installment in (new_opening_date, today] posts to `paying_account`.
            payer_opening_tx.date = new_opening_date
            apply_effective_date(payer_opening_tx, paying_account)
            await session.flush()
        else:
            await session.delete(payer_opening_tx)
            paying_account.balance = Decimal("0.00")
            await session.flush()

    if can_generate and new_opening_date is not None:
        from app.models.user import User

        owner = await session.get(User, account.user_id)
        owner_language = (
            (owner.preferences or {}).get("language") if owner is not None else None
        )
        await _generate_past_loan_payments(
            session,
            account,
            account.user_id,
            new_opening_date,
            Decimal(str(account.balance)),
            paying_account=paying_account,
            category_id=preserved_category_id,
            fees=effective_fees,
            skip_existing_payments=not is_dedicated_payer,
            preserved_linked_payments=preserved_linked_txs,
            preserved_skipped_payments=preserved_skipped_txs,
            previous_amounts_by_date=previous_amounts_by_date,
            resolutions=resolutions,
            language=owner_language or language,
        )
        await session.flush()

        if is_dedicated_payer and payer_opening_tx is not None and paying_account is not None:
            new_total_result = await session.scalar(
                select(func.coalesce(func.sum(Transaction.amount), 0)).where(
                    Transaction.workspace_id == workspace_id,
                    Transaction.account_id == paying_account.id,
                    Transaction.type == "debit",
                    Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                )
            )
            new_generated_total = quantize_bounded_conversion(
                Decimal(str(new_total_result or 0)), "balance"
            )
            if new_generated_total > Decimal("0.00"):
                payer_opening_tx.amount = new_generated_total
                payer_opening_tx.date = new_opening_date
                apply_effective_date(payer_opening_tx, paying_account)
                paying_account.balance = new_generated_total
            else:
                await session.delete(payer_opening_tx)
                paying_account.balance = Decimal("0.00")
            await session.flush()
    return pending_storage_keys


async def update_account(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AccountUpdate,
    *,
    language: Optional[str] = None,
) -> Optional[Account]:
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None

    old_opening_date = (
        await mortgage_service.opening_balance_date(session, account)
        if account.type == "loan"
        else None
    )
    previous_amounts_by_date = (
        _projected_loan_payments_by_date(
            account,
            old_opening_date,
            Decimal(str(account.balance)),
            app_today(),
        )
        if account.type == "loan"
        else None
    ) or None
    update_data = data.model_dump(exclude_unset=True)
    balance_date = update_data.pop("balance_date", None)
    confirm_duplicate_loan = bool(update_data.pop("confirm_duplicate_loan", False))
    regenerate_past_payments = bool(update_data.pop("regenerate_past_payments", False))
    update_data.pop("past_payments_fees", None)
    update_data.pop("past_payments_resolutions", None)
    new_type = update_data.get("type", account.type)
    if account.type == "loan" and new_type != "loan" and await _has_mortgage_allocations(session, account):
        raise ValueError("Remove this loan's mortgage payment breakdowns before changing its type")
    # Switching a manual account to or from a loan flips what the balance means
    # (money held vs. money owed). That is safe for an account that only has
    # its opening balance; with real history it would silently reinterpret it.
    # A connected account keeps its provider balance and history: the sync
    # renormalizes the balance to the new type on its next run.
    if (
        account.connection_id is None
        and new_type != account.type
        and "loan" in {account.type, new_type}
    ):
        has_history = await session.scalar(
            select(Transaction.id)
            .where(
                Transaction.account_id == account.id,
                Transaction.source != "opening_balance",
            )
            .limit(1)
        )
        if has_history is not None:
            raise ValueError("An account with transactions cannot switch to or from a loan")
    # The property link is dropped when the account stops being a loan, so only
    # a link sent with this edit is checked.
    await _validate_secured_asset(
        session,
        workspace_id,
        new_type,
        update_data.get(
            "secured_asset_id", account.secured_asset_id if new_type == "loan" else None
        ),
    )

    # Check whether this edit newly turns the account into an exact-terms
    # duplicate of another active loan in the workspace (either by changing
    # contract terms or by retyping another account to `loan`). Leaving
    # unchanged terms alone allows renaming or updating the balance of an
    # already-confirmed duplicate loan without re-prompting.
    if new_type == "loan" and not account.is_closed and not confirm_duplicate_loan:
        next_amount = update_data.get("loan_original_amount", account.loan_original_amount)
        next_rate = update_data.get("loan_interest_rate", account.loan_interest_rate)
        next_period = update_data.get("loan_rate_period", account.loan_rate_period)
        next_term = update_data.get("loan_term_months", account.loan_term_months)
        next_first = update_data.get("loan_first_payment_date", account.loan_first_payment_date)
        next_amort = update_data.get("loan_amortization", account.loan_amortization)
        if "loan_readjustments" in update_data:
            raw_adj = update_data["loan_readjustments"]
            next_adj = [
                loan_schedule.Readjustment(date=row["date"], percent=Decimal(str(row["percent"])))
                for row in (raw_adj or [])
            ]
        else:
            next_adj = _loan_readjustments(account.loan_readjustments)
        prev_adj = _loan_readjustments(account.loan_readjustments)
        terms_changed = (
            account.type != "loan"
            or (
                (None if account.loan_original_amount is None else Decimal(str(account.loan_original_amount)).quantize(Decimal("0.01")))
                != (None if next_amount is None else Decimal(str(next_amount)).quantize(Decimal("0.01")))
            )
            or (
                (None if account.loan_interest_rate is None else Decimal(str(account.loan_interest_rate)).normalize())
                != (None if next_rate is None else Decimal(str(next_rate)).normalize())
            )
            or account.loan_rate_period != next_period
            or account.loan_term_months != next_term
            or account.loan_first_payment_date != next_first
            or account.loan_amortization != next_amort
            or _normalized_readjustments_key(prev_adj) != _normalized_readjustments_key(next_adj)
        )
        if terms_changed:
            duplicate_loan = await _find_duplicate_loan_by_terms(
                session,
                workspace_id,
                currency=account.currency,
                loan_original_amount=next_amount,
                loan_interest_rate=next_rate,
                loan_rate_period=next_period,
                loan_term_months=next_term,
                loan_first_payment_date=next_first,
                loan_amortization=next_amort,
                loan_readjustments=next_adj,
                exclude_account_id=account.id,
            )
            if duplicate_loan is not None:
                raise DuplicateLoanTermsError(duplicate_loan)

    # Track whether we need to recompute effective_date for all transactions.
    # Changes to the CC cycle days shift which bill each historical purchase
    # belongs to, so stored effective_dates need to be rebuilt.
    cycle_fields_changed = any(
        k in update_data for k in ("statement_close_day", "payment_due_day")
    )
    old_type = account.type

    # Bank-connected accounts are managed by the sync pipeline. Beyond display
    # name and credit card metadata (limit + cycle days, which providers often
    # don't expose), users may also override the account `type` — providers
    # sometimes misreport it (e.g. Enable Banking labels an mBank savings
    # account as "checking"; issue #271). Sync only writes `type` on initial
    # account creation and never overwrites it afterwards, so the override
    # survives subsequent syncs without a separate field.
    if account.connection_id is not None:
        if regenerate_past_payments:
            raise ValueError("Only manual loan accounts can regenerate past payments")
        # The contract terms describe the agreement with the lender, not
        # anything the provider reports, so a connected loan can carry them
        # and the sync has nothing to say about them.
        editable_fields = {
            "display_name",
            "type",
            "secured_asset_id",
            "credit_limit",
            "statement_close_day",
            "payment_due_day",
            "minimum_payment",
            "card_brand",
            "card_level",
            *LOAN_TERM_FIELDS,
        }
        disallowed = set(update_data.keys()) - editable_fields
        if disallowed:
            raise ValueError("Cannot edit bank-connected accounts")
        old_type = account.type
        new_type = update_data.get("type", account.type)
        cc_fields = editable_fields - {"display_name", "type", "secured_asset_id", *LOAN_TERM_FIELDS}
        cc_update = {k: v for k, v in update_data.items() if k in cc_fields}
        if cc_update and new_type != "credit_card":
            raise ValueError("Credit card fields can only be set on credit card accounts")
        loan_update = {k: v for k, v in update_data.items() if k in LOAN_TERM_FIELDS}
        if loan_update and new_type != "loan":
            raise ValueError("Loan contract terms can only be set on loan accounts")
        for key, value in update_data.items():
            setattr(account, key, _loan_term_value(key, value))
        # SimpleFIN stores a card's balance with the raw provider sign (negative
        # for debt) under type="checking". When the user flips the type across
        # a liability boundary, the downstream display sites start (or stop)
        # applying the positive-for-debt negation, so the stored value must flip
        # too, otherwise the card double-counts. Mirror the ingestion-time
        # normalization (_provider_to_internal_balance) here so the correction
        # is immediate, not deferred to the next sync. Load the provider via
        # session.get (identity-map hit, never a lazy-load that throws).
        #
        # Leaving a loan needs that flip for every provider, so the debt the
        # account showed survives the way back. Entering one does not: the
        # normalization below takes the magnitude, which makes the flip moot.
        if (old_type in LIABILITY_ACCOUNT_TYPES) != (new_type in LIABILITY_ACCOUNT_TYPES):
            conn = (
                await session.get(BankConnection, account.connection_id)
                if account.connection_id is not None
                else None
            )
            if "loan" in (old_type, new_type) or (conn is not None and conn.provider == "simplefin"):
                account.balance = -account.balance
        if new_type == "loan":
            account.balance = _provider_to_internal_balance("", "loan", account.balance)
        # If the override moves the account away from credit_card, drop any
        # stale card metadata so it isn't left half credit-card.
        if new_type != "credit_card":
            account.credit_limit = None
            account.statement_close_day = None
            account.payment_due_day = None
            account.minimum_payment = None
            account.card_brand = None
            account.card_level = None
        if new_type != "loan":
            account.secured_asset_id = None
        if cycle_fields_changed or _card_type_changed(old_type, new_type):
            await _recompute_effective_dates(session, account)
        await session.commit()
        await session.refresh(account)
        return account

    for key, value in update_data.items():
        setattr(account, key, _loan_term_value(key, value))

    if account.type != "credit_card":
        account.credit_limit = None
        account.statement_close_day = None
        account.payment_due_day = None
        account.minimum_payment = None
        account.card_brand = None
        account.card_level = None
    if account.type != "loan":
        account.secured_asset_id = None
        for field in LOAN_TERM_FIELDS:
            setattr(account, field, None)

    opening_balance_type_changed = old_type != account.type and "loan" in {old_type, account.type}
    archived_from_deleted_opening: list[dict] = []
    # When balance changes, sync the opening_balance transaction
    if "balance" in update_data:
        new_balance = update_data["balance"]
        existing_opening = await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.source == "opening_balance",
                func.upper(Transaction.currency) == func.upper(account.currency),
            )
        )
        opening_tx = existing_opening.scalar_one_or_none()

        if new_balance != Decimal("0.00"):
            amount, opening_type = _opening_balance_values(account.type, new_balance)
            if opening_tx:
                opening_changed = (
                    Decimal(str(opening_tx.amount)).quantize(Decimal("0.01"))
                    != Decimal(str(amount)).quantize(Decimal("0.01"))
                    or opening_tx.type != opening_type
                    or (balance_date is not None and opening_tx.date != balance_date)
                )
                opening_tx.amount = amount
                opening_tx.type = opening_type
                if balance_date:
                    opening_tx.date = balance_date
                if opening_changed:
                    _clear_generated_opening_marker(opening_tx)
                apply_effective_date(opening_tx, account)
            else:
                opening_tx = Transaction(
                    user_id=account.user_id,
                    workspace_id=account.workspace_id,
                    account_id=account_id,
                    description="Saldo inicial",
                    amount=amount,
                    currency=account.currency,
                    date=balance_date or app_today(),
                    type=opening_type,
                    source="opening_balance",
                )
                apply_effective_date(opening_tx, account)
                session.add(opening_tx)
        elif opening_tx:
            if isinstance(opening_tx.raw_data, dict):
                archived_from_deleted_opening = list(
                    opening_tx.raw_data.get(mortgage_service.SUPPRESSED_LOAN_ROWS_KEY) or []
                )
            await session.delete(opening_tx)
    elif opening_balance_type_changed or balance_date:
        existing_opening = await session.execute(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.source == "opening_balance",
                func.upper(Transaction.currency) == func.upper(account.currency),
            )
        )
        opening_tx = existing_opening.scalar_one_or_none()
        if opening_tx:
            opening_changed = False
            if opening_balance_type_changed and account.balance != Decimal("0.00"):
                _, new_opening_type = _opening_balance_values(account.type, account.balance)
                if opening_tx.type != new_opening_type:
                    opening_tx.type = new_opening_type
                    opening_changed = True
            if balance_date and opening_tx.date != balance_date:
                opening_tx.date = balance_date
                opening_changed = True
            if opening_changed:
                _clear_generated_opening_marker(opening_tx)
            apply_effective_date(opening_tx, account)

    if cycle_fields_changed or _card_type_changed(old_type, account.type):
        await _recompute_effective_dates(session, account)

    pending_storage_keys: list[str] = []
    if regenerate_past_payments:
        await session.flush()
        new_opening_date = await mortgage_service.opening_balance_date(session, account)
        pending_storage_keys = await _regenerate_past_loan_payments(
            session,
            account,
            workspace_id,
            new_opening_date=new_opening_date,
            previous_amounts_by_date=previous_amounts_by_date,
            fees=data.past_payments_fees,
            resolutions=data.past_payments_resolutions,
            language=language,
        )
    elif account.type == "loan" and ("balance" in update_data or balance_date):
        await session.flush()
        await mortgage_service.resync_principal_entries(
            session,
            account,
            extra_archived_rows=archived_from_deleted_opening or None,
        )

    await session.commit()
    if pending_storage_keys:
        from app.services.attachment_service import delete_storage_files

        await delete_storage_files(pending_storage_keys)
    await session.refresh(account)
    return account


async def _validate_secured_asset(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_type: str,
    asset_id: Optional[uuid.UUID],
) -> None:
    if asset_id is None:
        return
    if account_type != "loan":
        raise ValueError("Only loan accounts can be linked to a property")
    asset = await session.scalar(
        select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    if asset is None or asset.type not in LOAN_COLLATERAL_TYPES:
        raise ValueError("Linked asset must be a property or vehicle in the same workspace")


async def _has_mortgage_allocations(session: AsyncSession, account: Account) -> bool:
    linked = await session.scalar(
        select(MortgagePaymentAllocation.id)
        .join(Transaction, Transaction.id == MortgagePaymentAllocation.payment_transaction_id)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            MortgagePaymentAllocation.loan_account_id == account.id,
            MortgagePaymentAllocation.workspace_id == account.workspace_id,
            Transaction.workspace_id == account.workspace_id,
            Account.workspace_id == account.workspace_id,
        )
        .limit(1)
    )
    return linked is not None


async def _delete_orphaned_mortgage_allocations(
    session: AsyncSession, account: Account, workspace_id: uuid.UUID
) -> None:
    """Drop stale breakdown rows whose payment transaction or paying account is gone."""
    live_payment_tx = (
        select(Transaction.id)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            Transaction.id == MortgagePaymentAllocation.payment_transaction_id,
            Transaction.workspace_id == workspace_id,
            Account.workspace_id == workspace_id,
        )
    )
    await session.execute(
        delete(MortgagePaymentAllocation).where(
            MortgagePaymentAllocation.loan_account_id == account.id,
            MortgagePaymentAllocation.workspace_id == workspace_id,
            ~exists(live_payment_tx),
        )
    )


def _card_type_changed(old_type: str, new_type: str) -> bool:
    """A card's rows are filed on bill due dates and any other account's on
    their own date, so moving in or out of credit_card refiles them (#1386)."""
    return (old_type == "credit_card") != (new_type == "credit_card")


async def _recompute_effective_dates(session: AsyncSession, account: Account) -> None:
    """Recompute effective_date on every transaction in this account.

    Called when an account's CC cycle metadata (statement_close_day,
    payment_due_day) changes, so historical transactions get rebucketed into
    the correct bill. Cheap: a few hundred rows per account at most.

    A row linked to a bank bill keeps that bill's due date, as the sync set
    it: the sync only refiles a row when its `bill_id` changes, so dropping
    it here would leave the row on the cycle-math date for good. Only this
    account's bills count: a row moved here from another card keeps its old
    `bill_id`, and that card's due date says nothing about this one.

    A synced row still on the legacy 1970 date is left alone: the sync
    repairs its date and effective_date together only while both are still
    on the sentinel (`connection_service._merge_sync_metadata`)."""
    result = await session.execute(
        select(Transaction).where(Transaction.account_id == account.id)
    )
    transactions = list(result.scalars())
    bill_ids = {tx.bill_id for tx in transactions if tx.bill_id is not None}
    due_dates: dict[uuid.UUID, _Date] = {}
    if bill_ids:
        rows = await session.execute(
            select(CreditCardBill.id, CreditCardBill.due_date).where(
                CreditCardBill.id.in_(bill_ids),
                CreditCardBill.account_id == account.id,
            )
        )
        due_dates = {bill_id: due_date for bill_id, due_date in rows.all()}
    for tx in transactions:
        if tx.source == "sync" and tx.date.year <= 1970:
            continue
        bill_due_date = due_dates.get(tx.bill_id) if tx.bill_id is not None else None
        apply_effective_date(tx, account, bill_due_date=bill_due_date)


async def sync_opening_balance_for_connected_account(
    session: AsyncSession, account: Account
) -> None:
    """Reconcile the opening_balance transaction so SUM(all txs) = account.balance.

    Providers (Pluggy etc.) typically only return ~1 year of history, so the sum
    of imported transactions rarely equals the account's true current balance.
    This helper computes the missing opening balance and upserts a synthetic
    `source='opening_balance'` transaction that closes the gap. After this runs,
    balance_history and running-balance walks line up with the card balance.

    Call after adding new transactions in a sync (initial or incremental).
    Does not commit; the caller is responsible for the transaction boundary.
    """
    if account.connection_id is None:
        return

    # The provider balance is a snapshot for today. Future-dated transactions
    # are projections and must not change the synthetic opening transaction;
    # otherwise a later-dated row can shift the opening balance even though it
    # is not part of the provider's current balance yet.
    balance_cutoff = app_today()

    # For connected CC accounts the stored balance is positive debt and the UI
    # displays it negated (account_service.serialize_account). The sum of signed
    # transaction amounts on a CC trends negative as debt accrues, so the target
    # we want SUM(signed txs) to hit is -balance. For every other account type
    # the target is simply the stored balance.
    is_liability = account.type in LIABILITY_ACCOUNT_TYPES
    target = -account.balance if is_liability else account.balance

    # Only count a cross-currency row once it has a primary-currency value.
    # The provider balance is the target, so an unconverted foreign row must
    # not be treated as 1:1 and inflate the synthetic opening balance (issue
    # #353).
    signed_amount = signed_amount_expr(account.currency)

    sum_result = await session.execute(
        select(func.coalesce(func.sum(signed_amount), 0)).where(
            Transaction.account_id == account.id,
            # Every row but the opening this call is about to rewrite. An
            # opening in another currency has to be counted here, or the
            # offset below leaves the account short by exactly its amount.
            or_(
                Transaction.source != "opening_balance",
                func.upper(Transaction.currency) != func.upper(account.currency),
            ),
            Transaction.date <= balance_cutoff,
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Transaction.category_id.not_in(
                    select(Category.id).where(Category.is_ignored == True)
                ),
            ),
        )
    )
    tx_sum = Decimal(str(sum_result.scalar() or 0))

    offset = Decimal(str(target)) - tx_sum

    # An account should carry one synthetic opening, but duplicates exist in
    # the wild (#1317). The offset above is computed from the other rows
    # alone, so keep the newest opening and drop the rest: the kept one then
    # takes the whole offset and the balance still reconciles.
    existing = await session.execute(
        select(Transaction)
        .where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
            func.upper(Transaction.currency) == func.upper(account.currency),
        )
        .order_by(Transaction.created_at.desc(), Transaction.id.desc())
    )
    existing_tx, *duplicates = existing.scalars().all() or [None]
    for duplicate in duplicates:
        await session.delete(duplicate)

    # Offsets below one cent are rounding noise; drop any stale opening tx.
    if abs(offset) < Decimal("0.01"):
        if existing_tx:
            await session.delete(existing_tx)
        return

    oldest_result = await session.execute(
        select(func.min(Transaction.date)).where(
            Transaction.account_id == account.id,
            Transaction.source != "opening_balance",
            Transaction.date <= balance_cutoff,
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Transaction.category_id.not_in(
                    select(Category.id).where(Category.is_ignored == True)
                ),
            ),
        )
    )
    oldest_date = oldest_result.scalar()
    opening_date = (oldest_date - timedelta(days=1)) if oldest_date else app_today()

    # Sign convention matches the rest of the codebase: credit = +, debit = -
    # regardless of account type. A positive offset needs a credit to raise the
    # running sum to target; a negative offset needs a debit.
    opening_type = "credit" if offset > 0 else "debit"
    amount = abs(offset).quantize(Decimal("0.01"))

    if existing_tx:
        existing_tx.amount = amount
        existing_tx.type = opening_type
        existing_tx.date = opening_date
        existing_tx.currency = account.currency
        apply_effective_date(existing_tx, account)
    else:
        opening_tx = Transaction(
            user_id=account.user_id,
            workspace_id=account.workspace_id,
            account_id=account.id,
            description="Saldo inicial",
            amount=amount,
            currency=account.currency,
            date=opening_date,
            type=opening_type,
            source="opening_balance",
        )
        apply_effective_date(opening_tx, account)
        session.add(opening_tx)
    await session.flush()


async def _convert_opening_again(session: AsyncSession, account: Account, opening: Transaction) -> None:
    """Redo the conversion of an opening whose amount or date changed.

    Stored rates only, so unlinking never waits on the rates provider; without
    one the FX healer fills it in.
    """
    opening.amount_primary = opening.fx_rate_used = None
    try:
        await stamp_primary_amount(session, account.user_id, opening, allow_fetch=False)
    except MoneyOutOfRange:
        pass  # converts past the column: left unconverted (#1795)
    await session.flush()


async def keep_balance_as_manual(session: AsyncSession, account: Account, balance: Decimal) -> None:
    """Make an account that just became manual show `balance`, the balance it showed while synced.

    A synced account shows its provider's balance; a manual one adds up its
    transactions, leaving out pending ones. The opening-balance transaction
    takes up the difference, so the account reads the same after unlinking.
    Does not commit.
    """
    today = app_today()
    opening = await session.scalar(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.source == "opening_balance",
            func.upper(Transaction.currency) == func.upper(account.currency),
        )
    )
    oldest = await session.scalar(
        select(func.min(Transaction.date)).where(
            Transaction.account_id == account.id, Transaction.source != "opening_balance"
        )
    )
    # Before every other row, but never in the future, where it would not count.
    opening_date = min(oldest - timedelta(days=1), today) if oldest else today
    if opening is not None and (opening.status != "posted" or opening.date > today):
        # The calendar opens the opening for editing. Left pending or in the
        # future, a manual account would not count it.
        opening.status = "posted"
        moved = opening.date > today
        if moved:
            opening.date = opening_date
        apply_effective_date(opening, account)
        await session.flush()
        if moved:
            await _convert_opening_again(session, account, opening)
    summary = await get_account_summary(session, account.id, account.workspace_id)
    if summary is None:
        return
    offset = balance - Decimal(str(summary["current_balance"]))
    if abs(offset) < Decimal("0.01"):
        return
    if opening is None:
        opening = Transaction(
            user_id=account.user_id,
            workspace_id=account.workspace_id,
            account_id=account.id,
            description="Saldo inicial",
            amount=Decimal("0"),
            currency=account.currency,
            date=opening_date,
            type="credit",
            source="opening_balance",
        )
        session.add(opening)
    elif opening.is_ignored or await session.scalar(
        select(Category.is_ignored).where(Category.id == opening.category_id)
    ):
        # An ignored opening is not in the sum above, so it starts from zero and
        # counts again. A second one would break editing the account, which
        # expects a single opening.
        opening.is_ignored = False
        opening.category_id = None
        opening.amount = Decimal("0")
    # Credit is +, debit is -, whatever the account type.
    signed = (opening.amount if opening.type == "credit" else -opening.amount) + offset
    opening.amount = abs(signed).quantize(Decimal("0.01"))
    opening.type = "credit" if signed >= 0 else "debit"
    apply_effective_date(opening, account)
    await _convert_opening_again(session, account, opening)


def _lock_payment_transactions_query(
    workspace_id: uuid.UUID, payment_tx_ids: list[uuid.UUID]
):
    """Lock candidate payer transactions in deterministic order (`FOR UPDATE`).

    Matches `PUT /api/mortgage-payments/{payment_id}`, which locks `Transaction`
    `FOR UPDATE`, so a concurrent breakdown edit or second-loan allocation on a
    payment cannot land between checking `is_generated` / shared allocations
    and removing rows.
    """
    return (
        select(Transaction.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.id.in_(payment_tx_ids),
        )
        .order_by(Transaction.id)
        .with_for_update()
    )


async def _cleanup_generated_loan_allocations(
    session: AsyncSession,
    account: Account,
    workspace_id: uuid.UUID,
    *,
    delete_payments: bool,
) -> None:
    """Detach auto-generated past payment breakdowns (and optionally delete generated payer rows).

    Refuses to remove anything if the loan also has hand-entered
    (`is_generated=False`) mortgage payment breakdowns, so hand-entered
    allocations stay protected. Removes all generated (`is_generated=True`)
    breakdowns — including those linked to the person's own existing payments —
    with undo on or off, while never deleting the person's own payments. When
    `delete_payments` is True, deletes solo `loan_generated` payer rows after
    locking candidate transactions `FOR UPDATE`, and also deletes any dedicated
    zero-net-worth checking account that was auto-created solely for this loan's
    generated payments.
    """
    from app.models.goal import Goal
    from app.models.import_log import ImportLog
    from app.models.recurring_transaction import RecurringTransaction
    from app.services.attachment_service import cleanup_attachment_files

    alloc_rows = (
        await session.execute(
            _live_loan_allocations_query(workspace_id, [account.id])
        )
    ).all()
    if not alloc_rows:
        return
    if any(not is_generated for _lid, _aid, _pid, is_generated, _source in alloc_rows):
        raise ValueError("Remove this loan's mortgage payment breakdowns before deleting it")

    payment_tx_ids = sorted({pid for _lid, _aid, pid, _gen, _source in alloc_rows})
    locked_ids = set(
        (
            await session.scalars(
                _lock_payment_transactions_query(workspace_id, payment_tx_ids)
            )
        ).all()
    )
    # Re-read under the row locks so any breakdown replaced concurrently for
    # this loan or added for another loan is observed before removing rows.
    alloc_rows = (
        await session.execute(
            _live_loan_allocations_query(workspace_id, [account.id])
        )
    ).all()
    if any(not is_generated for _lid, _aid, _pid, is_generated, _source in alloc_rows):
        raise ValueError("Remove this loan's mortgage payment breakdowns before deleting it")

    alloc_ids = [aid for _lid, aid, _pid, _gen, _source in alloc_rows]
    if alloc_ids:
        await session.execute(
            delete(MortgagePaymentAllocation).where(
                MortgagePaymentAllocation.id.in_(alloc_ids),
                MortgagePaymentAllocation.workspace_id == workspace_id,
            )
        )
    generated_payment_ids = sorted(
        {
            pid
            for _lid, _aid, pid, _gen, source in alloc_rows
            if source == LOAN_GENERATED_PAYMENT_SOURCE and pid in locked_ids
        }
    )
    if generated_payment_ids:
        # Keep any payment transaction that is also linked to a different loan.
        shared_payment_ids = set(
            (
                await session.scalars(
                    select(MortgagePaymentAllocation.payment_transaction_id).where(
                        MortgagePaymentAllocation.workspace_id == workspace_id,
                        MortgagePaymentAllocation.payment_transaction_id.in_(
                            generated_payment_ids
                        ),
                        MortgagePaymentAllocation.loan_account_id != account.id,
                    )
                )
            ).all()
        )
        solo_payment_ids = [
            pid for pid in generated_payment_ids if pid not in shared_payment_ids
        ]
        if solo_payment_ids:
            if delete_payments:
                solo_rows = (
                    await session.execute(
                        select(
                            Transaction.id,
                            Transaction.account_id,
                        ).where(
                            Transaction.id.in_(solo_payment_ids),
                            Transaction.workspace_id == workspace_id,
                            Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                        )
                    )
                ).all()
                solo_by_account: dict[uuid.UUID, list[uuid.UUID]] = {}
                for tx_id, payer_acc_id in solo_rows:
                    solo_by_account.setdefault(payer_acc_id, []).append(tx_id)

                dedicated_payers_to_delete: list[Account] = []
                generated_openings_to_delete: list[tuple[uuid.UUID, Account]] = []
                for payer_acc_id, acc_solo_ids in solo_by_account.items():
                    if payer_acc_id == account.id:
                        continue
                    paying_account = await get_account(
                        session, payer_acc_id, workspace_id
                    )
                    if (
                        paying_account is None
                        or paying_account.connection_id is not None
                        or paying_account.type != "checking"
                    ):
                        continue
                    payer_openings = (
                        await session.execute(
                            select(
                                Transaction.id,
                                Transaction.raw_data,
                            ).where(
                                Transaction.workspace_id == workspace_id,
                                Transaction.account_id == paying_account.id,
                                Transaction.source == "opening_balance",
                            )
                        )
                    ).all()
                    if len(payer_openings) != 1:
                        continue
                    opening_tx_id, opening_raw_data = payer_openings[0]
                    is_marked_for_loan = (
                        isinstance(opening_raw_data, dict)
                        and opening_raw_data.get(LOAN_GENERATED_OPENING_KEY)
                        == str(account.id)
                    )
                    if not is_marked_for_loan:
                        continue
                    other_payer_tx_id = await session.scalar(
                        select(Transaction.id)
                        .where(
                            Transaction.workspace_id == workspace_id,
                            Transaction.account_id == paying_account.id,
                            Transaction.source != "opening_balance",
                            Transaction.id.not_in(acc_solo_ids),
                        )
                        .limit(1)
                    )
                    has_refs = (
                        await session.scalar(
                            select(ImportLog.id)
                            .where(ImportLog.account_id == paying_account.id)
                            .limit(1)
                        )
                        is not None
                        or await session.scalar(
                            select(RecurringTransaction.id)
                            .where(
                                RecurringTransaction.account_id == paying_account.id
                            )
                            .limit(1)
                        )
                        is not None
                        or await session.scalar(
                            select(Goal.id)
                            .where(Goal.account_id == paying_account.id)
                            .limit(1)
                        )
                        is not None
                    )
                    if other_payer_tx_id is None and not has_refs:
                        dedicated_payers_to_delete.append(paying_account)
                    else:
                        generated_openings_to_delete.append(
                            (opening_tx_id, paying_account)
                        )

                await cleanup_attachment_files(session, solo_payment_ids)
                await session.execute(
                    delete(Transaction).where(
                        Transaction.id.in_(solo_payment_ids),
                        Transaction.workspace_id == workspace_id,
                        Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                    )
                )

                for opening_tx_id, kept_payer in generated_openings_to_delete:
                    await session.execute(
                        delete(Transaction).where(
                            Transaction.id == opening_tx_id,
                            Transaction.workspace_id == workspace_id,
                            Transaction.source == "opening_balance",
                        )
                    )
                    kept_payer.balance = Decimal("0.00")

                for dedicated_payer in dedicated_payers_to_delete:
                    remaining_tx_ids = list(
                        (
                            await session.scalars(
                                select(Transaction.id).where(
                                    Transaction.account_id == dedicated_payer.id,
                                    Transaction.workspace_id == workspace_id,
                                )
                            )
                        ).all()
                    )
                    if remaining_tx_ids:
                        await cleanup_attachment_files(session, remaining_tx_ids)
                        await session.execute(
                            delete(Transaction).where(
                                Transaction.id.in_(remaining_tx_ids),
                                Transaction.workspace_id == workspace_id,
                            )
                        )
                    await session.delete(dedicated_payer)
            else:
                # The user chose to keep these payments after deleting the loan
                # that generated them. Mark them as regular manual rows so a
                # future loan that skips/links them cannot treat them as its own
                # generated rows and delete them on undo.
                await session.execute(
                    update(Transaction)
                    .where(
                        Transaction.id.in_(solo_payment_ids),
                        Transaction.workspace_id == workspace_id,
                        Transaction.source == LOAN_GENERATED_PAYMENT_SOURCE,
                    )
                    .values(source="manual")
                )
    await session.flush()


async def delete_account(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    undo_generated_payments: bool = False,
) -> bool:
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return False

    # Only allow deleting manual accounts
    if account.connection_id is not None:
        raise ValueError("Cannot delete bank-connected accounts")
    if account.type == "loan":
        await _delete_orphaned_mortgage_allocations(session, account, workspace_id)
        await _cleanup_generated_loan_allocations(
            session, account, workspace_id, delete_payments=undo_generated_payments
        )
    if await _has_mortgage_allocations(session, account):
        raise ValueError("Remove this loan's mortgage payment breakdowns before deleting it")

    # Clean up attachment files for all transactions in this account
    from app.services.attachment_service import cleanup_attachment_files
    from app.models.import_log import ImportLog
    from app.models.recurring_transaction import RecurringTransaction
    from app.models.goal import Goal
    tx_result = await session.execute(
        select(Transaction.id).where(Transaction.account_id == account_id)
    )
    tx_ids = [row[0] for row in tx_result.all()]
    await cleanup_attachment_files(session, tx_ids)

    # Break FK references before deleting the account. In production these are
    # also enforced at the DB level (see migration 039) — this code path makes
    # the behavior explicit and keeps the FK bug from #110 from regressing for
    # any of the dependent tables.
    #
    # Order matters: transactions imported from a file reference import_logs
    # via transactions.import_id. We must null that out *before* deleting the
    # log rows, otherwise the log delete trips transactions_import_id_fkey.
    # The transaction rows themselves cascade-delete via Account.transactions
    # when session.delete(account) flushes below.
    await session.execute(
        update(Transaction)
        .where(Transaction.account_id == account_id)
        .values(import_id=None)
    )
    await session.execute(
        delete(ImportLog).where(ImportLog.account_id == account_id)
    )
    await session.execute(
        delete(RecurringTransaction).where(
            RecurringTransaction.account_id == account_id
        )
    )
    await session.execute(
        update(Goal)
        .where(Goal.account_id == account_id)
        .values(account_id=None)
    )

    await session.delete(account)
    await session.commit()
    return True


async def _get_account_for_reopen(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID,
) -> Optional[Account]:
    """Lock the account's feeds for reopening without waiting for a sync."""
    account = await get_account(session, account_id, workspace_id)
    if account is None:
        return None

    # Sync and link resolution take the connection, link and account locks
    # in that order. Take them before reading the account state again, so an
    # in-flight sync cannot overwrite the history checkpoint reset on reopen.
    # A sync can hold these locks while waiting for the bank; return busy
    # instead of keeping the user's request waiting for that network call.
    links = select(AccountConnectionLink.connection_id).where(
        AccountConnectionLink.workspace_id == workspace_id,
        AccountConnectionLink.account_id == account_id,
    )
    await session.execute(
        select(BankConnection.id)
        .where(
            BankConnection.workspace_id == workspace_id,
            or_(
                BankConnection.id == account.connection_id,
                BankConnection.id.in_(links),
            ),
        )
        .order_by(BankConnection.id)
        .with_for_update(nowait=True)
    )
    await session.execute(
        select(AccountConnectionLink.id)
        .where(
            AccountConnectionLink.workspace_id == workspace_id,
            AccountConnectionLink.account_id == account_id,
        )
        .order_by(AccountConnectionLink.id)
        .with_for_update(nowait=True)
    )
    return await get_account(session, account_id, workspace_id, for_update_nowait=True)


async def close_account(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Account]:
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None
    if account.is_closed:
        raise ValueError("Account is already closed")

    account.is_closed = True
    account.closed_at = datetime.now(timezone.utc)

    # Keep `connection_id` intact for connected accounts so the sync loop in
    # connection_service can find the account by (connection_id, external_id)
    # and honor the `is_closed` skip. Unlinking caused the next sync to treat
    # the provider account as new and create a duplicate active row, while
    # leaving the original entry stranded in "Closed Accounts" with no link
    # back to its connection (issue #90).

    await session.commit()
    await session.refresh(account)
    return account


async def reopen_account(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    confirm_duplicate_loan: bool = False,
) -> Optional[Account]:
    try:
        account = await _get_account_for_reopen(session, account_id, workspace_id)
    except DBAPIError as exc:
        # PostgreSQL lock_not_available (NOWAIT). Other database failures
        # keep their normal error handling.
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        await session.rollback()
        raise AccountConnectionBusyError("The connection is busy; try again in a moment") from exc
    if not account:
        return None
    if not account.is_closed:
        raise ValueError("Account is not closed")
    if account.type == "loan" and not confirm_duplicate_loan:
        duplicate_loan = await _find_duplicate_loan_by_terms(
            session,
            workspace_id,
            currency=account.currency,
            loan_original_amount=account.loan_original_amount,
            loan_interest_rate=account.loan_interest_rate,
            loan_rate_period=account.loan_rate_period,
            loan_term_months=account.loan_term_months,
            loan_first_payment_date=account.loan_first_payment_date,
            loan_amortization=account.loan_amortization,
            loan_readjustments=_loan_readjustments(account.loan_readjustments),
            exclude_account_id=account.id,
        )
        if duplicate_loan is not None:
            raise DuplicateLoanTermsError(duplicate_loan)

    closed_at = account.closed_at
    account.is_closed = False
    account.closed_at = None
    # In particular, migration 168 seeded even closed feeds from the
    # connection's last sync rather than their last transaction fetch.
    # Rewind only a checkpoint newer than the closure. An older or null
    # checkpoint may already represent unfinished history. Keep the known
    # date when possible: some providers' initial history window is shorter
    # than the period the account was closed.
    checkpoint = update(AccountConnectionLink).where(
        AccountConnectionLink.workspace_id == workspace_id,
        AccountConnectionLink.account_id == account_id,
        AccountConnectionLink.status == "active",
        AccountConnectionLink.is_primary_feed.is_(True),
    )
    if closed_at is not None:
        checkpoint = checkpoint.where(AccountConnectionLink.last_synced_at > closed_at)
    await session.execute(checkpoint.values(last_synced_at=closed_at))

    await session.commit()
    await session.refresh(account)
    return account


async def get_account_summary(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID,
    date_from: Optional[_Date] = None, date_to: Optional[_Date] = None,
    bill_id: Optional[uuid.UUID] = None,
    unbilled_only: bool = False,
) -> Optional[dict]:
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None

    today = app_today()
    # Captured before the defaults below fill in None dates, so the
    # bill-based window rule only applies to windows the caller actually
    # sent (issue #563).
    explicit_window = date_from is not None and date_to is not None
    if not date_from:
        date_from = today.replace(day=1)
    if not date_to:
        date_to = today

    # P/L surfaces (the summary totals and the bill's income/expense) still
    # read an unconverted cross-currency row 1:1. That fallback belongs to the
    # reporting rework, not to the balance helpers, so leave it here.
    effective_amount = case(
        (Transaction.currency == account.currency, Transaction.amount),
        else_=func.coalesce(Transaction.amount_account, Transaction.amount),
    )

    # For bank-connected accounts, use the stored balance from the provider
    if account.connection_id:
        current_balance = float(account.balance)
    else:
        # Current balance = SUM(credit amounts) - SUM(debit amounts). Unconverted
        # foreign rows stay out so this matches the history chart (#1263).
        balance_result = await session.execute(
            select(
                func.coalesce(
                    func.sum(signed_amount_expr(account.currency)),
                    0,
                )
            ).where(
                Transaction.account_id == account_id,
                is_not_future(today),
                # Same carve-out as the accounts list: a card's balance is the
                # debt owed and an authorized purchase is already owed. The
                # account is loaded here, so branch in Python rather than SQL.
                *([] if account.type == "credit_card" else [is_confirmed()]),
                Transaction.is_ignored == False,
                or_(
                    Transaction.category_id.is_(None),
                    Transaction.category_id.not_in(
                        select(Category.id).where(Category.is_ignored == True)
                    ),
                ),
            )
        )
        current_balance = float(balance_result.scalar() or 0)

    # Connected liabilities store positive for debt; transaction math already
    # gives a negative balance for manual accounts.
    if account.type in LIABILITY_ACCOUNT_TYPES and account.connection_id:
        current_balance = -current_balance

    # Reporting attribution may be corrected independently of the immutable
    # transaction list while balance reconstruction above stays on bank dates.
    bucket_date = reporting_date_col("cash")

    # Bill-based membership for the plain (cycle-math) window: when the
    # caller sent a window that is exactly one bill cycle of this credit
    # card account, an overridden tx belongs to the bill whose
    # (previous due date, due date] range contains the override, not to the
    # purchase window that contains it (for due-before-close cards a due
    # date sits in the NEXT cycle's window, issue #563).
    # The same rule holds for a cycle without a published bill
    # (`unbilled_only`), so an override counts on one bar only (#806).
    # A published bill (`bill_id`) applies it to its rows without a bill
    # link, so an override set before the bill was published still lands
    # on that bill and on no other bar.
    cycle = None
    if (
        explicit_window
        and account.type == "credit_card"
    ):
        cycle = cc_cycle_bill_due_dates(
            date_from, date_to,
            account.statement_close_day, account.payment_due_day,
        )
    if cycle is not None and bill_id is not None:
        # A published bill's view sends its due-to-due window, which can
        # also read as the purchase cycle of a later bill (close 6 / due 5).
        # The rule only holds when that cycle is this bill's own.
        bill_due = await session.scalar(
            select(CreditCardBill.due_date).where(CreditCardBill.id == bill_id)
        )
        if bill_due != cycle["this"]:
            cycle = None
    if cycle is not None and bill_id is None and unbilled_only:
        latest_due = await session.scalar(
            select(func.max(CreditCardBill.due_date)).where(
                CreditCardBill.account_id == account_id,
                CreditCardBill.due_date < cycle["this"],
            )
        )
        cycle = start_after_published_bill(
            cycle, date_from, account.statement_close_day, latest_due,
        )

    def _membership():
        """Window predicate for these totals: the plain date window, or
        the bill-based rule above when the window is one of this
        account's cycles. The actuals cap (bucket_date <= today) and the
        forecast condition stay on the queries, so a tx in one bill's
        window can still not leak into another bill's totals."""
        if cycle is None or cycle["degenerate"]:
            return and_(bucket_date >= date_from, bucket_date <= date_to)
        override = Transaction.effective_bill_date
        return or_(
            and_(
                override.is_(None),
                bucket_date >= date_from,
                bucket_date <= date_to,
            ),
            # (previous due date, this due date]: each override date maps
            # to exactly one bill.
            and_(override > cycle["prev"], override <= cycle["this"]),
        )

    # A selected bill places the rows no bill is linked to by the cycle they
    # were made in (see `in_bill_window`), not by purchase date up to the
    # due date (internal QA task 801).
    # When the window is one of this card's cycles (see `cycle` above), it
    # already is the purchase window of the bill it closes into.
    purchase_window = None
    if bill_id is not None and explicit_window and account.type == "credit_card":
        if cycle is not None and not cycle["degenerate"]:
            purchase_window = (date_from, date_to)
        else:
            purchase_window = bill_purchase_window(
                date_from, date_to, account.statement_close_day,
            )

    def _bill_membership():
        """Window predicate for a selected bill's rows without a bill link:
        `in_bill_window`, except that on one of this card's cycles an
        override joins the bill whose due date it names, as in
        `_membership` (#806)."""
        placed = in_bill_window(
            bucket_date, date_from, date_to, purchase_window, active_due_subq,
        )
        if cycle is None or cycle["degenerate"]:
            return placed
        override = Transaction.effective_bill_date
        return or_(
            and_(override.is_(None), placed),
            and_(override > cycle["prev"], override <= cycle["this"]),
        )

    def _before_window():
        """Rows that belong to an earlier cycle than this one, under the
        same rule as `_membership`: without a cycle, anything bucketed
        before the window; with one, rows without an override bucketed
        before the window plus overrides on or before the previous bill's
        due date. Keeps older debt and this cycle's rows disjoint, so a
        charge moved onto the previous bill counts as older debt. With a
        selected bill, an unlinked purchase without an override is older
        debt when it is filed on an earlier bill (`filed_on_a_bill`, by its
        effective date) or, when it is filed on none, when it was made
        before this bill's cycle; payments into the card stay on the bill
        window, as in `in_bill_window`."""
        if purchase_window is not None:
            by_bill_window = or_(
                Transaction.bill_id.is_not(None),
                Transaction.effective_bill_date.is_not(None),
                is_card_repayment(),
            )
            filed = filed_on_a_bill()
            earlier = or_(
                and_(by_bill_window, bucket_date < date_from),
                and_(
                    not_(by_bill_window),
                    or_(
                        and_(filed, Transaction.effective_date < date_from),
                        and_(not_(filed), bucket_date < purchase_window[0]),
                    ),
                ),
            )
            if cycle is None or cycle["degenerate"]:
                return earlier
            override = Transaction.effective_bill_date
            return or_(
                and_(override.is_(None), earlier), override <= cycle["prev"],
            )
        if cycle is None or cycle["degenerate"]:
            return bucket_date < date_from
        override = Transaction.effective_bill_date
        return or_(
            and_(override.is_(None), bucket_date < date_from),
            override <= cycle["prev"],
        )

    # Bill-driven filter (issue #92): when the caller passes bill_id, include
    #   (a) txs linked to this bill via Pluggy's billId mapping, AND
    #   (b) txs with NO bill_id (manual entries, OFX/CSV imports, recurring
    #       fills) whose bucketing date is in the cycle window — without (b)
    #       we'd drop user-added compensations for missing provider txs.
    # Without bill_id (cycle-math or non-CC), apply the date window straight.
    from sqlalchemy import and_ as _and, not_ as _not  # local: only for scope
    # Resolve the active bill's due_date once so the pending-exclusion can
    # trust our cycle-math pre-classification (see get_transactions).
    active_due_subq = (
        select(CreditCardBill.due_date)
        .where(CreditCardBill.id == bill_id)
        .scalar_subquery()
    ) if bill_id is not None else None

    def _scope(query):
        if bill_id is not None:
            unlinked_in_window = _and(
                Transaction.bill_id.is_(None),
                # Defer sync-pending txs only when their effective_date does
                # NOT match this bill — i.e., cycle math placed them in a
                # different bill. If effective_date matches, the tx is
                # pre-classified to this bill and we include it (the
                # in-progress case abdalanervoso reported empty).
                #
                # Manual override (effective_bill_date) bypasses the
                # exclusion entirely — the user explicitly hand-corrected
                # the bucketing, so the totals must reflect that even if
                # the override doesn't snap to a real bill due_date and
                # bill_id stays null (issue #162). Mirrors the same
                # carve-out in get_transactions.
                _not(_and(
                    Transaction.source == "sync",
                    Transaction.status == "pending",
                    Transaction.effective_bill_date.is_(None),
                    Transaction.effective_date != active_due_subq,
                )),
                _bill_membership(),
            )
            return query.where(or_(Transaction.bill_id == bill_id, unlinked_in_window))
        # Cycle-math fallback. Opt-in `unbilled_only` excludes already-billed
        # txs so an in-progress cycle's bar/total doesn't double-count past-
        # bill txs whose date falls in the window (see get_transactions).
        if unbilled_only and cycle is not None and not cycle["degenerate"]:
            # Bill-based membership, mirroring get_transactions: an
            # override counts on the one unbilled bar whose due date it
            # names (#806). Only the cycle still open today also takes
            # overrides past its own bill (issue #162), since no bar exists
            # for those yet; a closed cycle awaiting its bill has later
            # bars, and catching there counted the row twice.
            in_cycle = _membership()
            if date_to >= today:
                in_cycle = or_(
                    in_cycle, Transaction.effective_bill_date > cycle["this"],
                )
            return query.where(Transaction.bill_id.is_(None), in_cycle)
        if unbilled_only:
            # Forward-pointing override catch (issue #162): mirror
            # get_transactions so the in-progress cycle's totals include
            # txs whose manual override points past the cycle window.
            # Without this the tx list and totals diverge — the tx shows
            # in the list (after the catch in get_transactions) but its
            # amount drops out of the strip pill / summary card.
            future_override = _and(
                Transaction.effective_bill_date.is_not(None),
                Transaction.effective_bill_date > date_to,
            )
            return query.where(
                Transaction.bill_id.is_(None),
                or_(
                    _and(bucket_date >= date_from, bucket_date <= date_to),
                    future_override,
                ),
            )
        # Plain cycle-math window: bill-based membership when the window is
        # one of this credit card account's cycles (issue #563), plain date
        # window otherwise (non-CC accounts, wider ranges, degenerate
        # close/due pairs).
        return query.where(_membership())

    # Which exclusions these totals answer to. A credit card's four summary
    # numbers are all bill-side — they describe what the bank put on the
    # statement, so they keep purchases in `treat_as_transfer` categories
    # that the reporting filter drops. Every other account type keeps the
    # reporting view. See `counts_on_bill` for why the bill cannot simply
    # reuse `counts_as_pnl`.
    #
    # The reporting view reads a split transaction part by part, so a part in
    # a transfer-like category drops out alone; the bill reads whole rows.
    if account.type == "credit_card":
        summary_filter = counts_on_bill()
        summary_amount = effective_amount

        def summary_select(column):
            return select(column)
    else:
        summary_filter = counts_as_pnl(line_category_id())
        summary_amount = case(
            (Transaction.currency == account.currency, line_amount()),
            else_=line_account_or_amount(),
        )

        def summary_select(column):
            return with_category_lines(select(column).select_from(Transaction))

    # Intermediate payments into the card (the credit leg of a paired
    # transfer) reduce the bill total, but only by what is left after
    # they settle the debt that was already outstanding when the window
    # opened. Banks apply repayments oldest first: paying last cycle's
    # bill inside this window must not read as this cycle's charges
    # disappearing, while anything paid beyond that older debt can only
    # settle this cycle's charges, so the bank bills the net (issue #668).
    prior_debt = 0.0
    carried_credit = 0.0
    paid_now = 0.0
    paid_later = 0.0
    if account.type == "credit_card":
        prior_result = await session.execute(
            select(func.coalesce(func.sum(
                signed_amount_expr(account.currency)
            ), 0)).where(
                Transaction.account_id == account_id,
                _before_window(),
                # Rows linked to the selected bill belong to it whatever
                # their date (see `_scope`), so they are not older debt.
                *([] if bill_id is None else [or_(
                    Transaction.bill_id.is_(None), Transaction.bill_id != bill_id,
                )]),
                Transaction.is_ignored == False,
                or_(
                    Transaction.category_id.is_(None),
                    Transaction.category_id.not_in(
                        select(Category.id).where(Category.is_ignored == True)
                    ),
                ),
            )
        )
        prior_balance = float(prior_result.scalar() or 0)
        prior_debt = max(0.0, -prior_balance)
        # What earlier cycles left in the card's favour (a refund or a payment
        # beyond what was owed). Only a credit carries over: older debt is
        # paid on its own bill. The account page subtracts it from the bill
        # total of a card without bills from the bank, so the bill matches
        # the card's balance (#2345).
        carried_credit = max(0.0, prior_balance)
        paired_payment = and_(
            counts_on_bill(net_payments=True),
            is_paired_card_payment(),
            Transaction.source != "opening_balance",
        )
        paid_now_result = await session.execute(
            _scope(select(func.coalesce(func.sum(func.abs(effective_amount)), 0)).where(
                Transaction.account_id == account_id,
                bucket_date <= today,
                Transaction.status == "posted",
                paired_payment,
            ))
        )
        paid_now = float(paid_now_result.scalar() or 0)
        paid_later_result = await session.execute(
            _scope(select(func.coalesce(func.sum(func.abs(effective_amount)), 0)).where(
                Transaction.account_id == account_id,
                or_(Transaction.status == "pending", bucket_date > today),
                paired_payment,
            ))
        )
        paid_later = float(paid_later_result.scalar() or 0)
    # What the posted payments leave over after the older debt, and what
    # the pending/future ones add on top of that.
    netted_now = max(0.0, paid_now - prior_debt)
    netted_total = max(0.0, paid_now + paid_later - prior_debt)

    # Income = SUM of credit transactions in window (excluding opening_balance
    # and paired transfers).
    income_result = await session.execute(
        _scope(summary_select(func.coalesce(func.sum(summary_amount), 0)).where(
            Transaction.account_id == account_id,
            Transaction.type == "credit",
            Transaction.source != "opening_balance",
            bucket_date <= today,
            Transaction.status == "posted",
            summary_filter,
        ))
    )
    monthly_income = float(income_result.scalar())

    # Expenses = SUM of debit transactions in window (same exclusions).
    # For credit-card accounts, NET refund credits against debits so the
    # cycle's "Total da fatura" matches the bank's bill (refunds reduce
    # the invoice amount). Paired transfers are dropped by `transfer_pair_id`
    # and netted separately below (see `netted_now`); unpaired card payments
    # are dropped by `counts_on_bill`, on the bank's word or by its credit-side
    # `treat_as_transfer` exclusion (see its docstring for why that's
    # asymmetric with the debit side).
    if account.type == "credit_card":
        signed_for_bill = case(
            (Transaction.type == "credit", -func.abs(effective_amount)),
            else_=func.abs(effective_amount),
        )
        expenses_result = await session.execute(
            _scope(summary_select(func.coalesce(func.sum(signed_for_bill), 0)).where(
                Transaction.account_id == account_id,
                Transaction.source != "opening_balance",
                bucket_date <= today,
                Transaction.status == "posted",
                summary_filter,
            ))
        )
    else:
        expenses_result = await session.execute(
            _scope(summary_select(func.coalesce(func.sum(func.abs(summary_amount)), 0)).where(
                Transaction.account_id == account_id,
                Transaction.type == "debit",
                # A loan's debt, or an overdraft, opens the account as a debit.
                Transaction.source != "opening_balance",
                bucket_date <= today,
                Transaction.status == "posted",
                summary_filter,
            ))
        )
    monthly_expenses = float(expenses_result.scalar()) - netted_now

    # Forecast values use the same cycle/date scope as the actual totals, but
    # include every pending row and every row bucketed after today. The current
    # balance remains posted-only (or the provider number for connected
    # accounts); these fields are the payable/forecast view consumed by the
    # account-detail bill card.
    forecast_condition = or_(
        Transaction.status == "pending",
        bucket_date > today,
    )
    forecast_income_result = await session.execute(
        _scope(summary_select(func.coalesce(func.sum(summary_amount), 0)).where(
            Transaction.account_id == account_id,
            Transaction.type == "credit",
            Transaction.source != "opening_balance",
            forecast_condition,
            summary_filter,
        ))
    )
    forecast_income = float(forecast_income_result.scalar() or 0)

    if account.type == "credit_card":
        forecast_expense_result = await session.execute(
            _scope(summary_select(func.coalesce(func.sum(signed_for_bill), 0)).where(
                Transaction.account_id == account_id,
                Transaction.source != "opening_balance",
                forecast_condition,
                summary_filter,
            ))
        )
    else:
        forecast_expense_result = await session.execute(
            _scope(summary_select(func.coalesce(func.sum(func.abs(summary_amount)), 0)).where(
                Transaction.account_id == account_id,
                Transaction.type == "debit",
                Transaction.source != "opening_balance",
                forecast_condition,
                summary_filter,
            ))
        )
    forecast_expenses = float(forecast_expense_result.scalar() or 0) - (
        netted_total - netted_now
    )

    opening_balance = (
        await get_period_opening_balance(session, account, date_from)
        if account.type != "credit_card"
        else 0.0
    )

    return {
        "account_id": account_id,
        "current_balance": current_balance,
        "opening_balance": opening_balance,
        "monthly_income": monthly_income,
        "monthly_expenses": monthly_expenses,
        "projected_income": monthly_income + forecast_income,
        "projected_expenses": monthly_expenses + forecast_expenses,
        "carried_credit": carried_credit,
    }


def _held_row():
    """The row half of `_held_installment_clause`, for queries already narrowed
    to one account that `_holds_future_installments` names."""
    return and_(
        Transaction.source == "sync",
        Transaction.installment_purchase_date.is_not(None),
    )


async def _held_installment_effects(
    session: AsyncSession, account: Account, primary_currency: str,
) -> list[tuple[_Date, Decimal, Decimal]]:
    """Each installment a connected card's provider balance holds, as (the day
    it became debt, its signed effect in the account's currency, the same in
    the primary currency), so the account page's walk moves it on the day the
    calendar and the snapshots do (#904) instead of on its billing date.

    Ignored rows move nothing, as in `_running_balance_delta`.
    """
    today = app_today()
    rows = await session.execute(
        select(
            Transaction.date,
            Transaction.installment_purchase_date,
            Transaction.installment_number,
            _running_balance_delta(account.currency),
            _running_balance_delta_primary(primary_currency),
        )
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.account_id == account.id,
            Transaction.workspace_id == account.workspace_id,
            _held_installment_clause(),
        )
    )
    return [
        (
            _installment_purchased_on(row_date, purchase_date, number, today),
            Decimal(str(delta or 0)),
            Decimal(str(delta_primary or 0)),
        )
        for row_date, purchase_date, number, delta, delta_primary in rows.all()
    ]


async def get_period_opening_balance(
    session: AsyncSession, account: Account, date_from: _Date,
) -> float:
    """Projected balance of a non-credit-card account at (date_from - 1 day).

    It seeds the account-detail running-balance walk, so it includes pending
    rows and future-dated rows that occur before the visible window. The
    opening row itself is included when it falls inside the window and applied
    by the same walk as every other transaction. Shared by the summary, the
    list's `running_balance` and the running-balance series so all three start
    from the same number (#1202).
    """
    today = app_today()
    # A foreign row counts only once amount_primary was stamped, so the seed of
    # the running-balance walk agrees with the rows the walk applies (#1263).
    signed_amount = signed_amount_expr(account.currency)
    ob_base_filters = [
        Transaction.account_id == account.id,
        Transaction.is_ignored == False,
        or_(
            Transaction.category_id.is_(None),
            Transaction.category_id.not_in(
                select(Category.id).where(Category.is_ignored == True)
            ),
        ),
    ]
    if account.connection_id:
        # Connected current balance is the provider snapshot. Reconstruct
        # the balance before the visible window from that snapshot and all
        # settled/pending rows in the visible historical portion. This
        # preserves the provider number even when it includes pending rows.
        # A recurring placeholder is left out of that unwinding: we
        # generated it ourselves so it was never in the snapshot, and
        # removing it here would cancel it out when the walk re-applies it.
        # A card that holds its installments from their purchase (#2280)
        # unwinds them by purchase day instead, as the walk applies them.
        holds = _holds_future_installments(account)
        if holds:
            ob_base_filters.append(not_(_held_row()))
        period_filters = [
            *ob_base_filters,
            Transaction.date >= date_from,
            Transaction.date <= today,
        ]
        posted_result = await session.execute(
            select(func.coalesce(func.sum(signed_amount), 0)).where(
                *period_filters, Transaction.status == "posted",
            )
        )
        pending_result = await session.execute(
            select(func.coalesce(func.sum(signed_amount), 0)).where(
                *period_filters,
                Transaction.status == "pending",
                is_inside_provider_snapshot(),
            )
        )
        # The snapshot stores a liability's debt positive, while the walk this
        # seeds is signed like every other balance on screen. Only a loan
        # reaches this: a connected card returns 0.0 above.
        snapshot = float(account.balance)
        if account.type in LIABILITY_ACCOUNT_TYPES:
            snapshot = -snapshot
        opening_balance = snapshot - float(posted_result.scalar() or 0)
        opening_balance -= float(pending_result.scalar() or 0)
        if holds:
            opening_balance -= float(sum(
                amount
                for purchased, amount, _ in await _held_installment_effects(
                    session, account, account.currency,
                )
                if purchased >= date_from
            ))

        if date_from > today:
            before_window_result = await session.execute(
                select(func.coalesce(func.sum(signed_amount), 0)).where(
                    *ob_base_filters,
                    Transaction.date > today,
                    Transaction.date < date_from,
                    Transaction.status.in_(("posted", "pending")),
                )
            )
            opening_balance += float(before_window_result.scalar() or 0)
        return opening_balance

    manual_result = await session.execute(
        select(func.coalesce(func.sum(signed_amount), 0)).where(
            *ob_base_filters,
            Transaction.date < date_from,
            Transaction.status.in_(("posted", "pending")),
        )
    )
    return float(manual_result.scalar() or 0)


async def _account_balance_at(
    session: AsyncSession, account_id: uuid.UUID, cutoff: _Date,
    account_currency: str = "",
    *,
    include_pending: bool = False,
) -> float:
    """Get balance for a single account at a specific date.
    Excludes ignored transactions from the balance calculation.

    ``include_pending`` keeps authorized rows in the sum. A credit card's
    current balance counts them (``counts_in_current_balance``), so its
    history must too, or its last point disagrees with the accounts list.
    """
    status_filter = [] if include_pending else [Transaction.status == "posted"]
    result = await session.execute(
        select(func.coalesce(func.sum(signed_amount_expr(account_currency)), 0))
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id == account_id,
            Transaction.date <= min(cutoff, app_today()),
            *status_filter,
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
    )
    return float(result.scalar() or 0)


async def get_account_closing_balance(
    session: AsyncSession, account: Account, on: _Date,
) -> tuple[_Date, float]:
    """The account's balance at the end of ``on``, and the day it is for.

    A day after today resolves to today, where the result equals the summary's
    `current_balance`: the same rows count, and a connected account is worked
    back from the provider's snapshot rather than summed from its rows.
    """
    on = min(on, app_today())
    if account.connection_id:
        return on, await get_period_opening_balance(session, account, on + timedelta(days=1))
    return on, await _account_balance_at(
        session, account.id, on, account.currency,
        include_pending=account.type == "credit_card",
    )


async def _account_daily_balance_series(
    session: AsyncSession, account_id: uuid.UUID,
    date_from: _Date, date_to: _Date,
    account_currency: str = "",
    *,
    include_pending: bool = False,
) -> list[dict]:
    """Build daily balance series for [date_from, date_to] inclusive.
    Excludes ignored transactions from balance calculations.

    ``include_pending`` is for credit cards, whose current balance keeps
    authorized purchases: the series then ends on the same number the
    accounts list reports.
    """
    # Get balance at end of day before range start
    start_balance = await _account_balance_at(
        session, account_id, date_from - timedelta(days=1), account_currency,
        include_pending=include_pending,
    )

    # Get daily deltas within range: group by actual date
    # Exclude ignored transactions from daily deltas
    status_filter = [] if include_pending else [Transaction.status == "posted"]
    result = await session.execute(
        select(
            Transaction.date,
            func.sum(signed_amount_expr(account_currency)),
        )
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id == account_id,
            Transaction.date >= date_from,
            Transaction.date <= date_to,
            Transaction.date <= app_today(),
            *status_filter,
            Transaction.is_ignored == False,
            or_(
                Transaction.category_id.is_(None),
                Category.is_ignored == False,
            ),
        )
        .group_by(Transaction.date)
    )
    deltas = {row[0]: float(row[1] or 0) for row in result.all()}

    # Build daily series
    series = []
    balance = start_balance
    current = date_from
    while current <= date_to:
        balance += deltas.get(current, 0)
        series.append({"date": current.isoformat(), "balance": round(balance, 2)})
        current += timedelta(days=1)

    return series


async def get_account_balance_history(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID,
    date_from: Optional[_Date] = None, date_to: Optional[_Date] = None,
) -> Optional[list[dict]]:
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None

    today = app_today()
    if not date_from:
        date_from = today.replace(day=1)
    if not date_to:
        date_to = today

    sign = -1.0 if (account.type in LIABILITY_ACCOUNT_TYPES and account.connection_id) else 1.0

    series = await _account_daily_balance_series(
        session, account_id, date_from, date_to, account.currency,
        # A manual card's current balance counts authorized purchases, so the
        # last point of its history has to match the accounts list. A
        # connected card's list balance is the provider snapshot, which never
        # saw our recurring placeholders, so its history stays posted-only.
        include_pending=account.type == "credit_card" and not account.connection_id,
    )

    if sign != 1.0:
        for point in series:
            point["balance"] = round(point["balance"] * sign, 2)

    return series


def _running_balance_delta(account_currency: str):
    """A row's effect on the account-detail running balance (#1202).

    Shared by the transaction list and the daily series so a row moves both by
    the same amount. Ignored rows, by flag or by category, stay listed but move
    nothing, as in `get_period_opening_balance`. Status and date are not
    looked at: the walk is a projection, so pending and future-dated rows count.
    """
    return case((is_not_ignored(), signed_amount_expr(account_currency)), else_=0)


def _running_balance_delta_primary(primary_currency: str):
    """`_running_balance_delta` in the user's primary currency.

    A foreign row with no FX stamp moves nothing rather than being counted
    1:1, the same call the account page made when it walked the rows itself.
    """
    amount = case(
        (Transaction.amount_primary.is_not(None), Transaction.amount_primary),
        (Transaction.currency == primary_currency, Transaction.amount),
        else_=0,
    )
    signed = case((Transaction.type == "credit", amount), else_=-amount)
    return case((is_not_ignored(), signed), else_=0)


async def _running_balance_seed(
    session: AsyncSession, account: Account, date_from: _Date, primary_currency: str,
) -> tuple[Decimal, Optional[Decimal]]:
    """Opening balance, and its primary-currency value when the account is in
    another currency, converted like the summary's `opening_balance_primary`:
    with a real rate only, and left unset without one (#1165)."""
    opening = Decimal(str(await get_period_opening_balance(session, account, date_from)))
    if account.currency == primary_currency:
        return opening, None
    rate = await _resolve_rate(session, account.currency, primary_currency)
    if rate is None:
        return opening, None
    return opening, (opening * rate).quantize(Decimal("0.01"))


async def get_running_balances(
    session: AsyncSession, account: Account,
    date_from: _Date, row_ids: list[uuid.UUID], primary_currency: str,
) -> dict[uuid.UUID, tuple[float, Optional[float]]]:
    """Ledger balance right after each requested row, regardless of placement.

    Reporting dates decide which rows the list displays, not which movements
    affect their balances. Seed before the earliest requested bank date, then
    walk every ledger row in bank-date/created-at/id order, including rows
    moved outside the reporting window. Pagination cannot change the result.
    """
    if not row_ids:
        return {}
    bounds = await session.execute(
        select(func.min(Transaction.date), func.max(Transaction.date)).where(
            Transaction.account_id == account.id,
            Transaction.workspace_id == account.workspace_id,
            Transaction.id.in_(row_ids),
        )
    )
    earliest, latest = bounds.one()
    if earliest is None:
        return {}
    ledger_start = min(date_from, earliest)
    opening, opening_primary = await _running_balance_seed(
        session, account, ledger_start, primary_currency,
    )
    # A card that holds its installments from their purchase moves each one
    # on that day, the way the calendar and the snapshots do (#904): the row
    # itself moves nothing on its billing date.
    held: list[tuple[_Date, Decimal, Decimal]] = []
    delta = _running_balance_delta(account.currency)
    delta_primary = _running_balance_delta_primary(primary_currency)
    if _holds_future_installments(account):
        held = [
            effect
            for effect in await _held_installment_effects(session, account, primary_currency)
            if effect[0] >= ledger_start
        ]
        delta = case((_held_row(), 0), else_=delta)
        delta_primary = case((_held_row(), 0), else_=delta_primary)
    order_by = (Transaction.date.asc(), Transaction.created_at.asc(), Transaction.id.asc())
    columns = [
        Transaction.id,
        Transaction.date,
        func.sum(delta).over(order_by=order_by, rows=(None, 0)).label("walk"),
    ]
    if opening_primary is not None:
        columns.append(
            func.sum(delta_primary)
            .over(order_by=order_by, rows=(None, 0))
            .label("walk_primary")
        )
    walk = select(*columns).where(
        Transaction.account_id == account.id,
        Transaction.workspace_id == account.workspace_id,
        Transaction.date >= ledger_start,
        Transaction.date <= latest,
    ).subquery()
    result = await session.execute(select(walk).where(walk.c.id.in_(row_ids)))

    balances: dict[uuid.UUID, tuple[float, Optional[float]]] = {}
    for row in result.mappings():
        bought = [(amount, primary) for day, amount, primary in held if day <= row["date"]]
        balance = float(
            opening + Decimal(str(row["walk"] or 0)) + sum((a for a, _ in bought), Decimal(0))
        )
        balance_primary = (
            float(
                opening_primary
                + Decimal(str(row["walk_primary"] or 0))
                + sum((p for _, p in bought), Decimal(0))
            )
            if opening_primary is not None
            else None
        )
        balances[row["id"]] = (balance, balance_primary)
    return balances


async def get_account_running_balance(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID,
    primary_currency: str, date_from: _Date, date_to: _Date,
) -> Optional[list[dict]]:
    """End-of-day balance for every day in [date_from, date_to] (#1202).

    Balance movement always follows the bank date. A reporting-date override
    changes period attribution and list placement, but cannot move money in the
    account ledger. Pending and future-dated rows count because this is the
    account page's projected balance.
    """
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None
    # A card's page walks its bill cycle client-side; its balance is the debt.
    if account.type == "credit_card":
        raise ValueError("Running balance is not available for credit card accounts")

    opening, opening_primary = await _running_balance_seed(
        session, account, date_from, primary_currency,
    )
    date_col = Transaction.date
    result = await session.execute(
        select(
            date_col,
            func.sum(_running_balance_delta(account.currency)),
            func.sum(_running_balance_delta_primary(primary_currency)),
        )
        .where(
            Transaction.account_id == account.id,
            Transaction.workspace_id == workspace_id,
            date_col >= date_from,
            date_col <= date_to,
        )
        .group_by(date_col)
    )
    deltas = {
        day: (Decimal(str(delta or 0)), Decimal(str(delta_primary or 0)))
        for day, delta, delta_primary in result.all()
    }

    series = []
    balance, balance_primary = opening, opening_primary
    current = date_from
    while current <= date_to:
        delta, delta_primary = deltas.get(current, (Decimal(0), Decimal(0)))
        balance += delta
        if balance_primary is not None:
            balance_primary += delta_primary
        series.append({
            "date": current,
            "balance": float(balance),
            "balance_primary": float(balance_primary) if balance_primary is not None else None,
        })
        current += timedelta(days=1)
    return series


async def get_loan_schedule(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[dict]:
    """The loan's contract schedule next to what its ledger says is owed.

    None when the account does not exist in this workspace or is not a loan.
    """
    account = await get_account_with_balances(session, account_id, workspace_id)
    if not account or account["type"] != "loan":
        return None
    current_debt = max(Decimal("0"), -Decimal(str(account["current_balance"])))
    payload: dict = {
        "account_id": account["id"],
        "currency": account["currency"],
        "current_debt": float(current_debt),
        "configured": False,
    }
    required = (
        "loan_original_amount",
        "loan_interest_rate",
        "loan_rate_period",
        "loan_term_months",
        "loan_first_payment_date",
        "loan_amortization",
    )
    missing = [field for field in required if account.get(field) is None]
    if missing:
        payload["missing"] = missing
        return payload

    method = account["loan_amortization"]
    schedule = loan_schedule.build_schedule(
        principal=Decimal(str(account["loan_original_amount"])),
        rate_percent=Decimal(str(account["loan_interest_rate"])),
        rate_period=account["loan_rate_period"],
        term_months=account["loan_term_months"],
        first_payment_date=account["loan_first_payment_date"],
        method=method,
        readjustments=[
            loan_schedule.Readjustment(date=row["date"], percent=Decimal(str(row["percent"])))
            for row in account.get("loan_readjustments") or []
        ],
    )
    summary = loan_schedule.summarize(
        schedule,
        actual_balance=current_debt,
        today=app_today(),
        method=method,
        rate=loan_schedule.monthly_rate(
            Decimal(str(account["loan_interest_rate"])), account["loan_rate_period"]
        ),
    )

    def installment(row: loan_schedule.Installment) -> dict:
        return {
            "number": row.number,
            "due_date": row.due_date,
            "payment": float(row.payment),
            "interest": float(row.interest),
            "principal": float(row.principal),
            "balance": float(row.balance),
            "readjusted_by": float(row.readjusted_by) if row.readjusted_by is not None else None,
        }

    payload.update(
        configured=True,
        monthly_payment=float((summary.next_payment or schedule[0]).payment),
        payments_due=summary.payments_due,
        remaining_payments=summary.remaining_payments,
        next_payment=installment(summary.next_payment) if summary.next_payment else None,
        projected_remaining_payments=summary.projected_remaining_payments,
        projected_remaining_interest=(
            float(summary.projected_remaining_interest)
            if summary.projected_remaining_interest is not None
            else None
        ),
        projected_next_payment=(
            installment(summary.projected_next_payment) if summary.projected_next_payment else None
        ),
        scheduled_balance=float(summary.scheduled_balance),
        ahead_by=float(summary.ahead_by),
        total_interest=float(summary.total_interest),
        total_paid=float(summary.total_paid),
        payoff_date=summary.payoff_date,
        projected_payoff_date=summary.projected_payoff_date,
        paid_off=summary.paid_off,
        installments=[installment(row) for row in schedule],
        projected_installments=[installment(row) for row in summary.projected_installments],
    )
    return payload


async def _record_balance_difference(
    session: AsyncSession,
    account: Account,
    user_id: uuid.UUID,
    difference: Decimal,
    *,
    workspace_id: uuid.UUID,
    on: _Date,
    description: str,
    category_id: Optional[uuid.UUID] = None,
    exclude_from_pnl: bool,
) -> Transaction:
    """Add the transaction that moves the balance by `difference`. Does not commit."""
    transaction = Transaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=account.id,
        category_id=category_id,
        description=description,
        amount=abs(difference),
        currency=account.currency,
        date=on,
        type="credit" if difference > 0 else "debit",
        source="manual",
        status="posted",
        exclude_from_pnl=exclude_from_pnl,
    )
    apply_effective_date(transaction, account)
    session.add(transaction)
    await session.flush()
    await stamp_primary_amount(session, user_id, transaction)
    return transaction


async def adjust_loan_balance(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: LoanBalanceUpdate,
) -> Optional[dict]:
    """Record the gap between the lender's balance and the ledger's.

    Indexed or renegotiated contracts move in ways the schedule cannot
    compute, so the lender's statement wins: the difference becomes one
    ordinary transaction on the loan. A debt that grew is a cost of the loan
    (indexation, interest, fees) and counts as an expense. A debt that fell
    without a recorded payment is most often a payment missing from the
    ledger, so it moves the balance but stays out of income.

    None when the account does not exist in this workspace or is not a loan.
    """
    account = await get_account(session, account_id, workspace_id)
    if not account or account.type != "loan":
        return None
    if data.date > app_today():
        raise ValueError("The statement date cannot be in the future")

    owed = -Decimal(str(await _account_balance_at(session, account.id, data.date, account.currency)))
    difference = (data.balance - owed).quantize(Decimal("0.01"))
    transaction = None
    if difference != 0:
        bounded_conversion(difference, "amount")
        grew = difference > 0
        category_id = data.category_id if grew else None
        if category_id is not None:
            found = await session.execute(
                select(Category.id).where(Category.id == category_id, Category.workspace_id == workspace_id)
            )
            if found.scalar_one_or_none() is None:
                raise ValueError("Category not found")
        transaction = await _record_balance_difference(
            session,
            account,
            user_id,
            # A debt that grew lowers the loan's balance.
            -difference,
            workspace_id=workspace_id,
            on=data.date,
            description=data.description,
            category_id=category_id,
            exclude_from_pnl=not grew,
        )
        await session.commit()

    refreshed = await get_account_with_balances(session, account.id, workspace_id)
    assert refreshed is not None
    return {
        "adjustment": float(difference),
        "current_debt": float(max(Decimal("0"), -Decimal(str(refreshed["current_balance"])))),
        "transaction_id": transaction.id if transaction else None,
    }


async def adjust_account_balance(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AccountBalanceUpdate,
) -> Optional[dict]:
    """Record the gap between a manual account's real balance and the ledger's.

    The difference becomes one ordinary transaction dated today. The balance
    sent is absolute, so a page that is out of date still lands on it.

    None when the account does not exist in this workspace.
    """
    account = await get_account(session, account_id, workspace_id)
    if not account:
        return None
    # Held until the commit: a second request waits, then reads a balance that
    # already includes this adjustment and records nothing.
    await session.refresh(account, with_for_update=True)
    if account.connection_id:
        raise ValueError("The balance of a connected account comes from the bank")
    if account.type == "loan":
        raise ValueError("Use the loan balance adjustment for a loan")
    if account.is_closed:
        raise ValueError("A closed account cannot be adjusted")
    target = data.balance
    if account.type == "credit_card":
        if target < 0:
            raise ValueError("The amount owed on a card cannot be negative")
        target = -target

    today = app_today()
    _, balance = await get_account_closing_balance(session, account, today)
    difference = (target - Decimal(str(balance))).quantize(Decimal("0.01"))
    transaction = None
    with rates_in_callers_transaction():
        if difference != 0:
            bounded_money(abs(difference))
            transaction = await _record_balance_difference(
                session,
                account,
                user_id,
                difference,
                workspace_id=workspace_id,
                on=today,
                description=data.description,
                exclude_from_pnl=data.exclude_from_pnl,
            )
            # Money that already moved, like an opening balance: nothing to pay.
            transaction.is_paid = True
        await session.commit()

    refreshed = await get_account_with_balances(session, account.id, workspace_id)
    assert refreshed is not None
    return {
        "adjustment": float(difference),
        "current_balance": float(refreshed["current_balance"]),
        "transaction_id": transaction.id if transaction else None,
    }
