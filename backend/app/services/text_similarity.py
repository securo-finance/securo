"""How alike two descriptions are, in one place.

Token overlap over the longer side. It lived in `connection_service`,
where the bank-sync fuzzy merge tuned it, and was reproduced inside the
matching engine because that module is pure: it holds no session and
imports no service, so it could not reach across to a module that pulls in
models and SQLAlchemy.

Two copies of one formula drift, and this one is a threshold people tune
against. So it moves here instead: a function with no dependencies, which
the pure engine may import without giving up what makes it pure.

It is deliberately unforgiving. A bank string and a hand-typed one rarely
share tokens exactly, which is why the exact-amount signal carries the
weight and this only guards against two promises of the same value.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional


#: Shortest word taken for the cut-off start of a longer one by
#: `token_overlap(..., truncated=True)`.
_TRUNCATED_MIN = 5


def token_overlap(a: Optional[str], b: Optional[str], *, truncated: bool = False) -> float:
    """0 when nothing is shared, 1 when the words are the same set.

    With ``truncated``, a word of at least `_TRUNCATED_MIN` letters on one
    side that starts a longer word on the other counts as shared. A card hold
    can carry the merchant's name cut at a fixed width ("STAVANGER PARKE")
    that the booked entry spells out ("STAVANGER PARKERINGSSELSK"), so only
    callers comparing a hold with its booked entry ask for it. Each word
    counts once: only words left over from the exact matches pair this way,
    one with one.
    """
    if not a or not b:
        return 0.0
    tokens_a = {token for token in a.lower().split() if token}
    tokens_b = {token for token in b.lower().split() if token}
    if not tokens_a or not tokens_b:
        return 0.0
    shared = len(tokens_a & tokens_b)
    if truncated:
        shared += _cut_word_pairs(tokens_a - tokens_b, tokens_b - tokens_a)
    return shared / max(len(tokens_a), len(tokens_b))


def _is_cut_of(short: str, long: str) -> bool:
    return len(short) >= _TRUNCATED_MIN and len(short) < len(long) and long.startswith(short)


def _cut_word_pairs(left: set[str], right: set[str]) -> int:
    """The most pairs of a word in ``left`` with one in ``right`` where one
    is the cut start of the other, no word used twice (augmenting paths)."""
    pairs = {
        word: [other for other in right if _is_cut_of(word, other) or _is_cut_of(other, word)]
        for word in left
    }
    taken: dict[str, str] = {}

    def assign(word: str, seen: set[str]) -> bool:
        for other in pairs[word]:
            if other in seen:
                continue
            seen.add(other)
            if other not in taken or assign(taken[other], seen):
                taken[other] = word
                return True
        return False

    return sum(assign(word, set()) for word in sorted(left))


#: Words that name a kind of account rather than a particular one.
#: Without this list "Conta Corrente" would match every statement line
#: carrying the word *conta*, which in Brazil is most of them, and the
#: signal would be worse than not having it.
#:
#: Portuguese and English only, deliberately. These are matched against
#: what a **bank** printed, and the two languages cover the statements
#: this runs on; a Polish stopword that is nobody's account name costs a
#: reader of this list more than it buys.
_GENERIC_ACCOUNT_WORDS = frozenset(
    {
        "account",
        "accounts",
        "balance",
        "bank",
        "banco",
        "banking",
        "card",
        "cartao",
        "cash",
        "checking",
        "conta",
        "corrente",
        "credit",
        "credito",
        "current",
        "debit",
        "debito",
        "deposit",
        "deposito",
        "dinheiro",
        "investimento",
        "investment",
        "joint",
        "main",
        "money",
        "poupanca",
        "principal",
        "salario",
        "salary",
        "savings",
        "transfer",
        "transferencia",
        "wallet",
        "carteira",
    }
)

#: Below this a token is not identifying enough to be trusted on its own
#: as a substring, so it has to land as a whole word.
_PREFIX_MIN = 4


def normalize_words(value: Optional[str]) -> list[str]:
    """Lowercase, unaccented, punctuation-free words.

    Accents come off because the same bank prints the same account as
    *Itaú* in one field and *ITAU* in another, and a signal that reads one
    and not the other is a signal that works for half the statements in
    the country it was written for.
    """
    if not value:
        return []
    folded = unicodedata.normalize("NFKD", value.casefold())
    stripped = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return [word for word in re.split(r"[^0-9a-z]+", stripped) if word]


def names_account(text: Optional[str], account_name: Optional[str]) -> bool:
    """Does this text name that account?

    The one signal that reliably tells two same-amount transfers apart.
    When money leaves an account on the same day for two destinations,
    the amounts are identical, the dates are identical, and the *only*
    thing that says which is which is that one line reads
    `To FORTUNEO ACCOUNT` and the other reads `To Trade Republic`.

    Generic words are dropped first, so an account called *Conta
    Corrente* names nothing and this returns False rather than matching
    every line on the statement. What is left has to land either as a
    whole word or as the start of one, which is what catches the
    `NUBANK*IFOOD` and `fortuneo-account` shapes banks actually print
    without letting three letters match anywhere they happen to occur.
    """
    wanted = [
        word
        for word in normalize_words(account_name)
        if word not in _GENERIC_ACCOUNT_WORDS and len(word) >= 3
    ]
    if not wanted:
        return False

    printed = normalize_words(text)
    if not printed:
        return False

    exact = set(printed)
    for word in wanted:
        if word in exact:
            return True
        if len(word) >= _PREFIX_MIN and any(
            token.startswith(word) for token in printed
        ):
            return True
    return False
