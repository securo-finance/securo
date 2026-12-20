"""Match recurring bills to the real transactions that pay them (issue #116).

A recurring bill (rent, a subscription) is charged to a bank account or credit
card, and bank sync then imports that charge as its own transaction. Without
linking, the user ends up with two rows: the bill's generated placeholder and
the synced charge. This service reconciles the two.

## What changed, and what did not

The judgement used to live here as constants and a hand-rolled comparison.
It now lives in `reconciliation_engine`, under policy documents in
`reconciliation_policy`; the same decider an invoice goes through, because
**an invoice and a scheduled occurrence are the same kind of promise**: money
that is expected, waiting for the movement that confirms it.

**The decisions are unchanged, deliberately.** Same account, same direction,
exact amount, three days before and five after (two and two for a weekly bill,
five either side against a placeholder), description token-overlap at 0.6, and
the better-matching candidate wins rather than both being refused. This lands
under bills that have been reconciling this way since #116, and a matcher that
started finding pairs it used to miss would be a behaviour change nobody asked
for. What is gained today is only that those numbers are now reachable: a
threshold buried in a module is a threshold no one can ever be shown or offered.

The amount is part of that. The queries no longer filter on it, because a
filter in SQL decides before the policy is consulted and so would silently
defeat a workspace that allows a tolerance (a USD subscription on a EUR card
is never the same figure twice). The shipped rule is still exact, so the
engine rejects a different amount just as the query used to. Where a rule
does link on an approximate amount it must say `unique_candidate`, and since
these lookups ask the engine about one candidate at a time, that guard is
enforced here instead: two fits under such a rule are a question, not a pick.
Nor does this module pick the date range: the queries read it off the policy
(`_date_reach`), so a window a workspace has widened reaches the candidates
instead of being cut off before the policy sees them.

The queries stay here, because they are what differs: three lookups, in two
directions, over two tables. Only the verdict is shared.

One dormant edge is worth naming: a bill of zero is now never matched, because
a promise with nothing outstanding is not a candidate. Nothing reaches it:
banks do not post charges of zero, but it is a difference rather than an
identity.
"""
import copy
from contextlib import contextmanager
import unicodedata
import uuid
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from collections.abc import Generator
from typing import Any, Callable, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.services import reconciliation_policy, reconciliation_rule_service
from app.services.reconciliation_engine import Expectation, Movement, evaluate

# Real-transaction sources a recurring charge can arrive under. Excludes
# "recurring" itself: that is the generated placeholder, handled separately.
_REAL_SOURCES = ("sync", "import", "ofx", "csv", "manual")


def _at_the_charge(
    promise: Expectation, amount: Decimal, currency: str
) -> Expectation:
    """The same promise, read in the money the charge actually moved.

    A bill kept in a foreign currency (a USD subscription on a VND or BRL
    card) is charged in the account's currency at that month's rate, so both
    its amount and its currency move every month and the engine, which never
    converts, refuses it on both counts (#1073). The promise is therefore
    offered under the charge's own amount and currency. Every other
    condition the workspace's rule carries still decides: whether the rule
    is enabled at all, the window, the description similarity, the account
    and the direction.
    """
    return replace(promise, amount=amount, currency=currency)


async def _promise_at_the_charge(
    session: AsyncSession,
    promise: Expectation,
    payee_id: Optional[uuid.UUID],
    amount: Decimal,
    currency: str,
    on: date,
) -> Optional[Expectation]:
    """`_at_the_charge`, except for a bill with an expected payee.

    Its payee can stand in for the description check, so the amount is all
    that is left to tell its charge from any other the same payee sends: the
    promise is converted at a stored rate and compared under the bill's
    tolerance. With no rate there is nothing to compare, so None, and the
    charge is left for a person to answer.
    """
    if payee_id is None:
        return _at_the_charge(promise, amount, currency)
    from app.services.fx_rate_service import convert_or_none

    try:
        expected, _ = await convert_or_none(
            session, promise.amount, promise.currency, currency, on, allow_fetch=False,
        )
    except InvalidOperation:
        return None
    if expected is None:
        return None
    return replace(promise, amount=expected, currency=currency)


def _only_fit(fits: list) -> Optional[Any]:
    """One candidate or none: a rate-blind match is not worth guessing at."""
    return fits[0] if len(fits) == 1 else None


def _date_reach(policy: dict[str, Any]) -> tuple[int, int]:
    """How far before and after its expectation any rule lets a movement sit.

    Only the SQL date range is cut with it; the policy still decides, per
    candidate. Read off the policy itself, so the query can never be
    narrower than a rule a workspace has widened, nor drift from it.
    """
    before = after = 0
    for strategy in policy.get("strategies", []):
        if not strategy.get("enabled", True):
            continue
        window = strategy.get("when", {}).get("date") or {}
        before = max(before, int(window.get("before_days", 0)))
        after = max(after, int(window.get("after_days", 0)))
    return before, after


def _fold(text: str) -> str:
    """Lower-cased, accents dropped, whitespace collapsed: how keywords compare."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.lower().split())


def keyword_hit(recurring: RecurringTransaction, description: Optional[str]) -> bool:
    """Whether a bank description names this bill through its match keywords.

    A bank prints what it prints: a salary arrives as "Transferência
    Recebida", nothing like the "Salário" the bill is called, and description
    similarity can never link the two. The keywords are the person telling us
    what their bank writes, so a hit stands in for the similarity check.
    """
    if not recurring.match_keywords or not description:
        return False
    text = _fold(description)
    # A keyword is compared folded, so it is dropped when folding leaves
    # nothing of it (a lone accent like "´"): an empty string sits in every
    # description and would match them all.
    folded = (_fold(keyword) for keyword in recurring.match_keywords.split(","))
    return any(keyword in text for keyword in folded if keyword)


def _bill_policy(
    policy: dict[str, Any],
    recurring: RecurringTransaction,
    description: Optional[str] = None,
    late_side: str = "after_days",
) -> dict[str, Any]:
    """The policy as it applies to one bill.

    ``grace_days`` widens the side of the window on which a late charge sits,
    which is ``after_days`` when the charge is the movement and the occurrence
    the expectation, and ``before_days`` the other way round. A keyword hit on
    ``description`` drops the description check. ``amount_tolerance_percent``
    lets the amount differ by that much (a rent that carries the month's
    utilities), and because an approximate amount can fit more than one
    charge, the rule then asks for a single candidate. Returned unchanged (not
    copied) when none applies.
    """
    from app.services.recurring_transaction_service import (
        grace_days_for,
        late_window_for,
    )

    grace = grace_days_for(recurring)
    tolerance = Decimal(recurring.amount_tolerance_percent or 0)
    hit = keyword_hit(recurring, description)
    if not grace and not hit and not tolerance and not recurring.payee_id:
        return policy
    policy = copy.deepcopy(policy)
    for strategy in policy.get("strategies", []):
        when = strategy.get("when", {})
        window = when.get("date")
        if grace and window is not None:
            # The rule's own lateness plus the grace, kept shorter than a
            # weekly or biweekly period (late_window_for).
            late = late_window_for(recurring, window.get(late_side, 0))
            when["date"] = {**window, late_side: late}
        if hit:
            when.pop("description_similarity", None)
        amount = when.get("amount") or {"match": "exact"}
        if tolerance and amount.get("match", "exact") in ("exact", "tolerance"):
            current = Decimal(str(amount.get("percent", "0")))
            # Only how close the money must be changes: a workspace's own
            # limits on the amount (min, max) still hold, so a tolerance
            # never lets a charge past a cap the rule sets.
            when["amount"] = {
                **amount, "match": "tolerance", "percent": str(max(current, tolerance)),
            }
            when["unique_candidate"] = True
    if recurring.payee_id:
        policy = reconciliation_rule_service.with_expected_payee(policy, recurring.payee_id)
    return policy


def _pick_judged(
    linked: list[tuple[Any, Any, dict[str, Any]]], composed: dict[str, Any]
) -> tuple[Any, bool]:
    """``pick_linked`` for candidates each judged under a policy of its own.

    Each candidate was judged under its bill's ``_bill_policy``, which asks
    for a single candidate when the bill matches on an approximate amount,
    and ``composed`` knows nothing of that. So when several candidates linked
    under the winning rule and any of them did so under such a policy, none
    wins: the charge goes to a person, as it would for one bill with two
    close charges.

    Returns the winner and whether the pick was refused as ambiguous, which
    is not the same as nothing linking: a caller with a fallback pass must
    not let it choose what this one refused.
    """
    winner, rivals = reconciliation_rule_service.pick_linked(
        [(candidate, decision) for candidate, decision, _ in linked], composed
    )
    if len(rivals) < 2:
        return winner, False
    if winner is None:
        return None, True
    policies = {id(candidate): policy for candidate, _, policy in linked}
    for candidate, decision in rivals:
        strategy = next(
            (s for s in policies[id(candidate)].get("strategies", []) if s["id"] == decision.strategy),
            {},
        )
        if strategy.get("when", {}).get("unique_candidate", False):
            return None, True
    return winner, False


def _pick_across_bills(
    linked: list[tuple[Any, Any, dict[str, Any]]], composed: dict[str, Any]
) -> Any:
    """``_pick_judged`` for candidates that each belong to a different bill."""
    return _pick_judged(linked, composed)[0]


def _as_movement(transaction: Transaction) -> Movement:
    return Movement(
        amount=Decimal(transaction.amount or 0),
        currency=transaction.currency or "",
        direction=transaction.type,
        when=transaction.date,
        description=transaction.description,
        counterparty=transaction.payee,
        payee_id=transaction.payee_id,
        account_id=transaction.account_id,
        source=transaction.source,
    )


def _as_occurrence(
    recurring: RecurringTransaction, when: date
) -> Expectation:
    """One expected occurrence of a bill, as the engine sees it.

    `when` is passed rather than read off the row because the caller knows
    which occurrence is in question: the one being generated, or the next one
    due, adjusted for a weekend.
    """
    return Expectation(
        kind="recurring",
        id=recurring.id,
        amount=Decimal(recurring.amount or 0),
        currency=recurring.currency,
        direction=recurring.type,
        when=when,
        description=recurring.description,
        payee_id=recurring.payee_id,
        account_id=recurring.account_id,
    )


def _best_movement(
    candidates,
    expectation: Expectation,
    policy: dict,
    alternative_descriptions: Optional[dict[uuid.UUID, str]] = None,
    policy_for: Optional[Callable[[Transaction], dict]] = None,
) -> tuple[Optional[Transaction], bool]:
    """The charge that best answers one expected occurrence.

    The engine takes one movement and many promises; here it is the other way
    round, so it is asked once per candidate and the answers are ranked: the
    earlier rule first, then the best score. Two subscriptions of the same
    value on one account are told apart by their description, not refused,
    unless the rule that linked them asks for a single candidate. On an equal
    score the first candidate passed in wins, and the callers pass them nearest
    first.

    `alternative_descriptions` gives a candidate a second wording to be scored
    by when the first one does not link. A generated placeholder answers to the
    wording it was written with even after a `set_description` rule rewrote it:
    the charge at the bank still carries that text, so both must be offered or
    a renamed placeholder could never be found by it.

    `policy_for` gives a candidate the policy as its bill reads it (grace days,
    match keywords, amount tolerance); without it every candidate is judged
    under `policy`. The ranking keeps each candidate's own policy, so a bill
    that matches on an approximate amount still asks for a single candidate.

    Returns the winner and whether the pick was refused as ambiguous.
    """
    linked = []
    for candidate in candidates:
        if candidate.is_ignored:
            continue
        candidate_policy = policy_for(candidate) if policy_for else policy
        decision = _evaluate_candidate(
            _as_movement(candidate),
            expectation,
            candidate_policy,
            (alternative_descriptions or {}).get(candidate.id),
        )
        if decision.port == "linked":
            linked.append((candidate, decision, candidate_policy))
    return _pick_judged(linked, policy)


def _evaluate_candidate(
    movement: Movement,
    expectation: Expectation,
    policy: dict,
    alternative_description: Optional[str] = None,
) -> Any:
    """Judge one candidate, retrying it under a second wording if it did not link.

    Only a wording that differs from the first is worth a second pass, and only
    when the first pass linked nothing: a candidate the rule already refused on
    the amount or the date is not rescued by the description.
    """
    decision = evaluate(movement, [expectation], policy)
    if (
        decision.port != "linked"
        and alternative_description
        and alternative_description != movement.description
    ):
        decision = evaluate(
            replace(movement, description=alternative_description),
            [expectation],
            policy,
        )
    return decision


async def occurrence_reach(
    session: AsyncSession, workspace_id: uuid.UUID, frequency: str,
) -> tuple[int, int]:
    """Days a charge may sit before and after an occurrence it fulfills."""
    return _date_reach(
        await reconciliation_rule_service.resolve_recurring(session, workspace_id, frequency)
    )


async def find_real_tx_for_occurrence(
    session: AsyncSession,
    recurring: RecurringTransaction,
    occurrence_date: date,
) -> Optional[Transaction]:
    """Find an unlinked real transaction that fulfills this bill's occurrence.

    Used by generate_pending: instead of writing a duplicate placeholder for an
    occurrence a real charge already covers, link that charge to the bill.
    """
    resolved = await reconciliation_rule_service.resolve_recurring(
        session, recurring.workspace_id, recurring.frequency
    )
    policy = _bill_policy(resolved, recurring)
    # The charge is the movement and the occurrence the expectation, so the
    # charge may be up to `before` days earlier than the occurrence, or `after`
    # days later.
    before, after = _date_reach(policy)
    result = await session.execute(
        select(Transaction).where(
            # Sync can move the account to another workspace; its charges
            # then belong there and never link to this bill.
            Transaction.workspace_id == recurring.workspace_id,
            Transaction.account_id == recurring.account_id,
            Transaction.recurring_transaction_id.is_(None),
            Transaction.source.in_(_REAL_SOURCES),
            Transaction.currency == recurring.currency,
            Transaction.type == recurring.type,
            Transaction.date >= occurrence_date - timedelta(days=before),
            Transaction.date <= occurrence_date + timedelta(days=after),
        )
    )
    # The score only reads the description, so two charges can tie, and with a
    # window as long as the billing period that is no rare thing. Looking at
    # the nearest first makes the nearest win the tie rather than the database;
    # at equal distance the earlier wins, a fixed order rather than the
    # database's.
    nearest = sorted(
        result.scalars(),
        key=lambda tx: (abs((tx.date - occurrence_date).days), tx.date, tx.id),
    )
    def policy_for(tx: Transaction) -> dict:
        # A match keyword in the charge's description drops the similarity
        # check. Built from the rule as resolved, not from `policy`, which
        # already carries the bill's grace: adapting it again would add the
        # grace twice.
        if keyword_hit(recurring, tx.description):
            return _bill_policy(resolved, recurring, tx.description)
        return policy

    occurrence = _as_occurrence(recurring, occurrence_date)
    found, refused = _best_movement(nearest, occurrence, policy, policy_for=policy_for)
    if found is not None or refused:
        return found

    # A bill in a currency other than its account's is charged in the
    # account's currency, which the policy never links (#1073).
    account = await session.get(Account, recurring.account_id)
    if account is None or not account.currency or account.currency == recurring.currency:
        return None
    result = await session.execute(
        select(Transaction).where(
            Transaction.workspace_id == recurring.workspace_id,
            Transaction.account_id == recurring.account_id,
            Transaction.recurring_transaction_id.is_(None),
            Transaction.source.in_(_REAL_SOURCES),
            Transaction.currency == account.currency,
            Transaction.type == recurring.type,
            Transaction.date >= occurrence_date - timedelta(days=before),
            Transaction.date <= occurrence_date + timedelta(days=after),
        )
    )
    fits = []
    for charge in result.scalars():
        if charge.is_ignored:
            continue
        promise = await _promise_at_the_charge(
            session, occurrence, recurring.payee_id,
            Decimal(charge.amount or 0), charge.currency or "", charge.date,
        )
        if promise is None:
            continue
        decision = evaluate(_as_movement(charge), [promise], policy_for(charge))
        if decision.port == "linked":
            fits.append(charge)
    return _only_fit(fits)


MAX_GRACE_DAYS = 15  # the most grace_days a bill may carry


def _placeholder_reach(policy: dict[str, Any], composed: dict[str, Any]) -> tuple[int, int]:
    """Days before and after a charge the placeholder query has to reach.

    The two passes of `find_placeholder_for_incoming` read the window in
    opposite directions, so it is the wider of the two on each side.
    Narrowing for frequency only ever shrinks a window, so the unnarrowed
    rule is an upper bound. A bill's grace days only widen the side where
    the placeholder sits before the charge, by at most `MAX_GRACE_DAYS`.
    """
    p_before, p_after = _date_reach(policy)
    r_before, r_after = _date_reach(composed)
    return max(p_before, r_after) + MAX_GRACE_DAYS, max(p_after, r_before)


def _placeholders_query(account_id: uuid.UUID, date_lo: date, date_hi: date):
    """Generated rows of an account still waiting for their charge, with
    their bill, whose own rules judge the match."""
    return (
        select(Transaction, RecurringTransaction)
        .join(
            RecurringTransaction,
            RecurringTransaction.id == Transaction.recurring_transaction_id,
        )
        .where(
            Transaction.account_id == account_id,
            Transaction.source == "recurring",
            Transaction.recurring_transaction_id.is_not(None),
            Transaction.external_id.is_(None),
            Transaction.date >= date_lo,
            Transaction.date <= date_hi,
        )
    )


@dataclass
class IncomingMatchPool:
    """What the recurring lookups of one batch read, loaded once.

    An import asks both lookups about every row of one account. The
    workspace's recurring rule, the account's bills and its placeholders
    near the batch's dates are read here once, and each row is then judged
    in memory on the same terms the per-row queries use. The objects are the
    session's own, so a placeholder an earlier row upgraded (it is no longer
    `source="recurring"`) or a bill it advanced is seen as it now is.
    """

    composed: dict[str, Any]
    placeholders: list[tuple[Transaction, RecurringTransaction]]
    bills: list[RecurringTransaction]

    def placeholders_between(self, date_lo, date_hi, tx_type, currency_fits):
        return [
            (placeholder, bill)
            for placeholder, bill in self.placeholders
            if placeholder.source == "recurring"
            and placeholder.recurring_transaction_id is not None
            and placeholder.external_id is None
            and placeholder.type == tx_type
            and currency_fits(placeholder.currency)
            and date_lo <= placeholder.date <= date_hi
        ]


async def load_incoming_pool(
    session: AsyncSession,
    user_id: uuid.UUID,
    account: Account,
    first_date: date,
    last_date: date,
) -> IncomingMatchPool:
    """Read once what the lookups below need for charges dated in
    [first_date, last_date] on `account`."""
    composed = await reconciliation_rule_service.resolve(
        session, account.workspace_id, reconciliation_policy.MATCH_RECURRING["node"]
    )
    reach_before, reach_after = _placeholder_reach(
        reconciliation_policy.default_policy("reconciliation.match_placeholder"),
        composed,
    )
    placeholders = await session.execute(
        _placeholders_query(
            account.id,
            first_date - timedelta(days=reach_before),
            last_date + timedelta(days=reach_after),
        )
    )
    bills = await session.execute(
        select(RecurringTransaction).where(
            RecurringTransaction.user_id == user_id,
            RecurringTransaction.account_id == account.id,
            RecurringTransaction.is_active.is_(True),
        )
    )
    return IncomingMatchPool(
        composed=composed,
        placeholders=[(row[0], row[1]) for row in placeholders.all()],
        bills=list(bills.scalars().all()),
    )


async def find_placeholder_for_incoming(
    session: AsyncSession,
    account_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    tx_type: str,
    tx_date: date,
    description: Optional[str],
    *,
    pool: Optional[IncomingMatchPool] = None,
    payee_id: Optional[uuid.UUID] = None,
) -> Optional[Transaction]:
    """Find an unmatched generated placeholder this incoming charge fulfills.

    Placeholders carry ``source="recurring"`` and a ``recurring_transaction_id``
    but no ``external_id`` yet. The caller upgrades the matched row in place to
    the synced/imported charge, preserving the recurring link (no duplicate).

    Inverted from the rest of the module: the placeholder is the thing being
    searched for, so the incoming charge plays the part of the promise and each
    placeholder is scored against it. The shipped window is symmetric here: a
    placeholder was written for one specific occurrence, so unlike a bill it has
    no neighbour to be confused with.

    The shipped placeholder rule judges first and is exact. When it links
    nothing, the placeholders are judged again the way the workspace's
    recurring rule is written: the charge is the movement and each placeholder
    the occurrence it answers, because the placeholder is an occurrence of its
    bill. A workspace that lets the bill match a charge of a slightly
    different amount means the placeholder too, or the charge would be written
    next to it instead, and the rule's window and tolerance only mean what
    they say read that way round.

    The two passes read the window in opposite directions (the placeholder is
    the movement in one, the expectation in the other), so the query reaches as
    far as the wider of the two on each side and the policies decide from
    there. The workspace's rule is resolved before the query for that reason.

    A placeholder's current description is not the only wording it answers to.
    A rule may have rewritten it since it was generated (`set_description`),
    and the charge at the bank still carries the wording the placeholder was
    written with, which `set_description` keeps in `original_description`.
    Both are offered to the engine in each pass, the current text first, so a
    renamed placeholder is found by the charge it was written for. The bill's
    own description is deliberately not read here: it is today's wording, and
    an occurrence carries the one it was generated with.
    """
    account = await session.get(Account, account_id)
    if account is None:
        return None
    policy = reconciliation_policy.default_policy("reconciliation.match_placeholder")
    composed = (
        pool.composed
        if pool is not None
        else await reconciliation_rule_service.resolve(
            session,
            account.workspace_id,
            reconciliation_policy.MATCH_RECURRING["node"],
        )
    )
    reach_before, reach_after = _placeholder_reach(policy, composed)
    date_lo = tx_date - timedelta(days=reach_before)
    date_hi = tx_date + timedelta(days=reach_after)
    if pool is not None:
        found_rows = pool.placeholders_between(
            date_lo, date_hi, tx_type, lambda c: c == currency
        )
    else:
        result = await session.execute(
            _placeholders_query(account_id, date_lo, date_hi).where(
                Transaction.currency == currency, Transaction.type == tx_type
            )
        )
        found_rows = result.all()
    # The score only reads the description, so tied placeholders go to the
    # nearest in date, which both passes honour by seeing it first; at equal
    # distance the earlier wins, a fixed order rather than the database's.
    rows = sorted(
        found_rows,
        key=lambda row: (abs((row[0].date - tx_date).days), row[0].date, row[0].id),
    )
    incoming = Expectation(
        kind="recurring",
        id=uuid.uuid4(),
        amount=amount,
        currency=currency,
        direction=tx_type,
        when=tx_date,
        description=description,
        payee_id=payee_id,
        account_id=account_id,
    )
    charge = Movement(
        amount=amount,
        currency=currency,
        direction=tx_type,
        when=tx_date,
        description=description,
        payee_id=payee_id,
        account_id=account_id,
    )
    bills = {row[0].id: row[1] for row in rows}
    # Here the placeholder is the movement and the charge the expectation, so
    # a charge that arrives late leaves the placeholder *before* it.
    found, refused = _best_movement(
        [row[0] for row in rows if not row[1].payee_id],
        incoming,
        policy,
        {row[0].id: row[0].original_description for row in rows},
        policy_for=lambda placeholder: _bill_policy(
            policy, bills[placeholder.id], description, late_side="before_days"
        ),
    )
    # Two placeholders this charge fits equally under a bill's tolerance are a
    # question for a person: no later pass may answer it by picking one.
    if refused:
        return None
    if found is None and rows:
        found = _placeholder_under_workspace_rule(rows, charge, composed)
    if found is not None:
        return found

    # A placeholder for a bill kept in another currency, answered by a
    # charge in the account's own currency (#1073). The caller takes the
    # charge's amount and currency onto the row. The placeholder is offered
    # to the workspace's rule in the charge's currency, so a disabled rule
    # still links nothing.
    if not account.currency or currency != account.currency:
        return None
    if pool is not None:
        foreign_rows = pool.placeholders_between(
            date_lo, date_hi, tx_type, lambda c: c is not None and c != currency
        )
    else:
        result = await session.execute(
            _placeholders_query(account_id, date_lo, date_hi).where(
                Transaction.currency != currency, Transaction.type == tx_type
            )
        )
        foreign_rows = result.all()
    fits = []
    for placeholder, bill in foreign_rows:
        if placeholder.is_ignored:
            continue
        promise = await _promise_at_the_charge(
            session, replace(_as_placeholder(placeholder), payee_id=bill.payee_id),
            bill.payee_id, amount, currency, tx_date,
        )
        if promise is None:
            continue
        narrowed = _bill_policy(
            reconciliation_rule_service.narrow_for_frequency(composed, bill.frequency),
            bill,
            description,
        )
        decision = evaluate(charge, [promise], narrowed)
        if (
            decision.port != "linked"
            and placeholder.original_description
            and placeholder.original_description != promise.description
        ):
            decision = evaluate(
                charge,
                [replace(promise, description=placeholder.original_description)],
                narrowed,
            )
        if decision.port == "linked":
            fits.append(placeholder)
    return _only_fit(fits)


def _as_placeholder(placeholder: Transaction) -> Expectation:
    """A generated row as the promise it stands for."""
    return Expectation(
        kind="recurring",
        id=placeholder.id,
        amount=Decimal(placeholder.amount or 0),
        currency=placeholder.currency,
        direction=placeholder.type,
        when=placeholder.date,
        description=placeholder.description,
        account_id=placeholder.account_id,
    )


def _placeholder_under_workspace_rule(
    rows, charge: Movement, composed: dict
) -> Optional[Transaction]:
    """The second pass of `find_placeholder_for_incoming`: the charge is the
    movement and each placeholder the occurrence it answers."""
    linked = []
    for placeholder, bill in rows:
        if placeholder.is_ignored:
            continue
        occurrence = replace(_as_placeholder(placeholder), payee_id=bill.payee_id)
        policy = _bill_policy(
            reconciliation_rule_service.narrow_for_frequency(composed, bill.frequency),
            bill,
            charge.description,
        )
        decision = evaluate(charge, [occurrence], policy)
        if (
            decision.port != "linked"
            and placeholder.original_description
            and placeholder.original_description != placeholder.description
        ):
            decision = evaluate(
                charge,
                [replace(occurrence, description=placeholder.original_description)],
                policy,
            )
        if decision.port == "linked":
            linked.append((placeholder, decision, policy))
    return _pick_across_bills(linked, composed)


async def find_bill_for_incoming(
    session: AsyncSession,
    user_id: uuid.UUID,
    account_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    tx_type: str,
    tx_date: date,
    description: Optional[str],
    *,
    pool: Optional[IncomingMatchPool] = None,
    payee_id: Optional[uuid.UUID] = None,
) -> Optional[RecurringTransaction]:
    """Find an active bill whose expected occurrence this charge fulfills.

    Used when a real charge arrives before any placeholder was generated. The
    caller stamps the charge with the bill and advances the bill past the
    fulfilled occurrence so generate_pending won't later duplicate it.

    The one lookup shaped the way the engine natively is (one movement, many
    promises), except that each bill carries its own window, so each is asked
    under its own policy rather than all of them under one.
    """
    from app.services.recurring_transaction_service import nearest_occurrence

    if pool is not None:
        bills = [
            bill
            for bill in pool.bills
            # An earlier row may have advanced a bill past its end date,
            # which deactivates it.
            if bill.is_active
            and bill.account_id == account_id
            and bill.currency == currency
            and bill.type == tx_type
        ]
    else:
        result = await session.execute(
            select(RecurringTransaction).where(
                RecurringTransaction.user_id == user_id,
                RecurringTransaction.account_id == account_id,
                RecurringTransaction.is_active.is_(True),
                RecurringTransaction.currency == currency,
                RecurringTransaction.type == tx_type,
            )
        )
        bills = list(result.scalars())
    charge = Movement(
        amount=amount,
        currency=currency,
        direction=tx_type,
        when=tx_date,
        description=description,
        payee_id=payee_id,
        account_id=account_id,
    )

    linked = []
    # The workspace's rules are fetched once for the batch and then
    # narrowed per bill, rather than queried per candidate: every bill here
    # belongs to one account, so they share a workspace, and the only thing
    # that varies between them is how often they repeat.
    composed: Optional[dict] = None
    for recurring in bills:
        if composed is None and pool is not None:
            composed = pool.composed
        if composed is None:
            composed = await reconciliation_rule_service.resolve(
                session,
                recurring.workspace_id,
                reconciliation_policy.MATCH_RECURRING["node"],
            )
        # The occurrence nearest the charge, not only the one the pointer is
        # on: a pointer that fell behind (a month nothing matched) would
        # otherwise never meet a charge again, and every later month would
        # be projected next to the charge that paid it.
        _, occurrence = nearest_occurrence(recurring, tx_date)
        policy = _bill_policy(
            reconciliation_rule_service.narrow_for_frequency(
                composed, recurring.frequency
            ),
            recurring,
            description,
        )
        decision = evaluate(charge, [_as_occurrence(recurring, occurrence)], policy)
        if decision.port == "linked":
            linked.append((recurring, decision, policy))
    if composed is None:
        return None
    return _pick_across_bills(linked, composed)


def advance_past(recurring: RecurringTransaction, fulfilled_date: date, *, target: date | None = None) -> None:
    """Advance a bill's next_occurrence past the occurrence a charge fulfilled.

    The fulfilled occurrence is the one nearest the charge, the same one
    find_bill_for_incoming judged it against, so an *early-posted* charge (a
    Jan 8 charge for a Jan 10 occurrence) still moves the pointer past Jan 10,
    and a charge for a later occurrence than the pointer's (the pointer fell
    behind) moves it past that one rather than one period at a time.

    Deactivates the bill if it advances beyond its end_date. Lazy-imports the
    date helper to avoid a circular import with recurring_transaction_service.
    """
    from app.services.recurring_transaction_service import (
        _advance_date,
        nearest_occurrence,
    )

    intended_day = recurring.day_of_month or recurring.start_date.day
    if target is None:
        target, _ = nearest_occurrence(recurring, fulfilled_date)
    # The target is one of the schedule's own nominal dates, so the pointer
    # moves straight to the one after it, however far behind it was, and a
    # pointer already past it stays where it is.
    if recurring.next_occurrence <= target:
        recurring.next_occurrence = _advance_date(
            target, recurring.frequency, intended_day=intended_day
        )
    if recurring.end_date and recurring.next_occurrence > recurring.end_date:
        recurring.is_active = False


#: Where a sync keeps the charges it would follow until it has set aside the
#: card purchases its accounts mirror (`deferred_following`).
_DEFERRED_FOLLOWS = "recurring_deferred_follows"


@contextmanager
def deferred_following(session: AsyncSession) -> Generator[None]:
    """Keep what a sync's follows change undoable until the run is settled.

    A card purchase the connection also reports on its account is linked and
    posted like any other until the end of the run, when it is set aside as a
    mirror. Its follow still happens at once, so the run's later charges are
    matched against the amount it moved the bill to, but each bill's projection
    is kept from before the run and its questions are retired only at
    `run_deferred_following`, which replays the follows without the charges
    set aside. What is still held when the block ends (an early return, an
    error) is dropped.
    """
    if _DEFERRED_FOLLOWS in session.info:
        yield
        return
    session.info[_DEFERRED_FOLLOWS] = {"calls": [], "saved": {}}
    try:
        yield
    finally:
        session.info.pop(_DEFERRED_FOLLOWS, None)


_PROJECTION = ("amount", "amount_primary", "fx_rate_used", "last_followed_on")


async def run_deferred_following(session: AsyncSession) -> None:
    """Settle what `deferred_following` held: a bill that followed a charge set
    aside since goes back to its projection from before the run and follows
    the others again, in order; then the questions their occurrences answer
    are retired."""
    from app.services import category_line_service
    from app.services.reconciliation_service import retire_paid_questions

    held = session.info.get(_DEFERRED_FOLLOWS)
    if not held or not held["calls"]:
        return
    calls, saved = held["calls"], held["saved"]
    session.info[_DEFERRED_FOLLOWS] = None
    try:
        await session.flush()
        for _, transaction, _, _ in calls:
            await session.refresh(transaction, ["is_ignored", "status"])
        set_aside = {recurring.id for recurring, transaction, _, _ in calls if transaction.is_ignored}
        restored: set[uuid.UUID] = set()
        for recurring, _, _, _ in calls:
            if recurring.id not in set_aside or recurring.id in restored:
                continue
            restored.add(recurring.id)
            followed = recurring.amount
            for name, value in zip(_PROJECTION, saved[recurring.id]):
                setattr(recurring, name, value)
            await category_line_service.rescale_template_lines(session, recurring, followed)
            for again, transaction, matched_payee_id, paid_on in calls:
                if again.id == recurring.id and not transaction.is_ignored:
                    await _follow(session, again, transaction, matched_payee_id, paid_on)
        for recurring, transaction, _, _ in calls:
            if not transaction.is_ignored:
                await retire_paid_questions(session, recurring, transaction)
    finally:
        session.info[_DEFERRED_FOLLOWS] = {"calls": [], "saved": {}}


async def _newer_linked_charge(
    session: AsyncSession, recurring: RecurringTransaction, transaction: Transaction
) -> Optional[uuid.UUID]:
    """A posted charge of the bill dated after this one: how a bill that has not
    recorded a followed payment yet tells which charge is the latest."""
    return await session.scalar(select(Transaction.id).where(
        Transaction.workspace_id == recurring.workspace_id,
        Transaction.recurring_transaction_id == recurring.id,
        Transaction.source.in_(_REAL_SOURCES),
        Transaction.status == "posted",
        Transaction.is_ignored.is_(False),
        or_(
            Transaction.date > transaction.date,
            and_(Transaction.date == transaction.date, Transaction.created_at > transaction.created_at),
            and_(Transaction.date == transaction.date, Transaction.created_at == transaction.created_at, Transaction.id > transaction.id),
        ),
    ).limit(1))


async def follow_last_amount(
    session: AsyncSession, recurring: RecurringTransaction, transaction: Transaction,
    *, matched_payee_id: uuid.UUID | None = None,
    paid_on: date | None = None,
) -> None:
    """Project the most recent confirmed charge, in the bill's own currency.

    Import batches may arrive newest first; an older matched charge must never
    undo the current projection. No FX rate means no conversion, rather than
    silently copying an account-currency number into a foreign-currency bill.
    """
    held = session.info.get(_DEFERRED_FOLLOWS)
    if held is not None:
        if recurring.id not in held["saved"]:
            await session.flush()
            await session.refresh(recurring, list(_PROJECTION))
            held["saved"][recurring.id] = tuple(getattr(recurring, name) for name in _PROJECTION)
        held["calls"].append((recurring, transaction, matched_payee_id, paid_on))
        await _follow(session, recurring, transaction, matched_payee_id, paid_on)
        return
    from app.services.reconciliation_service import retire_paid_questions

    # Every path that links a real charge comes through here, whether or not the
    # bill follows amounts, and a pending charge pays its occurrence too.
    await retire_paid_questions(session, recurring, transaction)
    await _follow(session, recurring, transaction, matched_payee_id, paid_on)


async def _follow(
    session: AsyncSession, recurring: RecurringTransaction, transaction: Transaction,
    matched_payee_id: uuid.UUID | None, paid_on: date | None,
) -> None:
    """`follow_last_amount` without the questions it retires."""
    payee_id = matched_payee_id if matched_payee_id is not None else transaction.payee_id
    if (
        not recurring.follow_last_amount
        or transaction.source not in _REAL_SOURCES
        or transaction.status != "posted"
        or transaction.is_ignored
        or transaction.account_id != recurring.account_id
        or transaction.type != recurring.type
        or (recurring.payee_id is not None and payee_id != recurring.payee_id)
        or transaction.workspace_id != recurring.workspace_id
        or transaction.recurring_transaction_id != recurring.id
    ):
        return
    from app.core.money import MAX_MONEY_AMOUNT, as_stored_amount
    from app.services import category_line_service
    from app.services.fx_rate_service import convert_or_none

    # Serialize writers following different charges of the same bill. Avoid
    # refreshing pending attributes: the same transaction also advances it.
    await session.execute(select(RecurringTransaction.id).where(
        RecurringTransaction.id == recurring.id,
        RecurringTransaction.workspace_id == recurring.workspace_id,
    ).with_for_update())
    await session.refresh(recurring, ["amount", "currency", "account_id", "type", "follow_last_amount", "payee_id", "has_category_lines", "last_followed_on"])
    if (
        not recurring.follow_last_amount
        or transaction.account_id != recurring.account_id
        or transaction.type != recurring.type
        or (recurring.payee_id is not None and payee_id != recurring.payee_id)
    ):
        return
    await session.flush()
    paid = paid_on or transaction.date
    if recurring.last_followed_on is not None:
        # A filled placeholder keeps its occurrence's date, so the order of
        # payments is the one recorded when each was followed.
        if paid < recurring.last_followed_on:
            return
        newer = None
    else:
        newer = await _newer_linked_charge(session, recurring, transaction)
    if newer is not None:
        return
    amount = Decimal(transaction.amount)
    if transaction.currency != recurring.currency:
        try:
            amount, _ = await convert_or_none(
                session, amount, transaction.currency, recurring.currency,
                paid_on or transaction.date, allow_fetch=False,
            )
        except InvalidOperation:
            # Too large to round: same as unrepresentable below.
            return
        if amount is None:
            return
    # Following a projection is optional: unrepresentable conversions must
    # not reject an otherwise valid imported or synced charge.
    if not amount.is_finite() or amount <= 0 or amount > MAX_MONEY_AMOUNT:
        return
    amount = as_stored_amount(amount)
    if amount <= 0:
        return
    recurring.last_followed_on = paid
    if amount == recurring.amount:
        return
    old_amount = recurring.amount
    recurring.amount = amount
    recurring.amount_primary = None
    recurring.fx_rate_used = None
    await category_line_service.rescale_template_lines(session, recurring, old_amount)
