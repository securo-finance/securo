"""Recurring records created from patterns when transactions land (ADR 0077).

A connection sync, a plugin connection's sync and a file import queue one
detection run after they commit (`queue_detection`). The run
(`detect_and_create_recurring`) reads the accounts that got new transactions
through `recurring_detector_service.detect_recurring_patterns`, with the
stricter thresholds kept next to it, and creates a recurring record for each
plain pattern nobody has yet: `auto_generate=False`, `source="detected"`.
A person who deletes one dismisses its pattern for good
(`dismiss_detected`); undoing the import whose run created one takes it back
unless other transactions still show the pattern (`forget_import`).

The workspace's `RecurringDetectionState` row is the lock every write here
takes: a run holds it from its claim to its commit, and deleting a detected
record takes it before writing the dismissal, so neither reads what the other
is about to change. A run and an import undo meet on the import log's row.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.import_log import ImportLog
from app.models.recurring_detection import RecurringDetectionState, RecurringDismissal
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.forecast import CadenceEnum, DetectedRecurringItem, FlowDirectionEnum
from app.services import notification_service, recurring_detector_service
from app.services.fx_rate_service import convert_or_none, stamp_primary_amount
from app.services.module_service import ModuleId, resolve_modules
from app.services.workspace_status_service import hold_active, is_suspended

logger = logging.getLogger(__name__)

#: What queued a run: a connection's sync, its first one, a file import, or
#: the hourly pass over the accounts a debounced sync left waiting.
TRIGGERS: tuple[str, ...] = ("sync", "first_sync", "import", "deferred", "manual")
#: The runs that wait `DEBOUNCE_WINDOW` after the workspace's last one. A first
#: sync and an import run at once: one is rare, the other was asked for, and an
#: import's run is the one that ties its records to its log.
DEBOUNCED_TRIGGERS = frozenset({"sync", "deferred"})

SOURCE_DETECTED = "detected"

#: A sync waits this long after the last run in the workspace; its accounts
#: are kept and read by the next run that goes.
DEBOUNCE_WINDOW = timedelta(hours=24)

#: Room for a merchant key in `detected_key` and `RecurringDismissal.merchant_key`.
KEY_MAX_LENGTH = 255

#: The detector's cadence as a recurring record's frequency.
CADENCE_TO_FREQUENCY: dict[CadenceEnum, str] = {
    CadenceEnum.WEEKLY: "weekly",
    CadenceEnum.MONTHLY: "monthly",
    CadenceEnum.QUARTERLY: "quarterly",
    CadenceEnum.SEMI_ANNUAL: "semiannual",
    CadenceEnum.ANNUAL: "yearly",
}


@dataclass
class DetectionRun:
    """What one run did."""

    run_id: uuid.UUID
    ran: bool = False
    #: Why it did not run, when it did not.
    skipped: Optional[str] = None
    created_ids: list[uuid.UUID] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _record_type(direction: FlowDirectionEnum) -> str:
    return "credit" if direction == FlowDirectionEnum.INFLOW else "debit"


def bounded_key(key: str) -> str:
    """A merchant key that fits `KEY_MAX_LENGTH`: itself when it does, else its
    start and a SHA-256 of all of it, so two long keys that share a start stay
    apart. Merchant keys are letters, digits and symbols, never "#"."""
    if len(key) <= KEY_MAX_LENGTH:
        return key
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"{key[: KEY_MAX_LENGTH - len(digest) - 1]}#{digest}"


def pattern_key(name: Optional[str]) -> str:
    """The key a pattern, a detected record and a dismissal are compared by."""
    return bounded_key(recurring_detector_service.merchant_key(name))


def _record_key(record: RecurringTransaction) -> str:
    return record.detected_key or pattern_key(record.description)


# --- Queueing -----------------------------------------------------------------


def queue_detection(
    workspace_id: uuid.UUID,
    account_ids: list[uuid.UUID] | set[uuid.UUID],
    trigger: str,
    import_log_id: Optional[uuid.UUID] = None,
) -> bool:
    """Queue a detection run. Call it after the caller's commit, only when
    new transactions landed. Never raises: the caller's work is done and
    stays done whatever happens here."""
    try:
        from app.tasks.recurring_tasks import detect_recurring_on_new_transactions

        detect_recurring_on_new_transactions.delay(
            str(workspace_id),
            sorted(str(account_id) for account_id in account_ids),
            trigger,
            str(import_log_id) if import_log_id is not None else None,
        )
        return True
    except Exception:
        logger.exception(
            "Could not queue recurring detection for workspace %s (%s)", workspace_id, trigger
        )
        return False


# --- The run ------------------------------------------------------------------


async def lock_state(session: AsyncSession, workspace_id: uuid.UUID) -> RecurringDetectionState:
    """The workspace's detection state, created when missing, locked until the
    caller commits."""
    query = (
        select(RecurringDetectionState)
        .where(RecurringDetectionState.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    state = await session.scalar(query)
    if state is None:
        try:
            async with session.begin_nested():
                session.add(RecurringDetectionState(workspace_id=workspace_id))
        except IntegrityError:
            logger.debug("Detection state of workspace %s created by another run", workspace_id)
        state = await session.scalar(query)
    assert state is not None  # just created, by this run or another
    return state


async def _claim_run(
    session: AsyncSession, workspace_id: uuid.UUID, account_ids: list[uuid.UUID], debounced: bool,
    *, advance_clock: bool = True,
) -> Optional[set[uuid.UUID]]:
    """Lock the workspace's detection state and say which accounts this run
    reads, or None when it waits.

    Two runs of one workspace wait for each other here; the second one reads
    the time the first one stamped. A run that waits leaves its accounts
    pending, and the next run that goes reads them as well. A manual run
    (`advance_clock=False`) reads and clears the pending accounts like any
    other run but leaves the clock alone: it could not see transactions
    that land afterwards, so stamping it would make the next sync wait out
    a debounce window for a run that already happened without its data."""
    state = await lock_state(session, workspace_id)
    pending = {uuid.UUID(value) for value in state.pending_account_ids or []}
    wanted = pending | set(account_ids)
    now = _now()
    if debounced and state.last_run_at is not None and now - _aware(state.last_run_at) < DEBOUNCE_WINDOW:
        if wanted != pending:
            state.pending_account_ids = sorted(str(account_id) for account_id in wanted)
        await session.flush()
        return None
    if advance_clock:
        state.last_run_at = now
    state.pending_account_ids = None
    await session.flush()
    return wanted


async def _hold_import(session: AsyncSession, import_log_id: uuid.UUID) -> bool:
    """Lock an import's log until the run commits, so undoing it waits for the
    run (and sees its records) or went first (and the run stops). False when
    the import is already undone."""
    held = await session.scalar(
        select(ImportLog.id).where(ImportLog.id == import_log_id).with_for_update()
    )
    return held is not None


async def _eligible_accounts(
    session: AsyncSession, workspace_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The given accounts of this workspace, credit cards left out entirely."""
    if not account_ids:
        return set()
    rows = await session.scalars(
        select(Account.id).where(
            Account.id.in_(account_ids),
            Account.workspace_id == workspace_id,
            Account.type != "credit_card",
        )
    )
    return set(rows.all())


def _amount_matches(a: Decimal, b: Decimal) -> bool:
    larger = max(abs(a), abs(b))
    return abs(abs(a) - abs(b)) <= recurring_detector_service.AUTO_CREATE_AMOUNT_BAND * larger


def matches_record(
    record: RecurringTransaction,
    key: str,
    record_type: str,
    frequency: str,
    amount: Decimal,
    currency: str,
) -> bool:
    """Whether an existing record, however it was created, already stands for
    this pattern: the same merchant, direction and cadence, and an amount in
    the same band (any amount when the currencies differ)."""
    if record.type != record_type or record.frequency != frequency:
        return False
    names = {pattern_key(record.description)}
    if record.detected_key:
        names.add(record.detected_key)
    if key not in names:
        return False
    if record.currency != currency:
        return True
    return _amount_matches(Decimal(str(record.amount)), amount)


async def _native_terms(
    session: AsyncSession, item: DetectedRecurringItem
) -> Optional[tuple[Decimal, str, uuid.UUID]]:
    """Amount, currency and author of a pattern, from its own transactions
    (ADR 0008): the latest charge's currency, and the average of the recent
    charges in it."""
    rows = list(
        (
            await session.scalars(
                select(Transaction).where(Transaction.id.in_(item.sample_transaction_ids))
            )
        ).all()
    )
    if not rows:
        return None
    rows.sort(key=lambda tx: tx.date)
    latest = rows[-1]
    same = [abs(Decimal(str(tx.amount))) for tx in rows if tx.currency == latest.currency]
    amount = (sum(same, Decimal("0")) / Decimal(len(same))).quantize(Decimal("0.01"))
    if amount <= 0:
        return None
    return amount, latest.currency, latest.user_id


async def detect_and_create_recurring(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: list[uuid.UUID],
    trigger: str,
    import_log_id: Optional[uuid.UUID] = None,
) -> DetectionRun:
    """One detection run for the accounts that got new transactions. Commits.

    A sync waits `DEBOUNCE_WINDOW` after the workspace's last run and leaves
    its accounts pending for the next one; a first sync and an import run at
    once. A `deferred` run reads only the pending accounts."""
    run = DetectionRun(run_id=uuid.uuid4())
    if trigger not in TRIGGERS:
        run.skipped = "unknown_trigger"
        return run
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or workspace.is_archived or await is_suspended(session, workspace_id):
        run.skipped = "workspace"
        return run
    if ModuleId.RECURRING.value not in resolve_modules(workspace):
        run.skipped = "module"
        return run
    if import_log_id is not None and trigger != "import":
        import_log_id = None
    # The import log first, then the state: an undo takes only the log, a
    # deletion only the state, so no two of them wait on each other in turn.
    if import_log_id is not None and not await _hold_import(session, import_log_id):
        await session.rollback()
        run.skipped = "import_undone"
        return run

    accounts = await _claim_run(
        session, workspace_id, account_ids, debounced=trigger in DEBOUNCED_TRIGGERS,
        advance_clock=trigger != "manual",
    )
    if accounts is None:
        # Kept: the accounts it leaves for the next run.
        await session.commit()
        run.skipped = "debounced"
        return run
    if trigger == "deferred" and not accounts:
        await session.rollback()
        run.skipped = "nothing_pending"
        return run
    run.ran = True

    eligible = await _eligible_accounts(session, workspace_id, sorted(accounts))
    if eligible:
        run.created_ids = await _create_from_patterns(session, workspace_id, eligible)
    if run.created_ids:
        try:
            async with session.begin_nested():
                await notification_service.recurring_detected(
                    session,
                    workspace_id=workspace_id,
                    run_id=run.run_id,
                    recurring_ids=run.created_ids,
                    trigger=trigger,
                )
        except Exception:
            # The records stand without the notification.
            logger.exception("Could not tell of detected recurring records in %s", workspace_id)
    # Held through the commit, so a suspension waits for this run (ADR 0052).
    if workspace_id not in await hold_active(session, [workspace_id]):
        await session.rollback()
        return DetectionRun(run_id=run.run_id, skipped="workspace")
    await session.commit()
    if run.created_ids:
        logger.info(
            "Created %d detected recurring records in workspace %s (%s)",
            len(run.created_ids), workspace_id, trigger,
        )
    return run


async def _auto_patterns(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: set[uuid.UUID],
    exclude_recurring_ids: Optional[set[uuid.UUID]] = None,
    *,
    still_running: bool = True,
) -> list[DetectedRecurringItem]:
    """The patterns plain enough to become records, in these accounts, each
    account read on its own: charges on two accounts never add up to one
    pattern a record would then stand for on one of them. With
    `still_running=False` a pattern whose last charge is old still counts
    (checking records that exist, not making new ones).

    The detector's year of history and three charges would never admit a
    yearly bill, which shows up twice in `AUTO_CREATE_LONG_LOOKBACK_DAYS` at
    most, and rarely a semiannual one. A second, longer read adds those two
    cadences only; the others keep the year, where a pause or an old price
    long ago does not blur a monthly bill."""
    detector = recurring_detector_service
    items: list[DetectedRecurringItem] = []
    for account_id in sorted(account_ids):
        found = (
            await detector.detect_recurring_patterns(
                session,
                workspace_id,
                min_occurrences=2,
                account_ids={account_id},
                auto_create_only=True,
                exclude_recurring_ids=exclude_recurring_ids,
                still_running=still_running,
            )
        ).items
        # Making records, the year's pattern wins over the longer read's. Checking
        # them, both stay: with no recency limit the year can show a quarterly
        # run inside a semiannual bill, and the record is the semiannual one.
        def _key(item: DetectedRecurringItem) -> tuple:
            key = (pattern_key(item.merchant_name), item.direction)
            return key if still_running else (*key, item.cadence)

        seen = {_key(item) for item in found}
        longer = await detector.detect_recurring_patterns(
            session,
            workspace_id,
            min_occurrences=2,
            lookback_days=detector.AUTO_CREATE_LONG_LOOKBACK_DAYS,
            account_ids={account_id},
            auto_create_only=True,
            exclude_recurring_ids=exclude_recurring_ids,
            still_running=still_running,
        )
        for item in longer.items:
            if item.cadence not in detector.AUTO_CREATE_LONG_CADENCES:
                continue
            if _key(item) in seen:
                continue
            found.append(item)
        items.extend(found)
    return items


async def _create_from_patterns(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: set[uuid.UUID],
) -> list[uuid.UUID]:
    existing = list(
        (
            await session.scalars(
                select(RecurringTransaction).where(RecurringTransaction.workspace_id == workspace_id)
            )
        ).all()
    )
    dismissed = {
        (bounded_key(row.merchant_key), row.direction)
        for row in (
            await session.scalars(
                select(RecurringDismissal).where(RecurringDismissal.workspace_id == workspace_id)
            )
        ).all()
    }
    detected = await _auto_patterns(
        session,
        workspace_id,
        account_ids,
        # Charges already linked to a record are that record's.
        exclude_recurring_ids={record.id for record in existing},
    )
    created: list[uuid.UUID] = []
    for item in detected:
        frequency = CADENCE_TO_FREQUENCY.get(item.cadence)
        if frequency is None:
            continue
        key = pattern_key(item.merchant_name)
        record_type = _record_type(item.direction)
        if (key, record_type) in dismissed:
            continue
        terms = await _native_terms(session, item)
        if terms is None:
            continue
        amount, currency, user_id = terms
        if any(
            matches_record(record, key, record_type, frequency, amount, currency)
            for record in existing
        ):
            continue
        record = await _insert(
            session, workspace_id, item, key, record_type, frequency, amount, currency,
            # Whichever run finds it, a record is tied to the import its own
            # charges came from, so undoing that import checks it again.
            user_id, await _latest_import(session, item),
        )
        if record is not None:
            existing.append(record)
            created.append(record.id)
    return created


async def _insert(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    item: DetectedRecurringItem,
    key: str,
    record_type: str,
    frequency: str,
    amount: Decimal,
    currency: str,
    user_id: uuid.UUID,
    import_log_id: Optional[uuid.UUID],
) -> Optional[RecurringTransaction]:
    """Write one detected record, or None when another run wrote it first
    (the unique `uq_recurring_tx_detected_key`)."""
    # The next expected charge is on or after today (`app_today`, ADR 0009):
    # the record starts there, so nothing before it is expected again.
    start = item.next_expected_date
    record = RecurringTransaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=item.account_id,
        category_id=item.category_id,
        description=item.merchant_name[:500],
        amount=amount,
        currency=currency,
        type=record_type,
        frequency=frequency,
        weekend_adjustment="none",
        day_of_month=item.first_seen_date.day if frequency != "weekly" else None,
        start_date=start,
        next_occurrence=start,
        is_active=True,
        auto_generate=False,
        source=SOURCE_DETECTED,
        import_log_id=import_log_id,
        detected_key=key,
    )
    try:
        async with session.begin_nested():
            session.add(record)
            await session.flush()
    except IntegrityError:
        logger.debug("Detected recurring %s already exists in %s", key, workspace_id)
        return None
    await stamp_primary_amount(session, user_id, record, date_field="start_date", allow_fetch=False)
    return record


# --- Deleting -----------------------------------------------------------------


async def dismiss_detected(session: AsyncSession, record: RecurringTransaction) -> None:
    """A person deleted a detected record: its pattern is never created again.
    Does not commit."""
    if record.source != SOURCE_DETECTED:
        return
    # Taken before the dismissal is written and held through the caller's
    # commit: a run that read the dismissals before it would otherwise write
    # the pattern again once the record is gone.
    await lock_state(session, record.workspace_id)
    key = _record_key(record)
    exists = await session.scalar(
        select(RecurringDismissal.id).where(
            RecurringDismissal.workspace_id == record.workspace_id,
            RecurringDismissal.merchant_key == key,
            RecurringDismissal.direction == record.type,
        )
    )
    if exists is not None:
        return
    try:
        async with session.begin_nested():
            session.add(
                RecurringDismissal(
                    workspace_id=record.workspace_id, merchant_key=key, direction=record.type
                )
            )
    except IntegrityError:
        logger.debug("Pattern %s already dismissed", key)


async def _amount_in(
    session: AsyncSession, item: DetectedRecurringItem, currency: str
) -> Optional[Decimal]:
    """A pattern's amount in another currency: each of its recent charges in
    the latest charge's currency valued at the stored rate of its own date,
    then averaged. None when one has no rate."""
    rows = list(
        (
            await session.scalars(
                select(Transaction).where(Transaction.id.in_(item.sample_transaction_ids))
            )
        ).all()
    )
    if not rows:
        return None
    latest = max(rows, key=lambda tx: tx.date)
    values: list[Decimal] = []
    for tx in rows:
        if tx.currency != latest.currency:
            continue
        converted, _rate = await convert_or_none(
            session, abs(Decimal(str(tx.amount))), tx.currency, currency, tx.date, allow_fetch=False
        )
        if converted is None:
            return None
        values.append(converted)
    return (sum(values, Decimal("0")) / Decimal(len(values))).quantize(Decimal("0.01"))


async def _supports(
    session: AsyncSession, record: RecurringTransaction, item: DetectedRecurringItem
) -> bool:
    """Whether a pattern found in the transactions is the one a record stands
    for: the same merchant, direction, account and cadence, and an amount in
    the same band. A pattern in another currency is compared in the record's,
    each charge at the stored rate of its date; without one, it holds nothing
    (the next run makes the record again if the pattern deserves one)."""
    if item.account_id != record.account_id:
        return False
    frequency = CADENCE_TO_FREQUENCY.get(item.cadence)
    if frequency is None:
        return False
    terms = await _native_terms(session, item)
    if terms is None:
        return False
    amount, currency, _ = terms
    if currency != record.currency:
        converted = await _amount_in(session, item, record.currency)
        if converted is None:
            return False
        amount, currency = converted, record.currency
    return matches_record(
        record, pattern_key(item.merchant_name), _record_type(item.direction), frequency, amount, currency
    )


async def forget_import(
    session: AsyncSession, workspace_id: uuid.UUID, import_log_id: uuid.UUID
) -> list[uuid.UUID]:
    """Undoing an import: check again every detected record tied to an import
    on the accounts it touched, and delete the ones the transactions left no
    longer show. A record tied to another import is checked too, since its
    pattern may have leaned on this one's charges as well. Records tied to no
    import (only synced or typed charges showed them) are left alone. Writes
    no dismissal: the person undid an import, not the record.

    Call it with the import log locked (a run of that import holds it until
    it commits) and once the import's transactions are deleted (flushed),
    before the log goes. Does not commit; returns the deleted ids."""
    accounts: set[uuid.UUID] = {
        account_id
        for account_id in (
            await session.scalars(
                select(RecurringTransaction.account_id).where(
                    RecurringTransaction.workspace_id == workspace_id,
                    RecurringTransaction.import_log_id == import_log_id,
                )
            )
        ).all()
        if account_id is not None
    }
    log_account = await session.scalar(select(ImportLog.account_id).where(ImportLog.id == import_log_id))
    if log_account is not None:
        accounts.add(log_account)
    if not accounts:
        return []
    records = list(
        (
            await session.scalars(
                select(RecurringTransaction).where(
                    RecurringTransaction.workspace_id == workspace_id,
                    RecurringTransaction.source == SOURCE_DETECTED,
                    RecurringTransaction.import_log_id.is_not(None),
                    RecurringTransaction.account_id.in_(accounts),
                )
            )
        ).all()
    )
    if not records:
        return []
    # Charges that stopped a while ago still stand for the record they made:
    # only what the undo took away can bring one down.
    detected = await _auto_patterns(session, workspace_id, accounts, still_running=False)
    deleted: list[uuid.UUID] = []
    for record in records:
        support = None
        for item in detected:
            if await _supports(session, record, item):
                support = item
                break
        if support is not None:
            record.import_log_id = await _latest_import(session, support)
            continue
        deleted.append(record.id)
        await session.delete(record)
    await session.flush()
    return deleted


async def _latest_import(session: AsyncSession, item: DetectedRecurringItem) -> Optional[uuid.UUID]:
    """The import a record leans on: the latest of its pattern's recent
    charges that came from an import, so undoing that import (or any other on
    the account) checks the record again. None when they came from no
    import."""
    row = await session.execute(
        select(Transaction.import_id)
        .where(
            Transaction.id.in_(item.sample_transaction_ids),
            Transaction.import_id.is_not(None),
        )
        .order_by(Transaction.date.desc())
        .limit(1)
    )
    return row.scalar_one_or_none()
