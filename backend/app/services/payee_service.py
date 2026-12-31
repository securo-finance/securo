import uuid
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Optional, cast

from sqlalchemy import CursorResult, case, literal, or_, select, func, update, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payee import Payee, PayeeMapping, PayeeTaxId
from app.models.transaction import Transaction, mark_payee_removed
from app.models.recurring_transaction import RecurringTransaction
from app.models.category import Category
from app.fiscal.registry import TaxIdKind, format_for_display, normalise_and_validate
from app.schemas.payee import PayeeCreate, PayeeUpdate


async def get_payees(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    q: Optional[str] = None,
    type: Optional[str] = None,
    is_favorite: Optional[bool] = None,
) -> list[Payee]:
    """List all payees in a workspace with transaction counts."""
    count_subq = (
        select(
            Transaction.payee_id,
            func.count(Transaction.id).label("tx_count"),
        )
        .where(Transaction.payee_id.isnot(None))
        .group_by(Transaction.payee_id)
        .subquery()
    )
    tx_count = func.coalesce(count_subq.c.tx_count, 0)
    stmt = (
        select(Payee, tx_count.label("transaction_count"))
        .outerjoin(count_subq, Payee.id == count_subq.c.payee_id)
        .where(Payee.workspace_id == workspace_id)
    )

    if q:
        from sqlalchemy import or_
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(or_(Payee.name.ilike(pattern), Payee.notes.ilike(pattern)))

    if type:
        stmt = stmt.where(Payee.type == type)

    if is_favorite is not None:
        stmt = stmt.where(Payee.is_favorite == is_favorite)

    stmt = stmt.order_by(Payee.name)
    result = await session.execute(stmt)
    payees = []
    for row in result.all():
        payee = row[0]
        payee.transaction_count = row[1]
        payees.append(payee)
    return payees


async def get_payee(session: AsyncSession, payee_id: uuid.UUID, workspace_id: uuid.UUID) -> Optional[Payee]:
    result = await session.execute(
        select(Payee).where(Payee.id == payee_id, Payee.workspace_id == workspace_id)
    )
    return result.scalar_one_or_none()



def _same_name_as(name: str):
    """The predicate the uq_payees_workspace_id_lower_name index enforces,
    with both sides folded by the database.

    Folding the incoming name in Python instead looks equivalent and is not:
    `lower()` follows the database's locale, and a cluster created with the
    C locale (a common default in Kubernetes Postgres charts, unlike the
    en_US.utf8 our compose file gets) leaves every non-ASCII capital alone
    where Python folds it. "MÜLLER GmbH" then never matched itself: the
    lookup missed, the insert hit the index, the retry missed again, and a
    whole bank sync went down over one counterparty (#678). Sending the name
    through the same `lower(trim())` the index uses makes lookup and
    constraint agree by construction, whatever the locale.
    """
    return func.lower(func.trim(Payee.name)) == func.lower(func.trim(literal(name)))


async def find_payee_by_name(
    session: AsyncSession, workspace_id: uuid.UUID, name: str
) -> Optional[Payee]:
    """Find the payee that the workspace unique index would consider the same.

    Read-only counterpart of the duplicate check `create_payee` performs, for
    callers that need to report a collision before writing anything.
    """
    result = await session.execute(
        select(Payee).where(
            Payee.workspace_id == workspace_id,
            _same_name_as(name),
        )
    )
    return result.scalar_one_or_none()


def parse_sync_tax_id(
    kind: Optional[str], value: Optional[str]
) -> tuple[TaxIdKind, str] | None:
    """A provider's document as (kind, stored value), or None when it fails.

    A masked or mistyped number is dropped rather than stored: the document
    is used as identity, and a wrong one would merge unrelated people.
    """
    if not kind or not value:
        return None
    try:
        tax_kind = TaxIdKind(kind)
    except ValueError:
        return None
    normalised, error = normalise_and_validate(tax_kind, value)
    return None if error is not None else (tax_kind, normalised)


async def _find_by_tax_id(
    session: AsyncSession, workspace_id: uuid.UUID, kind: TaxIdKind, value: str
) -> Optional[Payee]:
    result = await session.execute(
        select(Payee)
        .join(PayeeTaxId, PayeeTaxId.payee_id == Payee.id)
        .where(
            Payee.workspace_id == workspace_id,
            PayeeTaxId.workspace_id == workspace_id,
            PayeeTaxId.kind == kind.value,
            PayeeTaxId.value == value,
        )
        .order_by(Payee.created_at, Payee.id)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _find_by_document_name(
    session: AsyncSession, workspace_id: uuid.UUID, kind: TaxIdKind, value: str
) -> Optional[Payee]:
    """A payee an older sync named after the bare document, when no name came."""
    document_names = {value, format_for_display(kind, value)}
    result = await session.execute(
        select(Payee)
        .where(
            Payee.workspace_id == workspace_id,
            or_(*(_same_name_as(document_name) for document_name in document_names)),
        )
        .order_by(Payee.created_at, Payee.id)
        .limit(1)
    )
    return result.scalar_one_or_none()


def _sync_name(name: str) -> str:
    return name.strip()[:255]


async def find_sync_payee(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    name: Optional[str],
    *,
    tax_id_kind: Optional[str] = None,
    tax_id_value: Optional[str] = None,
) -> Optional[Payee]:
    """The payee `get_or_create_payee` would link for this name and document,
    without writing anything.

    Lookup order: the document (a person keeps it when the bank spells the
    name differently), then the name, then a payee an older sync named after
    the document itself.
    """
    tax_id = parse_sync_tax_id(tax_id_kind, tax_id_value)
    if tax_id is not None:
        payee = await _find_by_tax_id(session, workspace_id, *tax_id)
        if payee is not None:
            return payee
    clean = _sync_name(name or "")
    if clean:
        payee = await find_payee_by_name(session, workspace_id, clean)
        if payee is not None:
            return payee
    if tax_id is not None:
        return await _find_by_document_name(session, workspace_id, *tax_id)
    return None


async def get_or_create_payee(
    session: AsyncSession,
    user_id: uuid.UUID,
    name: str,
    *,
    workspace_id: uuid.UUID,
    source: str = "sync",
    tax_id_kind: Optional[str] = None,
    tax_id_value: Optional[str] = None,
) -> Payee:
    """Find a normalized workspace payee or create it.

    `source` is stamped only on rows this call creates. An existing payee
    keeps its source, so a counterparty somebody entered by hand keeps
    saying so even after sync sees the same name — the same protection that
    already keeps sync from overwriting manual edits.

    A valid document (`tax_id_kind`, `tax_id_value`) is matched before the
    name (`find_sync_payee`) and attached to the payee returned when it holds
    none of that kind. A payee a sync once named after the bare document
    takes the incoming name.

    Defaults to `sync` because that is what this function is for: the bulk
    path that turns bank descriptors into rows. The CSV importer passes
    `import` explicitly.
    """
    name = _sync_name(name)
    if not name:
        raise ValueError("Payee name cannot be empty")

    tax_id = parse_sync_tax_id(tax_id_kind, tax_id_value)
    payee = await find_sync_payee(
        session, workspace_id, name, tax_id_kind=tax_id_kind, tax_id_value=tax_id_value
    )
    if payee is not None:
        if tax_id is not None:
            await _attach_sync_tax_id(session, payee, workspace_id, *tax_id)
            await _replace_legacy_document_name(session, payee, workspace_id, name, *tax_id)
        return payee

    # Mirrors the uq_payees_workspace_id_lower_name index exactly, so the
    # retry hits the same row the unique constraint rejected.
    lookup = select(Payee).where(
        Payee.workspace_id == workspace_id,
        _same_name_as(name),
    )
    payee = Payee(
        user_id=user_id,
        workspace_id=workspace_id,
        name=name,
        source=source,
    )
    try:
        async with session.begin_nested():
            session.add(payee)
            await session.flush()
    except IntegrityError:
        # Another sync/import created it after our lookup. The savepoint keeps
        # the caller's transaction usable; return the winner instead.
        result = await session.execute(lookup)
        existing = result.scalar_one_or_none()
        if existing:
            payee = existing
        else:
            raise

    if tax_id is not None:
        await _attach_sync_tax_id(session, payee, workspace_id, *tax_id)
    return payee


async def _attach_sync_tax_id(
    session: AsyncSession,
    payee: Payee,
    workspace_id: uuid.UUID,
    kind: TaxIdKind,
    value: str,
) -> None:
    result = await session.execute(
        select(PayeeTaxId).where(
            PayeeTaxId.payee_id == payee.id,
            PayeeTaxId.kind == kind.value,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        try:
            async with session.begin_nested():
                session.add(
                    PayeeTaxId(
                        payee_id=payee.id,
                        workspace_id=workspace_id,
                        kind=kind.value,
                        value=value,
                    )
                )
                await session.flush()
        except IntegrityError:
            # Another sync may have attached the same document after our read.
            result = await session.execute(
                select(PayeeTaxId).where(
                    PayeeTaxId.payee_id == payee.id,
                    PayeeTaxId.kind == kind.value,
                )
            )
            row = result.scalar_one_or_none()
            if row is None:
                raise
    if row is not None and row.value != value:
        return

    if payee.type is None:
        if kind == TaxIdKind.CPF:
            payee.type = "person"
        elif kind == TaxIdKind.CNPJ:
            payee.type = "company"
    await session.flush()


async def _replace_legacy_document_name(
    session: AsyncSession,
    payee: Payee,
    workspace_id: uuid.UUID,
    incoming_name: str,
    kind: TaxIdKind,
    value: str,
) -> None:
    """Rename a sync payee called by the bare document once a name arrives.

    Only a payee the sync named (not one typed by hand), only while its name
    is still that same document, and never to another spelling of the
    document or to a name another payee already holds.
    """
    if payee.source != "sync":
        return
    stored_value, error = normalise_and_validate(kind, payee.name)
    if error is not None or stored_value != value:
        return
    incoming_value, incoming_error = normalise_and_validate(kind, incoming_name)
    if incoming_error is None and incoming_value == value:
        return
    conflict = await session.execute(
        select(Payee.id)
        .where(
            Payee.workspace_id == workspace_id,
            Payee.id != payee.id,
            _same_name_as(incoming_name),
        )
        .limit(1)
    )
    if conflict.scalar_one_or_none() is None:
        payee.name = incoming_name
        await session.flush()


async def _apply_tax_ids(
    session: AsyncSession,
    payee: Payee,
    workspace_id: uuid.UUID,
    incoming: list,
) -> None:
    """Replace this payee's fiscal documents with `incoming`.

    Replace rather than merge: the caller sends the set that should remain,
    which makes removing a document the same operation as changing one and
    leaves no way to end up with a stale row nobody meant to keep.

    Validation is by document kind and deliberately not by the workspace's
    jurisdiction. A Brazilian consultancy billing a Berlin client stores a
    German VAT number, and it is checked as a VAT number.
    """
    normalised: dict[TaxIdKind, str] = {}
    for item in incoming:
        kind = TaxIdKind(item.kind)
        value, error = normalise_and_validate(kind, item.value)
        # An emptied field means "drop this document", not "store nothing".
        if error == "empty":
            continue
        if error:
            raise ValueError(f"invalid_tax_id:{kind.value}:{error}")
        # One document per kind, enforced by a unique constraint. Keeping the
        # last silently would discard the caller's earlier value: two CNPJs on
        # one counterparty is a mistake worth reporting, not resolving.
        if kind in normalised:
            raise ValueError(f"duplicate_tax_id:{kind.value}")
        normalised[kind] = value

    # Queried rather than read off `payee.tax_ids`: a freshly flushed payee
    # would lazy-load the collection, and lazy IO inside an async session is
    # exactly the MissingGreenlet this codebase must not hand a user.
    rows = await session.execute(
        select(PayeeTaxId).where(PayeeTaxId.payee_id == payee.id)
    )
    existing = {row.kind: row for row in rows.scalars().all()}
    for kind_value, row in existing.items():
        if TaxIdKind(kind_value) not in normalised:
            await session.delete(row)
    for kind, value in normalised.items():
        row = existing.get(kind.value)
        if row is None:
            session.add(
                PayeeTaxId(
                    payee_id=payee.id,
                    workspace_id=workspace_id,
                    kind=kind.value,
                    value=value,
                )
            )
        elif row.value != value:
            row.value = value
    await session.flush()


def written_details(details: Optional[Mapping[str, str | bool]]) -> Optional[dict[str, str | bool]]:
    """Without the blanks. An empty one is a client whose details were cleared,
    and `None` one nobody ever filled in."""
    if details is None:
        return None
    said = {k: v.strip() if isinstance(v, str) else v for k, v in details.items()}
    return {key: value for key, value in said.items() if value}


async def create_payee(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: PayeeCreate,
) -> Payee:
    name = data.name.strip()
    if not name:
        raise ValueError("Payee name cannot be empty")

    # Raised as a code, like the tax-id errors above: the client turns it into
    # a translated sentence, which prose in English here could never be.
    existing = await session.execute(
        select(Payee).where(
            Payee.workspace_id == workspace_id,
            _same_name_as(name),
        )
    )
    if existing.scalar_one_or_none():
        raise ValueError("duplicate_payee_name")

    fields = data.model_dump(exclude={"tax_ids"})
    fields["name"] = name
    fields["fiscal_details"] = written_details(data.fiscal_details)
    # Stamped here rather than taken from the request: this is the path a
    # person went through a form to reach.
    payee = Payee(user_id=user_id, workspace_id=workspace_id, source="manual", **fields)
    session.add(payee)
    await session.flush()
    await _apply_tax_ids(session, payee, workspace_id, data.tax_ids)

    # Self-mapping for merge tracking
    mapping = PayeeMapping(id=payee.id, user_id=user_id, workspace_id=workspace_id, target_id=payee.id)
    session.add(mapping)

    await session.commit()
    await session.refresh(payee)
    payee.transaction_count = 0
    return payee


async def name_is_taken(session: AsyncSession, payee: Payee, name: str) -> bool:
    """Whether another payee of the same workspace has this name."""
    other = await session.scalar(
        select(Payee.id)
        .where(
            Payee.workspace_id == payee.workspace_id,
            _same_name_as(name),
            Payee.id != payee.id,
        )
        .limit(1)
    )
    return other is not None


async def apply_update(session: AsyncSession, payee: Payee, data: PayeeUpdate) -> None:
    """`update_payee` for a caller that saves something else with it. Doesn't commit."""
    update_data = data.model_dump(exclude_unset=True)
    # Documents are handled separately: they live in their own table and are
    # replaced as a set, not assigned onto the payee row.
    tax_ids = update_data.pop("tax_ids", None)

    # Check name uniqueness if name is being changed
    if "name" in update_data:
        name = (update_data["name"] or "").strip()
        if not name:
            raise ValueError("Payee name cannot be empty")
        update_data["name"] = name
        if await name_is_taken(session, payee, name):
            raise ValueError("duplicate_payee_name")

    if "fiscal_details" in update_data:
        update_data["fiscal_details"] = written_details(update_data["fiscal_details"])

    for key, value in update_data.items():
        setattr(payee, key, value)

    if tax_ids is not None:
        await _apply_tax_ids(session, payee, payee.workspace_id, data.tax_ids or [])


async def update_payee(
    session: AsyncSession, payee_id: uuid.UUID, workspace_id: uuid.UUID, data: PayeeUpdate
) -> Optional[Payee]:
    payee = await get_payee(session, payee_id, workspace_id)
    if not payee:
        return None
    await apply_update(session, payee, data)
    await session.commit()
    await session.refresh(payee)
    return payee


async def _invoice_count(session: AsyncSession, payee_ids: list[uuid.UUID]) -> int:
    """How many invoices name any of these counterparties.

    Reads the model rather than calling the invoicing service: this is
    the same layer, and a service-to-service call here would make the
    payee module depend on a module most workspaces never enable.
    """
    from app.models.invoice import Invoice

    result = await session.execute(
        select(func.count())
        .select_from(Invoice)
        .where(Invoice.payee_id.in_(payee_ids))
    )
    return int(result.scalar_one())


async def _live_schedule_count(session: AsyncSession, payee_ids: list[uuid.UUID]) -> int:
    """How many live recurring invoice agreements name these counterparties.

    Same reasoning as `_invoice_count`: read the model here instead of
    depending on the invoicing service. A live agreement is about the
    future, so a merge must not silently rewrite who the client is billed
    by. An ended one is history, like the invoices it issued, and moves
    with them.
    """
    from app.models.invoice_schedule import InvoiceSchedule

    result = await session.execute(
        select(func.count())
        .select_from(InvoiceSchedule)
        .where(InvoiceSchedule.payee_id.in_(payee_ids))
        .where(InvoiceSchedule.status != "ended")
    )
    return int(result.scalar_one())


async def _unlink_transactions(session: AsyncSession, payee_ids: list[uuid.UUID]) -> None:
    """Take deleted payees off their transactions.

    A synced row records the removal (`mark_payee_removed`), so a later
    sync does not link it to a name its payload now reads. The rows are
    locked first: their flush unlinks by id, so an edit moving one to
    another payee in the meantime would otherwise lose its payee.
    """
    synced = await session.execute(
        select(Transaction)
        .where(Transaction.payee_id.in_(payee_ids), Transaction.source == "sync")
        .with_for_update()
    )
    for row in synced.scalars():
        mark_payee_removed(row)
        row.payee_id = None
    await session.flush()
    await session.execute(
        update(Transaction)
        .where(Transaction.payee_id.in_(payee_ids))
        .values(payee_id=None)
    )


async def delete_payee(session: AsyncSession, payee_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    payee = await get_payee(session, payee_id, workspace_id)
    if not payee:
        return False

    # Invoices hold this payee under a RESTRICT foreign key, deliberately:
    # deleting a client must never silently delete the record of money
    # they owed. Refuse in words rather than letting the constraint
    # surface as a 500, and point at the way out — merging keeps the
    # history, which is what someone deleting a duplicate actually wants.
    invoiced = await _invoice_count(session, [payee_id])
    if invoiced:
        raise ValueError(
            f"payee_has_invoices:{invoiced}"
        )

    await _unlink_transactions(session, [payee_id])

    await session.execute(update(RecurringTransaction).where(RecurringTransaction.workspace_id == workspace_id, RecurringTransaction.payee_id == payee_id).values(payee_id=None))

    # Delete mappings pointing to this payee
    await session.execute(
        delete(PayeeMapping).where(PayeeMapping.target_id == payee_id)
    )

    await session.delete(payee)
    await session.commit()
    return True


async def bulk_delete_payees(session: AsyncSession, workspace_id: uuid.UUID, payee_ids: list[uuid.UUID]) -> int:
    # Check which payees exist in this workspace first
    payees_query = await session.execute(
        select(Payee.id).where(Payee.id.in_(payee_ids), Payee.workspace_id == workspace_id)
    )
    valid_ids = [row[0] for row in payees_query.all()]

    if not valid_ids:
        return 0

    invoiced = await _invoice_count(session, valid_ids)
    if invoiced:
        raise ValueError(f"payee_has_invoices:{invoiced}")

    await _unlink_transactions(session, valid_ids)

    await session.execute(update(RecurringTransaction).where(RecurringTransaction.workspace_id == workspace_id, RecurringTransaction.payee_id.in_(valid_ids)).values(payee_id=None))

    # Delete mappings pointing to this payee
    await session.execute(
        delete(PayeeMapping).where(PayeeMapping.target_id.in_(valid_ids))
    )

    # Delete payees
    result = await session.execute(
        delete(Payee).where(Payee.id.in_(valid_ids))
    )
    
    await session.commit()
    return cast(CursorResult, result).rowcount


async def merge_payees(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    target_id: uuid.UUID,
    source_ids: list[uuid.UUID],
) -> int:
    """Merge source payees into target. Returns number of transactions reassigned."""
    # Validate target
    target = await get_payee(session, target_id, workspace_id)
    if not target:
        raise ValueError("Target payee not found")

    # Validate sources
    for source_id in source_ids:
        if source_id == target_id:
            continue
        source = await get_payee(session, source_id, workspace_id)
        if not source:
            raise ValueError(f"Source payee {source_id} not found")

    # A live schedule is the agreement to bill this client every period,
    # not a record of what was already billed. Moving it would silently
    # change who the client signed with, so refuse, and say why. An ended
    # agreement is history: the invoices it issued already move, so the row
    # follows them below.
    merging_ids = [source_id for source_id in source_ids if source_id != target_id]
    scheduled = await _live_schedule_count(session, merging_ids) if merging_ids else 0
    if scheduled:
        raise ValueError(f"payee_has_schedules:{scheduled}")

    # Reassign transactions
    result = await session.execute(
        update(Transaction)
        .where(Transaction.payee_id.in_(source_ids))
        .values(payee_id=target_id)
    )
    await session.execute(update(RecurringTransaction).where(RecurringTransaction.workspace_id == workspace_id, RecurringTransaction.payee_id.in_(source_ids)).values(payee_id=target_id))
    reassigned = cast(CursorResult, result).rowcount

    # Invoices follow the merge for the same reason transactions do: the
    # two rows were one counterparty all along, and leaving the invoices
    # behind would both strand them and trip the RESTRICT foreign key on
    # the delete below.
    #
    # The issued document is untouched by this. Its snapshot froze the
    # client's name and documents at issuance, so a merge changes who the
    # invoice is *linked to* without rewriting what the client received.
    from app.models.invoice import Invoice

    await session.execute(
        update(Invoice)
        .where(Invoice.payee_id.in_(source_ids))
        .values(payee_id=target_id)
    )

    # Ended schedules are the agreements those invoices were issued under,
    # so they follow the same route. Nothing live is left here: it was
    # refused above. Without the move the RESTRICT foreign key would fail
    # the delete below with a 500.
    from app.models.invoice_schedule import InvoiceSchedule

    await session.execute(
        update(InvoiceSchedule)
        .where(InvoiceSchedule.payee_id.in_(source_ids))
        .values(payee_id=target_id)
    )

    # Update mappings: point source mappings to target
    for source_id in source_ids:
        if source_id == target_id:
            continue
        await session.execute(
            update(PayeeMapping)
            .where(PayeeMapping.target_id == source_id)
            .values(target_id=target_id)
        )

    # Delete source payees. Their fiscal documents would cascade with them,
    # so each one moves to the target first, unless the target already holds
    # that kind: uq_payee_tax_id_kind allows one document per kind.
    held_kinds = {document.kind for document in target.tax_ids}
    for source_id in source_ids:
        if source_id == target_id:
            continue
        source = await get_payee(session, source_id, workspace_id)
        if source:
            for document in list(source.tax_ids):
                if document.kind not in held_kinds:
                    held_kinds.add(document.kind)
                    target.tax_ids.append(document)
            # Whole or not at all: half an address of each is nobody's.
            if source.fiscal_details and not target.fiscal_details:
                target.fiscal_details = source.fiscal_details
            await session.delete(source)

    await session.commit()
    return reassigned


async def get_payee_summary(
    session: AsyncSession,
    payee_id: uuid.UUID,
    workspace_id: uuid.UUID,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> dict:
    """Return spending analytics for a payee."""
    payee = await get_payee(session, payee_id, workspace_id)
    if not payee:
        raise ValueError("Payee not found")

    base = select(Transaction).where(
        Transaction.payee_id == payee_id,
        Transaction.workspace_id == workspace_id,
    )
    if start_date:
        base = base.where(Transaction.date >= start_date)
    if end_date:
        base = base.where(Transaction.date <= end_date)

    # Totals
    totals = await session.execute(
        select(
            func.coalesce(func.sum(
                case(
                    (Transaction.type == "debit", Transaction.amount),
                    else_=Decimal("0"),
                )
            ), Decimal("0")).label("total_spent"),
            func.coalesce(func.sum(
                case(
                    (Transaction.type == "credit", Transaction.amount),
                    else_=Decimal("0"),
                )
            ), Decimal("0")).label("total_received"),
            func.count(Transaction.id).label("tx_count"),
            func.max(Transaction.date).label("last_date"),
        )
        .where(
            Transaction.payee_id == payee_id,
            Transaction.workspace_id == workspace_id,
        )
    )
    row = totals.one()

    # Most common category
    cat_result = await session.execute(
        select(Transaction.category_id, func.count(Transaction.id).label("cnt"))
        .where(
            Transaction.payee_id == payee_id,
            Transaction.workspace_id == workspace_id,
            Transaction.category_id.isnot(None),
        )
        .group_by(Transaction.category_id)
        .order_by(func.count(Transaction.id).desc())
        .limit(1)
    )
    cat_row = cat_result.first()
    most_common_category = None
    if cat_row:
        cat = await session.execute(
            select(Category).where(Category.id == cat_row[0])
        )
        most_common_category = cat.scalar_one_or_none()

    payee.transaction_count = row.tx_count
    return {
        "payee": payee,
        "total_spent": row.total_spent,
        "total_received": row.total_received,
        "transaction_count": row.tx_count,
        "most_common_category": most_common_category,
        "last_transaction_date": row.last_date,
    }
