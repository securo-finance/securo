"""Recurring charges on credit cards: subscriptions and habits.

A card statement names a company on every line, but the same company is
printed many ways ("NETFLIX.COM", "NETFLIX ENTRETENIMENTO", "EBN*SPOTIFY")
and one name can carry two plans ("Apple.Com/Bill" at 19.90 and at 59.90).
So card charges are grouped by brand (the first significant word once the
card network's noise is gone), then split by amount band:

- a band billed about once a month at a stable amount is a subscription;
- a brand billed once a month whose amount left one band is one
  subscription: at its current price when the price moved, at its average
  when the amount varies bill to bill (a supplier's bill);
- what is left of a brand, seen in at least ``HABIT_MIN_MONTHS`` of the
  window, is a habit (rides, fuel, coffee), summed per brand.

Installments end on their own and are left out. Checking accounts are not
read: there most debits are one-off Pix and bills already repeat one exact
name, which ``recurring_detector_service`` handles.
"""

import re
import statistics
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable, Optional, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.forecast import CardRecurringItem, CardRecurringKindEnum, CardRecurringResponse
from app.services.recurring_detector_service import amount_in_currency, pnl_transaction_amounts

LOOKBACK_DAYS = 365
BAND_TOLERANCE = Decimal("0.20")  # a price increase up to 20% stays in its band
SUBSCRIPTION_MIN_CHARGES = 3
SUBSCRIPTION_GAP_DAYS = (25, 35)  # days between two monthly charges
SUBSCRIPTION_MONTHLY_GAP_SHARE = 2 / 3  # of the gaps; the rest may be a skipped month
SUBSCRIPTION_MIN_GAP_DAYS = 20  # two charges closer than this are not one a month
SUBSCRIPTION_MAX_PER_MONTH = 1.2
SUBSCRIPTION_MAX_AMOUNT_CV = 0.15  # coefficient of variation of the amounts
HABIT_ONLY_ABOVE_PER_MONTH = 3.0  # a brand charged this often is a habit, whatever the bands
HABIT_MIN_MONTHS = 6
ACTIVE_WITHIN_DAYS = 45

# Card networks and payment facilitators print their own code before the
# merchant: "EBN*SPOTIFY", "DL *UBER", "MP*MELIMAIS", "PG *TRADEMAP".
_ACQUIRER_PREFIX = re.compile(
    r"^\s*(ebn|dl|mp|pg|pag|pp|paypal|ec|sumup|stone|cielo|pagseguro|mercpago|iz|ton|hna|gpay)\s*\*+\s*",
    re.IGNORECASE,
)
# Delivery apps print their code before each restaurant: every "IFD*" order is iFood.
_DELIVERY_PREFIX = re.compile(r"^\s*ifd\s*\*", re.IGNORECASE)
_INSTALLMENT_MARK = re.compile(r"\b(parc(?:ela)?\.?\s*)?(\d{1,2})/(\d{1,2})\b", re.IGNORECASE)


def _has_installment_mark(text: str, charged_on: date) -> bool:
    """ "03/06" is installment 3 of 6. "28/01" (no installment 28 of 1) and the
    charge's own day/month are dates, unless labelled: "PARCELA 01/03".

    ponytail: any other date on the line (05/12 on a charge of 07/12) still
    reads as an installment; bank installment metadata is checked first.
    """
    own_date = (charged_on.day, charged_on.month)
    return any(
        1 <= int(n) <= int(total)
        and int(total) >= 2
        and (label or (int(n), int(total)) != own_date)
        for label, n, total in _INSTALLMENT_MARK.findall(text)
    )


_NOISE = re.compile(
    r"(\b\d{1,2}/\d{1,2}\b|\b\d{4,}\b|\.?com(\.?br)?/?bill\b|\.com(\.br)?\b|/bill\b|\bltda\b|\bs\.?a\.?(?=\s|$)|\bbr\b|\bbrasil\b)",
    re.IGNORECASE,
)
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
_STOP_WORDS = {"de", "da", "do", "dos", "das", "e", "the", "loja", "com", "comercio", "casa"}
# Kinds of shop, not shops: "CONVENIENCIA DO LUIZ" and "CONVENIENCIA MAIOLIN"
# are two places, so the next word goes with it.
_GENERIC_WORDS = {
    "acougue",
    "bar",
    "carnes",
    "conveniencia",
    "drogaria",
    "farmacia",
    "lanchonete",
    "mercado",
    "padaria",
    "panificadora",
    "posto",
    "restaurante",
    "supermercado",
}

T = TypeVar("T")


def brand_key(description: str) -> str:
    """The first significant word of a card line, lowercased."""
    if _DELIVERY_PREFIX.match(description):
        return "ifood"
    text = _ACQUIRER_PREFIX.sub("", description.strip())
    # A seller code repeated after the "*" adds nothing: MERCADO*MERCADOLIVRE.
    before, star, after = text.partition("*")
    if star and before.split() and after.strip().lower().startswith(before.split()[0].lower()):
        text = after
    text = _CAMEL.sub(" ", text)  # "UberRides" -> "Uber Rides"
    text = _NOISE.sub(" ", text).lower()
    words = [w for w in re.split(r"[\W_]+", text) if w]
    significant = [w for w in words if len(w) >= 3 and w not in _STOP_WORDS]
    if significant:
        if significant[0] in _GENERIC_WORDS and len(significant) > 1:
            return f"{significant[0]} {significant[1]}"
        return significant[0]
    return words[0] if words else description.strip().lower()


def amount_bands(items: list[T], amount: Callable[[T], Decimal] = lambda x: x) -> list[list[T]]:
    """Group items whose amounts are within BAND_TOLERANCE of their band's median."""
    bands: list[list[T]] = []
    for item in sorted(items, key=amount):
        value = amount(item)
        for band in bands:
            median = statistics.median([amount(x) for x in band])
            if abs(value - median) <= median * BAND_TOLERANCE:
                band.append(item)
                break
        else:
            bands.append([item])
    return bands


def _months(rows: list[tuple[Transaction, Decimal]]) -> int:
    return len({(tx.date.year, tx.date.month) for tx, _ in rows})


def _sellers(rows: list[tuple[Transaction, Decimal]]) -> set[str]:
    """Who sold, after the "*" of marketplace lines: MERCADOLIVRE*ACME TOOLS -> acme tools.

    An acquirer code before the "*" (EBN*NETFLIX.COM) names no marketplace,
    so those lines carry no seller. Legal suffixes are dropped: ACME TOOLS LTDA
    is ACME TOOLS.
    """
    return {
        " ".join(re.split(r"[\W_]+", _NOISE.sub(" ", name.split("*", 1)[1]).lower())).strip()
        for tx, _ in rows
        if "*" in (name := tx.payee or tx.description or "") and not _ACQUIRER_PREFIX.match(name)
    } - {""}


def _billed_monthly(rows: list[tuple[Transaction, Decimal]]) -> bool:
    """Charged about once a month, by one seller.

    Most gaps fall in SUBSCRIPTION_GAP_DAYS (a skipped month may be left)
    and none is shorter than SUBSCRIPTION_MIN_GAP_DAYS: a median alone let
    two buys on one day and gaps of 80 days pass as monthly.
    """
    if len(rows) < SUBSCRIPTION_MIN_CHARGES:
        return False
    # The same price from different sellers of a marketplace is shopping.
    if len(_sellers(rows)) > 1:
        return False
    rows = sorted(rows, key=lambda r: r[0].date)
    gaps = [(rows[i][0].date - rows[i - 1][0].date).days for i in range(1, len(rows))]
    low, high = SUBSCRIPTION_GAP_DAYS
    if min(gaps) < SUBSCRIPTION_MIN_GAP_DAYS:
        return False
    if sum(low <= g <= high for g in gaps) < SUBSCRIPTION_MONTHLY_GAP_SHARE * len(gaps):
        return False
    return len(rows) / _months(rows) <= SUBSCRIPTION_MAX_PER_MONTH


def _price_moved(
    rows: list[tuple[Transaction, Decimal]], bands: list[list[tuple[Transaction, Decimal]]]
) -> bool:
    """The price stepped from one level to another instead of going up and down.

    In date order each band is one stretch, except at most one band that
    comes back once. 39.90 until May and 55.90 since is a price that moved,
    even one charge after the change; 55.90, a three-month discount at 27.95,
    then 55.90 again is a promo that ended. 990, 1260, 1050, 1383 is a bill
    that varies, its bands taking turns again and again.
    """
    band_of = {id(row): n for n, band in enumerate(bands) for row in band}
    ordered = [band_of[id(row)] for row in sorted(rows, key=lambda r: r[0].date)]
    stretches = 1 + sum(a != b for a, b in zip(ordered, ordered[1:]))
    return stretches - len(bands) <= 1


def _one_off_purchase(
    rows: list[tuple[Transaction, Decimal]], bands: list[list[tuple[Transaction, Decimal]]]
) -> Optional[tuple[Transaction, Decimal]]:
    """The one charge alone at its amount that came before the next bill was
    due: a purchase from the plan's brand, not its new price, so it is left
    out of the bill's cadence and price.

    A plan at 14.90 on the 9th and one 49.90 buy on the 30th stays a plan at
    14.90, however many price steps came before. A new price arrives on the
    billing day, so a single charge at a new amount a month after the last
    bill still reads as a price change. Only one is set aside: a brand with
    several such buys is shopping.
    """
    ordered = sorted(rows, key=lambda r: r[0].date)
    alone = {id(band[0]) for band in bands if len(band) == 1}
    off_cycle = [
        row
        for previous, row in zip(ordered, ordered[1:])
        if id(row) in alone and (row[0].date - previous[0].date).days < SUBSCRIPTION_GAP_DAYS[0]
    ]
    return off_cycle[0] if len(off_cycle) == 1 else None


def _billing(rows: list[tuple[Transaction, Decimal]], today: date) -> bool:
    """Charged recently enough to still be running."""
    return (today - max(tx.date for tx, _ in rows)).days <= ACTIVE_WITHIN_DAYS


def _is_subscription(rows: list[tuple[Transaction, Decimal]]) -> bool:
    if not _billed_monthly(rows):
        return False
    amounts = [float(a) for _, a in rows]
    mean = statistics.mean(amounts)
    return mean > 0 and statistics.pstdev(amounts) / mean < SUBSCRIPTION_MAX_AMOUNT_CV


def _item(
    brand: str,
    kind: CardRecurringKindEnum,
    rows: list[tuple[Transaction, Decimal]],
    currency: str,
    today: date,
    window_days: int,
    variable: bool = False,
    whole_brand: bool = False,
) -> CardRecurringItem:
    rows = sorted(rows, key=lambda r: r[0].date)
    last_tx, last_amount = rows[-1]
    if kind == CardRecurringKindEnum.SUBSCRIPTION:
        total = sum((a for _, a in rows), Decimal("0"))
        if variable:
            # A bill that changes every month costs its average, not its last amount.
            monthly = total / len(rows)
            # Over a whole year it cost what was billed (a skipped month
            # included); seen for less, its average stands for the months unseen.
            covers_year = (today - rows[0][0].date).days >= window_days - SUBSCRIPTION_GAP_DAYS[1]
            # The window holds both ends, so a bill on the same day of the
            # month can be seen 13 times; a year is the last window_days.
            year_total = sum(
                (a for tx, a in rows if (today - tx.date).days < window_days), Decimal("0")
            )
            annual = year_total if covers_year else monthly * 12
        else:
            monthly = last_amount  # the current price, not an average over old ones
            annual = monthly * 12
        # A brand that is one subscription keeps one key whether its amounts
        # fall in one band or several: a hidden row stays hidden when an old
        # amount leaves the window, or when a one-off purchase from the same
        # brand comes and goes. Only a brand with several plans keys them by
        # price.
        if variable or whole_brand:
            key = f"{brand}:monthly"
        else:
            key = f"{brand}:{statistics.median([a for _, a in rows]):.2f}"
    else:
        annual = sum((a for _, a in rows), Decimal("0")) * 365 / window_days
        monthly = annual / 12
        key = f"{brand}:habit"
    return CardRecurringItem(
        key=key,
        brand=brand,
        kind=kind,
        merchant_names=sorted({tx.description for tx, _ in rows if tx.description}),
        account_id=last_tx.account_id,
        occurrence_count=len(rows),
        months_with_charges=_months(rows),
        first_seen_date=rows[0][0].date,
        last_seen_date=last_tx.date,
        last_amount=last_amount.quantize(Decimal("0.01")),
        monthly_cost=monthly.quantize(Decimal("0.01")),
        annual_cost=annual.quantize(Decimal("0.01")),
        amount_varies=kind == CardRecurringKindEnum.SUBSCRIPTION and variable,
        currency=currency,
        is_active=_billing(rows, today),
    )


async def _amount_billed(
    session: AsyncSession, tx: Transaction, card_currency: str, currency: str, amount: Decimal
) -> Optional[Decimal]:
    """The charge in ``currency``, preferring what the card was billed.

    A foreign purchase (ChatGPT in USD) carries the bank's own amount in the
    card's currency; when that is the workspace's, it is the real cost, with
    the bank's rate, and needs no stored FX rate.
    """
    if tx.currency != currency and card_currency == currency and tx.amount_account and tx.amount:
        return abs(amount * Decimal(str(tx.amount_account)) / Decimal(str(tx.amount)))
    return await amount_in_currency(session, tx, currency, amount)


async def detect_card_recurring(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    reference_date: Optional[date] = None,
) -> CardRecurringResponse:
    today = reference_date or app_today()
    start = today - timedelta(days=LOOKBACK_DAYS)
    workspace = await session.get(Workspace, workspace_id)
    currency = workspace.default_currency if workspace else get_settings().default_currency

    # Same exclusions the reports use (transfers, ignored rows, settlement
    # debits), on card accounts only.
    reportable = pnl_transaction_amounts(workspace_id)
    result = await session.execute(
        select(Transaction, reportable.c.amount, Account.currency)
        .join(reportable, reportable.c.transaction_id == Transaction.id)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            Transaction.workspace_id == workspace_id,
            Account.type == "credit_card",
            Transaction.type == "debit",
            Transaction.status == "posted",
            Transaction.source != "opening_balance",
            Transaction.date >= start,
            Transaction.date <= today,
        )
    )

    installments_left_out = 0
    unconverted: set[str] = set()
    by_brand: dict[str, list[tuple[Transaction, Decimal]]] = defaultdict(list)
    for tx, reportable_amount, card_currency in result.all():
        description = tx.payee or tx.description or ""
        # The mark can be on the bank's line when the payee was renamed.
        if tx.total_installments or any(
            _has_installment_mark(text, tx.date) for text in (description, tx.description or "")
        ):
            installments_left_out += 1
            continue
        if not description.strip():
            continue
        amount = await _amount_billed(
            session, tx, card_currency, currency, Decimal(str(reportable_amount))
        )
        if amount is None:
            unconverted.add(tx.currency)
            continue
        by_brand[brand_key(description)].append((tx, amount))

    items: list[CardRecurringItem] = []
    for brand, rows in by_brand.items():
        habit_rows = rows
        if len(rows) / _months(rows) <= HABIT_ONLY_ABOVE_PER_MONTH:
            bands = amount_bands(rows, amount=lambda r: r[1])
            one_off = _one_off_purchase(rows, bands)
            bill_rows = [r for r in rows if r is not one_off]
            bill_bands = [b for b in bands if b != [one_off]]
            # A brand billed every month whose amount left one band is one
            # subscription, not several stopped plans: at its current price
            # when the price moved, at its average when every bill differs.
            if (
                len(bill_bands) > 1
                and _months(bill_rows) >= HABIT_MIN_MONTHS
                and _billed_monthly(bill_rows)
            ):
                items.append(
                    _item(
                        brand,
                        CardRecurringKindEnum.SUBSCRIPTION,
                        bill_rows,
                        currency,
                        today,
                        LOOKBACK_DAYS,
                        variable=not _price_moved(bill_rows, bill_bands),
                        whole_brand=True,
                    )
                )
                continue
            habit_rows, subscription_bands = [], []
            for band in bands:
                if _is_subscription(band):
                    subscription_bands.append(band)
                else:
                    habit_rows.extend(band)
            # A store bought from regularly hits the same price now and then:
            # when the other purchases outnumber the "subscription", it is one habit.
            if (
                habit_rows
                and _months(habit_rows) >= HABIT_MIN_MONTHS
                and len(habit_rows) > sum(map(len, subscription_bands))
            ):
                habit_rows = rows
                subscription_bands = []
            # The plan still billing keeps the brand's key, with or without
            # one-off purchases beside it and while a stopped plan of the same
            # brand drops out of the window; two plans billing key by price.
            billing = [b for b in subscription_bands if _billing(b, today)]
            for band in subscription_bands:
                items.append(
                    _item(
                        brand,
                        CardRecurringKindEnum.SUBSCRIPTION,
                        band,
                        currency,
                        today,
                        LOOKBACK_DAYS,
                        whole_brand=len(subscription_bands) == 1
                        or (len(billing) == 1 and billing[0] is band),
                    )
                )
        if habit_rows and _months(habit_rows) >= HABIT_MIN_MONTHS:
            items.append(
                _item(
                    brand, CardRecurringKindEnum.HABIT, habit_rows, currency, today, LOOKBACK_DAYS
                )
            )

    # Subscriptions first, the stopped ones at the end of each kind.
    items.sort(
        key=lambda i: (
            i.kind != CardRecurringKindEnum.SUBSCRIPTION,
            not i.is_active,
            -i.annual_cost,
        )
    )
    active_subs = [i for i in items if i.kind == CardRecurringKindEnum.SUBSCRIPTION and i.is_active]
    return CardRecurringResponse(
        workspace_id=workspace_id,
        currency=currency,
        items=items,
        active_subscriptions_monthly=sum((i.monthly_cost for i in active_subs), Decimal("0")),
        active_subscriptions_annual=sum((i.annual_cost for i in active_subs), Decimal("0")),
        habits_annual=sum(
            (i.annual_cost for i in items if i.kind == CardRecurringKindEnum.HABIT), Decimal("0")
        ),
        installment_rows_left_out=installments_left_out,
        unconverted_currencies=sorted(unconverted),
    )
