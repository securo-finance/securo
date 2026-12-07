"""Recurring records created from patterns when transactions land (ADR 0076).

A connection sync, a plugin connection's sync and a file import queue one
detection run after they commit (`queue_detection`). The run
(`detect_and_create_recurring`) reads the accounts that got new transactions
through `recurring_detector_service.detect_recurring_patterns`, with the
stricter thresholds kept next to it, and creates a recurring record for each
plain pattern nobody has yet: `auto_generate=False`, `source="detected"`.
A person who deletes one dismisses its pattern for good
(`dismiss_detected`); undoing the import whose run created one takes it back
unless other transactions still show the pattern (`forget_import`).
"""
from __future__ import annotations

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
from app.services.fx_rate_service import stamp_primary_amount
from app.services.module_service import ModuleId, resolve_modules
from app.services.workspace_status_service import hold_active, is_suspended

logger = logging.getLogger(__name__)

#: What queued a run: a connection's sync, its first one, or a file import.
TRIGGERS: tuple[str, ...] = ("sync", "first_sync", "import")

SOURCE_DETECTED = "detected"

#: An import with at least this many new transactions runs in full, like a
#: first sync: it is a history, not a few new rows.
FULL_RUN_MIN_IMPORTED = 20
#: Any other run waits this long after the last one in the workspace.
DEBOUNCE_WINDOW = timedelta(hours=24)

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


async def _is_full(
    session: AsyncSession, trigger: str, import_log_id: Optional[uuid.UUID]
) -> bool:
    if trigger == "first_sync":
        return True
    if trigger == "import" and import_log_id is not None:
        imported = await session.scalar(
            select(ImportLog.transaction_count).where(ImportLog.id == import_log_id)
        )
        return (imported or 0) >= FULL_RUN_MIN_IMPORTED
    return False


async def _claim_run(session: AsyncSession, workspace_id: uuid.UUID, full: bool) -> bool:
    """Lock the workspace's detection state and say whether this run goes.

    Two runs of one workspace wait for each other here; the second one reads
    the time the first one stamped, so a debounced one stops."""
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
    if state is None:  # pragma: no cover - the row was just created
        return False
    now = _now()
    if not full and state.last_run_at is not None and now - _aware(state.last_run_at) < DEBOUNCE_WINDOW:
        return False
    state.last_run_at = now
    await session.flush()
    return True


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
    names = {recurring_detector_service.merchant_key(record.description)}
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

    Runs in full on a first sync and on an import of `FULL_RUN_MIN_IMPORTED`
    rows or more; any other run waits `DEBOUNCE_WINDOW` after the last one."""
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

    full = await _is_full(session, trigger, import_log_id)
    if not await _claim_run(session, workspace_id, full):
        await session.rollback()
        run.skipped = "debounced"
        return run
    run.ran = True

    eligible = await _eligible_accounts(session, workspace_id, account_ids)
    if eligible:
        run.created_ids = await _create_from_patterns(
            session, workspace_id, eligible, import_log_id if trigger == "import" else None
        )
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


async def _create_from_patterns(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    account_ids: set[uuid.UUID],
    import_log_id: Optional[uuid.UUID],
) -> list[uuid.UUID]:
    existing = list(
        (
            await session.scalars(
                select(RecurringTransaction).where(RecurringTransaction.workspace_id == workspace_id)
            )
        ).all()
    )
    dismissed = {
        (row.merchant_key, row.direction)
        for row in (
            await session.scalars(
                select(RecurringDismissal).where(RecurringDismissal.workspace_id == workspace_id)
            )
        ).all()
    }
    detected = await recurring_detector_service.detect_recurring_patterns(
        session,
        workspace_id,
        account_ids=account_ids,
        auto_create_only=True,
        # Charges already linked to a record are that record's.
        exclude_recurring_ids={record.id for record in existing},
    )
    created: list[uuid.UUID] = []
    for item in detected.items:
        frequency = CADENCE_TO_FREQUENCY.get(item.cadence)
        if frequency is None:
            continue
        key = recurring_detector_service.merchant_key(item.merchant_name)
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
            user_id, import_log_id,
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
        detected_key=key[:255],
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
    key = record.detected_key or recurring_detector_service.merchant_key(record.description)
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


async def forget_import(
    session: AsyncSession, workspace_id: uuid.UUID, import_log_id: uuid.UUID
) -> list[uuid.UUID]:
    """Undoing an import: delete the detected records its run created, unless
    transactions outside it still show the pattern. Writes no dismissal: the
    person undid an import, not the record.

    Call it once the import's transactions are deleted (flushed), before the
    import log goes. Does not commit; returns the deleted ids."""
    records = list(
        (
            await session.scalars(
                select(RecurringTransaction).where(
                    RecurringTransaction.workspace_id == workspace_id,
                    RecurringTransaction.import_log_id == import_log_id,
                    RecurringTransaction.source == SOURCE_DETECTED,
                )
            )
        ).all()
    )
    if not records:
        return []
    accounts = set(
        (
            await session.scalars(
                select(Account.id).where(
                    Account.workspace_id == workspace_id, Account.type != "credit_card"
                )
            )
        ).all()
    )
    detected = await recurring_detector_service.detect_recurring_patterns(
        session, workspace_id, account_ids=accounts, auto_create_only=True
    )
    still_shown = {
        (recurring_detector_service.merchant_key(item.merchant_name), _record_type(item.direction))
        for item in detected.items
    }
    deleted: list[uuid.UUID] = []
    for record in records:
        key = record.detected_key or recurring_detector_service.merchant_key(record.description)
        if (key, record.type) in still_shown:
            record.import_log_id = None
            continue
        deleted.append(record.id)
        await session.delete(record)
    await session.flush()
    return deleted
