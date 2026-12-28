import calendar
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import NamedTuple, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.app_clock import app_today, get_workspace_timezone, today_in
from app.core.currency import check_transaction_currency
from app.core.money import as_stored_amount
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.recurring_transaction import (
    ALREADY_ENDED,
    END_BEFORE_START,
    RecurringMonthSummary,
    RecurringTransactionCreate,
    RecurringTransactionUpdate,
    ends_before_start,
)
from app.services import category_line_service, category_service, payee_service, recurring_match_service
from app.services._query_filters import category_counts_as_pnl, line_cents, pnl_direction
from app.services.business_days import (
    next_banking_day,
    nth_business_day,
    previous_banking_day,
)
from app.services.credit_card_service import apply_effective_date
from app.services.fx_rate_service import (
    convert_or_none,
    rates_in_callers_transaction,
    resolve_primary_stamp,
    stamp_primary_amount,
)
from app.services.rule_service import apply_rules_to_transaction, settle_rows_by_rule
from app.services.workspace_status_service import hold_active, in_active_workspace


class RecurringDateRangeError(ValueError):
    """An edit would leave the bill ending before it starts.

    Checked against the stored dates, since an edit may send only one of
    them; the router turns it into a 422 like the schema's own check.
    """


class RecurringConflictError(Exception):
    """The bill already exists, or the source transaction already has one.

    The router turns this into a 409 so the UI can say what happened instead
    of showing a 500 from the unique constraint or a silent duplicate.
    """


class RecurringNotGeneratableError(Exception):
    """The bill's next occurrence cannot be generated on request.

    The router turns this into a 409 whose message says what to change.
    """


DUPLICATE_RECURRING_MESSAGE = (
    "A recurring transaction with the same description, frequency and start date already exists"
)
NOT_ACTIVE_MESSAGE = "This recurring transaction is inactive. Turn it on to generate it."
NOTHING_LEFT_MESSAGE = "This recurring transaction has no occurrence left before its end date"
NO_ACCOUNT_MESSAGE = "This recurring transaction has no account to write to. Pick one to generate it."
MOVED_MESSAGE = "This recurring transaction's next date has changed. Check it and try again."
BUSY_MESSAGE = "This recurring transaction is being updated. Try again in a moment."
SOURCE_ALREADY_LINKED_MESSAGE = "This transaction already belongs to a recurring transaction"
DUPLICATE_DETECTED_MESSAGE = (
    "Another detected recurring transaction already covers this merchant and direction"
)


async def _verify_account_in_workspace(
    session: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID
) -> Account:
    """The account, or ValueError if it isn't reachable from this workspace."""
    result = await session.execute(
        select(Account)
        .outerjoin(BankConnection)
        .where(
            Account.id == account_id,
            or_(
                Account.workspace_id == workspace_id,
                BankConnection.workspace_id == workspace_id,
            ),
        )
    )
    account = result.scalar_one_or_none()
    if account is None:
        raise ValueError("Account not found")
    return account


async def _verify_category_in_workspace(
    session: AsyncSession, workspace_id: uuid.UUID, category_id: Optional[uuid.UUID]
) -> None:
    """Raise ValueError unless the category is this workspace's own.

    An unknown id and another workspace's id get the same answer, so the
    response never tells whether a category exists elsewhere.
    """
    if category_id is not None and not await category_service.get_category(
        session, category_id, workspace_id
    ):
        raise ValueError("Category not found")


async def _verify_payee_in_workspace(
    session: AsyncSession, workspace_id: uuid.UUID, payee_id: Optional[uuid.UUID]
) -> None:
    if payee_id is not None and not await payee_service.get_payee(session, payee_id, workspace_id):
        raise ValueError("Payee not found")


async def get_recurring_transactions(
    session: AsyncSession, workspace_id: uuid.UUID
) -> list[RecurringTransaction]:
    result = await session.execute(
        select(RecurringTransaction)
        .where(RecurringTransaction.workspace_id == workspace_id)
        .order_by(RecurringTransaction.next_occurrence)
    )
    return list(result.scalars().all())


async def get_recurring_transaction(
    session: AsyncSession,
    recurring_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Optional[RecurringTransaction]:
    query = select(RecurringTransaction).where(
        RecurringTransaction.id == recurring_id,
        RecurringTransaction.workspace_id == workspace_id,
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none()


async def _fetch_rate_and_check_bounds(
    session: AsyncSession,
    user_id: uuid.UUID,
    amount: Decimal,
    currency: str,
    start_date: Optional[date],
) -> None:
    """Make the bill's rate available, and refuse a conversion past the column.

    An on-demand rate fetch commits the session. Call this before the bill is
    written or locked: run later, the fetch would save an edit that is about to
    be refused and release the lock. The stamp then reads stored rates only.
    """
    user = await session.get(User, user_id)
    if user is not None:
        await resolve_primary_stamp(session, user.primary_currency, amount, currency, start_date)


async def _find_duplicate_recurring(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    description: str,
    frequency: str,
    start_date: date,
    *,
    exclude_id: Optional[uuid.UUID] = None,
) -> Optional[uuid.UUID]:
    """The id of a bill this one repeats: the uq_recurring_tx columns, with the
    description compared without case or the spaces around it, so "Netflix "
    and "NETFLIX" next to "Netflix" are the same bill. `exclude_id` leaves out
    the bill being edited, in the query, so it never hides another match."""
    wanted = _same_name_key(description)
    # uq_recurring_tx compares the raw description, so it lets "Netflix" and
    # "NETFLIX" through together. Two creates of the same bill wait for each
    # other here until the first commits, and the second then reads its row.
    # PostgreSQL only; SQLite, which the tests use, serialises writers itself.
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        key = f"recurring-name:{workspace_id}:{user_id}:{frequency}:{start_date}:{wanted}"
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(key))))
    query = select(RecurringTransaction.id, RecurringTransaction.description).where(
        RecurringTransaction.workspace_id == workspace_id,
        RecurringTransaction.user_id == user_id,
        RecurringTransaction.frequency == frequency,
        RecurringTransaction.start_date == start_date,
    )
    if exclude_id is not None:
        query = query.where(RecurringTransaction.id != exclude_id)
    candidates = await session.execute(query)
    return next(
        (row.id for row in candidates if _same_name_key(row.description) == wanted),
        None,
    )


def _same_name_key(description: str) -> str:
    # In Python, not SQL: SQLite's lower() leaves accented letters alone.
    return description.strip().casefold()


async def create_recurring_transaction(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: RecurringTransactionCreate,
) -> RecurringTransaction:
    account = await _verify_account_in_workspace(session, workspace_id, data.account_id)
    # The same rule as a transaction: a supported code, or the account's own.
    currency = check_transaction_currency(data.currency, account.currency)
    await _verify_category_in_workspace(session, workspace_id, data.category_id)
    await _verify_payee_in_workspace(session, workspace_id, data.payee_id)
    _validate_rules(data.frequency, data.business_day)
    if data.category_id and data.category_lines and data.category_lines.lines:
        raise ValueError("Choose either a category or a split across categories")
    await _fetch_rate_and_check_bounds(
        session, user_id, data.amount, currency, data.start_date
    )
    source_transaction = None
    if data.source_transaction_id is not None:
        source_transaction = (
            await session.execute(
                select(Transaction).where(
                    Transaction.id == data.source_transaction_id,
                    Transaction.workspace_id == workspace_id,
                )
                # Two requests making a bill from the same charge wait for each
                # other here, so the second one reads the committed link and
                # answers 409 instead of building a second bill over it.
                .with_for_update()
            )
        ).scalar_one_or_none()
        if source_transaction is None:
            raise ValueError("Source transaction not found")
        if source_transaction.recurring_transaction_id is not None:
            raise RecurringConflictError(SOURCE_ALREADY_LINKED_MESSAGE)
    intended_day = data.day_of_month or data.start_date.day
    rules = {
        "weekend_adjustment": data.weekend_adjustment,
        "business_day": data.business_day,
        "count_saturdays": data.count_saturdays,
        "holiday_calendar": data.holiday_calendar,
    }
    next_occ = _first_pointer(data.start_date, data.frequency, intended_day, rules)
    # The first occurrence is already covered while skip_first says so, and
    # while the source transaction itself sits on the start date (or on the
    # day the rules move that first occurrence to): generating it would charge
    # the user twice for the same bill.
    if data.skip_first or (
        source_transaction is not None
        and source_transaction.date
        in (data.start_date, adjust_weekend_date(next_occ, **rules))
    ):
        next_occ = _advance_date(next_occ, data.frequency, intended_day=intended_day)
    # The same check the uq_recurring_tx constraint makes, done first so the
    # caller gets a readable message instead of an IntegrityError.
    if await _find_duplicate_recurring(
        session, workspace_id, user_id, data.description, data.frequency, data.start_date
    ) is not None:
        raise RecurringConflictError(DUPLICATE_RECURRING_MESSAGE)
    recurring = RecurringTransaction(
        user_id=user_id,
        workspace_id=workspace_id,
        account_id=data.account_id,
        category_id=data.category_id,
        description=data.description,
        amount=data.amount,
        currency=currency,
        type=data.type,
        frequency=data.frequency,
        weekend_adjustment=data.weekend_adjustment,
        day_of_month=data.day_of_month,
        business_day=data.business_day,
        count_saturdays=data.count_saturdays,
        holiday_calendar=data.holiday_calendar,
        grace_days=data.grace_days,
        payee_id=data.payee_id,
        follow_last_amount=data.follow_last_amount,
        match_keywords=data.match_keywords,
        amount_tolerance_percent=data.amount_tolerance_percent,
        start_date=data.start_date,
        end_date=data.end_date,
        auto_generate=data.auto_generate,
        is_active=data.is_active,
        next_occurrence=next_occ,
    )
    session.add(recurring)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two requests racing past the check above still end in the 409, never
        # in a 500 from the constraint.
        await session.rollback()
        raise RecurringConflictError(DUPLICATE_RECURRING_MESSAGE) from exc
    if source_transaction is not None:
        # The transaction the bill was made from becomes its first occurrence,
        # so the row stops offering "make recurring" and the series knows the
        # charge it already covers.
        source_transaction.recurring_transaction_id = recurring.id
    await category_line_service.replace_template_lines(session, recurring, data.category_lines)
    if source_transaction is not None:
        await recurring_match_service.follow_last_amount(session, recurring, source_transaction)
    await stamp_primary_amount(
        session, user_id, recurring,
        date_field="start_date",
        allow_fetch=False,
    )
    await session.commit()
    await session.refresh(recurring, ["category_lines"])
    await session.refresh(recurring)
    return recurring


async def update_recurring_transaction(
    session: AsyncSession, recurring_id: uuid.UUID, workspace_id: uuid.UUID, data: RecurringTransactionUpdate
) -> Optional[RecurringTransaction]:
    recurring = await get_recurring_transaction(session, recurring_id, workspace_id)
    if not recurring:
        return None

    update_data = data.model_dump(exclude_unset=True)
    if "currency" in update_data:
        # A new code must be supported; the bill's own one is kept as it is,
        # so a bill stored before this check still saves other edits.
        update_data["currency"] = check_transaction_currency(
            update_data["currency"], recurring.currency
        )
    new_amount = update_data.get("amount", recurring.amount)
    new_currency = update_data.get("currency") or recurring.currency
    if (new_amount, new_currency) != (recurring.amount, recurring.currency):
        await _fetch_rate_and_check_bounds(
            session, recurring.user_id, new_amount, new_currency,
            update_data.get("start_date") or recurring.start_date,
        )
    # Two edits of one bill wait for each other here, so the second converts
    # the amount and currency the first one committed.
    recurring = await get_recurring_transaction(
        session, recurring_id, workspace_id, for_update=True
    )
    if not recurring:
        return None
    if "currency" in update_data:
        # Checked again against the locked row: an edit that committed while
        # this one waited may have moved the bill off the code sent back.
        update_data["currency"] = check_transaction_currency(
            update_data["currency"], recurring.currency
        )
    # Same payload rules as a transaction: absent keeps the parts, a list
    # replaces them, an empty list undoes the split.
    lines_payload = data.category_lines if "category_lines" in update_data else None
    update_data.pop("category_lines", None)
    splitting = lines_payload is not None and bool(lines_payload.lines)
    unsplitting = lines_payload is not None and not lines_payload.lines
    if splitting and update_data.get("category_id") is not None:
        raise ValueError("Choose either a category or a split across categories")
    if (splitting or (recurring.has_category_lines and not unsplitting)) and "category_id" in update_data:
        if update_data["category_id"] is not None and not unsplitting:
            raise ValueError("Undo the split across categories before choosing a single category")
        update_data.pop("category_id")
    if unsplitting and update_data.get("category_id") is None:
        # The editor sends a null category alongside; the largest part's
        # category is what an undone split keeps.
        update_data.pop("category_id", None)
    await _verify_category_in_workspace(session, workspace_id, update_data.get("category_id"))
    await _verify_payee_in_workspace(session, workspace_id, update_data.get("payee_id"))
    old_amount = recurring.amount
    old_currency = recurring.currency

    for required in (
        "weekend_adjustment", "start_date", "frequency", "count_saturdays", "grace_days",
        "amount_tolerance_percent", "follow_last_amount",
    ):
        if required in update_data and update_data[required] is None:
            raise ValueError(f"{required} is required")
    # Only an edit of the dates is checked: a bill an older version saved
    # ending before its start can still be paused, renamed or repriced.
    if ("start_date" in update_data or "end_date" in update_data) and ends_before_start(
        update_data.get("start_date", recurring.start_date),
        update_data["end_date"] if "end_date" in update_data else recurring.end_date,
    ):
        raise RecurringDateRangeError(END_BEFORE_START)

    # A recurring transaction must always have an account — reject an explicit
    # null, and verify ownership of any new account_id.
    if "account_id" in update_data:
        new_account_id = update_data["account_id"]
        if new_account_id is None:
            raise ValueError("account_id is required")
        if new_account_id != recurring.account_id:
            await _verify_account_in_workspace(session, workspace_id, new_account_id)

    schedule_changed = any(
        key in update_data and update_data[key] != getattr(recurring, key)
        for key in _SCHEDULE_FIELDS
    )
    previous_next_occurrence = recurring.next_occurrence
    end_changed = "end_date" in update_data and update_data["end_date"] != recurring.end_date
    switching_on = update_data.get("is_active") is True and not recurring.is_active

    _validate_rules(
        update_data.get("frequency", recurring.frequency),
        update_data.get("business_day", recurring.business_day),
    )

    money_changed = any(
        key in update_data and update_data[key] != getattr(recurring, key)
        for key in ("amount", "currency")
    )

    # An edit that renames or moves the bill onto another one, in other case
    # or spacing, is the same duplicate a create refuses. Only a changed key is
    # checked, so a pair an older version saved can still take other edits.
    # The value that will be stored: a field sent empty is checked as empty,
    # only one left out (or null) keeps the bill's own.
    def _stored(field: str):
        value = update_data.get(field)
        return getattr(recurring, field) if value is None else value

    new_description = _stored("description")
    new_key = (
        _same_name_key(new_description),
        _stored("frequency"),
        _stored("start_date"),
    )
    if new_key != (
        _same_name_key(recurring.description), recurring.frequency, recurring.start_date
    ) and await _find_duplicate_recurring(
        session, workspace_id, recurring.user_id,
        new_description,
        new_key[1], new_key[2],
        exclude_id=recurring.id,
    ) is not None:
        raise RecurringConflictError(DUPLICATE_RECURRING_MESSAGE)

    if unsplitting:
        await category_line_service.replace_template_lines(session, recurring, lines_payload)
    for key, value in update_data.items():
        setattr(recurring, key, value)
    try:
        await session.flush()
    except IntegrityError as exc:
        # A detected record turned into another one's direction (ADR 0077), or
        # a bill edited into one that exists: a 409, never a 500.
        await session.rollback()
        detected = "detected_key" in str(exc.orig)
        raise RecurringConflictError(
            DUPLICATE_DETECTED_MESSAGE if detected else DUPLICATE_RECURRING_MESSAGE
        ) from exc
    if splitting:
        await session.flush()
        await category_line_service.replace_template_lines(session, recurring, lines_payload)
    elif "amount" in update_data:
        # An amount edited without new parts resizes the split.
        await category_line_service.rescale_template_lines(session, recurring, old_amount)
    if {"type", "account_id"} & update_data.keys():
        # A debit turned card credit may now carry a transfer part the
        # statement cannot drop.
        await session.flush()
        await category_line_service.validate_template_lines(session, recurring)

    if money_changed:
        # The stamped primary amount converts the old figure; keeping it would
        # project the old value. Cleared first so a currency with no rate yet
        # falls back to the native amount instead of the stale conversion.
        recurring.amount_primary = None
        recurring.fx_rate_used = None
        # Stored rates only: the prefetch above already asked the provider,
        # and a fetch here commits the edit before a refusal below can undo it.
        await stamp_primary_amount(
            session, recurring.user_id, recurring, date_field="start_date",
            allow_fetch=False,
        )

    if schedule_changed:
        intended_day = recurring.day_of_month or recurring.start_date.day
        recurring.next_occurrence = _first_occurrence_on_or_after(
            _first_pointer(
                recurring.start_date, recurring.frequency, intended_day,
                occurrence_rules(recurring),
            ),
            recurring.frequency,
            intended_day=intended_day,
            floor=previous_next_occurrence,
        )

    if recurring.end_date and recurring.next_occurrence > recurring.end_date:
        if switching_on:
            # Switched on, it would sit active with nothing left to generate.
            await session.rollback()
            raise RecurringDateRangeError(ALREADY_ENDED)
        if end_changed or schedule_changed:
            # The same rule generation applies, so an earlier end date stops
            # the bill now instead of when the generator next reaches it. Only
            # an edit of the end or the calendar does: a rename of a bill an
            # older version saved ending early must not switch it off.
            recurring.is_active = False

    if (recurring.amount, recurring.currency) != (old_amount, old_currency):
        # Converted again as on creation, so it follows the edit and one past
        # the column is refused here instead of when an occurrence is written.
        # Cleared first: without a rate, reads fall back to the native amount
        # instead of the conversion of the old figure.
        recurring.amount_primary = None
        recurring.fx_rate_used = None
        await stamp_primary_amount(
            session, recurring.user_id, recurring, date_field="start_date",
            allow_fetch=False,
        )

    await session.commit()
    await session.refresh(recurring, ["category_lines"])
    await session.refresh(recurring)
    return recurring


async def delete_recurring_transaction(
    session: AsyncSession, recurring_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    from app.services import recurring_detection_service

    recurring = await get_recurring_transaction(session, recurring_id, workspace_id)
    if not recurring:
        return False

    # A detected record someone deletes was not recurring to them: its
    # pattern is never created again (ADR 0077).
    await recurring_detection_service.dismiss_detected(session, recurring)
    await session.delete(recurring)
    await session.commit()
    return True


def _advance_months(current: date, months: int, intended_day: int) -> date:
    """Advance by calendar months, clamping only in a shorter target month."""
    month_index = current.month - 1 + months
    year = current.year + month_index // 12
    month = month_index % 12 + 1
    day = min(intended_day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _advance_date(
    current: date, frequency: str, intended_day: Optional[int] = None,
) -> date:
    """Advance a date by the given frequency.

    For the month-based recurrences (monthly up to every 3 years), ``intended_day`` is the day
    the user actually wants (e.g. 31). We cap it to the target month's length
    so short months clamp, but subsequent occurrences recover to the intended
    day when it exists again. Falls back to ``current.day`` when not provided.
    """
    if frequency == "weekly":
        return current + timedelta(weeks=1)
    if frequency == "biweekly":
        return current + timedelta(weeks=2)
    if frequency == "fourweekly":
        return current + timedelta(weeks=4)

    target_day = intended_day if intended_day else current.day
    if frequency == "monthly":
        return _advance_months(current, 1, target_day)
    if frequency == "quarterly":
        return _advance_months(current, 3, target_day)
    if frequency == "semiannual":
        return _advance_months(current, 6, target_day)
    if frequency == "yearly":
        year = current.year + 1
        day = min(target_day, calendar.monthrange(year, current.month)[1])
        return date(year, current.month, day)
    if frequency == "biennial":
        return _advance_months(current, 24, target_day)
    if frequency == "triennial":
        return _advance_months(current, 36, target_day)

    # Preserve the existing monthly fallback for unknown legacy values.
    return _advance_months(current, 1, target_day)


# Fields the occurrence schedule is derived from; changing any of them moves
# the next_occurrence pointer.
_SCHEDULE_FIELDS = (
    "start_date", "day_of_month", "frequency",
    "business_day", "count_saturdays", "holiday_calendar",
)

_MONTH_BASED_FREQUENCIES = (
    "monthly", "quarterly", "semiannual", "yearly", "biennial", "triennial",
)


def _validate_rules(frequency: str, business_day: Optional[int]) -> None:
    """A business-day rule names a day of a month, so it needs months."""
    if business_day is not None and frequency not in _MONTH_BASED_FREQUENCIES:
        raise ValueError(
            "business_day requires a monthly, quarterly, semiannual, yearly, biennial or triennial frequency"
        )


def occurrence_rules(recurring) -> dict:
    """The fields that turn a nominal pointer into the day money moves.

    Passed as keyword arguments to ``adjust_weekend_date`` and
    ``get_occurrences_in_range``, so every caller derives the same date from
    the same row.
    """
    return {
        "weekend_adjustment": recurring.weekend_adjustment or "none",
        "business_day": recurring.business_day,
        "count_saturdays": bool(recurring.count_saturdays),
        "holiday_calendar": recurring.holiday_calendar,
    }


def effective_date_for(recurring, nominal: date) -> date:
    """The day this recurring's occurrence at ``nominal`` is actually due."""
    return adjust_weekend_date(nominal, **occurrence_rules(recurring))


# Days between two occurrences of the schedules short enough for a bill's
# grace (at most 15 days) to reach the next one.
_SHORT_PERIOD_DAYS = {"weekly": 7, "biweekly": 14}


def grace_days_for(recurring) -> int:
    """The grace a bill's late charge gets, kept shorter than its period.

    A grace as long as the period makes an on-day charge read as the previous
    occurrence paid late: a weekly bill with ten days of grace would take a
    charge on the 15th for the occurrence of the 8th. So a weekly bill gets at
    most six days and a biweekly one thirteen, whatever is stored; month-based
    periods are longer than any grace a bill may carry.
    """
    grace = int(recurring.grace_days or 0)
    period = _SHORT_PERIOD_DAYS.get(recurring.frequency)
    return min(grace, period - 1) if period else grace


def late_window_for(recurring, rule_days: int) -> int:
    """The late side of a rule's window once the bill's grace is added to it.

    Capping the grace alone is not enough: the rule already lets a charge be
    ``rule_days`` late, and the grace comes on top. With the default rules a
    weekly bill (two days late) with five days of grace, or a biweekly one
    (five days) with nine, would reach the next due date, and after an unpaid
    occurrence every on-day charge would be linked to the one before. So the
    whole window stays shorter than a weekly or biweekly period. The grace
    never narrows what the rule itself allows, though: a window the workspace
    set that wide is the workspace's choice, not the bill's.
    """
    rule_days = int(rule_days)
    widened = rule_days + grace_days_for(recurring)
    period = _SHORT_PERIOD_DAYS.get(recurring.frequency)
    if period:
        widened = min(widened, period - 1)
    return max(rule_days, widened)


def nearest_occurrence(recurring, when: date, *, include_past: bool = False) -> tuple[date, date]:
    """The occurrence, from the pointer onward, whose due date is nearest ``when``.

    With include_past, start at the first scheduled occurrence instead.

    Returns ``(nominal, effective)``. On a tie the earlier occurrence wins: a
    charge exactly between two is more likely the late one than the early
    one. Lateness within ``grace_days`` does not count toward the distance,
    because the bill says a charge that late is still that occurrence: with
    fifteen days of grace, a charge on 16 Feb pays the bill due 1 Feb, not the
    one due 1 Mar that is two days closer. Occurrences past ``end_date`` are
    not considered; when none is left the pointer's own occurrence is
    returned.
    """
    grace = grace_days_for(recurring)

    def distance(effective: date) -> int:
        late = (when - effective).days
        return max(0, late - grace) if late > 0 else -late

    intended_day = recurring.day_of_month or recurring.start_date.day
    if include_past:
        first = _first_pointer(recurring.start_date, recurring.frequency, intended_day, occurrence_rules(recurring))
        target = min(when, recurring.end_date) if recurring.end_date else when
        pointer = _skip_ahead(first, recurring.frequency, intended_day, target, grace)
    else:
        pointer = recurring.next_occurrence
    best = (pointer, effective_date_for(recurring, pointer))
    for _ in range(600):
        if recurring.end_date and pointer > recurring.end_date:
            break
        effective = effective_date_for(recurring, pointer)
        if distance(effective) < distance(best[1]):
            best = (pointer, effective)
        if effective >= when:
            break
        pointer = _advance_date(pointer, recurring.frequency, intended_day=intended_day)
    return best


# Days one period of a week-based schedule spans, and months one of a
# month-based schedule.
_PERIOD_DAYS = {**_SHORT_PERIOD_DAYS, "fourweekly": 28}
_PERIOD_MONTHS = {
    "monthly": 1, "quarterly": 3, "semiannual": 6, "yearly": 12, "biennial": 24, "triennial": 36,
}


def _skip_ahead(first: date, frequency: str, intended_day: int, when: date, grace: int) -> date:
    """A nominal occurrence of the schedule well before ``when``, reached in one jump.

    Advancing is path independent (week counts, or months from ``first`` on
    ``intended_day``), so the k-th occurrence is computed directly instead of
    stepping from a start that may be centuries old. The jump stops two
    periods plus the grace and a month of business-day shift short of
    ``when``, so every occurrence that could be nearest is still scanned.
    """
    if (when - first).days <= grace + 31:
        return first
    before = when - timedelta(days=grace + 31)
    if frequency in _PERIOD_DAYS:
        period = _PERIOD_DAYS[frequency]
        k = (before - first).days // period - 2
        return first + timedelta(days=period * k) if k > 0 else first
    months = _PERIOD_MONTHS.get(frequency, 1)
    k = ((before.year - first.year) * 12 + before.month - first.month) // months - 2
    return _advance_months(first, months * k, intended_day) if k > 0 else first


def _first_pointer(start: date, frequency: str, intended_day: int, rules: dict) -> date:
    """The schedule's first nominal occurrence, given it starts on ``start``.

    A month-based schedule falls on ``intended_day``, so when the start date
    is another day (start 1 Aug, day 17) the first occurrence is the 17th, not
    the 1st: putting it on the start date made it due on a day nothing is
    charged, and no charge on the 17th could ever be matched to it. An
    occurrence whose effective date would land before ``start`` (the 5th
    business day, for a schedule starting on the 20th) is not one either.

    With a business-day rule only the month of the pointer matters, so the
    start month is judged by its effective date (the 15th business day of a
    month starting on the 10th is still ahead), never by the nominal day.
    """
    pointer = start
    if frequency in _MONTH_BASED_FREQUENCIES:
        day = min(intended_day, calendar.monthrange(start.year, start.month)[1])
        pointer = date(start.year, start.month, day)
        if pointer < start and not rules.get("business_day"):
            pointer = _advance_date(pointer, frequency, intended_day=intended_day)
    if not rules.get("business_day"):
        # A weekend adjustment moving the first occurrence a day or two
        # before the start date is still that occurrence.
        return pointer
    guard = 0
    while adjust_weekend_date(pointer, **rules) < start and guard < 24:
        pointer = _advance_date(pointer, frequency, intended_day=intended_day)
        guard += 1
    return pointer


def _first_occurrence_on_or_after(
    start: date, frequency: str, intended_day: Optional[int], floor: date,
) -> date:
    """Return the first occurrence of the schedule on or after ``floor``.

    The schedule starts at ``start``, as on creation. ``floor`` is the pointer
    before the edit: every occurrence before it was already generated or
    matched, so the new pointer never moves behind it. That keeps an edit from
    backfilling past periods or repeating one that was already charged, while a
    ``start`` later than ``floor`` still defers the rule to ``start``.
    """
    current = start
    while current < floor:
        current = _advance_date(current, frequency, intended_day=intended_day)
    return current


def adjust_weekend_date(
    nominal_date: date,
    weekend_adjustment: str = "none",
    business_day: Optional[int] = None,
    count_saturdays: bool = False,
    holiday_calendar: Optional[str] = None,
) -> date:
    """Return the effective date without changing the nominal schedule date.

    With ``business_day`` the occurrence is the n-th business day of the
    nominal date's month; only the month of the pointer matters then. The
    result is moved off a day no money moves on by ``weekend_adjustment``:
    a weekend, or with ``holiday_calendar`` a holiday too. Without a holiday
    calendar, "previous_friday" and "next_monday" are exactly what they say.
    """
    if weekend_adjustment not in ("none", "previous_friday", "next_monday"):
        raise ValueError(f"Unsupported weekend adjustment: {weekend_adjustment}")

    day = nominal_date
    if business_day:
        day = nth_business_day(
            nominal_date.year, nominal_date.month, business_day,
            holiday_calendar=holiday_calendar, count_saturdays=count_saturdays,
        )
    if weekend_adjustment == "previous_friday":
        return previous_banking_day(day, holiday_calendar)
    if weekend_adjustment == "next_monday":
        return next_banking_day(day, holiday_calendar)
    return day


# The furthest an effective date can sit from its nominal one, in days. A
# business day can be anywhere in the pointer's month; a holiday calendar can
# close for over a week (China's Spring Festival moves 28 January 2025 to
# 5 February), and no calendar closes for a month. Queries that preselect
# schedules by date widen their bound by this much, so a shifted occurrence
# reaches the scan that dates it.
MAX_EFFECTIVE_SHIFT_DAYS = 35


def _scan_margin(business_day: Optional[int], holiday_calendar: Optional[str]) -> int:
    """How far an effective date can sit from its nominal one, in days."""
    if business_day or holiday_calendar:
        return MAX_EFFECTIVE_SHIFT_DAYS
    return 2


def get_occurrences_in_range(
    start: date, frequency: str, end_date: Optional[date],
    range_start: date, range_end: date,
    intended_day: Optional[int] = None,
    weekend_adjustment: str = "none",
    business_day: Optional[int] = None,
    count_saturdays: bool = False,
    holiday_calendar: Optional[str] = None,
) -> list[date]:
    """Compute effective occurrence dates within ``[range_start, range_end)``.

    Schedule advancement and end-date checks use nominal dates. The scan
    margin captures nominal occurrences whose effective date moves across a
    range boundary; filtering happens only after calculating each effective
    date.

    The requested range is what ends the scan, not a count: a caller that
    reads a whole multi-year window (the income-expenses report, #584) gets
    every occurrence in it. The step budget below only stops a schedule that
    refuses to advance, so a wide range is never silently truncated (#1904).
    """
    day = intended_day if intended_day else start.day
    margin = timedelta(days=_scan_margin(business_day, holiday_calendar))
    nominal_range_start = range_start - margin
    nominal_range_end = range_end + margin
    occurrences: list[date] = []
    current = start
    while current < nominal_range_start:
        if end_date and current > end_date:
            return occurrences
        current = _advance_date(current, frequency, intended_day=day)
    # A step advances the schedule by at least a week, so the window cannot
    # hold more occurrences than it has days: the budget is an upper bound on
    # the loop itself and never cuts a date inside the range.
    steps_left = (nominal_range_end - nominal_range_start).days + 1
    while current < nominal_range_end:
        if end_date and current > end_date:
            break
        effective_date = adjust_weekend_date(
            current, weekend_adjustment,
            business_day=business_day, count_saturdays=count_saturdays,
            holiday_calendar=holiday_calendar,
        )
        if range_start <= effective_date < range_end:
            occurrences.append(effective_date)
        current = _advance_date(current, frequency, intended_day=day)
        steps_left -= 1
        if steps_left <= 0:
            break
    return occurrences


def _schedule_anchor(rec) -> date:
    """The nominal occurrence a scan of the whole schedule starts from.

    The schedule's first occurrence as creation sets it, not ``start_date``:
    with a business-day rule the start month's occurrence can fall before the
    start (the first business day, for a bill starting on the 20th), and a day
    of month other than the start's (start 1 Aug, day 17) puts it later. A
    pointer behind that, as on a row created before the first occurrence was
    computed this way, keeps the occurrences it already reached.
    """
    intended_day = rec.day_of_month or rec.start_date.day
    first = _first_pointer(rec.start_date, rec.frequency, intended_day, occurrence_rules(rec))
    return min(first, rec.next_occurrence) if rec.next_occurrence else first


async def _charged_occurrences(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    month_start: date,
    month_end: date,
) -> dict[uuid.UUID, set[date]]:
    """The month's occurrences each stopped definition charged.

    A linked charge belongs to the occurrence it fulfills, not to the month
    of its own date: generation links a charge up to the policy's reach
    before or after the occurrence, so a December 1 occurrence can be paid
    by a November 30 charge and must still count in December.

    Generation walks occurrences in order and stops at the pointer, so the
    occurrences it reached are exactly those before ``next_occurrence``. The
    hand-out walks them backwards from the pointer, each taking the nearest
    charge in its reach that a later one did not take: a later occurrence
    holds its own charge first, and an occurrence generation skipped, such as
    a first one left out on creation, never takes a charge.
    """
    stopped = (await session.execute(
        select(RecurringTransaction).where(
            RecurringTransaction.workspace_id == workspace_id,
            RecurringTransaction.is_active == False,
        )
    )).scalars().all()
    if not stopped:
        return {}
    rule_reach = {
        frequency: await recurring_match_service.occurrence_reach(
            session, workspace_id, frequency
        )
        for frequency in {rec.frequency for rec in stopped}
    }
    # Each bill's grace widens the late side, as it does when generation
    # links a charge (find_real_tx_for_occurrence), so a charge linked within
    # the grace is attributed to its occurrence here too.
    reach = {
        rec.id: (
            rule_reach[rec.frequency][0],
            late_window_for(rec, rule_reach[rec.frequency][1]),
        )
        for rec in stopped
    }
    # A charge sits at most `before` days ahead of its occurrence or `after`
    # days behind it. The walk covers one reach on each side of the month, so
    # the occurrences around it take their own charges first.
    widest = max(before + after for before, after in reach.values())
    walk_start = month_start - timedelta(days=widest)
    walk_end = month_end + timedelta(days=widest)
    linked = (await session.execute(
        select(Transaction.recurring_transaction_id, Transaction.date).where(
            # An account moved to another workspace keeps its charges' links.
            Transaction.workspace_id == workspace_id,
            Transaction.recurring_transaction_id.in_([rec.id for rec in stopped]),
            Transaction.date >= walk_start - timedelta(days=widest),
            Transaction.date < walk_end + timedelta(days=widest),
        )
    )).all()
    charges: dict[uuid.UUID, list[date]] = {}
    for rec_id, charge_date in linked:
        charges.setdefault(rec_id, []).append(charge_date)

    charged: dict[uuid.UUID, set[date]] = {}
    for rec in stopped:
        pending = charges.get(rec.id, [])
        if not pending:
            continue
        before, after = reach[rec.id]
        # Nominal dates past the pointer were never generated.
        reached_until = rec.next_occurrence - timedelta(days=1)
        if rec.end_date and rec.end_date < reached_until:
            reached_until = rec.end_date
        for occurrence in reversed(get_occurrences_in_range(
            start=_schedule_anchor(rec),
            frequency=rec.frequency,
            end_date=reached_until,
            range_start=walk_start,
            range_end=walk_end,
            intended_day=rec.day_of_month or rec.start_date.day,
            **occurrence_rules(rec),
        )):
            in_reach = [
                day for day in pending
                if occurrence - timedelta(days=before) <= day <= occurrence + timedelta(days=after)
            ]
            if not in_reach:
                continue
            taken = min(in_reach, key=lambda day: (abs((day - occurrence).days), day))
            pending.remove(taken)
            if month_start <= occurrence < month_end:
                charged.setdefault(rec.id, set()).add(occurrence)
    return charged


async def get_month_summary(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    month: date,
    primary_currency: str,
    source: Optional[str] = None,
) -> RecurringMonthSummary:
    """Income, expenses and net the definitions expect in ``month``.

    A stopped definition, paused or completed by generation, counts only the
    occurrences it charged in the month, so a completed one keeps its last
    month and a paused one adds nothing it never charged.

    Each definition counts once per occurrence in the month, from its own
    schedule (start date, frequency, day, end date, weekend adjustment), so a
    weekly one counts four or five times and a yearly one only in its month.
    Occurrences already generated count too: this is the month's plan, not
    what is still to come. Ignored categories are left out, and so are
    transfer-like ones, which are only counted. An amount in another
    currency converts from its native amount at the month's first-day rate,
    not from the stamped primary amount, which was taken in the currency of
    whoever created the definition; without a rate, it is left out and
    counted, never read 1:1.

    ``source="detected"`` keeps only the definitions Securo detected, so the
    totals match the list the notification's link shows.
    """
    month_start = month.replace(day=1)
    month_end = _advance_months(month_start, 1, 1)
    # Neither is_active nor the pointer tells a paused definition from one
    # generation completed: an edit can move the pointer of a paused one past
    # its end date. What a stopped definition really charged, through the
    # occurrences linked to it, is what counts for it.
    charged = await _charged_occurrences(session, workspace_id, month_start, month_end)
    result = await session.execute(
        select(RecurringTransaction)
        .outerjoin(Account, RecurringTransaction.account_id == Account.id)
        .where(
            RecurringTransaction.workspace_id == workspace_id,
            or_(
                RecurringTransaction.is_active == True,
                RecurringTransaction.id.in_(list(charged)),
            ),
            # A shifted occurrence can fall before its nominal date (a
            # holiday next to the start of the next month), so the bound
            # leaves room for the furthest shift; the scan dates each one.
            RecurringTransaction.start_date
            < month_end + timedelta(days=MAX_EFFECTIVE_SHIFT_DAYS),
            or_(Account.id.is_(None), Account.is_closed == False),
            *([RecurringTransaction.source == source] if source else []),
        )
        .options(selectinload(RecurringTransaction.category))
    )

    income = expenses = Decimal("0")
    transfer_count = unconverted_count = 0
    rates: dict[str, Optional[Decimal]] = {}
    for rec in result.scalars().all():
        occurrences = get_occurrences_in_range(
            start=_schedule_anchor(rec),
            frequency=rec.frequency,
            end_date=rec.end_date,
            range_start=month_start,
            range_end=month_end,
            intended_day=rec.day_of_month or rec.start_date.day,
            **occurrence_rules(rec),
        )
        if not rec.is_active:
            occurrences = [day for day in occurrences if day in charged[rec.id]]
        if not occurrences:
            continue
        template = abs(rec.amount)
        if rec.has_category_lines and rec.category_lines:
            parts = [(line.category, abs(line.amount)) for line in rec.category_lines]
        else:
            parts = [(rec.category, template)]
        # The total each part counts in; None for one out of both.
        directions = [
            pnl_direction(rec.type, category) if category_counts_as_pnl(category) else None
            for category, _ in parts
        ]
        if any(category and category.treat_as_transfer
               and not category.is_ignored for category, _ in parts):
            transfer_count += len(occurrences)
        if not any(directions) or not template:
            continue

        currency = (rec.currency or "").upper()
        if currency == primary_currency.upper():
            primary = template
        else:
            if currency not in rates:
                # The unrounded rate: each occurrence's total is rounded below.
                rates[currency] = (await convert_or_none(
                    session, Decimal("1"), currency, primary_currency.upper(),
                    month_start,
                ))[1]
            rate = rates[currency]
            if rate is None:
                unconverted_count += len(occurrences)
                continue
            primary = as_stored_amount(template * rate)
        # Each part in the cents the totals read for it once posted: every
        # occurrence is a row of its own, stamped in cents before its lines
        # are read.
        cents = line_cents(primary, [amount for _, amount in parts])
        for direction, part in zip(directions, cents):
            part *= len(occurrences)
            if direction == "income":
                income += part
            elif direction == "expense":
                # A credit filed in a spending category is money back and
                # takes off expenses (#1177).
                expenses += -part if rec.type == "credit" else part

    return RecurringMonthSummary(
        month=month_start,
        currency=primary_currency,
        income=income,
        expenses=expenses,
        net=income - expenses,
        transfer_count=transfer_count,
        unconverted_count=unconverted_count,
    )


async def generate_pending(
    session: AsyncSession,
    user_id: uuid.UUID,
    up_to: Optional[date] = None,
    include_manual: bool = False,
    workspace_id: Optional[uuid.UUID] = None,
) -> int:
    """Generate transactions for all pending recurring transactions up to a given date.
    If up_to is None, defaults to today. This allows the dashboard to pre-generate
    transactions for future months when the user navigates ahead.

    Schedules with auto_generate off are left alone unless include_manual is
    set: the hourly task must never materialize them, while the Generate
    Pending button is the user asking for exactly that.

    workspace_id narrows the run to one workspace. The button passes the
    workspace it was authorized for, so a click there cannot write into
    another workspace the user merely belongs to; unattended runs leave it
    unset and cover all of them.
    Returns the count of transactions generated."""
    # A rate fetched for a new row must not commit midway: the commit would
    # release the workspaces held below while the loop still writes.
    with rates_in_callers_transaction():
        return await _generate_pending(
            session, user_id, up_to, include_manual, workspace_id
        )


async def _generate_pending(
    session: AsyncSession,
    user_id: uuid.UUID,
    up_to: Optional[date],
    include_manual: bool,
    workspace_id: Optional[uuid.UUID],
) -> int:
    # Unattended runs only materialize schedules that opted in to
    # auto-generation. The others are still visited, to link a real charge
    # that already arrived for a due occurrence: without that, a charge the
    # sync could not place (a late salary, a bill whose pointer fell behind)
    # left the occurrence projected forever next to the charge that paid it.
    # Nothing is written into a suspended workspace (ADR 0052).
    generation_filter = in_active_workspace(RecurringTransaction.workspace_id)
    if workspace_id is not None:
        generation_filter = and_(
            generation_filter, RecurringTransaction.workspace_id == workspace_id
        )
    # A person's recurring rows may live in several workspaces, and each
    # workspace keeps its own calendar, so "today" is resolved per workspace.
    # The query is bounded by the latest of those days and the loop below
    # applies each row's own cutoff.
    cutoffs: dict[uuid.UUID, date] = {}
    if up_to is None:
        workspace_ids = (
            await session.execute(
                select(RecurringTransaction.workspace_id)
                .where(
                    RecurringTransaction.user_id == user_id,
                    RecurringTransaction.is_active == True,
                    generation_filter,
                )
                .distinct()
            )
        ).scalars().all()
        for ws_id in workspace_ids:
            cutoffs[ws_id] = today_in(await get_workspace_timezone(session, ws_id))
        if not cutoffs:
            return 0
        latest_cutoff = max(cutoffs.values())
    else:
        latest_cutoff = up_to

    result = await session.execute(
        select(RecurringTransaction)
        .where(
            RecurringTransaction.user_id == user_id,
            RecurringTransaction.is_active == True,
            generation_filter,
            # An effective date can sit before its nominal pointer (a Friday
            # before a weekend, the 5th business day of a month whose pointer
            # is on the 20th), so the query reaches past the cutoff by the
            # widest such gap and the loop applies the exact date.
            RecurringTransaction.next_occurrence <= latest_cutoff + timedelta(days=35),
        )
    )
    recurring_list = list(result.scalars().all())

    # Paired with the workspace: a person may have bills in several, and a
    # category of one of them is still foreign to a bill of another. The
    # lookup asks only for the workspaces these bills belong to, so a legacy
    # bill that still carries another workspace's category never reads that
    # row, not even to discard it.
    category_ids = {r.category_id for r in recurring_list if r.category_id is not None}
    bill_workspaces = {r.workspace_id for r in recurring_list}
    own_categories: set[tuple[uuid.UUID | None, uuid.UUID]] = set()
    if category_ids:
        rows = await session.execute(
            select(Category.id, Category.workspace_id).where(
                Category.id.in_(category_ids),
                Category.workspace_id.in_(bill_workspaces),
            )
        )
        own_categories = {(row.id, row.workspace_id) for row in rows}

    count = 0
    generated: list[Transaction] = []
    # Whether each workspace was still active when its first bill came up.
    # The selection above may be older than a suspension of a workspace whose
    # bills come later in the loop, so each one is read again, and held until
    # the commit, before anything is written into it (ADR 0052).
    held: dict[uuid.UUID, bool] = {}
    for recurring in recurring_list:
        # Legacy rows may exist with a null account_id from before account_id
        # was required. Skip them rather than crashing on Transaction's NOT NULL
        # constraint — the user should edit the recurring to fix it.
        if recurring.account_id is None:
            continue
        if recurring.workspace_id not in held:
            held[recurring.workspace_id] = recurring.workspace_id in await hold_active(
                session, [recurring.workspace_id]
            )
        if not held[recurring.workspace_id]:
            continue
        # Acceptance links a charge and moves the pointer under the bill's
        # lock, after locking that charge. This run takes the same lock, so a
        # placeholder never lands beside a charge accepted for its occurrence
        # and the pointer never goes back behind one, and skips what is held
        # rather than waiting: a bill or charge being settled now is handled on
        # the next run. Everything below is read from the bill as locked, so an
        # edit that landed since the selection (another account, category) is
        # the one used.
        held_bill = await session.scalar(
            select(RecurringTransaction)
            .where(RecurringTransaction.id == recurring.id)
            .with_for_update(of=RecurringTransaction, skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if held_bill is None or not held_bill.is_active or held_bill.account_id is None:
            continue
        generates = include_manual or held_bill.auto_generate
        account = await session.get(Account, recurring.account_id)
        # Sync can move the account to another workspace. Nothing this bill
        # generates may land there, so it waits, pointer untouched, until the
        # account is back or the user points the bill at another one. With row
        # security on, the policy hides a moved account, so None means the same.
        if account is None or account.workspace_id != recurring.workspace_id:
            continue
        # A bill stored with a category of another workspace generates
        # uncategorized, so that category never reaches a transaction here.
        category_id = recurring.category_id
        if (category_id, recurring.workspace_id) not in own_categories:
            # One the selection did not see (an edit since) is checked here.
            category_id = await _own_category_id(session, recurring)
        cutoff = up_to or cutoffs.get(recurring.workspace_id) or app_today()
        if not generates:
            await _link_due_charges(session, recurring, cutoff)
            continue
        # Generate while the effective date is due. The nominal pointer remains
        # authoritative and is the only date used for schedule advancement and
        # end-date evaluation.
        while True:
            effective_occurrence = effective_date_for(
                recurring, recurring.next_occurrence
            )
            if effective_occurrence > cutoff:
                break
            if recurring.end_date and recurring.next_occurrence > recurring.end_date:
                recurring.is_active = False
                break

            settled = await _settle_occurrence(
                session, user_id, recurring, account, category_id, effective_occurrence
            )
            if settled.held:
                break
            category_id = settled.category_id
            if settled.created is not None:
                generated.append(settled.created)
                count += 1

            # Advance to next occurrence
            recurring.next_occurrence = _advance_date(
                recurring.next_occurrence, recurring.frequency,
                intended_day=recurring.day_of_month or recurring.start_date.day,
            )

            # Check again if past end_date after advancing
            if recurring.end_date and recurring.next_occurrence > recurring.end_date:
                recurring.is_active = False

    # Shared once all are written, so each rule owner hears of them in one batch.
    await settle_rows_by_rule(session, generated)
    await session.commit()
    return count


class GeneratedNext(NamedTuple):
    """One occurrence settled on request: a placeholder was written, or a
    real charge that already paid it was linked instead, now or before."""

    recurring: RecurringTransaction
    generated: int
    linked: int
    # The day the settled occurrence was due, by the bill's rules as locked.
    due_date: date


async def generate_next(
    session: AsyncSession,
    recurring_id: uuid.UUID,
    workspace_id: uuid.UUID,
    expected_occurrence: date,
) -> Optional[GeneratedNext]:
    """Generate one bill's next occurrence now, whether or not it came due.

    The row behind each bill: a bill paid a day early, or one the user wants
    on the books before its date, without generating every other pending
    bill. It does to that single occurrence what generate_pending does to a
    due one: the row carries the occurrence's own date, so every reading that
    ties a charge to its occurrence by date still finds it, a real charge that
    already paid it is linked instead of duplicated, and the pointer moves on.
    One click, one occurrence, also when several are overdue.

    ``expected_occurrence`` is the pointer the caller was looking at. A bill
    that moved on since (another member's click, a second click before the
    list refreshed, the hourly run) is refused rather than generated one
    period further than anyone asked for.

    Returns None when the bill is not in this workspace.
    """
    with rates_in_callers_transaction():
        return await _generate_next(session, recurring_id, workspace_id, expected_occurrence)


async def _generate_next(
    session: AsyncSession,
    recurring_id: uuid.UUID,
    workspace_id: uuid.UUID,
    expected_occurrence: date,
) -> Optional[GeneratedNext]:
    if await get_recurring_transaction(session, recurring_id, workspace_id) is None:
        return None
    # Held until the commit, like the unattended run: nothing is written
    # into a workspace suspended meanwhile (ADR 0052).
    if workspace_id not in await hold_active(session, [workspace_id]):
        raise RecurringNotGeneratableError(BUSY_MESSAGE)
    # The same lock, taken the same way, as generate_pending: a bill being
    # settled elsewhere is reported as busy rather than waited for, since the
    # request settling it may hold a charge this one would need.
    recurring = await session.scalar(
        select(RecurringTransaction)
        .where(
            RecurringTransaction.id == recurring_id,
            RecurringTransaction.workspace_id == workspace_id,
        )
        .with_for_update(of=RecurringTransaction, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if recurring is None:
        raise RecurringNotGeneratableError(BUSY_MESSAGE)
    # Read under the lock: this is the pointer the request will move.
    if recurring.next_occurrence != expected_occurrence:
        raise RecurringNotGeneratableError(MOVED_MESSAGE)
    # Before the inactive check: a bill that ran out is inactive too, and
    # turning it back on would not give it an occurrence.
    if recurring.end_date and recurring.next_occurrence > recurring.end_date:
        raise RecurringNotGeneratableError(NOTHING_LEFT_MESSAGE)
    if not recurring.is_active:
        raise RecurringNotGeneratableError(NOT_ACTIVE_MESSAGE)
    account = (
        await session.get(Account, recurring.account_id)
        if recurring.account_id is not None
        else None
    )
    # A legacy bill without an account, or one whose account sync moved to
    # another workspace: nothing it generates may land there.
    if account is None or account.workspace_id != recurring.workspace_id:
        raise RecurringNotGeneratableError(NO_ACCOUNT_MESSAGE)

    due_date = effective_date_for(recurring, recurring.next_occurrence)
    # The row belongs to the bill's owner, as it would had the unattended run
    # written it, whoever in the workspace clicked.
    settled = await _settle_occurrence(
        session,
        recurring.user_id,
        recurring,
        account,
        await _own_category_id(session, recurring),
        due_date,
    )
    if settled.held:
        raise RecurringNotGeneratableError(BUSY_MESSAGE)
    recurring.next_occurrence = _advance_date(
        recurring.next_occurrence, recurring.frequency,
        intended_day=recurring.day_of_month or recurring.start_date.day,
    )
    if recurring.end_date and recurring.next_occurrence > recurring.end_date:
        recurring.is_active = False
    created = [settled.created] if settled.created is not None else []
    await settle_rows_by_rule(session, created)
    await session.commit()
    await session.refresh(recurring, ["category_lines"])
    await session.refresh(recurring)
    return GeneratedNext(
        recurring, generated=len(created), linked=1 - len(created), due_date=due_date
    )


class _Settled(NamedTuple):
    """What became of one occurrence: a charge held elsewhere stops the bill,
    a real charge was linked or already was, or a placeholder was created."""

    held: bool
    created: Optional[Transaction]
    category_id: Optional[uuid.UUID]


async def _settle_occurrence(
    session: AsyncSession,
    user_id: uuid.UUID,
    recurring: RecurringTransaction,
    account: Account,
    category_id: Optional[uuid.UUID],
    effective_occurrence: date,
) -> _Settled:
    """Link the real charge that paid an occurrence, or write its placeholder.

    The caller holds the bill's lock and moves the pointer afterwards.
    """
    # A real charge linked to the bill may already pay the occurrence at the
    # pointer: the transaction a bill was made from, when the bill starts
    # before it, is linked without the pointer moving past it. The lookup
    # below only reads unlinked charges, so it would not see that one and a
    # second row would be written beside it. Nothing else is linked either:
    # another charge near a paid occurrence is another expense.
    if await _already_paid(
        session, recurring, (recurring.next_occurrence, effective_occurrence)
    ):
        return _Settled(False, None, category_id)
    # If a real transaction (synced/imported/manual) already covers this
    # occurrence, link it to the bill instead of writing a duplicate
    # placeholder (issue #116). Otherwise materialize the placeholder,
    # stamped with the recurring link so a later synced charge merges
    # into it rather than duplicating.
    existing_real = await recurring_match_service.find_real_tx_for_occurrence(
        session, recurring, effective_occurrence
    )
    if existing_real is not None:
        if await _charge_is_held(session, existing_real):
            return _Settled(True, None, category_id)
        existing_real.recurring_transaction_id = recurring.id
        category_before = recurring.category_id
        await recurring_match_service.follow_last_amount(session, recurring, existing_real)
        if recurring.category_id != category_before:
            # Following can leave a split it could not keep on its
            # largest category: what this run generates next carries it.
            category_id = await _own_category_id(session, recurring)
        # A split bill hands its parts to an uncategorized charge.
        await category_line_service.apply_template_split(session, existing_real, recurring)
        return _Settled(False, None, category_id)
    else:
        # An occurrence reaches this point once it came due, or earlier
        # when the user asked for it by hand (generate_next), so the row is
        # a charge that happened rather than a forecast.
        # Whether to trust that depends on who else writes to the
        # account:
        #
        # Bank-synced: the incoming charge often fails to match this
        # placeholder, and two posted rows for one charge inflate the
        # balance silently. Holding the placeholder as pending keeps
        # it out of the actuals until something confirms it, so a
        # missed match costs a visible stale row instead of a wrong
        # number. Improving the match itself is the real fix (#588);
        # this is the guard until then.
        #
        # Manual: nothing else ever writes to the account, so there is
        # no charge to duplicate against and nothing that would ever
        # post the row. Pending there buys no safety and stops the
        # balance from moving.
        is_synced_account = account is not None and account.connection_id is not None
        transaction = Transaction(
            user_id=user_id,
            workspace_id=recurring.workspace_id,
            account_id=recurring.account_id,
            category_id=category_id,
            description=recurring.description,
            amount=recurring.amount,
            currency=recurring.currency,
            date=effective_occurrence,
            type=recurring.type,
            source="recurring",
            status="pending" if is_synced_account else "posted",
            recurring_transaction_id=recurring.id,
            payee_id=recurring.payee_id,
        )
        apply_effective_date(transaction, account)
        if recurring.has_category_lines:
            # The occurrence starts split like its template.
            category_line_service.copy_lines_to(transaction, recurring.category_lines)
        session.add(transaction)
        await session.flush()
        await stamp_primary_amount(session, user_id, transaction)
        # A new row reads the rules like any other (#568). The
        # template's category is already set, so category rules
        # leave it alone.
        await apply_rules_to_transaction(session, user_id, transaction)
        if transaction.status == "pending":
            # The matcher skips ignored placeholders, so an ignored
            # one would leave its bank charge to land beside it.
            # Sync and import carry the rule's ignore over when the
            # charge is folded in.
            transaction.is_ignored = False
        return _Settled(False, transaction, category_id)


async def _already_paid(
    session: AsyncSession, recurring: RecurringTransaction, occurrence: tuple[date, date]
) -> bool:
    """Whether a real charge linked to the bill pays this ``(nominal, effective)``
    occurrence.

    The link does not say which occurrence a charge paid, and the nearest one
    is not always it: a weekly bill with four days of grace takes a charge six
    days late, one day before the next occurrence. Read as paying that next
    one, it would settle two and the second expense would never be written. So
    a charge the matcher could have linked to an earlier occurrence pays that
    one while nothing else does, and each charge pays a single occurrence.
    """
    rows = (await session.execute(
        select(Transaction.date, Transaction.source, Transaction.is_ignored)
        .where(
            Transaction.workspace_id == recurring.workspace_id,
            Transaction.recurring_transaction_id == recurring.id,
        )
        .order_by(Transaction.date, Transaction.id)
    )).all()
    charges = [day for day, source, ignored in rows if source != "recurring" and not ignored]
    nearest = {day: nearest_occurrence(recurring, day, include_past=True) for day in set(charges)}
    if occurrence not in nearest.values():
        return False
    # A generated row stands for the occurrence it was written for.
    taken = {
        nearest_occurrence(recurring, day, include_past=True)
        for day, source, _ in rows
        if source == "recurring"
    }
    late = await recurring_match_service.late_reach(session, recurring)
    for day in charges:
        earlier = _occurrences_between(recurring, day - timedelta(days=late), nearest[day][1])
        paid = next((one for one in earlier if one not in taken), nearest[day])
        if paid == occurrence:
            return True
        taken.add(paid)
    return False


def _occurrences_between(recurring, since: date, before: date) -> list[tuple[date, date]]:
    """The bill's ``(nominal, effective)`` occurrences from ``since`` until the
    day before ``before``."""
    intended_day = recurring.day_of_month or recurring.start_date.day
    first = _first_pointer(
        recurring.start_date, recurring.frequency, intended_day, occurrence_rules(recurring)
    )
    pointer = _skip_ahead(first, recurring.frequency, intended_day, since, 0)
    found = []
    while (effective := effective_date_for(recurring, pointer)) < before:
        if effective >= since:
            found.append((pointer, effective))
        pointer = _advance_date(pointer, recurring.frequency, intended_day=intended_day)
    return found


# What a charge is matched on, and its link to a bill.
_MATCHED_ON = (
    "recurring_transaction_id", "workspace_id", "account_id", "date", "amount", "currency",
    "type", "description", "payee_id", "category_id", "is_ignored",
)


async def _charge_is_held(session: AsyncSession, charge: Transaction) -> bool:
    """Lock a charge about to be linked, unless another request holds it: one
    settling it holds it before the bill, so waiting here could close a cycle.

    A charge linked, edited or deleted since it was read counts as held too:
    what made it fit may no longer be true, so the next run judges it again.
    """
    locked = (await session.execute(
        select(*(getattr(Transaction, name) for name in _MATCHED_ON))
        .where(Transaction.id == charge.id)
        .with_for_update(of=Transaction, skip_locked=True)
    )).one_or_none()
    return locked is None or tuple(locked) != tuple(getattr(charge, name) for name in _MATCHED_ON)


async def _own_category_id(
    session: AsyncSession, recurring: RecurringTransaction
) -> Optional[uuid.UUID]:
    """The bill's category, when it belongs to the bill's own workspace."""
    if recurring.category_id is None:
        return None
    category = await session.get(Category, recurring.category_id)
    if category is None or category.workspace_id != recurring.workspace_id:
        return None
    return category.id


async def _link_due_charges(
    session: AsyncSession, recurring: RecurringTransaction, cutoff: date
) -> None:
    """Link real charges to the due occurrences of a bill that is not generated.

    No placeholder is ever written here. Each due occurrence is looked up on
    its own, and the pointer moves only past the last one a charge answered:
    an occurrence nothing paid stays projected, so an unpaid bill is still
    visible, unless a later occurrence was paid, which settles that the
    schedule moved on.
    """
    intended_day = recurring.day_of_month or recurring.start_date.day
    pointer = recurring.next_occurrence
    last_linked: Optional[date] = None
    for _ in range(60):
        if recurring.end_date and pointer > recurring.end_date:
            break
        effective = effective_date_for(recurring, pointer)
        if effective > cutoff:
            break
        real = await recurring_match_service.find_real_tx_for_occurrence(
            session, recurring, effective
        )
        if real is not None:
            if await _charge_is_held(session, real):
                break
            real.recurring_transaction_id = recurring.id
            await recurring_match_service.follow_last_amount(session, recurring, real)
            await session.flush()
            last_linked = pointer
        pointer = _advance_date(pointer, recurring.frequency, intended_day=intended_day)
    if last_linked is None:
        return
    recurring.next_occurrence = _advance_date(
        last_linked, recurring.frequency, intended_day=intended_day
    )
    if recurring.end_date and recurring.next_occurrence > recurring.end_date:
        recurring.is_active = False
