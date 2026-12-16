"""A re-sync of a stored Pluggy row takes corrected payees and documents.

Each test stores a row as the sync would have (payload in ``raw_data``, payee
linked), then feeds a later payload for the same id through
``_refresh_provider_values`` with the real Pluggy parser.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Optional

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.payee import Payee, PayeeTaxId
from app.models.transaction import PAYEE_REMOVED_KEY, Transaction
from app.models.user import User
from app.providers.pluggy import PluggyProvider
from app.services.connection_service import (
    SYNC_PAYEE_KEY,
    _merge_sync_metadata,
    _refresh_payee,
    _refresh_provider_values,
)
from app.schemas.transaction import TransactionUpdate
from app.services.payee_service import (
    bulk_delete_payees,
    delete_payee,
    get_or_create_payee,
    merge_payees,
)
from app.services.transaction_service import update_transaction
from app.providers.base import TransactionData

CPF = "12345678909"
OTHER_CPF = "11144477735"


def _payload(
    *,
    name: Optional[str],
    cpf: Optional[str] = CPF,
    description: str = "Transferência recebida|PESSOA TESTE",
    ext_id: str = "pluggy-1",
) -> dict:
    payer: dict = {"name": name}
    if cpf is not None:
        payer["documentNumber"] = {"type": "CPF", "value": cpf}
    return {
        "id": ext_id,
        "description": description,
        "amount": 50.0,
        "date": "2026-03-02T00:00:00.000Z",
        "type": "CREDIT",
        "status": "POSTED",
        "paymentData": {"payer": payer},
    }


async def _stored_row(
    session: AsyncSession,
    user: User,
    account: Account,
    raw: dict,
    *,
    payee_name: Optional[str],
    payee_id: Optional[uuid.UUID],
) -> Transaction:
    row = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        external_id=raw["id"],
        description=raw["description"],
        amount=Decimal("50.00"),
        currency="BRL",
        date=date(2026, 3, 2),
        type="credit",
        source="sync",
        payee=payee_name,
        payee_id=payee_id,
        raw_data=raw,
    )
    session.add(row)
    await session.flush()
    return row


async def _resync(session: AsyncSession, row: Transaction, raw: dict) -> None:
    provider = PluggyProvider()
    incoming = provider._parse_transaction(raw, "auto")
    await _refresh_provider_values(
        session,
        provider,
        row,
        incoming,
        payee_source="auto",
        account_currency="BRL",
        user_currency="BRL",
    )


async def _documents(session: AsyncSession, payee_id: uuid.UUID) -> list[str]:
    result = await session.execute(
        select(PayeeTaxId.value).where(PayeeTaxId.payee_id == payee_id)
    )
    return list(result.scalars())


async def _payee(session: AsyncSession, user: User, account: Account, name: str, **tax):
    return await get_or_create_payee(
        session, user.id, name, workspace_id=account.workspace_id, **tax
    )


@pytest.mark.asyncio
async def test_legacy_document_payee_takes_the_name_on_resync(
    session: AsyncSession, test_user: User, test_account: Account
):
    """A row synced before descriptions were read holds the bare CPF."""
    legacy = await _payee(session, test_user, test_account, CPF)
    row = await _stored_row(
        session, test_user, test_account, _payload(name=None),
        payee_name=CPF, payee_id=legacy.id,
    )

    await _resync(session, row, _payload(name=None))

    assert row.payee == "PESSOA TESTE"
    assert row.payee_id == legacy.id
    assert legacy.name == "PESSOA TESTE"
    assert legacy.type == "person"
    assert await _documents(session, legacy.id) == [CPF]


@pytest.mark.asyncio
async def test_description_payee_takes_the_bank_name_on_resync(
    session: AsyncSession, test_user: User, test_account: Account
):
    """The name stored from the description still reads as the provider's."""
    first = _payload(name=None, description="Transferência recebida|Alice")
    payee = await _payee(
        session, test_user, test_account, "Alice", tax_id_kind="cpf", tax_id_value=CPF
    )
    row = await _stored_row(
        session, test_user, test_account, first, payee_name="Alice", payee_id=payee.id
    )

    await _resync(
        session, row, _payload(name="Alice Silva", description="Transferência recebida|Alice")
    )

    assert row.payee == "Alice Silva"
    # Same CPF, same person: the row keeps the payee the document resolves to.
    assert row.payee_id == payee.id


@pytest.mark.asyncio
async def test_row_linked_by_document_under_another_name_takes_corrections(
    session: AsyncSession, test_user: User, test_account: Account
):
    """The sync linked the row to the payee holding the CPF, whose name differs
    from the row's: the link is still the provider's."""
    holder = await _payee(
        session, test_user, test_account, "Alice Silva", tax_id_kind="cpf", tax_id_value=CPF
    )
    row = await _stored_row(
        session, test_user, test_account, _payload(name="ALICE S"),
        payee_name="ALICE S", payee_id=holder.id,
    )

    # The bank corrects the counterparty itself.
    await _resync(session, row, _payload(name="BOB", cpf=OTHER_CPF))

    assert row.payee == "BOB"
    assert row.payee_id is not None and row.payee_id != holder.id
    assert await _documents(session, row.payee_id) == [OTHER_CPF]


@pytest.mark.asyncio
async def test_unchanged_name_moves_row_to_the_payee_holding_the_document(
    session: AsyncSession, test_user: User, test_account: Account
):
    """New entries with the CPF link the holder; a re-synced one does too,
    when the sync's record shows it gave the row its current payee."""
    by_name = await _payee(session, test_user, test_account, "Alice")
    holder = await _payee(
        session, test_user, test_account, "Alice Silva", tax_id_kind="cpf", tax_id_value=CPF
    )
    raw = _payload(name="Alice")
    row = await _stored_row(
        session, test_user, test_account, {**raw, SYNC_PAYEE_KEY: str(by_name.id)},
        payee_name="Alice", payee_id=by_name.id,
    )

    await _resync(session, row, raw)

    assert row.payee == "Alice"
    assert row.payee_id == holder.id
    # The record follows, so the row does not read as the user's later.
    assert isinstance(row.raw_data, dict)
    assert row.raw_data[SYNC_PAYEE_KEY] == str(holder.id)
    assert await _documents(session, by_name.id) == []


@pytest.mark.asyncio
async def test_same_name_payee_without_a_sync_record_stays(
    session: AsyncSession, test_user: User, test_account: Account
):
    """A payee the user picked under the payload's own name looks like the
    sync's; without the sync's record, the row keeps it."""
    picked = await _payee(session, test_user, test_account, "Alice")
    holder = await _payee(
        session, test_user, test_account, "Alice Silva", tax_id_kind="cpf", tax_id_value=CPF
    )
    raw = _payload(name="Alice")
    row = await _stored_row(
        session, test_user, test_account, raw, payee_name="Alice", payee_id=picked.id
    )

    await _resync(session, row, raw)

    assert row.payee_id == picked.id
    # The document stays with the payee that already holds it.
    assert await _documents(session, picked.id) == []
    assert await _documents(session, holder.id) == [CPF]


@pytest.mark.asyncio
async def test_payee_changed_after_the_sync_record_stays_on_a_name_correction(
    session: AsyncSession, test_user: User, test_account: Account
):
    """The record names another payee than the row's: the user changed it,
    even to one with the payload's name."""
    synced = await _payee(session, test_user, test_account, "ALICE S")
    picked = await _payee(session, test_user, test_account, "Alice")
    raw = _payload(name="Alice")
    row = await _stored_row(
        session, test_user, test_account, {**raw, SYNC_PAYEE_KEY: str(synced.id)},
        payee_name="Alice", payee_id=picked.id,
    )

    await _resync(session, row, _payload(name="Alice Silva"))

    assert row.payee == "Alice Silva"
    assert row.payee_id == picked.id
    assert isinstance(row.raw_data, dict)
    assert row.raw_data[SYNC_PAYEE_KEY] == str(synced.id)


@pytest.mark.asyncio
async def test_unchanged_name_attaches_the_document_to_the_linked_payee(
    session: AsyncSession, test_user: User, test_account: Account
):
    payee = await _payee(session, test_user, test_account, "Alice")
    raw = _payload(name="Alice")
    row = await _stored_row(
        session, test_user, test_account, raw, payee_name="Alice", payee_id=payee.id
    )

    await _resync(session, row, raw)

    assert row.payee_id == payee.id
    assert await _documents(session, payee.id) == [CPF]
    assert payee.type == "person"


@pytest.mark.asyncio
async def test_payee_the_user_picked_stays(
    session: AsyncSession, test_user: User, test_account: Account
):
    await _payee(session, test_user, test_account, "Alice")
    picked = await _payee(session, test_user, test_account, "Mãe")
    raw = _payload(name="Alice")
    row = await _stored_row(
        session, test_user, test_account, raw, payee_name="Alice", payee_id=picked.id
    )

    await _resync(session, row, _payload(name="Alice Silva"))

    assert row.payee_id == picked.id
    assert await _documents(session, picked.id) == []


@pytest.mark.asyncio
async def test_removed_payee_is_not_recreated_by_a_document(
    session: AsyncSession, test_user: User, test_account: Account
):
    """Deleting a payee clears the row's link; an unchanged re-sync with a CPF
    must not bring the payee back."""
    raw = _payload(name="Alice")
    row = await _stored_row(
        session, test_user, test_account, raw, payee_name="Alice", payee_id=None
    )

    await _resync(session, row, raw)

    assert row.payee_id is None
    created = await session.scalar(
        select(Payee).where(Payee.workspace_id == test_account.workspace_id)
    )
    assert created is None


@pytest.mark.asyncio
async def test_removed_payee_is_not_recreated_by_a_name_correction(
    session: AsyncSession, test_user: User, test_account: Account
):
    row = await _stored_row(
        session, test_user, test_account, _payload(name="Alice"),
        payee_name="Alice", payee_id=None,
    )

    await _resync(session, row, _payload(name="Alice Silva"))

    assert row.payee == "Alice Silva"
    assert row.payee_id is None
    created = await session.scalar(
        select(Payee).where(Payee.workspace_id == test_account.workspace_id)
    )
    assert created is None


@pytest.mark.asyncio
async def test_masked_document_is_ignored(
    session: AsyncSession, test_user: User, test_account: Account
):
    payee = await _payee(session, test_user, test_account, "Alice")
    raw = _payload(name="Alice", cpf="***.456.789-**")
    row = await _stored_row(
        session, test_user, test_account, raw, payee_name="Alice", payee_id=payee.id
    )

    await _resync(session, row, raw)

    assert row.payee_id == payee.id
    assert await _documents(session, payee.id) == []


@pytest.mark.asyncio
async def test_twin_refresh_without_a_previous_document_keeps_name_rules(
    session: AsyncSession, test_user: User, test_account: Account
):
    """A plugin snapshot has no document: ownership falls back to the name."""
    payee = await _payee(session, test_user, test_account, "Alice")
    other = await _payee(
        session, test_user, test_account, "Bob", tax_id_kind="cpf", tax_id_value=OTHER_CPF
    )
    row = await _stored_row(
        session, test_user, test_account, _payload(name="Alice"),
        payee_name="Alice", payee_id=payee.id,
    )
    incoming = TransactionData(
        external_id="pluggy-1",
        description="x",
        amount=Decimal("50.00"),
        date=date(2026, 3, 2),
        type="credit",
        payee="Robert",
        payee_tax_id_kind="cpf",
        payee_tax_id_value=OTHER_CPF,
    )

    linked = await _refresh_payee(session, row, "Alice", incoming)

    assert row.payee == "Robert"
    assert linked == other.id
    assert row.payee_id == other.id


@pytest.mark.asyncio
async def test_pluggy_amount_correction_follows_only_an_untouched_amount(
    session: AsyncSession, test_user: User, test_account: Account
):
    """With a snapshot to compare against, Pluggy rows take a corrected
    amount under the same id (#1398); an amount the user changed stays."""
    raw = _payload(name="Alice")
    corrected = {**raw, "amount": 75.0}
    untouched = await _stored_row(
        session, test_user, test_account, raw, payee_name="Alice", payee_id=None
    )
    edited = await _stored_row(
        session, test_user, test_account, {**raw, "id": "pluggy-2"},
        payee_name="Alice", payee_id=None,
    )
    edited.amount = Decimal("60.00")

    await _resync(session, untouched, corrected)
    await _resync(session, edited, {**corrected, "id": "pluggy-2"})

    assert untouched.amount == Decimal("75.00")
    assert edited.amount == Decimal("60.00")


_ACQUIRER_CNPJ = "12345678000195"


def _card_payload() -> dict:
    return {
        "id": "pluggy-card-1",
        "description": "Compra com Cartão",
        "amount": -50.0,
        "date": "2026-03-02T00:00:00.000Z",
        "type": "DEBIT",
        "status": "POSTED",
        "merchant": None,
        "paymentData": {
            "receiver": {"documentNumber": {"type": "CNPJ", "value": _ACQUIRER_CNPJ}}
        },
        "operationTypeAdditionalInfo": "                02/03 09:10 SHOP TEST*TRIP",
    }


async def _legacy_card_row(
    session: AsyncSession, user: User, account: Account, payee_id: uuid.UUID
) -> Transaction:
    """A card purchase synced before operationTypeAdditionalInfo was read:
    it holds the receiver's CNPJ, often the acquirer's, as its payee."""
    row = await _stored_row(
        session, user, account, _card_payload(), payee_name=_ACQUIRER_CNPJ, payee_id=payee_id
    )
    row.type = "debit"
    return row


async def _payee_named(session: AsyncSession, account: Account, name: str) -> Optional[Payee]:
    result = await session.execute(
        select(Payee).where(Payee.workspace_id == account.workspace_id, Payee.name == name)
    )
    return result.scalar_one_or_none()


@pytest.mark.asyncio
async def test_card_row_stored_with_the_acquirer_document_moves_to_the_shop(
    session: AsyncSession, test_user: User, test_account: Account
):
    """The payee is still named after the CNPJ, as the sync left it: the row
    takes the shop's name and payee, and the acquirer's payee keeps its name
    and document."""
    acquirer = await _payee(
        session, test_user, test_account, _ACQUIRER_CNPJ,
        tax_id_kind="cnpj", tax_id_value=_ACQUIRER_CNPJ,
    )
    row = await _legacy_card_row(session, test_user, test_account, acquirer.id)

    await _resync(session, row, _card_payload())

    assert row.payee == "SHOP TEST*TRIP"
    assert row.payee_id is not None and row.payee_id != acquirer.id
    assert acquirer.name == _ACQUIRER_CNPJ
    assert await _documents(session, acquirer.id) == [_ACQUIRER_CNPJ]
    assert await _documents(session, row.payee_id) == []


@pytest.mark.asyncio
async def test_card_row_on_a_renamed_acquirer_payee_keeps_its_link(
    session: AsyncSession, test_user: User, test_account: Account
):
    """Someone renamed the payee the CNPJ created: the link is theirs now.
    A payee that holds the CNPJ under the acquirer's own name looks the
    same, and keeps its rows too."""
    acquirer = await _payee(
        session, test_user, test_account, _ACQUIRER_CNPJ,
        tax_id_kind="cnpj", tax_id_value=_ACQUIRER_CNPJ,
    )
    row = await _legacy_card_row(session, test_user, test_account, acquirer.id)
    acquirer.name = "Cielo"
    await session.flush()

    await _resync(session, row, _card_payload())

    assert row.payee_id == acquirer.id
    assert acquirer.name == "Cielo"
    assert await _documents(session, acquirer.id) == [_ACQUIRER_CNPJ]
    assert await _payee_named(session, test_account, "SHOP TEST*TRIP") is None


@pytest.mark.asyncio
async def test_card_row_on_a_merged_acquirer_payee_keeps_its_link(
    session: AsyncSession, test_user: User, test_account: Account
):
    """Someone merged the payee the CNPJ created into another: the row stays
    on the one they kept, which now holds the CNPJ."""
    acquirer = await _payee(
        session, test_user, test_account, _ACQUIRER_CNPJ,
        tax_id_kind="cnpj", tax_id_value=_ACQUIRER_CNPJ,
    )
    kept = await _payee(session, test_user, test_account, "Maquininha")
    row = await _legacy_card_row(session, test_user, test_account, acquirer.id)
    await merge_payees(session, test_account.workspace_id, kept.id, [acquirer.id])
    await session.refresh(row)
    assert row.payee_id == kept.id

    await _resync(session, row, _card_payload())

    assert row.payee_id == kept.id
    assert await _documents(session, kept.id) == [_ACQUIRER_CNPJ]
    assert await _payee_named(session, test_account, "SHOP TEST*TRIP") is None


def _nameless_card_payload() -> dict:
    """A card purchase with no merchant and nothing in paymentData: only
    operationTypeAdditionalInfo names the shop."""
    return {**_card_payload(), "paymentData": None}


async def _nameless_card_row(
    session: AsyncSession,
    user: User,
    account: Account,
    *,
    payee_id: Optional[uuid.UUID] = None,
) -> Transaction:
    """The row a parser that did not read operationTypeAdditionalInfo stored."""
    row = await _stored_row(
        session, user, account, _nameless_card_payload(), payee_name=None, payee_id=payee_id
    )
    row.type = "debit"
    return row


@pytest.mark.asyncio
async def test_card_row_an_older_parser_left_without_a_payee_takes_the_shop(
    session: AsyncSession, test_user: User, test_account: Account
):
    """#2409: the row is linked as a freshly synced one would be."""
    row = await _nameless_card_row(session, test_user, test_account)

    await _resync(session, row, _nameless_card_payload())

    shop = await _payee_named(session, test_account, "SHOP TEST*TRIP")
    assert row.payee == "SHOP TEST*TRIP"
    assert shop is not None and row.payee_id == shop.id


@pytest.mark.asyncio
async def test_nameless_card_row_keeps_the_payee_someone_gave_it(
    session: AsyncSession, test_user: User, test_account: Account
):
    """A payee a rule or the user gave the row stays; only the name follows."""
    picked = await _payee(session, test_user, test_account, "Viagem")
    row = await _nameless_card_row(session, test_user, test_account, payee_id=picked.id)

    await _resync(session, row, _nameless_card_payload())

    assert row.payee == "SHOP TEST*TRIP"
    assert row.payee_id == picked.id
    assert await _payee_named(session, test_account, "SHOP TEST*TRIP") is None


@pytest.mark.asyncio
async def test_nameless_card_row_keeps_a_payee_picked_while_the_sync_ran(
    session: AsyncSession, test_user: User, test_account: Account
):
    """The sync loaded the row before someone picked a payee for it: the
    row is read again under a lock, and the pick stays."""
    picked = await _payee(session, test_user, test_account, "Viagem")
    row = await _nameless_card_row(session, test_user, test_account)
    await session.commit()

    # Another request picks a payee; the row the sync holds stays stale.
    await session.execute(
        update(Transaction)
        .where(Transaction.id == row.id)
        .values(payee_id=picked.id, payee="Viagem")
        .execution_options(synchronize_session=False)
    )
    assert row.payee_id is None

    await _resync(session, row, _nameless_card_payload())
    await session.flush()

    stored = (
        await session.execute(
            select(Transaction.payee, Transaction.payee_id).where(Transaction.id == row.id)
        )
    ).one()
    assert stored == ("Viagem", picked.id)
    assert await _payee_named(session, test_account, "SHOP TEST*TRIP") is None


@pytest.mark.asyncio
async def test_nameless_card_row_keeps_a_removal_made_while_the_sync_ran(
    session: AsyncSession, test_user: User, test_account: Account
):
    """Someone gave the row a payee and took it off after the sync loaded
    it: the name and the link match what the sync holds again, and only the
    removal record tells. It stands, and the sync does not write over it."""
    row = await _nameless_card_row(session, test_user, test_account)
    await session.commit()

    await session.execute(
        update(Transaction)
        .where(Transaction.id == row.id)
        .values(raw_data={**_nameless_card_payload(), PAYEE_REMOVED_KEY: True})
        .execution_options(synchronize_session=False)
    )
    assert PAYEE_REMOVED_KEY not in (row.raw_data or {})

    # The second round is a later sync, which reads what the first one stored.
    for _ in range(2):
        await _resync(session, row, _nameless_card_payload())
        _merge_sync_metadata(
            row, PluggyProvider()._parse_transaction(_nameless_card_payload(), "auto")
        )
        await session.commit()
        await session.refresh(row)

        assert row.payee == "SHOP TEST*TRIP"
        assert row.payee_id is None
        assert (row.raw_data or {})[PAYEE_REMOVED_KEY] is True
    assert await _payee_named(session, test_account, "SHOP TEST*TRIP") is None


@pytest.mark.asyncio
async def test_nameless_card_row_whose_payee_was_cleared_stays_without_one(
    session: AsyncSession, test_user: User, test_account: Account
):
    """Someone took off the payee a rule gave the row: the row looks like one
    an older parser left empty, and the removal record keeps it so."""
    picked = await _payee(session, test_user, test_account, "Viagem")
    row = await _nameless_card_row(session, test_user, test_account, payee_id=picked.id)

    await update_transaction(
        session, row.id, test_account.workspace_id, test_user.id,
        TransactionUpdate(payee_id=None),
    )
    assert row.payee_id is None
    assert (row.raw_data or {})[PAYEE_REMOVED_KEY] is True

    await _resync(session, row, _nameless_card_payload())

    assert row.payee_id is None
    assert await _payee_named(session, test_account, "SHOP TEST*TRIP") is None


@pytest.mark.asyncio
async def test_nameless_card_row_whose_payee_was_deleted_stays_without_one(
    session: AsyncSession, test_user: User, test_account: Account
):
    picked = await _payee(session, test_user, test_account, "Viagem")
    row = await _nameless_card_row(session, test_user, test_account, payee_id=picked.id)
    await session.commit()

    assert await delete_payee(session, picked.id, test_account.workspace_id)
    await session.refresh(row)
    assert row.payee_id is None
    assert (row.raw_data or {})[PAYEE_REMOVED_KEY] is True

    await _resync(session, row, _nameless_card_payload())

    assert row.payee_id is None


@pytest.mark.asyncio
async def test_bulk_deleting_payees_marks_only_synced_rows(
    session: AsyncSession, test_user: User, test_account: Account
):
    picked = await _payee(session, test_user, test_account, "Viagem")
    synced = await _nameless_card_row(session, test_user, test_account, payee_id=picked.id)
    manual = await _stored_row(
        session, test_user, test_account, {**_payload(name=None), "id": "manual-1"},
        payee_name=None, payee_id=picked.id,
    )
    manual.source = "manual"
    manual.raw_data = None
    await session.commit()

    assert await bulk_delete_payees(session, test_account.workspace_id, [picked.id]) == 1
    await session.refresh(synced)
    await session.refresh(manual)

    assert synced.payee_id is None and (synced.raw_data or {})[PAYEE_REMOVED_KEY] is True
    assert manual.payee_id is None and manual.raw_data is None
