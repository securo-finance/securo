"""Payouts a holding made (dividends, interest on equity, coupons), and their
links to the credits that brought them in (issue #2457).

A payout is entered on the holding, or made by linking a credit from the
transactions list to one or more holdings. Linking never changes the credit:
cash reports go on reading it by its category, and asset reports read the
payout, so nothing is counted twice.

What a credit links is capped by its amount, once per holding, and only to
holdings of the workspace the credit is in: a payout lives in the asset's
workspace, and a link across workspaces would let one remove another's
income when the credit is deleted.
"""

import uuid
from datetime import date as _date
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional, cast

from sqlalchemy import delete, exists, func, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.money import MAX_MONEY_AMOUNT
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.transaction import Transaction
from app.schemas.asset_income import (
    AssetIncomeCreate,
    AssetIncomeLinkInput,
    AssetIncomeLinkRead,
    AssetIncomeRead,
    AssetIncomeUpdate,
    IncomeType,
    TransactionAssetLink,
    TransactionAssetLinksRead,
)
from app.services import fx_rate_service

_CENT = Decimal("0.01")
_ZERO = Decimal("0")


class IncomeLinkError(ValueError):
    """A link or a payout that would break one of the rules above."""


def _quantize(amount: Decimal) -> Decimal:
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _magnitude(tx: Transaction) -> Decimal:
    return abs(Decimal(str(tx.amount or 0)))


def _net(income: AssetIncome) -> Decimal:
    return Decimal(str(income.amount)) - Decimal(str(income.tax_withheld or 0))


def _gross(net: Decimal, tax: Decimal) -> Decimal:
    """What reached the account plus the tax on top, refused past what the
    money column holds rather than failing at the flush."""
    gross = net + tax
    if gross > MAX_MONEY_AMOUNT:
        raise IncomeLinkError("The gross amount is too large")
    return gross


def _read(income: AssetIncome, asset: Asset, cash: Optional[Transaction] = None) -> AssetIncomeRead:
    return AssetIncomeRead(
        id=income.id,
        asset_id=income.asset_id,
        income_type=cast(IncomeType, income.income_type),
        amount=Decimal(str(income.amount)),
        tax_withheld=Decimal(str(income.tax_withheld or 0)),
        net_amount=_net(income),
        currency=income.currency,
        date=income.date,
        ex_date=income.ex_date,
        notes=income.notes,
        cash_transaction_id=income.cash_transaction_id,
        cash_amount=Decimal(str(income.cash_amount)) if income.cash_amount is not None else None,
        cash_currency=cash.currency if cash is not None else None,
        cash_description=cash.description if cash is not None else None,
    )


async def _asset(session: AsyncSession, workspace_id: uuid.UUID, asset_id: uuid.UUID) -> Asset:
    asset = await session.scalar(
        select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    if asset is None:
        raise LookupError("Asset not found")
    return asset


async def _income(
    session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID
) -> tuple[AssetIncome, Asset]:
    row = (
        await session.execute(
            select(AssetIncome, Asset)
            .join(Asset, Asset.id == AssetIncome.asset_id)
            .where(AssetIncome.id == income_id, AssetIncome.workspace_id == workspace_id)
        )
    ).first()
    if row is None:
        raise LookupError("Income not found")
    return row[0], row[1]


# ---------------------------------------------------------------------------
# From the holding
# ---------------------------------------------------------------------------


async def list_for_asset(
    session: AsyncSession, workspace_id: uuid.UUID, asset_id: uuid.UUID
) -> list[AssetIncomeRead]:
    """A holding's payouts, newest first."""
    asset = await _asset(session, workspace_id, asset_id)
    rows = await session.execute(
        select(AssetIncome, Transaction)
        .outerjoin(Transaction, Transaction.id == AssetIncome.cash_transaction_id)
        .where(AssetIncome.asset_id == asset.id, AssetIncome.workspace_id == workspace_id)
        .order_by(AssetIncome.date.desc(), AssetIncome.created_at.desc())
    )
    return [_read(income, asset, cash) for income, cash in rows.all()]


async def create(
    session: AsyncSession, workspace_id: uuid.UUID, asset_id: uuid.UUID, data: AssetIncomeCreate
) -> AssetIncomeRead:
    asset = await _asset(session, workspace_id, asset_id)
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
    return _read(income, asset)


async def update(
    session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID, data: AssetIncomeUpdate
) -> AssetIncomeRead:
    income, asset = await _income(session, workspace_id, income_id)
    changes = data.model_dump(exclude_unset=True)
    for required in ("income_type", "amount", "tax_withheld", "date"):
        if required in changes and changes[required] is None:
            raise IncomeLinkError(f"{required} cannot be empty")

    cash: Optional[Transaction] = None
    if income.cash_transaction_id is not None:
        # The credit says when it was paid and what reached the account; the
        # tax is what the user adds on top, so the gross follows it.
        if "amount" in changes and Decimal(str(changes["amount"])) != Decimal(str(income.amount)):
            raise IncomeLinkError("Change what this payout brought in from its transaction")
        if "date" in changes and changes["date"] != income.date:
            raise IncomeLinkError("Change the date of this payout from its transaction")
        # Held until the commit, as a relink holds it: a relink that lands
        # while this reads the net would otherwise have its new net
        # overwritten by the old one plus this tax.
        cash = await session.scalar(
            select(Transaction).where(Transaction.id == income.cash_transaction_id).with_for_update()
        )
        try:
            await session.refresh(income)
        except InvalidRequestError:
            # Unlinked (and so deleted) while this waited for the lock.
            raise LookupError("Income not found")
        if "tax_withheld" in changes:
            net = _net(income)
            income.amount = _gross(net, changes["tax_withheld"])
            income.tax_withheld = changes["tax_withheld"]
    else:
        if "amount" in changes:
            income.amount = changes["amount"]
        if "tax_withheld" in changes:
            income.tax_withheld = changes["tax_withheld"]
        if "date" in changes:
            income.date = changes["date"]
        if Decimal(str(income.tax_withheld)) >= Decimal(str(income.amount)):
            raise IncomeLinkError("The tax withheld must be less than the gross amount")

    for field in ("income_type", "ex_date", "notes"):
        if field in changes:
            setattr(income, field, changes[field])
    await session.flush()
    return _read(income, asset, cash)


async def delete_income(session: AsyncSession, workspace_id: uuid.UUID, income_id: uuid.UUID) -> None:
    """Delete a payout. One backed by a credit is unlinked from it; the credit stays."""
    income, _ = await _income(session, workspace_id, income_id)
    await session.delete(income)
    await session.flush()


async def totals(
    session: AsyncSession, workspace_id: uuid.UUID, asset_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """Gross and tax withheld received per holding, in its currency, up to
    today: a payout dated later is listed but not yet received."""
    ids = list(set(asset_ids))
    if not ids:
        return {}
    # A payout recorded before the asset's currency changed is left out
    # rather than added up in the wrong currency.
    rows = await session.execute(
        select(AssetIncome.asset_id, func.sum(AssetIncome.amount), func.sum(AssetIncome.tax_withheld))
        .join(Asset, Asset.id == AssetIncome.asset_id)
        .where(
            AssetIncome.workspace_id == workspace_id,
            AssetIncome.asset_id.in_(ids),
            AssetIncome.currency == Asset.currency,
            AssetIncome.date <= app_today(),
        )
        .group_by(AssetIncome.asset_id)
    )
    return {
        asset_id: (Decimal(str(gross or 0)), Decimal(str(tax or 0)))
        for asset_id, gross, tax in rows.all()
    }


# ---------------------------------------------------------------------------
# From the credit
# ---------------------------------------------------------------------------


def link_block_reason(tx: Transaction) -> Optional[str]:
    """Why `tx` cannot be linked to a holding as income, or None when it can."""
    if tx.type != "credit":
        return "Only a credit can be linked to a holding as income"
    if tx.transfer_pair_id is not None:
        return "A transfer cannot be linked to a holding as income"
    if not _magnitude(tx):
        return "A transaction with no amount cannot be linked to a holding"
    return None


async def linked_total(session: AsyncSession, transaction_id: uuid.UUID) -> Decimal:
    """The part of a credit its links account for, in its currency."""
    total = await session.scalar(
        select(func.sum(AssetIncome.cash_amount)).where(
            AssetIncome.cash_transaction_id == transaction_id
        )
    )
    return Decimal(str(total or 0))


def linked_clause():
    """SQL: the `Transaction` row backs a payout."""
    return exists().where(AssetIncome.cash_transaction_id == Transaction.id)


async def is_linked(session: AsyncSession, transaction_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(AssetIncome.id).where(AssetIncome.cash_transaction_id == transaction_id).limit(1)
    )
    return found is not None


async def ensure_can_be_transfer(session: AsyncSession, transaction_id: uuid.UUID) -> None:
    """Refuse pairing a linked credit as a transfer: the money would be both
    moved between accounts and paid out by a holding."""
    if await is_linked(session, transaction_id):
        raise ValueError("Unlink the asset income before linking it as a transfer")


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
        raise ValueError("Unlink the asset income before changing the direction")
    # What each payout took from the credit is in the credit's currency.
    if (
        new_currency is not None
        and new_currency.upper() != (tx.currency or "").upper()
        and await is_linked(session, tx.id)
    ):
        raise ValueError("Unlink the asset income before changing the currency")
    if new_amount is None:
        return
    if await linked_total(session, tx.id) > abs(Decimal(str(new_amount))):
        raise ValueError("The amount cannot be less than what is linked to holdings")


async def follow_date(session: AsyncSession, tx: Transaction, new_date: _date) -> None:
    """Move the payouts a credit backs to the date an edit gives it."""
    await session.execute(
        sql_update(AssetIncome)
        .where(AssetIncome.cash_transaction_id == tx.id, AssetIncome.date != new_date)
        .values(date=new_date)
    )


async def get_links(session: AsyncSession, tx: Transaction) -> TransactionAssetLinksRead:
    rows = await session.execute(
        select(AssetIncome, Asset)
        .join(Asset, Asset.id == AssetIncome.asset_id)
        .where(AssetIncome.cash_transaction_id == tx.id)
        .order_by(Asset.name)
    )
    links: list[AssetIncomeLinkRead] = []
    linked = _ZERO
    for income, asset in rows.all():
        cash_amount = Decimal(str(income.cash_amount))
        linked += cash_amount
        links.append(
            AssetIncomeLinkRead(
                income_id=income.id,
                asset_id=asset.id,
                asset_name=asset.name,
                ticker=asset.ticker,
                asset_currency=income.currency,
                income_type=cast(IncomeType, income.income_type),
                cash_amount=cash_amount,
                amount=Decimal(str(income.amount)),
                tax_withheld=Decimal(str(income.tax_withheld or 0)),
                net_amount=_net(income),
                ex_date=income.ex_date,
            )
        )
    return TransactionAssetLinksRead(
        transaction_id=tx.id,
        currency=tx.currency,
        amount=_magnitude(tx),
        unallocated=_magnitude(tx) - linked,
        links=links,
    )


async def replace_links(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    tx: Transaction,
    links: list[AssetIncomeLinkInput],
) -> None:
    """Replace every holding `tx` pays out for with `links`.

    An empty list unlinks the credit. A holding kept from before keeps its
    payout row (and its notes), updated in place. Raises IncomeLinkError
    when a rule would break; nothing is written then.
    """
    existing = {
        income.asset_id: income
        for income in (
            await session.execute(
                select(AssetIncome).where(AssetIncome.cash_transaction_id == tx.id)
            )
        ).scalars()
    }
    if not links:
        if existing:
            await session.execute(delete(AssetIncome).where(AssetIncome.cash_transaction_id == tx.id))
            await session.flush()
        return

    if tx.workspace_id != workspace_id:
        raise IncomeLinkError("A transaction from another workspace cannot be linked to a holding")
    reason = link_block_reason(tx)
    if reason:
        raise IncomeLinkError(reason)

    asset_ids = [link.asset_id for link in links]
    if len(set(asset_ids)) != len(asset_ids):
        raise IncomeLinkError("Each holding can appear only once")
    whole = _magnitude(tx)
    if len(links) > 1 and any(link.cash_amount is None for link in links):
        raise IncomeLinkError("Give each holding its part of the transaction")
    parts = [link.cash_amount if link.cash_amount is not None else whole for link in links]
    if sum(parts, _ZERO) > whole:
        raise IncomeLinkError("The parts add up to more than the transaction")

    assets = {
        asset.id: asset
        for asset in (
            await session.execute(
                select(Asset).where(Asset.id.in_(asset_ids), Asset.workspace_id == workspace_id)
            )
        ).scalars()
    }
    if len(assets) != len(asset_ids):
        raise IncomeLinkError("Asset not found")

    resolved: list[tuple[AssetIncomeLinkInput, Decimal, Decimal, str]] = []
    for link, cash_amount in zip(links, parts):
        # A payout kept from before stays in the currency it was recorded in,
        # and its tax with it; a new one takes the asset's.
        kept = existing.get(link.asset_id)
        currency = kept.currency if kept is not None else assets[link.asset_id].currency
        if kept is not None and kept.cash_amount is not None and Decimal(str(kept.cash_amount)) == cash_amount:
            # The same part as before keeps the net it was recorded at, so
            # changing only the type, tax or ex-date doesn't reconvert it at
            # a rate refreshed since.
            net: Optional[Decimal] = _net(kept)
        elif tx.currency.upper() == currency.upper():
            net = cash_amount
        else:
            net, _ = await fx_rate_service.convert_or_none(
                session, cash_amount, tx.currency, currency, tx.date
            )
        if net is None:
            raise IncomeLinkError(
                f"No exchange rate from {tx.currency} to {currency} on {tx.date.isoformat()}"
            )
        net = _quantize(net)
        if net <= 0:
            raise IncomeLinkError("Each holding's part must be more than zero")
        _gross(net, link.tax_withheld)
        resolved.append((link, cash_amount, net, currency))

    for link, cash_amount, net, currency in resolved:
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
        income.cash_amount = cash_amount
        income.amount = _gross(net, link.tax_withheld)
        income.tax_withheld = link.tax_withheld
        income.date = tx.date
        income.ex_date = link.ex_date
    for stale in existing.values():
        await session.delete(stale)
    await session.flush()


async def annotate(
    session: AsyncSession, transactions: Iterable[Transaction], workspace_id: uuid.UUID
) -> None:
    """Fill each credit's `asset_links` for a list, in one query.

    Only the viewer's own holdings: a credit shared in from another
    workspace would otherwise name that workspace's holdings.
    """
    rows = {tx.id: tx for tx in transactions}
    if not rows:
        return
    result = await session.execute(
        select(AssetIncome.cash_transaction_id, Asset.id, Asset.name, Asset.ticker, AssetIncome.income_type)
        .join(Asset, Asset.id == AssetIncome.asset_id)
        .where(
            AssetIncome.cash_transaction_id.in_(list(rows)),
            AssetIncome.workspace_id == workspace_id,
        )
        .order_by(Asset.name)
    )
    found: dict[uuid.UUID, list[TransactionAssetLink]] = {}
    for tx_id, asset_id, name, ticker, income_type in result.all():
        found.setdefault(tx_id, []).append(
            TransactionAssetLink(asset_id=asset_id, asset_name=name, ticker=ticker, income_type=income_type)
        )
    # Every row is set, so a second read in the same session neither repeats
    # a link nor keeps one that is gone.
    for tx_id, tx in rows.items():
        tx.asset_links = found.get(tx_id)
