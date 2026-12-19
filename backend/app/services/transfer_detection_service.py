"""Pairing the two legs of one transfer.

Money leaving one account and arriving in another is one event recorded
twice, and until the two rows know about each other the books are wrong
in a specific way: the same money counts once as an expense and once as
income, and every total that separates the two is overstated at both
ends.

## What changed, and what did not

This ran for a long time as a self-contained heuristic: same amount,
different account, within two days, link them. The signals were right.
What was wrong was that they were **constants nobody could see**, and
three reports say so in three different ways:

  - It never read the description, so two transfers of the same amount
    leaving one account on the same day were told apart by whichever row
    the database returned first, even when one line plainly named its
    destination.
  - It could only link, never ask, so a reimbursement that happened to
    match a purchase was silently removed from income and from the card's
    bill with nothing to review.
  - It could not be turned off.

So the rules moved into `reconciliation_policy` where a workspace can
read and change them, and this module became what is left: load the
candidates, ask the engine, write down what it decided. The engine holds
no session and decides without writing, which is what makes the rule
below possible at all.

## Both sides have to agree

The rule this module exists to enforce: **a pair is linked only when each
leg is the other's single best answer.**

The old code asked in one direction. It walked the debits, and for each
one took the nearest unpaired credit of the same amount. From a debit's
point of view a lone matching credit is unambiguous, so it linked, even
when a second debit was sitting right beside it with an equal claim.
That is the whole of the wrong-counterpart report, and asking the credit
the same question is the whole of the answer: it has two candidates, it
cannot choose, and the pair stops being certain.

Non-mutual pairs are not dropped. They become suggestions, which is the
honest description of them: two rows that look like a transfer, and a
reason we will not say so on our own.
"""
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Callable, Optional, cast

from sqlalchemy import CursorResult, exists, select, update
from sqlalchemy.orm import noload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.transaction import CARD_REFUND, Transaction
from app.services import asset_income_service, reconciliation_policy, reimbursement_service
from app.services import reconciliation_rule_service as rule_service
from app.services import reconciliation_suggestion_service as suggestions
from app.services.reconciliation_engine import (
    Decision,
    Expectation,
    Movement,
    evaluate,
)

NODE = reconciliation_policy.MATCH_TRANSFER["node"]

#: The opposite of what a leg did, which is what the other leg must do.
_OPPOSITE = {"debit": "credit", "credit": "debit"}


def _enabled(policy: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in policy.get("strategies", []) if s.get("enabled", True)]


def _widest_window(policy: dict[str, Any]) -> int:
    """The largest number of days any enabled rule reaches.

    A prefilter, never a decision. Nothing outside the widest window can
    satisfy any rule, so narrowing to it changes no outcome and keeps a
    workspace with years of unpaired rows from being compared against all
    of them.
    """
    days = 0
    for strategy in _enabled(policy):
        window = strategy.get("when", {}).get("date", {})
        days = max(
            days, int(window.get("before_days", 0)), int(window.get("after_days", 0))
        )
    return days


def _widest_amount_ratio(policy: dict[str, Any]) -> Optional[Decimal]:
    """How far from the figure any enabled rule is willing to look.

    `None` means no useful prefilter: a rule matching a part payment or a
    set has no band around the amount, so every candidate in the window
    has to reach the engine. Zero means every enabled rule wants the
    exact figure, which is the common case and the one worth being fast
    at.
    """
    worst = Decimal("0")
    for strategy in _enabled(policy):
        amount = strategy.get("when", {}).get("amount", {})
        match = amount.get("match", "exact")
        if match == "tolerance":
            worst = max(worst, Decimal(str(amount.get("percent", "0"))) / Decimal("100"))
        elif match != "exact":
            return None
    return worst


def _candidate_batches(
    candidate_rows: list[tuple[uuid.UUID, date]], window: int
) -> list[list[uuid.UUID]]:
    """Split new rows into date batches that no rule can reach across.

    A row is only a neighbour of another within `window` days. Batches run
    one after the other, so a pair an earlier batch links leaves the pool
    before the next one looks, and that can settle a tie the next batch
    would otherwise have seen: a new row's best match (one window away)
    may have been weighing a competitor (two windows away) that the
    earlier batch just paired with one of its own rows (three windows
    away). Past `3 * window` no such chain fits, so groups of new rows
    further apart than that give the same pairs in one call or one batch
    at a time.

    Splitting matters for a file import: the pool it loads runs from the
    earliest candidate date to the latest, so a file carrying one very old
    row and one from today would otherwise read the whole history between
    them. In a batch, the pool is only as wide as the rows that can
    matter.
    """
    reach = 3 * window
    ids_by_date: dict[date, list[uuid.UUID]] = defaultdict(list)
    for row_id, day in candidate_rows:
        ids_by_date[day].append(row_id)
    batches: list[list[uuid.UUID]] = []
    current: list[uuid.UUID] = []
    previous: Optional[date] = None
    for day in sorted(ids_by_date):
        if previous is not None and (day - previous).days > reach:
            batches.append(current)
            current = []
        current.extend(ids_by_date[day])
        previous = day
    if current:
        batches.append(current)
    return batches


def _as_movement(tx: Transaction, account: Optional[Account]) -> Movement:
    return Movement(
        amount=abs(Decimal(tx.amount)),
        currency=tx.currency,
        direction=tx.type,
        when=tx.date,
        description=tx.description,
        counterparty=tx.payee or tx.original_description,
        payee_id=tx.payee_id,
        account_id=tx.account_id,
        # The bank's name: descriptions name accounts as the bank does.
        account_name=account.name if account else None,
        account_type=account.type if account else None,
        source=tx.source,
    )


def _as_expectation(tx: Transaction, account: Optional[Account]) -> Expectation:
    """This leg, seen as the promise it makes about the other one.

    A debit of 100 is the expectation that a credit of 100 lands
    somewhere else, so the direction is flipped on the way in. That is
    what lets the engine's ordinary direction check keep meaning what it
    says: it compares a movement against what was expected, and here what
    is expected is the mirror of what this row did.
    """
    return Expectation(
        kind="transaction",
        id=tx.id,
        amount=abs(Decimal(tx.amount)),
        currency=tx.currency,
        direction=_OPPOSITE.get(tx.type, tx.type),
        when=tx.date,
        description=tx.description,
        counterparty=tx.payee or tx.original_description,
        payee_id=tx.payee_id,
        account_id=tx.account_id,
        # The bank's name: descriptions name accounts as the bank does.
        account_name=account.name if account else None,
        account_type=account.type if account else None,
    )


def _excluded_leg(
    tx: Transaction, account: Optional[Account], rules_: list[dict[str, Any]]
) -> bool:
    """Is this row the kind of thing that is never half of a transfer?

    Asked once, before any rule sees it, and asked of **both sides**.
    That symmetry is the point: a card purchase has to disappear whether
    it is the row being examined or the row being offered as a
    counterpart, and a check that ran in only one direction would let it
    back in from the other.

    A veto rather than a rule, because there is nothing here to weigh. A
    debit on a credit card is money that went to a shop; it has no
    second leg to find, so the number of candidates is zero and a rule
    that got to look would only be choosing between wrong answers.
    """
    for rule in rules_:
        kinds = rule.get("account_types")
        if kinds and (account is None or account.type not in kinds):
            continue
        direction = rule.get("direction")
        if direction and tx.type != direction:
            continue
        return True
    return False


def _is_card_refund(tx: Transaction, account: Optional[Account]) -> bool:
    """A credit the bank calls a refund has no other leg: the merchant gave
    the money back. Not a policy knob: workspace rule overrides must not
    re-enable it."""
    return (
        account is not None
        and account.type == "credit_card"
        and tx.type == "credit"
        and tx.card_credit_kind == CARD_REFUND
    )


async def _pool(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    ignored_sources: set[str],
    excluded: list[dict[str, Any]],
    accounts: dict[uuid.UUID, Account],
    *,
    near_dates: Optional[list[date]] = None,
    window_days: int = 0,
) -> list[Transaction]:
    """Every row still looking for its other half.

    `near_dates` narrows the history to the rows that can still take part
    when only some rows are new: the new rows, their neighbours, and the
    rows those neighbours can see. Each neighbour has a rule window of its
    own to look in, so a row two windows away from a new row can still
    contest the answer; anything further is out of reach of every rule
    that could run, and loading it would make every hand-added row pay
    for the whole workspace.
    """
    query = select(Transaction).where(
        Transaction.workspace_id == workspace_id,
        Transaction.transfer_pair_id.is_(None),
        # A mortgage payment with a saved breakdown already moves its
        # principal to the loan, and the principal entry is that movement.
        # Pairing either as a transfer would move the money a second time.
        # Not a policy knob: workspace rule overrides must not re-enable it.
        Transaction.source != MORTGAGE_PRINCIPAL_SOURCE,
        ~exists().where(MortgagePaymentAllocation.payment_transaction_id == Transaction.id),
        # A row split across categories is not one movement: a transfer
        # leaves income and expenses as a whole row.
        Transaction.has_category_lines.is_(False),
        # Nor a row linked as a reimbursement: that already says what it is,
        # and pairing it would silently undo the netting.
        ~reimbursement_service.linked_clause(),
        # Nor a credit a holding paid out: it is income, not money moved.
        ~asset_income_service.linked_clause(),
    )
    # The pool never holds a split row, so skip the per-batch line query
    # the relationship would otherwise issue for thousands of rows.
    query = query.options(noload(Transaction.category_lines))
    if ignored_sources:
        query = query.where(Transaction.source.not_in(ignored_sources))
    if near_dates:
        earliest = min(near_dates) - timedelta(days=2 * window_days)
        latest = max(near_dates) + timedelta(days=2 * window_days)
        query = query.where(Transaction.date >= earliest, Transaction.date <= latest)
    result = await session.execute(query)
    return [
        tx
        for tx in result.scalars().all()
        if not _excluded_leg(tx, accounts.get(tx.account_id), excluded)
        and not _is_card_refund(tx, accounts.get(tx.account_id))
    ]


class _PairTaken(Exception):
    """Raised inside the savepoint when a leg is no longer free."""


async def _link_pair(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    first: Transaction,
    second: Transaction,
) -> Optional[uuid.UUID]:
    """Write the shared pair id only when both legs are still free.

    Two requests can reach the same decision at once: each loaded the pool
    while the other leg still said free, so both believe they found the
    counterpart. Writing the value already on the ORM objects would let the
    later commit overwrite the pair the earlier one made and leave the
    losing new row pointing at a pair id no other row carries, which takes
    it out of income with no counterpart to show for it (issue #448).

    One conditional statement makes the link all-or-nothing. A row a
    concurrent writer claimed stops matching `IS NULL`, and the savepoint
    undoes the half that did match, so the caller can fall back to asking.

    A leg a payout link took since the pool was read is no longer free
    either. Both legs are locked first, since a link save locks its credit
    the same way: one saved meanwhile is then seen here, and one saved after
    finds the pair and is refused. Checked in its own statement, because a
    predicate in the update would be read before its lock wait ended.
    """
    pair_id = uuid.uuid4()
    legs = (first.id, second.id)
    try:
        async with session.begin_nested():
            await session.execute(
                select(Transaction.id)
                .where(Transaction.workspace_id == workspace_id, Transaction.id.in_(legs))
                .order_by(Transaction.id)
                .with_for_update()
            )
            backs_payout = await session.scalar(
                select(Transaction.id)
                .where(Transaction.id.in_(legs), asset_income_service.linked_clause())
                .limit(1)
            )
            if backs_payout is not None:
                raise _PairTaken
            result = await session.execute(
                update(Transaction)
                .where(
                    Transaction.workspace_id == workspace_id,
                    Transaction.id.in_(legs),
                    Transaction.transfer_pair_id.is_(None),
                )
                .values(transfer_pair_id=pair_id)
                # The guard is the database's: whether each row still
                # matched is in `rowcount`, not in the attributes this
                # request loaded earlier.
                .execution_options(synchronize_session=False)
            )
            if cast(CursorResult, result).rowcount != 2:
                raise _PairTaken
    except _PairTaken:
        return None
    # The write did not go through the unit of work, so tell the objects
    # what the database now holds. The create response reads it back.
    set_committed_value(first, "transfer_pair_id", pair_id)
    set_committed_value(second, "transfer_pair_id", pair_id)
    return pair_id


async def _pair_ids(
    session: AsyncSession, workspace_id: uuid.UUID, ids: set[uuid.UUID]
) -> dict[uuid.UUID, Optional[uuid.UUID]]:
    """The pair each of these rows belongs to, as the database has it.

    The pool behind `decisions` was read before any concurrent scan
    committed, so a leg another request linked in the meantime still looks
    free here. Naming the rows again is the only way to tell.
    """
    if not ids:
        return {}
    result = await session.execute(
        select(Transaction.id, Transaction.transfer_pair_id).where(
            Transaction.workspace_id == workspace_id,
            Transaction.id.in_(ids),
        )
    )
    return {row.id: row.transfer_pair_id for row in result.all()}


# A cluster larger than this is left to the queue: it is not a chain of
# transfers anyone made by hand, and counting its pairings grows quickly.
_MAX_CLUSTER = 8


def _only_complete_pairings(
    decisions: dict[uuid.UUID, tuple[Decision, Movement, Transaction]],
    paired: set[uuid.UUID],
    policy: dict[str, Any],
    accounts: dict[uuid.UUID, Account],
    involves_new: Callable[[uuid.UUID, uuid.UUID], bool],
    neighbours: Callable[[Transaction], list[Transaction]],
    examined_ids: set[uuid.UUID],
) -> list[tuple[Transaction, Transaction]]:
    """Pairs that are certain only once the rows around them are counted.

    Money passed through an account in one day (A to B, then B to a card on
    C, all the same amount) leaves two rows with a single candidate each and
    two rows with two, so no pair is unique from both sides and every one
    became a question. Taken together, though, only one way pairs every row
    in that cluster: B's credit with A, B's debit with C. A link here needs
    exactly that: an edge is a pair that, on each side, the rule that decided
    for the row would link on its own, and the cluster is linked only when exactly one pairing covers all of
    its rows. Two transfers of the same amount to one account, or a debit
    with two possible credits and one left over, still have no single
    complete answer and stay in the queue.
    """
    open_rows = {
        tx_id: entry for tx_id, entry in decisions.items() if tx_id not in paired
    }
    edges: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    # Every pair some rule has a say about, whichever side it spoke for.
    contenders: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for tx_id, (decision, movement, tx) in open_rows.items():
        for other_tx in neighbours(tx):
            if other_tx.id not in open_rows:
                continue
            alone = evaluate(
                movement,
                [_as_expectation(other_tx, accounts.get(other_tx.account_id))],
                policy,
                trigger="money_arrives",
            )
            if alone.port == "unmatched":
                continue
            contenders[tx_id].add(other_tx.id)
            contenders[other_tx.id].add(tx_id)
            # Asked about one row alone, a later rule can answer where an
            # earlier one already spoke for this movement about another row.
            # Rules are ordered and the first to match wins, so only the rule
            # that decided with every candidate in view may draw an edge.
            if (
                alone.port == "linked"
                and alone.strategy == decision.strategy
                and involves_new(tx_id, other_tx.id)
            ):
                edges[tx_id].add(other_tx.id)
    mutual = {
        tx_id: {other for other in others if tx_id in edges.get(other, set())}
        for tx_id, others in edges.items()
    }
    mutual = {tx_id: others for tx_id, others in mutual.items() if others}

    found: list[tuple[Transaction, Transaction]] = []
    seen: set[uuid.UUID] = set()
    for start in mutual:
        if start in seen:
            continue
        cluster: list[uuid.UUID] = []
        stack = [start]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            cluster.append(node)
            stack.extend(mutual[node] - seen)
        if len(cluster) % 2 or len(cluster) > _MAX_CLUSTER:
            continue
        # A sync examines the new rows and their neighbours only. A row one
        # step further out could contest this cluster unseen, so the cluster
        # counts as whole only when every neighbour of its rows was examined.
        #
        # A neighbour paired earlier in this run is not counted out either: a
        # pair made before must not settle a tie it took part in, so a cluster
        # whose rows could have gone to a row paired in pass one stays open.
        if any(
            other.id not in examined_ids or other.id in paired
            for node in cluster
            for other in neighbours(open_rows[node][2])
        ):
            continue
        # Nor is it whole while an open row outside it could still take one of
        # its rows: a rule that only suggests keeps that row out of the
        # cluster, and its question has to reach the person.
        members = set(cluster)
        if any(contenders[node] - members for node in cluster):
            continue
        matchings = _complete_pairings(sorted(cluster), mutual, limit=2)
        if len(matchings) != 1:
            continue
        for a, b in matchings[0]:
            found.append((open_rows[a][2], open_rows[b][2]))
    return found


def _complete_pairings(
    rows: list[uuid.UUID],
    edges: dict[uuid.UUID, set[uuid.UUID]],
    *,
    limit: int,
) -> list[list[tuple[uuid.UUID, uuid.UUID]]]:
    """Up to ``limit`` ways to pair every row in ``rows`` along ``edges``."""
    if not rows:
        return [[]]
    first, rest = rows[0], rows[1:]
    out: list[list[tuple[uuid.UUID, uuid.UUID]]] = []
    for partner in sorted(edges.get(first, set()) & set(rest)):
        remaining = [row for row in rest if row != partner]
        for tail in _complete_pairings(remaining, edges, limit=limit - len(out)):
            out.append([(first, partner), *tail])
            if len(out) >= limit:
                return out
    return out


async def detect_transfer_pairs(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    candidate_ids: Optional[list[uuid.UUID]] = None,
) -> int:
    """Link the transfers this workspace's rules are sure about.

    `candidate_ids` narrows the work to rows that just arrived, and
    carries one rule of its own: **a pair may only form when at least one
    leg is new.** Without it a sync would keep reconsidering years of
    unpaired history and pairing two old rows on the strength of a rule
    somebody edited this morning, which is a change nobody asked for
    arriving at a moment nobody is watching.

    Rows outside `candidate_ids` are still *examined*, because that is
    the only way to ask whether they have a competing claim. They are
    simply never paired with each other.

    Returns the number of pairs created.
    """
    policy = await rule_service.resolve(session, workspace_id, NODE)
    strategies = _enabled(policy)
    if not strategies:
        # Every rule turned off is a supported answer, and the one the
        # old code could not give: this workspace pairs its transfers by
        # hand.
        return 0

    # **An empty list is not the same as no list.** `None` means "look at
    # everything"; `[]` means "a sync just ran and brought nothing new",
    # which is the one case where there is certainly nothing to do.
    # Collapsing the two sent a quiet sync off to reconsider the whole
    # workspace and pair two rows that had both been sitting there for
    # months, which is exactly what restricting to new rows prevents.
    if candidate_ids is not None and not candidate_ids:
        return 0

    window = _widest_window(policy)
    ratio = _widest_amount_ratio(policy)

    near_dates: Optional[list[date]] = None
    if candidate_ids is not None:
        result = await session.execute(
            select(Transaction.id, Transaction.date).where(
                Transaction.workspace_id == workspace_id,
                Transaction.id.in_(candidate_ids),
            )
        )
        candidate_rows = [(row.id, row.date) for row in result.all()]
        if not candidate_rows:
            # A pair needs one new leg, and these rows are not here.
            return 0
        batches = _candidate_batches(candidate_rows, window)
        if len(batches) > 1:
            # A file import can carry rows years apart in a single call
            # (#1802). No rule reaches across that gap, so those rows can
            # never contest each other, and one pool running from the
            # earliest date to the latest would load every unpaired row in
            # between for nothing. Each batch gets its own narrowed pool,
            # and the outcome is identical.
            created = 0
            for batch in batches:
                created += await detect_transfer_pairs(
                    session, workspace_id, candidate_ids=batch
                )
            return created
        near_dates = [day for _row_id, day in candidate_rows]

    scope = policy.get("scope", {})
    # Loaded before the pool, because what counts as a leg at all depends
    # on the kind of account it sits on.
    accounts = {
        account.id: account
        for account in (
            await session.execute(
                select(Account).where(Account.workspace_id == workspace_id)
            )
        ).scalars()
    }

    ignored = set(scope.get("ignore_transaction_sources", []))
    pool = await _pool(
        session,
        workspace_id,
        ignored,
        scope.get("exclude_legs", []),
        accounts,
        near_dates=near_dates,
        window_days=window,
    )
    if len(pool) < 2:
        return 0
    by_date: dict[Any, list[Transaction]] = defaultdict(list)
    for tx in pool:
        by_date[tx.date].append(tx)

    def neighbours(tx: Transaction) -> list[Transaction]:
        """Rows close enough in time and size to be worth asking about."""
        found: list[Transaction] = []
        for offset in range(-window, window + 1):
            for other in by_date.get(tx.date + timedelta(days=offset), ()):
                if other.id == tx.id or other.account_id == tx.account_id:
                    continue
                if other.type != _OPPOSITE.get(tx.type):
                    continue
                if ratio is not None:
                    moved = abs(Decimal(tx.amount))
                    theirs = abs(Decimal(other.amount))
                    if abs(moved - theirs) > (theirs * ratio):
                        continue
                found.append(other)
        return found

    new_ids = None if candidate_ids is None else set(candidate_ids)

    # Which rows to ask about. Everything when this is a full run;
    # otherwise the new rows plus whatever could contest them, because a
    # claim you never asked about is a claim you cannot weigh.
    if new_ids is None:
        examined = pool
    else:
        relevant: dict[uuid.UUID, Transaction] = {}
        for tx in pool:
            if tx.id in new_ids:
                relevant[tx.id] = tx
                for other in neighbours(tx):
                    relevant.setdefault(other.id, other)
        examined = list(relevant.values())

    decisions: dict[uuid.UUID, tuple[Decision, Movement, Transaction]] = {}
    for tx in examined:
        candidates = [
            _as_expectation(other, accounts.get(other.account_id))
            for other in neighbours(tx)
        ]
        if not candidates:
            continue
        movement = _as_movement(tx, accounts.get(tx.account_id))
        decision = evaluate(movement, candidates, policy, trigger="money_arrives")
        if decision.port == "unmatched" or decision.expectation is None:
            continue
        decisions[tx.id] = (decision, movement, tx)

    def involves_new(a: uuid.UUID, b: uuid.UUID) -> bool:
        return new_ids is None or a in new_ids or b in new_ids

    # Pass one: the pairs both sides agree on.
    paired: set[uuid.UUID] = set()
    pairs_created = 0
    for tx_id, (decision, _movement, tx) in decisions.items():
        expectation = decision.expectation
        if decision.port != "linked" or tx_id in paired or expectation is None:
            continue
        other_id = expectation.id
        if other_id in paired or not involves_new(tx_id, other_id):
            continue
        mirror = decisions.get(other_id)
        if mirror is None:
            continue
        other_decision, _m, other_tx = mirror
        if other_decision.port != "linked" or other_decision.expectation is None:
            continue
        if other_decision.expectation.id != tx_id:
            # Each side named somebody else. Neither is wrong on its own
            # terms; together they are two claims on one row, and the
            # queue is where that gets settled.
            continue

        if await _link_pair(session, workspace_id, tx, other_tx) is None:
            # Another request claimed a leg between our decision and this
            # write. Pass two asks about the pair only while the database
            # still shows both legs free.
            continue
        paired.update({tx_id, other_id})
        pairs_created += 1

    # Pass one and a half: a cluster that only one pairing explains whole.
    for tx, other_tx in _only_complete_pairings(
        decisions, paired, policy, accounts, involves_new,
        neighbours, {tx.id for tx in examined},
    ):
        if await _link_pair(session, workspace_id, tx, other_tx) is None:
            continue
        paired.update({tx.id, other_tx.id})
        pairs_created += 1

    # Pass two: everything that looked like a transfer and was not certain.
    # Keyed on the unordered pair, because the same two rows reach here
    # from both ends and a person should be asked once.
    asked: set[frozenset[uuid.UUID]] = set()
    questions: list[tuple[uuid.UUID, uuid.UUID, Decision, Movement]] = []
    for tx_id, (decision, movement, _tx) in decisions.items():
        expectation = decision.expectation
        if tx_id in paired or expectation is None:
            continue
        other_id = expectation.id
        if other_id in paired or not involves_new(tx_id, other_id):
            continue
        key = frozenset({tx_id, other_id})
        if key in asked:
            continue
        asked.add(key)
        questions.append((tx_id, other_id, decision, movement))

    # Another request can link the very pair this one is about, between its
    # read of the pool and this point. Pass one learns nothing about that:
    # `_link_pair` returns None on a lost race and leaves `paired` alone.
    # Asking anyway puts a settled pair in the queue, where accepting it
    # answers `already_paired`, so the links are read again.
    #
    # Only a pair the database already holds whole is dropped. A leg that
    # went to somebody else keeps its question, which is what leaves the
    # losing row visible for review instead of silently pairing or
    # vanishing.
    links = await _pair_ids(
        session,
        workspace_id,
        {leg for tx_id, other_id, _decision, _movement in questions for leg in (tx_id, other_id)},
    )

    for tx_id, other_id, decision, movement in questions:
        pair = links.get(tx_id)
        if pair is not None and pair == links.get(other_id):
            continue
        if decision.port == "linked":
            # Wanted to link and could not: the other leg named somebody
            # else, or never answered. Asking is what is left, and it is
            # the truthful version of what the old code did silently.
            decision.port = "suggested"
        await suggestions.record(
            session, workspace_id, tx_id, decision, movement, NODE
        )

    return pairs_created


async def unlink_transfer_pair(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    pair_id: uuid.UUID,
) -> int:
    """Remove a transfer pair link. Returns number of transactions unlinked."""
    result = await session.execute(
        select(Transaction).where(
            Transaction.workspace_id == workspace_id,
            Transaction.transfer_pair_id == pair_id,
        )
    )
    transactions = list(result.scalars().all())

    for tx in transactions:
        tx.transfer_pair_id = None

    return len(transactions)
