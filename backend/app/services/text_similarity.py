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


#: Shorter than this, a name run together is not distinctive enough to be
#: looked for inside a statement line: "ai" or "tv" occur everywhere.
_COMPACT_MIN = 5

#: What a containment hit is worth. Every word of the shorter side found
#: in the longer one is strong evidence, but weaker than the two reading
#: the same, so it sits below 1.0 and an identical pair still ranks first
#: when a caller sorts several candidates by score.
_CONTAINED_WEIGHT = 0.9


def description_match(a: Optional[str], b: Optional[str]) -> float:
    """How alike a hand-typed name and a statement line are, either way round.

    `token_overlap` divides by the longer side, which is right for two
    statement lines and wrong for the pair recurring matching actually
    sees: a person types *Netflix* and the bank prints
    `NETFLIX.COM 866-579-7172 CA`. One word shared out of four is 0.25,
    `PAYPAL *SPOTIFY*P47A2033189708 NY` against *Spotify* is 0.0 because
    the asterisks glue the name to its neighbours, and so every real
    charge failed the 0.6 bar and sat next to its own placeholder as a
    duplicate.

    So three readings are taken and the best one kept:

      - the plain overlap, unchanged, so two statement lines still grade
        as they always did;
      - **containment**: the share of the shorter side's words found in
        the longer side, as a whole word or (for words of four letters
        or more) as the start of one, the same rule `names_account`
        trusts; a two-word name needs both words, so *Google One* does
        not take a `GOOGLE *YOUTUBE TV` charge of the same value;
      - the name run together as a substring of the line run together,
        for banks that print `YOUTUBETV` as one word.

    Words are normalised first (case, accents, punctuation), so *Disney+*
    reads as *disney* and `MIKO.AI` as two words. Order does not matter:
    the placeholder is the movement in one lookup and the candidate in
    the other.
    """
    overlap = token_overlap(a, b)
    words_a, words_b = normalize_words(a), normalize_words(b)
    if not words_a or not words_b:
        return overlap
    shorter, longer = (
        (words_a, words_b) if len(words_a) <= len(words_b) else (words_b, words_a)
    )
    wanted = set(shorter)
    printed = set(longer)
    hits = sum(
        1
        for word in wanted
        if word in printed
        or (
            len(word) >= _PREFIX_MIN
            and any(token.startswith(word) for token in printed)
        )
    )
    contained = hits / len(wanted)
    compact = "".join(shorter)
    if len(compact) >= _COMPACT_MIN and compact in "".join(longer):
        contained = 1.0
    return max(overlap, contained * _CONTAINED_WEIGHT)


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


# ---------------------------------------------------------------------------
# One bank entry's text against the row stored for it (#2388)
# ---------------------------------------------------------------------------

#: Letters NFKD does not take apart, folded by hand so "Overføring" and
#: "Overforing" read the same.
_LETTER_FOLD = str.maketrans(
    {"ø": "o", "æ": "ae", "œ": "oe", "ð": "d", "þ": "th", "ß": "ss", "ł": "l", "đ": "d"}
)

#: Words a bank prints around the merchant that name the kind of entry or a
#: field, not who was paid: Nordea's "KJØPSDATO" and "Kortnr" on a booked
#: card purchase, DNB's "Overføring" and "Tpp", the "Visa" and "NOK" of a
#: card line. Norwegian first, since those are the banks this was measured
#: on; a word goes on the list when a real pair needs it.
_BANK_LABEL_WORDS = frozenset(
    {"kjopsdato", "kortnr", "overforing", "tpp", "varekjop", "visa", "nok"}
)

#: Score at or above which two texts name the same entry, see `entry_text_score`.
ENTRY_TEXT_MATCH = 1.0

def entry_text_words(value: Optional[str]) -> list[str]:
    """The words of a bank entry's text that can name who was paid.

    Lowercased and folded (accents and Nordic letters), split on anything
    that is not a letter or a digit. Words with a digit go (card and account
    numbers, dates, times, terminal ids, amounts), and so do the bank's label
    words and a two-letter country code at the end.
    """
    if not value:
        return []
    folded = unicodedata.normalize("NFKD", value.casefold().translate(_LETTER_FOLD))
    stripped = "".join(ch for ch in folded if not unicodedata.combining(ch))
    words = [
        word
        for word in re.split(r"[^0-9a-z]+", stripped)
        if word and not any(ch.isdigit() for ch in word) and word not in _BANK_LABEL_WORDS
    ]
    if len(words) > 1 and len(words[-1]) == 2:
        words.pop()
    return words


#: The authorisation time Bank Norwegian puts first on a card hold
#: ("11-27 12:30:34 SHOP OSLO NO"); the booked entry has none.
_HOLD_TIME_STAMP = re.compile(r"^\s*\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+")


def entry_text_numbers(value: Optional[str]) -> set[str]:
    """The numbers in a bank entry's text: store and terminal numbers, card
    endings, dates, amounts. `entry_text_words` leaves them out, and so does
    this a hold's leading authorisation time."""
    if not value:
        return set()
    text = _HOLD_TIME_STAMP.sub("", value.casefold())
    return {token for token in re.split(r"[^0-9a-z]+", text) if token.isdigit()}


#: Shortest word read as the start of a longer one, see `_same_word`.
_CUT_WORD_MIN = 5


def _same_word(a: str, b: str) -> bool:
    """Equal, or one cut short of the other (Bank Norwegian sends a pending
    card purchase with the merchant cut at 15 characters)."""
    if a == b:
        return True
    shorter, longer = sorted((a, b), key=len)
    return len(shorter) >= _CUT_WORD_MIN and longer.startswith(shorter)


def entry_text_score(a: Optional[str], b: Optional[str]) -> float:
    """How far one text a bank sent for an entry is contained in the other,
    0 to 1: the share of the words of the shorter (`entry_text_words`) that
    the longer one holds, each word counted once on either side (Nordea
    repeats the merchant on a second line).

    A bank that rewrites an entry adds or drops what is around the merchant:
    a label, a card number, a date, the payment provider ("Tpp: Vipps
    Mobilepay As"), the city. What names the merchant stays, so one text's
    words are all in the other and the score is 1. Two merchants that share
    words ("ALPHA COFFEE SHOP", "BETA COFFEE SHOP") each have one the other
    lacks, and score under 1. Callers hold the amount, the direction and the
    date equal before they ask.
    """
    words_a = list(dict.fromkeys(entry_text_words(a)))
    words_b = list(dict.fromkeys(entry_text_words(b)))
    if not words_a or not words_b:
        return 0.0
    # The numbers follow the same rule: a rewording adds a card number or a
    # date, it does not change a store's number ("KIWI 505", "KIWI 512").
    numbers_a, numbers_b = entry_text_numbers(a), entry_text_numbers(b)
    fewer, more = sorted((numbers_a, numbers_b), key=len)
    if not fewer <= more:
        return 0.0
    shorter, longer = sorted((words_a, words_b), key=len)
    # Exact words pair first, so a cut word never takes the word another
    # one matches in full, and the order the texts come in does not matter.
    exact = set(shorter) & set(longer)
    rest_short = [word for word in shorter if word not in exact]
    rest_long = [word for word in longer if word not in exact]
    return (len(exact) + _entry_cut_word_pairs(rest_short, rest_long)) / len(shorter)


def _entry_cut_word_pairs(words: list[str], others: list[str]) -> int:
    """How many of ``words`` pair one to one with a word of ``others`` one
    is cut from (`_same_word`), at most: a maximum bipartite matching, so
    which word comes first never decides it."""
    paired_to: dict[int, int] = {}

    def place(i: int, seen: set[int]) -> bool:
        for j, other in enumerate(others):
            if j in seen or not _same_word(words[i], other):
                continue
            seen.add(j)
            if j not in paired_to or place(paired_to[j], seen):
                paired_to[j] = i
                return True
        return False

    return sum(place(i, set()) for i in range(len(words)))
