"""Payouts a holding made (dividends, interest on equity, coupons), and their
links to the credits that brought them in (issue #2457, ADR 0094).

A payout is entered on the holding, or made by linking a credit from the
transactions list to one or more holdings. Linking never changes the credit:
cash reports go on reading it by its category, and asset reports read the
payout, so nothing is counted twice.

What a credit links is capped by its amount, once per holding, and only to
holdings of the workspace the credit is in: a payout lives in the asset's
workspace, and a link across workspaces would let one remove another's
income when the credit is deleted.

A linked payout keeps no date of its own: it is paid on its credit's date,
read through the credit (`paid_on`, `paid_on_value`), so nothing has to
follow the credit when an edit, a sync or "posted today" moves it. The
payout's amounts are its own recorded figures in its own currency; the
credit supplies the part of it (`cash_amount`), the date and whether the
money is in (`received_by`).

Writers lock the row they write before reading it: `update` and
`delete_income` reselect the payout FOR UPDATE, `replace_links` locks the
credit (the route does), the payouts it keeps, and holds the holdings with
FOR KEY SHARE so a holding cannot be deleted under a new link.
"""

import hashlib
import uuid
from datetime import date as _date
from decimal import ROUND_DOWN, Decimal
from typing import Any, Iterable, Optional, Sequence, cast

from sqlalchemy import Select, and_, delete, exists, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.app_clock import app_today
from app.core.money import (
    MoneyOutOfRange,
    as_stored_amount,
    bounded_conversion,
    quantize_bounded_conversion,
)
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.category import Category
from app.models.transaction import Transaction
from app.schemas.asset_income import (
    AssetIncomeCreate,
    AssetIncomeLinkInput,
    AssetIncomeLinkRead,
    AssetIncomeList,
    AssetIncomeRead,
    AssetIncomeUpdate,
    CashBasis,
    CreditsLinked,
    IncomeType,
    TransactionAssetLink,
    TransactionAssetLinksRead,
)
from app.services import fx_rate_service, reimbursement_service
from app.services.bookkeeping_sources import BOOKKEEPING_SOURCES
from app.services.loan_schedule import add_months
# Whole-cent shares, the way split lines are resized.
from app.services._query_filters import is_confirmed, is_not_future, is_not_ignored

_ZERO = Decimal("0")

# Payout types left out of received income: a return of capital gives back
# part of what was paid for the holding, it is not income on it.
NOT_INCOME_TYPES = ("return_of_capital",)


class IncomeLinkError(ValueError):
    """A link or a payout that would break one of the rules above.

    Carries a stable `code` (all start with `asset_income_`) the frontend
    translates, and the values its sentence needs. A ValueError, so a route
    that only knows ValueError still answers with the English message.
    """

    def __init__(self, code: str, message: str, **values: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.values = values

    def detail(self, with_values: bool = True) -> dict[str, Any]:
        """`with_values=False` for a caller that may not read the holdings:
        the refusal and its code stay, the payout figures go."""
        if not with_values:
            return {"code": self.code, "message": self.message}
        return {"code": self.code, "message": self.message, **self.values}


# ---------------------------------------------------------------------------
# Reading through the credit
# ---------------------------------------------------------------------------

# The credit behind a payout, joined under its own name so a query over
# `transactions` can join it too.
CREDIT = aliased(Transaction, name="credit")


def with_credit(stmt):
    """Outer join a statement over `asset_incomes` to each payout's credit,
    in the payout's own workspace."""
    return stmt.outerjoin(
        CREDIT,
        and_(
            CREDIT.id == AssetIncome.cash_transaction_id,
            CREDIT.workspace_id == AssetIncome.workspace_id,
        ),
    )


def paid_on():
    """SQL: the payment date, the credit's for a linked payout. Needs
    `with_credit`."""
    return func.coalesce(AssetIncome.date, CREDIT.date)


def paid_on_value(income: AssetIncome, credit: Optional[Transaction]) -> _date:
    """Python twin of `paid_on` for a loaded row and its credit."""
    if income.date is not None:
        return income.date
    if credit is None or credit.id != income.cash_transaction_id:
        raise RuntimeError(f"Payout {income.id} is linked but was read without its credit")
    return credit.date


def _credit_is(*conditions):
    """SQL: the payout's credit meets the conditions, which name `transactions`."""
    return (
        select(Transaction.id)
        .where(
            Transaction.id == AssetIncome.cash_transaction_id,
            Transaction.workspace_id == AssetIncome.workspace_id,
            *conditions,
        )
        .correlate(AssetIncome)
        .exists()
    )


def received_by(as_of: _date):
    """SQL: the payout's money is in by `as_of`.

    One entered on the holding once its date is reached (today or
    earlier); a linked one once its credit is posted, dated by `as_of` and
    not ignored. A pending credit can be linked, and counts once the bank
    posts it.
    """
    credit_in = _credit_is(is_confirmed(), is_not_future(as_of), is_not_ignored())
    return or_(
        and_(AssetIncome.cash_transaction_id.is_(None), AssetIncome.date <= as_of),
        and_(AssetIncome.cash_transaction_id.is_not(None), credit_in),
    )


def left_on():
    """SQL: the day the payout left the holding's price, its ex-date, or the
    payment date when none is recorded. Needs `with_credit`."""
    return func.coalesce(AssetIncome.ex_date, paid_on())


def counts_in_return(as_of: _date):
    """SQL: the payout counts in its holding's return by `as_of` (ADR 0100).

    From its ex-date on, received or not: the price has dropped by it
    already. Without an ex-date, once it is received. Never through an
    ignored credit. Needs `with_credit`.
    """
    return and_(
        left_on() <= as_of,
        or_(
            received_by(as_of),
            and_(
                AssetIncome.ex_date.is_not(None),
                or_(AssetIncome.cash_transaction_id.is_(None), _credit_is(is_not_ignored())),
            ),
        ),
    )


async def payout_figures(
    session: AsyncSession, workspace_id: uuid.UUID, assets: Sequence[Asset]
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """Per holding with payouts, before tax and in the holding's currency:
    everything its return counts, a return of capital included, and the
    income received in the last twelve months. One query for all of them.

    A payout recorded in another currency converts at the stored rate of the
    day it left the price, and is left out when there is none, never added 1:1.
    """
    if not assets:
        return {}
    today = app_today()
    year_ago = add_months(today, -12)
    currencies = {asset.id: asset.currency for asset in assets}
    rows = (
        await session.execute(
            with_credit(
                select(
                    AssetIncome, paid_on(), left_on(), counts_in_return(today), received_by(today)
                )
            ).where(
                AssetIncome.workspace_id == workspace_id,
                AssetIncome.asset_id.in_(currencies),
            )
        )
    ).all()
    book = fx_rate_service.DatedRateBook(session, allow_fetch=False)
    figures: dict[uuid.UUID, tuple[Decimal, Decimal]] = {}
    for income, paid, left, counted, received in rows:
        gross = await book.convert_or_none(
            _gross(income), income.currency, currencies[income.asset_id], left
        )
        if gross is None:
            continue
        total, last_year = figures.get(income.asset_id, (_ZERO, _ZERO))
        if counted:
            total += gross
        if received and income.income_type not in NOT_INCOME_TYPES and paid > year_ago:
            last_year += gross
        figures[income.asset_id] = (total, last_year)
    return figures


def _rows():
    """Payouts with their holding, their credit and whether they are received."""
    return with_credit(
        select(AssetIncome, Asset, CREDIT, received_by(app_today()).label("received")).join(
            Asset, Asset.id == AssetIncome.asset_id
        )
    )


def _gross(income: AssetIncome) -> Decimal:
    return Decimal(str(income.amount))


def _tax(income: AssetIncome) -> Decimal:
    return Decimal(str(income.tax_withheld or 0))


def _net(income: AssetIncome) -> Decimal:
    return _gross(income) - _tax(income)


def _recorded_part(income: AssetIncome) -> Decimal:
    """A linked payout's part in its own currency: the side its basis fixes."""
    return _gross(income) if income.cash_basis == "gross" else _net(income)


def _magnitude(tx: Transaction) -> Decimal:
    """The credit's size as its column stores it: a provider can send more
    decimals than the column keeps, and the parts are funded from what is
    stored."""
    return abs(as_stored_amount(Decimal(str(tx.amount or 0))))


def _bounded_gross(gross: Decimal) -> Decimal:
    """A gross worked out here (net plus tax), refused past the money column."""
    try:
        return bounded_conversion(gross, "amount")
    except MoneyOutOfRange as e:
        raise IncomeLinkError("asset_income_gross_too_large", str(e)) from e


def tax_for_rate(part: Decimal, percent: Decimal, basis: CashBasis = "net") -> Decimal:
    """The tax a flat withholding rate (15 for 15%) takes from a payout whose
    `part` is the net (gross = net ÷ (1 − rate)) or the gross."""
    base = 100 - percent if basis == "net" else Decimal(100)
    return as_stored_amount(part * percent / base)


def _tax_below_gross(tax: Decimal, gross: Decimal) -> None:
    if tax >= gross:
        raise IncomeLinkError(
            "asset_income_tax_not_below_gross", "The tax withheld must be less than the gross amount"
        )


def _read(income: AssetIncome, credit: Optional[Transaction], received: bool) -> AssetIncomeRead:
    return AssetIncomeRead(
        id=income.id,
        asset_id=income.asset_id,
        income_type=cast(IncomeType, income.income_type),
        amount=_gross(income),
        tax_withheld=_tax(income),
        net_amount=_net(income),
        currency=income.currency,
        date=paid_on_value(income, credit),
        ex_date=income.ex_date,
        notes=income.notes,
        is_received=bool(received),
        cash_basis=cast(CashBasis, income.cash_basis or "net"),
        cash_transaction_id=income.cash_transaction_id,
        cash_amount=Decimal(str(income.cash_amount)) if income.cash_amount is not None else None,
        cash_currency=credit.currency if credit is not None else None,
        cash_description=credit.description if credit is not None else None,
    )


async def _read_one(session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID) -> AssetIncomeRead:
    row = (
        await session.execute(
            _rows().where(AssetIncome.id == income_id, AssetIncome.workspace_id == workspace_id)
        )
    ).first()
    if row is None:
        raise LookupError("Income not found")
    income, _asset_row, credit, received = row
    return _read(income, credit, received)


async def _asset(
    session: AsyncSession, workspace_id: uuid.UUID, asset_id: uuid.UUID, *, hold: bool = False
) -> Asset:
    """The holding; with `hold`, under FOR KEY SHARE, which blocks only its
    deletion until the commit, so a payout is never added to a holding being
    deleted."""
    stmt = select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    if hold:
        stmt = stmt.with_for_update(read=True, key_share=True)
    asset = await session.scalar(stmt)
    if asset is None:
        raise LookupError("Asset not found")
    return asset


async def _lock_income(
    session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID
) -> AssetIncome:
    """The payout as stored now, locked until the commit.

    Read under the lock rather than read and then locked: a relink of its
    credit landing in between would otherwise be overwritten with what this
    request read before it. LookupError when it is gone (unlinked, deleted).
    """
    row = (
        await session.execute(
            select(AssetIncome, Asset)
            .join(Asset, Asset.id == AssetIncome.asset_id)
            .where(AssetIncome.id == income_id, AssetIncome.workspace_id == workspace_id)
            .with_for_update(of=AssetIncome)
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        raise LookupError("Income not found")
    return row[0]


# ---------------------------------------------------------------------------
# From the holding
# ---------------------------------------------------------------------------


async def list_for_asset(
    session: AsyncSession, workspace_id: uuid.UUID, asset_id: uuid.UUID
) -> AssetIncomeList:
    """A holding's payouts, newest first, and what it has received."""
    asset = await _asset(session, workspace_id, asset_id)
    rows = await session.execute(
        _rows()
        .where(AssetIncome.asset_id == asset.id, AssetIncome.workspace_id == workspace_id)
        .order_by(paid_on().desc(), AssetIncome.created_at.desc(), AssetIncome.id.desc())
    )
    loaded = rows.all()
    items = [_read(income, credit, received) for income, _a, credit, received in loaded]
    # Summed from the rows just read, so the totals and the list come from one
    # snapshot. Received income leaves out a return of capital, and a payout
    # recorded before the holding's currency changed rather than adding it up
    # in the wrong currency.
    counted = [
        income
        for income, _a, _credit, received in loaded
        if received and income.income_type not in NOT_INCOME_TYPES and income.currency == asset.currency
    ]
    received_gross: Optional[Decimal] = None
    received_net: Optional[Decimal] = None
    if counted:
        received_gross = sum((_gross(i) for i in counted), _ZERO)
        received_net = received_gross - sum((_tax(i) for i in counted), _ZERO)
    return AssetIncomeList(
        asset_id=asset.id,
        currency=asset.currency,
        received_gross=received_gross,
        received_net=received_net,
        items=items,
    )


def _typed_in(typed: Optional[str], currency: str) -> None:
    """Refuse figures typed in `typed` for a payout recorded in `currency`:
    a sync changed the holding's currency while the form was open."""
    if typed is not None and typed.upper() != currency.upper():
        raise IncomeLinkError(
            "asset_income_currency_changed",
            f"The payout is now recorded in {currency}: review its amounts",
            currency=currency,
        )


async def create(
    session: AsyncSession, workspace_id: uuid.UUID, asset_id: uuid.UUID, data: AssetIncomeCreate
) -> AssetIncomeRead:
    asset = await _asset(session, workspace_id, asset_id, hold=True)
    _typed_in(data.currency, asset.currency)
    _tax_below_gross(data.tax_withheld, data.amount)
    income = AssetIncome(
        workspace_id=workspace_id,
        asset_id=asset.id,
        income_type=data.income_type,
        currency=asset.currency,
        amount=data.amount,
        tax_withheld=data.tax_withheld,
        date=data.date,
        ex_date=data.ex_date,
        notes=data.notes,
    )
    session.add(income)
    await session.flush()
    return await _read_one(session, workspace_id, income.id)


async def update(
    session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID, data: AssetIncomeUpdate
) -> AssetIncomeRead:
    income = await _lock_income(session, workspace_id, income_id)
    changes = data.model_dump(exclude_unset=True)
    for required in ("income_type", "amount", "tax_withheld", "date"):
        if required in changes and changes[required] is None:
            raise IncomeLinkError(
                "asset_income_field_empty", f"{required} cannot be empty", field=required
            )

    if income.cash_transaction_id is not None:
        # The credit says when it was paid and what part of it this is; the
        # tax moves the side the basis leaves free.
        credit = await session.scalar(
            select(Transaction).where(
                Transaction.id == income.cash_transaction_id,
                Transaction.workspace_id == income.workspace_id,
            )
        )
        if "amount" in changes and Decimal(str(changes["amount"])) != Decimal(str(income.amount)):
            raise IncomeLinkError(
                "asset_income_linked_amount", "Change what this payout brought in from its transaction"
            )
        if "date" in changes and changes["date"] != paid_on_value(income, credit):
            raise IncomeLinkError(
                "asset_income_linked_date", "Change the date of this payout from its transaction"
            )
        if "tax_withheld" in changes:
            tax = changes["tax_withheld"]
            if income.cash_basis == "gross":
                _tax_below_gross(tax, _gross(income))
            else:
                income.amount = _bounded_gross(_net(income) + tax)
            income.tax_withheld = tax
    else:
        if "amount" in changes:
            income.amount = changes["amount"]
        if "tax_withheld" in changes:
            income.tax_withheld = changes["tax_withheld"]
        if "date" in changes:
            income.date = changes["date"]
        _tax_below_gross(Decimal(str(income.tax_withheld)), Decimal(str(income.amount)))

    for field in ("income_type", "ex_date", "notes"):
        if field in changes:
            setattr(income, field, changes[field])
    await session.flush()
    return await _read_one(session, workspace_id, income.id)


async def delete_income(session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID) -> None:
    """Delete a payout. One backed by a credit is unlinked from it; the credit stays."""
    income = await _lock_income(session, workspace_id, income_id)
    await session.delete(income)
    await session.flush()


# ---------------------------------------------------------------------------
# From the credit
# ---------------------------------------------------------------------------


def block_reason(
    tx: Transaction, *, in_ignored_category: bool, reimbursed: bool
) -> Optional[IncomeLinkError]:
    """Why `tx` cannot be linked to a holding as income, or None when it can.

    The rows a reimbursement may not take are refused here too (bookkeeping
    sources, ignored rows), and a row in a reimbursement is refused: a credit
    is either a holding's income or money paid back, never both. A pending
    credit can be linked; it counts as received once posted.
    """
    if tx.type != "credit":
        return IncomeLinkError(
            "asset_income_not_credit", "Only a credit can be linked to a holding as income"
        )
    if tx.transfer_pair_id is not None:
        return IncomeLinkError(
            "asset_income_transfer_leg", "A transfer cannot be linked to a holding as income"
        )
    if not _magnitude(tx):
        return IncomeLinkError(
            "asset_income_zero_amount", "A transaction with no amount cannot be linked to a holding"
        )
    if tx.source in BOOKKEEPING_SOURCES:
        return IncomeLinkError(
            "asset_income_bookkeeping_source",
            "An opening balance, a settlement or a mortgage principal row cannot be linked to a holding",
        )
    if tx.is_ignored or in_ignored_category:
        return IncomeLinkError(
            "asset_income_ignored", "An ignored transaction cannot be linked to a holding as income"
        )
    if reimbursed:
        return IncomeLinkError(
            "asset_income_reimbursement_linked",
            "A transaction linked as a reimbursement cannot be linked to a holding as income",
        )
    return None


async def link_block_reason(session: AsyncSession, tx: Transaction) -> Optional[IncomeLinkError]:
    """`block_reason` for one row."""
    return block_reason(
        tx,
        in_ignored_category=await _in_ignored_category(session, tx),
        reimbursed=await reimbursement_service.is_linked(session, tx.id),
    )


async def _in_ignored_category(session: AsyncSession, tx: Transaction) -> bool:
    """The category half of `is_not_ignored`, for one loaded row."""
    if tx.category_id is None:
        return False
    ignored = await session.scalar(
        select(Category.is_ignored).where(Category.id == tx.category_id)
    )
    return bool(ignored)


def _links_of(transaction_id: uuid.UUID):
    """SQL: the payouts `transaction_id` backs in its own workspace."""
    return and_(
        AssetIncome.cash_transaction_id == transaction_id,
        exists().where(
            Transaction.id == AssetIncome.cash_transaction_id,
            Transaction.workspace_id == AssetIncome.workspace_id,
        ),
    )


def _backed_by(tx: Transaction):
    """SQL: the payouts `tx` backs, in its own workspace (no EXISTS on the
    credit, unlike `_links_of`)."""
    return and_(
        AssetIncome.cash_transaction_id == tx.id,
        AssetIncome.workspace_id == tx.workspace_id,
    )


async def linked_total(session: AsyncSession, transaction_id: uuid.UUID) -> Decimal:
    """The part of a credit its links account for, in its currency."""
    total = await session.scalar(
        select(func.sum(AssetIncome.cash_amount)).where(_links_of(transaction_id))
    )
    return Decimal(str(total or 0))


def linked_clause():
    """SQL: the `Transaction` row backs a payout."""
    return exists().where(
        AssetIncome.cash_transaction_id == Transaction.id,
        AssetIncome.workspace_id == Transaction.workspace_id,
    )


async def is_linked(session: AsyncSession, transaction_id: uuid.UUID) -> bool:
    found = await session.scalar(select(AssetIncome.id).where(_links_of(transaction_id)).limit(1))
    return found is not None


async def ensure_can_be_transfer(session: AsyncSession, transaction_id: uuid.UUID) -> None:
    """Refuse pairing a linked credit as a transfer: the money would be both
    moved between accounts and paid out by a holding."""
    if await is_linked(session, transaction_id):
        raise IncomeLinkError(
            "asset_income_transfer_linked", "Unlink the asset income before linking it as a transfer"
        )


async def check_edit(
    session: AsyncSession,
    tx: Transaction,
    *,
    new_amount: Optional[Decimal] = None,
    new_type: Optional[str] = None,
    new_currency: Optional[str] = None,
) -> None:
    """Refuse a manual edit that would break the credit's links.

    A sync is not refused: the bank's amount wins, and the link dialog then
    shows the credit with more linked than it holds.
    """
    if new_type is not None and new_type != tx.type and await is_linked(session, tx.id):
        raise IncomeLinkError(
            "asset_income_edit_direction", "Unlink the asset income before changing the direction"
        )
    # What each payout took from the credit is in the credit's currency.
    if (
        new_currency is not None
        and new_currency.upper() != (tx.currency or "").upper()
        and await is_linked(session, tx.id)
    ):
        raise IncomeLinkError(
            "asset_income_edit_currency", "Unlink the asset income before changing the currency"
        )
    if new_amount is None:
        return
    linked = await linked_total(session, tx.id)
    if linked > abs(as_stored_amount(Decimal(str(new_amount)))):
        raise IncomeLinkError(
            "asset_income_edit_below_linked",
            "The amount cannot be less than what is linked to holdings",
            linked=str(linked),
        )


def _share_out(whole: Decimal, parts: list[Decimal]) -> Optional[list[Decimal]]:
    """`whole`, smaller than the parts' sum, shared over `parts` in whole
    cents and in their proportions. Each share keeps at least one cent (a link
    needs a part above zero) and never grows past its part, since the credit
    shrank. None when `whole` cannot give every part a cent.

    Each part keeps its cent, and the rest of `whole` is shared in proportion
    to what each part has above that cent. The cents the rounding leaves go to
    the largest remainders; a part with a remainder is below its own size, so
    the extra cent never lifts it past what it was."""
    cent = Decimal("0.01")
    floor = cent * len(parts)
    if whole < floor:
        return None
    room = [part - cent for part in parts]
    total_room = sum(room, _ZERO)
    rest = whole - floor
    raw = [rest * r / total_room if total_room else _ZERO for r in room]
    shares = [value.quantize(cent, rounding=ROUND_DOWN) for value in raw]
    leftover = int((rest - sum(shares, _ZERO)) / cent)
    by_remainder = sorted(range(len(parts)), key=lambda i: raw[i] - shares[i], reverse=True)
    for i in by_remainder[:leftover]:
        shares[i] += cent
    return [share + cent for share in shares]


async def follow_takeover(
    session: AsyncSession, tx: Transaction, old_amount: Decimal, old_currency: str
) -> None:
    """Keep `tx`'s payouts consistent after something other than the user
    changed it: a bank charge taking over a recurring placeholder, or a sync
    correcting the amount. The twin of `category_line_service.rescale_lines`.

    In the same currency, parts that now add up to more than the credit are
    shared out over its new amount in whole cents, in their proportions, and
    each payout's figures scale with its part. A credit that changed currency
    or is no longer a credit, or is too small to give every holding a cent,
    lets its payouts go: they stay on their holdings as entered there, on the
    credit's date.
    """
    incomes = list(
        (
            await session.execute(
                select(AssetIncome)
                .where(_backed_by(tx))
                .order_by(AssetIncome.created_at, AssetIncome.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not incomes:
        return
    if tx.type != "credit" or (old_currency or "").upper() != (tx.currency or "").upper():
        _detach(incomes, tx)
        await session.flush()
        return
    whole = _magnitude(tx)
    parts = [Decimal(str(income.cash_amount)) for income in incomes]
    if sum(parts, _ZERO) <= whole:
        return
    new_parts = _share_out(whole, parts)
    if new_parts is None:
        _detach(incomes, tx)
        await session.flush()
        return
    for income, old_part, new_part in zip(incomes, parts, new_parts):
        _scale(income, tx, old_part, new_part)
    await session.flush()


async def release_moved_credits(session: AsyncSession, moved_ids: Select[tuple[uuid.UUID]]) -> None:
    """Let go of the payouts whose credit a bank sync just moved to another
    workspace (the heal that brings an account back to its connection's
    workspace). A payout lives in its holding's workspace and a link never
    crosses workspaces, so each one stays on its holding as if entered there,
    paid on the credit's date, with its figures kept. `moved_ids` is a select
    of the moved transaction ids."""
    credit = aliased(Transaction)
    await session.execute(
        sql_update(AssetIncome)
        .where(
            AssetIncome.cash_transaction_id.in_(moved_ids),
            exists().where(
                credit.id == AssetIncome.cash_transaction_id,
                credit.workspace_id != AssetIncome.workspace_id,
            ),
        )
        .values(
            date=select(credit.date).where(credit.id == AssetIncome.cash_transaction_id).scalar_subquery(),
            cash_transaction_id=None,
            cash_amount=None,
        )
        .execution_options(synchronize_session=False)
    )


def _detach(incomes: list[AssetIncome], tx: Transaction) -> None:
    for income in incomes:
        income.date = tx.date
        income.cash_transaction_id = None
        income.cash_amount = None


def _scale(income: AssetIncome, tx: Transaction, old_part: Decimal, new_part: Decimal) -> None:
    """Shrink a payout with its part: the figure in the payout's currency and
    the tax withheld keep their ratio to the part."""
    ratio = new_part / old_part
    if income.currency.upper() == tx.currency.upper():
        converted = new_part
    else:
        converted = quantize_bounded_conversion(_recorded_part(income) * ratio, "amount")
    tax = quantize_bounded_conversion(_tax(income) * ratio, "tax_withheld")
    # Decide before writing anything: a figure that rounds to nothing (or, on
    # the gross basis, leaves no net) can no longer back a valid payout, which
    # then keeps the figures it was recorded with and leaves the credit.
    if converted <= 0 or (income.cash_basis == "gross" and tax >= converted):
        _detach([income], tx)
        return
    income.cash_amount = new_part
    income.tax_withheld = tax
    income.amount = converted if income.cash_basis == "gross" else converted + tax


def _links_version(tx: Transaction, incomes: Iterable[AssetIncome]) -> str:
    """A short fingerprint of a credit's links as a form reads them: the
    credit's amount and currency, and every figure of each payout. A save
    made from a form that read another version is refused, so it cannot
    replace what someone else (or a sync) wrote meanwhile."""
    def cents(value: Any) -> str:
        # As the column stores it: a value just written can still carry the
        # scale it was sent with ("15" where a read gives "15.00").
        return str(as_stored_amount(Decimal(str(value or 0))))

    state = sorted(
        (
            str(income.id),
            str(income.asset_id),
            income.income_type,
            income.currency.upper(),
            income.cash_basis or "net",
            cents(income.cash_amount),
            cents(_gross(income)),
            cents(_tax(income)),
            str(income.ex_date),
        )
        for income in incomes
    )
    seed = repr((cents(_magnitude(tx)), (tx.currency or "").upper(), state))
    return hashlib.sha256(seed.encode()).hexdigest()[:16]


# `Asset.display_label` in SQL: the name people gave the holding, else the
# provider's.
_ASSET_LABEL = func.coalesce(func.nullif(Asset.display_name, ""), Asset.name)


async def get_links(session: AsyncSession, tx: Transaction) -> TransactionAssetLinksRead:
    rows = await session.execute(
        select(AssetIncome, Asset)
        .join(Asset, Asset.id == AssetIncome.asset_id)
        .where(_backed_by(tx))
        .order_by(_ASSET_LABEL, Asset.id)
    )
    links: list[AssetIncomeLinkRead] = []
    linked = _ZERO
    pairs = rows.all()
    for income, asset in pairs:
        cash_amount = Decimal(str(income.cash_amount))
        linked += cash_amount
        links.append(
            AssetIncomeLinkRead(
                income_id=income.id,
                asset_id=asset.id,
                asset_name=asset.display_label,
                ticker=asset.ticker,
                asset_type=asset.type,
                isin=asset.isin,
                is_archived=bool(asset.is_archived),
                currency=income.currency,
                income_type=cast(IncomeType, income.income_type),
                cash_basis=cast(CashBasis, income.cash_basis or "net"),
                cash_amount=cash_amount,
                converted_part=_recorded_part(income),
                amount=_gross(income),
                tax_withheld=_tax(income),
                net_amount=_net(income),
                ex_date=income.ex_date,
            )
        )
    whole = _magnitude(tx)
    return TransactionAssetLinksRead(
        transaction_id=tx.id,
        currency=tx.currency,
        amount=whole,
        unallocated=whole - linked,
        links=links,
        version=_links_version(tx, (income for income, _asset in pairs)),
    )


async def _converted_part(
    session: AsyncSession,
    tx: Transaction,
    link: AssetIncomeLinkInput,
    part: Decimal,
    currency: str,
    kept: Optional[AssetIncome],
) -> Decimal:
    """The credit's `part` in the payout's `currency`.

    The broker's own figure when the client states it; a kept link's
    recorded figure when its part and basis are unchanged, so a rate
    refreshed since never reconverts it; else the market rate of the
    credit's date.
    """
    same_currency = tx.currency.upper() == currency.upper()
    if link.converted_part is not None:
        if same_currency:
            raise IncomeLinkError(
                "asset_income_converted_part_same_currency",
                "An amount in the holding's currency is only for a transaction in another currency",
            )
        return link.converted_part
    if same_currency:
        return part
    if (
        kept is not None
        and kept.cash_amount is not None
        and Decimal(str(kept.cash_amount)) == part
        and kept.cash_basis == link.cash_basis
    ):
        return _recorded_part(kept)
    # A rate fetched on demand is stored in a savepoint: a commit here would
    # release the credit's lock the route holds until its own commit.
    with fx_rate_service.rates_in_callers_transaction():
        value, _rate = await fx_rate_service.convert_or_none(
            session, part, tx.currency, currency, tx.date
        )
    if value is None:
        raise IncomeLinkError(
            "asset_income_no_rate",
            f"No exchange rate from {tx.currency} to {currency} on {tx.date.isoformat()}:"
            f" give the amount in {currency}",
            # Named as the translated message's placeholders.
            **{"from": tx.currency, "to": currency, "date": tx.date.isoformat()},
        )
    try:
        return quantize_bounded_conversion(value, "amount")
    except MoneyOutOfRange as e:
        raise IncomeLinkError("asset_income_gross_too_large", str(e)) from e


async def hold_holdings(
    session: AsyncSession, workspace_id: uuid.UUID, asset_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, Asset]:
    """The holdings, under FOR KEY SHARE (see `_asset`), locked in id order
    like every write that takes several."""
    result = await session.execute(
        select(Asset)
        .where(Asset.id.in_(set(asset_ids)), Asset.workspace_id == workspace_id)
        .order_by(Asset.id)
        .with_for_update(read=True, key_share=True)
    )
    return {asset.id: asset for asset in result.scalars()}


async def replace_links(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    tx: Transaction,
    links: list[AssetIncomeLinkInput],
    version: Optional[str] = None,
) -> None:
    """Replace every holding `tx` pays out for with `links`.

    The caller holds `tx` FOR UPDATE. An empty list unlinks the credit. A
    holding kept from before keeps its payout row (and its notes), updated
    in place. Raises IncomeLinkError when a rule would break; nothing is
    written then.

    `version` is the one `get_links` gave the form the links came from;
    when it no longer matches, the save is refused (`asset_income_links_changed`).
    A link's `currency`, when given, is the one its figures were typed in;
    it must still be the currency the payout is recorded in.
    """
    # Holdings before their payouts, the order delete_asset takes them in
    # (holding FOR UPDATE, then its payouts through the cascade): the other
    # order lets the two deadlock. FOR KEY SHARE only blocks a delete.
    asset_ids = [link.asset_id for link in links]
    assets = await hold_holdings(session, workspace_id, asset_ids) if links else {}
    existing = {
        income.asset_id: income
        for income in (
            await session.execute(
                select(AssetIncome)
                .where(_backed_by(tx))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    if version is not None and version != _links_version(tx, existing.values()):
        raise IncomeLinkError(
            "asset_income_links_changed",
            "These links changed since they were opened: reopen them to see the current ones",
        )
    if not links:
        if existing:
            await session.execute(
                delete(AssetIncome).where(_backed_by(tx))
            )
            await session.flush()
        return

    if tx.workspace_id != workspace_id:
        raise IncomeLinkError(
            "asset_income_other_workspace",
            "A transaction from another workspace cannot be linked to a holding",
        )
    blocked = await link_block_reason(session, tx)
    if blocked is not None:
        raise blocked

    if len(set(asset_ids)) != len(asset_ids):
        raise IncomeLinkError("asset_income_holding_twice", "Each holding can appear only once")
    whole = _magnitude(tx)
    if len(links) > 1 and any(link.cash_amount is None for link in links):
        raise IncomeLinkError("asset_income_part_missing", "Give each holding its part of the transaction")
    parts = [link.cash_amount if link.cash_amount is not None else whole for link in links]
    if sum(parts, _ZERO) > whole:
        raise IncomeLinkError(
            "asset_income_parts_over_credit",
            "The parts add up to more than the transaction",
            amount=str(whole),
        )

    if len(assets) != len(asset_ids):
        raise IncomeLinkError("asset_income_asset_not_found", "Asset not found")

    resolved: list[tuple[AssetIncomeLinkInput, Decimal, str, Decimal]] = []
    for link, part in zip(links, parts):
        # A payout kept from before stays in the currency it was recorded in;
        # a new one takes the holding's.
        kept = existing.get(link.asset_id)
        currency = kept.currency if kept is not None else assets[link.asset_id].currency
        _typed_in(link.currency, currency)
        converted = await _converted_part(session, tx, link, part, currency, kept)
        if converted <= 0:
            raise IncomeLinkError(
                "asset_income_part_not_positive", "Each holding's part must be more than zero"
            )
        if link.cash_basis == "gross":
            gross = converted
            _tax_below_gross(link.tax_withheld, gross)
        else:
            gross = _bounded_gross(converted + link.tax_withheld)
        resolved.append((link, part, currency, gross))

    for link, part, currency, gross in resolved:
        income = existing.pop(link.asset_id, None)
        if income is None:
            income = AssetIncome(
                workspace_id=workspace_id,
                asset_id=link.asset_id,
                cash_transaction_id=tx.id,
            )
            session.add(income)
        income.income_type = link.income_type
        income.currency = currency
        income.cash_amount = part
        income.cash_basis = link.cash_basis
        income.amount = gross
        income.tax_withheld = link.tax_withheld
        # Paid on the credit's date, read through it.
        income.date = None
        income.ex_date = link.ex_date
    for stale in existing.values():
        await session.delete(stale)
    await session.flush()


async def links_for(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[TransactionAssetLink]]:
    """The holdings each credit pays out for, for a page of transactions, in
    one query.

    Only the viewer's own holdings: a credit shared in from another
    workspace would otherwise name that workspace's holdings.
    """
    ids = list(set(transaction_ids))
    if not ids:
        return {}
    result = await session.execute(
        select(
            AssetIncome.cash_transaction_id,
            Asset.id,
            _ASSET_LABEL,
            Asset.ticker,
            Asset.type,
            Asset.isin,
            AssetIncome.income_type,
        )
        .join(Asset, Asset.id == AssetIncome.asset_id)
        .where(
            AssetIncome.cash_transaction_id.in_(ids),
            AssetIncome.workspace_id == workspace_id,
            Asset.workspace_id == workspace_id,
        )
        .order_by(_ASSET_LABEL, Asset.id)
    )
    found: dict[uuid.UUID, list[TransactionAssetLink]] = {}
    for tx_id, asset_id, name, ticker, asset_type, isin, income_type in result.all():
        found.setdefault(tx_id, []).append(
            TransactionAssetLink(
                asset_id=asset_id,
                asset_name=name,
                ticker=ticker,
                asset_type=asset_type,
                isin=isin,
                income_type=income_type,
            )
        )
    return found


# ---------------------------------------------------------------------------
# Whole credits: by a rule, or several at once
# ---------------------------------------------------------------------------


def _with_rate(
    part: Decimal, withholding_rate: Optional[Decimal], cash_basis: CashBasis
) -> tuple[Decimal, Decimal]:
    """The gross and tax of a payout whose credit is `part`, refused when no
    payout can hold them."""
    if part <= 0:
        raise IncomeLinkError(
            "asset_income_part_not_positive", "Each holding's part must be more than zero"
        )
    tax = (
        tax_for_rate(part, withholding_rate, cash_basis) if withholding_rate is not None else _ZERO
    )
    gross = _bounded_gross(part if cash_basis == "gross" else part + tax)
    _tax_below_gross(tax, gross)
    return gross, tax


async def whole_credit_figures(
    session: AsyncSession,
    tx: Transaction,
    currency: str,
    withholding_rate: Optional[Decimal],
    cash_basis: CashBasis = "net",
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """The gross and tax, in `currency`, of a payout taking the whole of `tx`
    as its net or its gross, for a preview: no rate is fetched, so (None, None) when the
    credit is in another currency and no rate is stored for its date.
    IncomeLinkError when the figures are past what a payout can hold."""
    part, _rate = await fx_rate_service.convert_or_none(
        session, _magnitude(tx), tx.currency, currency, tx.date, allow_fetch=False
    )
    if part is None:
        return None, None
    return _with_rate(part, withholding_rate, cash_basis)


async def link_whole_credit(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    tx: Transaction,
    asset_id: uuid.UUID,
    income_type: IncomeType,
    withholding_rate: Optional[Decimal] = None,
    cash_basis: CashBasis = "net",
    *,
    posted_only: bool = False,
) -> None:
    """Link all of `tx`, as its net or its gross, to one holding.

    Only a credit with no links yet: one linked by hand (or by an earlier
    rule) is left as it is, refused with `asset_income_already_linked`. The
    link is made by `replace_links`, so it is refused for everything a link
    made in the dialog is. With `withholding_rate`, the tax is worked out in
    the payout's currency (`tax_for_rate`); without it, none is recorded.
    `posted_only` is for a rule, which runs again when a pending credit posts;
    a user links a pending one here as in the dialog.

    Locks `tx` first, as the link route does; writes this session's changes
    before, since the lock re-reads the row.
    """
    await session.flush()
    await session.refresh(
        tx,
        ["workspace_id", "type", "status", "amount", "currency", "date", "transfer_pair_id",
         "source", "is_ignored", "category_id"],
        with_for_update=True,
    )
    if await is_linked(session, tx.id):
        raise IncomeLinkError(
            "asset_income_already_linked", "The transaction is already linked to a holding"
        )
    # Pending again since the batch read it.
    if posted_only and tx.status != "posted":
        raise IncomeLinkError("asset_income_pending", "A rule links a credit only once it posts")
    # Refused before a rate is fetched for a credit that cannot be linked.
    blocked = await link_block_reason(session, tx)
    if blocked is not None:
        raise blocked
    asset = await _asset(session, workspace_id, asset_id)
    other_currency = tx.currency.upper() != asset.currency.upper()
    probe = AssetIncomeLinkInput(asset_id=asset_id, income_type=income_type)
    # The credit in the payout's currency, converted once here so the tax is
    # worked out on the figure the payout records.
    part = await _converted_part(session, tx, probe, _magnitude(tx), asset.currency, None)
    _gross_amount, tax = _with_rate(part, withholding_rate, cash_basis)
    await replace_links(
        session,
        workspace_id,
        tx,
        [
            AssetIncomeLinkInput(
                asset_id=asset_id,
                income_type=income_type,
                tax_withheld=tax,
                cash_basis=cash_basis,
                converted_part=part if other_currency else None,
            )
        ],
    )


async def link_credits(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    asset_id: uuid.UUID,
    transaction_ids: Iterable[uuid.UUID],
    income_type: IncomeType,
    withholding_rate: Optional[Decimal] = None,
    cash_basis: CashBasis = "net",
) -> CreditsLinked:
    """Link each of the credits, whole, to one holding (`link_whole_credit`).

    A row that cannot be linked (a debit, a transfer, one already linked, one
    of another workspace) is skipped and the others go on. LookupError when
    the holding is not in the workspace.

    Missing exchange rates are fetched first, so no row waits locked for the
    provider; the links then read what is stored. Locks the credits in id
    order, then the holding: the order of the link route, and of the other
    bulk edits for the rows.
    """
    ids = set(transaction_ids)
    chosen = (Transaction.id.in_(ids), Transaction.workspace_id == workspace_id)
    # Only the column: the holding itself is read once locked, so a currency
    # changed while the rates are fetched is seen.
    currency = await session.scalar(
        select(Asset.currency).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    if currency is None:
        raise LookupError("Asset not found")
    pairs = await session.execute(
        select(Transaction.currency, Transaction.date)
        .where(*chosen, Transaction.type == "credit")
        .distinct()
        .order_by(Transaction.date)
    )
    # The book stops asking after a few dates fail in a row.
    rates = fx_rate_service.DatedRateBook(session)
    for credit_currency, day in pairs.all():
        await rates.rate(credit_currency, currency, day)

    credits = (
        await session.scalars(
            select(Transaction)
            .where(*chosen)
            .order_by(Transaction.id)
            .with_for_update(of=Transaction)
        )
    ).all()
    await _asset(session, workspace_id, asset_id, hold=True)
    updated = 0
    no_rate: list[uuid.UUID] = []
    with fx_rate_service.stored_rates_only():
        for tx in credits:
            try:
                await link_whole_credit(
                    session, workspace_id, tx, asset_id, income_type, withholding_rate, cash_basis
                )
                updated += 1
            except IncomeLinkError as e:
                if e.code == "asset_income_no_rate":
                    no_rate.append(tx.id)
    return CreditsLinked(updated=updated, skipped=len(ids) - updated, no_rate=no_rate)
