import re
import unicodedata
import uuid
from collections.abc import Collection, Iterable
from datetime import timedelta
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import as_stored_amount
from app.models.account import Account
from app.models.transaction import Transaction


# One card charge as two sources write it: Nubank's statement file and its
# Open Finance feed (Pluggy). Applied to the normalized text of both sides,
# on credit card accounts only: on a checking account "Estorno de Pix" is a
# reversal, not the "Pix" it reverses.
_CARD_SPELLINGS = (
    # The feed names a refund "Estorno de <charge>"; the file repeats the
    # charge's text on the credit. The type tells a refund from the charge.
    (re.compile(r"^estorno de "), ""),
    # The file adds the payment method: "Uber - NuPay" is the feed's "Uber".
    (re.compile(r" nupay$"), ""),
    # "<merchant> - Parcela 1/12" in the file, "<merchant> 1/12" in the feed.
    (re.compile(r" parcela (\d+ \d+)$"), r" \1"),
)
# The file names the purchase the tax is on, in quotes; the feed only says it
# is on one. Matched before punctuation is dropped, so other IOF (on credit,
# on a withdrawal) stays distinct. The quoted form normalizes to the feed's
# text plus the merchant after a "|" (never left in normalized text): it
# matches the feed's text, and another quoted IOF only for the same merchant.
_QUOTED_IOF = re.compile(r'^\s*iof de ["\u201c\u201d](.+)["\u201c\u201d]\s*$')
_IOF_ON_PURCHASE = "iof de compra internacional"


def _collapse(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def _normalize_description(value: str | None, *, card: bool = False) -> str:
    text = unicodedata.normalize("NFKD", (value or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    if card and (quoted := _QUOTED_IOF.match(text)):
        return f"{_IOF_ON_PURCHASE}|{_collapse(quoted[1])}"
    text = _collapse(text)
    if card:
        for pattern, replacement in _CARD_SPELLINGS:
            text = pattern.sub(replacement, text)
    return text


def _normalized_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    # A quoted IOF against the feed's text, which names no merchant.
    return ("|" in a) != ("|" in b) and a.partition("|")[0] == b.partition("|")[0]


def _quoted_merchants(texts: Iterable[str]) -> set[str]:
    return {text.partition("|")[2] for text in texts if "|" in text}


def descriptions_match(a: str | None, b: str | None, *, card: bool = False) -> bool:
    """Match only normalized merchant text; never infer from shared fragments."""
    return _normalized_match(
        _normalize_description(a, card=card), _normalize_description(b, card=card)
    )


async def find_unique_transaction_match(
    session: AsyncSession,
    account_id: uuid.UUID,
    txn_data,
    sources: Collection[str],
    *,
    date_tolerance_days: int = 3,
    unclaimed_only: bool = False,
    exclude_ids: Collection[uuid.UUID] = (),
    exclude_external_ids: Collection[str] = (),
    candidates: Optional[Iterable[Transaction]] = None,
    card: Optional[bool] = None,
) -> Optional[Transaction]:
    """Return one unambiguous imported/provider counterpart, never a guess.

    `candidates`, when given, stands in for the query: every row of the
    account under `sources` within reach of `txn_data`, loaded once by a
    caller that asks about many rows of one account (an import). They are
    filtered here on the same terms the query uses, amounts compared as the
    column stores them: the query rounded the bound amount to the column's
    scale before matching (issue #616).

    `card` says whether the account is a credit card, whose charges the
    statement file and the feed spell differently; left out, it is read
    from the account when a row is in reach.
    """
    date_lo = txn_data.date - timedelta(days=date_tolerance_days)
    date_hi = txn_data.date + timedelta(days=date_tolerance_days)
    if candidates is not None:
        amount = as_stored_amount(txn_data.amount)
        found = [
            candidate
            for candidate in candidates
            if candidate.account_id == account_id
            and candidate.source in sources
            and as_stored_amount(candidate.amount) == amount
            and candidate.type == txn_data.type
            and date_lo <= candidate.date <= date_hi
            and not (unclaimed_only and candidate.raw_data is not None)
            and candidate.id not in exclude_ids
            and (
                not exclude_external_ids
                or candidate.external_id is None
                or candidate.external_id not in exclude_external_ids
            )
        ]
    else:
        statement = select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source.in_(sources),
            Transaction.amount == txn_data.amount,
            Transaction.type == txn_data.type,
            Transaction.date >= date_lo,
            Transaction.date <= date_hi,
        )
        if unclaimed_only:
            statement = statement.where(Transaction.raw_data.is_(None))
        if exclude_ids:
            statement = statement.where(Transaction.id.not_in(exclude_ids))
        if exclude_external_ids:
            statement = statement.where(
                or_(
                    Transaction.external_id.is_(None),
                    Transaction.external_id.not_in(exclude_external_ids),
                )
            )
        found = list((await session.execute(statement)).scalars().all())

    if card is None:
        card = bool(found) and (
            await session.scalar(select(Account.type).where(Account.id == account_id))
        ) == "credit_card"
    is_card = bool(card)
    incoming_texts = [
        normalized
        for value in (
            txn_data.description,
            getattr(txn_data, "payee", None),
            getattr(txn_data, "payee_raw", None),
        )
        if (normalized := _normalize_description(value, card=is_card))
    ]
    incoming_merchants = _quoted_merchants(incoming_texts)

    def texts_of(candidate: Transaction) -> list[str]:
        return [
            normalized
            for value in (candidate.description, candidate.original_description, candidate.payee)
            if (normalized := _normalize_description(value, card=is_card))
        ]

    matches: list[Transaction] = []
    strict: list[Transaction] = []
    for candidate in found:
        texts = texts_of(candidate)
        merchants = _quoted_merchants(texts)
        if incoming_merchants and merchants and not incoming_merchants & merchants:
            # The IOF of another purchase, whatever generic text it also kept.
            continue
        if any(_normalized_match(incoming, text) for incoming in incoming_texts for text in texts):
            matches.append(candidate)
            if set(incoming_texts) & set(texts):
                strict.append(candidate)
    if len(matches) <= 1:
        return matches[0] if matches else None
    # A row naming the same text (the same merchant's IOF) before one that
    # only says it is an IOF on a purchase. Indistinguishable candidates form
    # a multiset: consume one deterministically; the caller's exclusions
    # prevent reusing it. Rows naming different purchases are not
    # indistinguishable, even when each kept the generic IOF text in another
    # field: taking one would be a guess.
    pool = strict or matches
    if len({frozenset(_quoted_merchants(texts_of(c))) for c in pool}) > 1:
        return None
    return min(pool, key=lambda candidate: str(candidate.id))
