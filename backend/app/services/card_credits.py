"""What a credit on a credit card is, and when its bill closed."""

import calendar
from datetime import date
from decimal import Decimal
from typing import Optional

from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import CARD_PAYMENT, CARD_REFUND, Transaction
from app.services.text_similarity import normalize_words

#: Pluggy raw categories that identify a credit-card bill payment (debt
#: repayment) rather than a merchant refund.
_CARD_PAYMENT_RAW_CATEGORIES = frozenset({
    "credit card payment",
    "transfer",
    "transfers",
    "wire transfers",
    "same person transfer",
})

#: Normalized token prefixes that mark a credit on a credit card as a
#: refund/reversal rather than a bill payment. Checked before payment keywords
#: so wording like "ESTORNO PAGAMENTO" stays a refund.
_CARD_REFUND_PREFIXES = (
    "estorn",
    "refund",
    "reembols",
    "devoluc",
    "devolv",
    "chargeback",
    "cashback",
    "cancel",
    "revers",
)

#: Normalized whole tokens that mark a credit on a credit card as a bill
#: payment (Brazilian and English statement wording).
_CARD_PAYMENT_WORDS = frozenset({
    "pagamento",
    "pagto",
    "pgto",
    "payment",
    "autopay",
})


def compute_bill_close_date(due_date: date, close_day: Optional[int]) -> date:
    """The cycle's close date — when the bank snapshots the bill and applies
    finance charges. We don't get this from the provider directly; we derive
    it as "the most recent statement_close_day on or before the bill's
    due_date" (a few days before due, the typical close-to-due gap). When
    the account has no close_day configured we fall back to due_date.

    Why this date, not due_date: charges accrue at close, before the user
    pays the bill. Stamping them at due_date makes them appear chronologically
    after the payment in the tx list, which doesn't match real bank semantics.
    """
    if not close_day:
        return due_date
    last = calendar.monthrange(due_date.year, due_date.month)[1]
    same_month = date(due_date.year, due_date.month, min(close_day, last))
    if same_month <= due_date:
        return same_month
    if due_date.month == 1:
        py, pm = due_date.year - 1, 12
    else:
        py, pm = due_date.year, due_date.month - 1
    plast = calendar.monthrange(py, pm)[1]
    return date(py, pm, min(close_day, plast))


def reported_closing_date(bill: CreditCardBill) -> Optional[date]:
    """The closing date the provider gives the bill, or None."""
    raw = bill.raw_data if isinstance(bill.raw_data, dict) else None
    if raw is not None:
        for key in ("billClosingDate", "closingDate"):
            value = raw.get(key)
            if isinstance(value, str) and len(value) >= 10:
                try:
                    return date.fromisoformat(value[:10])
                except ValueError:
                    continue
    return None


def bill_closing_date(
    bill: CreditCardBill, statement_close_day: Optional[int]
) -> Optional[date]:
    """Statement closing date for a CreditCardBill, or None when unknown."""
    reported = reported_closing_date(bill)
    if reported is not None:
        return reported
    if statement_close_day:
        return compute_bill_close_date(bill.due_date, statement_close_day)
    return None


def tx_amount_in_account_currency(tx: Transaction, account_currency: str) -> Decimal:
    """Transaction magnitude in its account's currency (ADR 0027).

    Matches ``amount_in_account_currency`` in ``_query_filters.py``: an
    unconverted foreign row contributes zero instead of being read 1:1.
    """
    if (tx.currency or "").upper() == (account_currency or "").upper():
        return abs(Decimal(str(tx.amount)))
    if tx.amount_account is not None:
        return abs(Decimal(str(tx.amount_account)))
    return Decimal("0")


def _tx_words(tx: Transaction) -> set[str]:
    return set(normalize_words(tx.original_description)) | set(
        normalize_words(tx.description)
    )


def is_card_refund(tx: Transaction) -> bool:
    """The bank's word when it gave one, the description's otherwise."""
    if tx.card_credit_kind is not None:
        return tx.card_credit_kind == CARD_REFUND
    return any(word.startswith(_CARD_REFUND_PREFIXES) for word in _tx_words(tx))


def is_card_payment_credit(tx: Transaction, category: Optional[Category]) -> bool:
    """Whether a credit-card ``credit`` row is a bill payment (not a refund).

    Bill payments settle debt oldest-first (first any unpaid prior closed bill,
    then the current open cycle). Refunds reduce the current open cycle
    directly so a refund within the cycle cancels its charges even before the
    previous bill is paid. What the bank says the credit is comes before the
    pair, the category and the wording.
    """
    if tx.card_credit_kind is not None:
        return tx.card_credit_kind == CARD_PAYMENT
    if tx.transfer_pair_id is not None:
        return True
    if category is not None and category.treat_as_transfer:
        return True
    words = _tx_words(tx)
    if any(word.startswith(_CARD_REFUND_PREFIXES) for word in words):
        return False
    raw = tx.raw_data if isinstance(tx.raw_data, dict) else None
    if raw is not None:
        raw_cat = raw.get("category")
        if isinstance(raw_cat, str):
            raw_cat_lower = raw_cat.strip().lower()
            if (
                raw_cat_lower in _CARD_PAYMENT_RAW_CATEGORIES
                or "credit card payment" in raw_cat_lower
            ):
                return True
    if _CARD_PAYMENT_WORDS.intersection(words):
        return True
    if {"debito", "automatico"} <= words or {"deb", "aut"} <= words:
        return True
    return False
