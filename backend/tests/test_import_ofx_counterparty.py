"""The counterparty a Brazilian bank prints inside an OFX memo.

Nubank (and banks with the same layout) put no <PAYEE> on a Pix: the memo
reads "<kind> - <name> - <document> - <bank, branch and account>". The name
becomes the row's payee, which lets an imported statement recognise the rows
a bank connection already brought in. Every name and document here is made up.
"""

import uuid
from unittest.mock import ANY
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.import_log import ImportLog
from app.models.transaction import Transaction, statement_rows_of
from app.models.user import User
from app.providers.base import TransactionData
from app.schemas.transaction import TransactionImport
from app.services.connection_service import _merge_sync_metadata
from app.services.import_service import _memo_counterparty, import_transactions, parse_ofx


def _ofx(*memos: str, payee: str | None = None, days: tuple[int, ...] = ()) -> bytes:
    rows = "".join(
        "<STMTTRN>\n"
        "<TRNTYPE>CREDIT\n"
        f"<DTPOSTED>202603{days[index] if days else 4:02d}000000[-3:BRT]\n"
        "<TRNAMT>125.40\n"
        f"<FITID>fit-{index}\n" + (f"<NAME>{payee}\n" if payee else "") + f"<MEMO>{memo}\n"
        "</STMTTRN>\n"
        for index, memo in enumerate(memos)
    )
    return (
        "OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\n"
        "ENCODING:UTF-8\nCHARSET:NONE\nCOMPRESSION:NONE\n"
        "OLDFILEUID:NONE\nNEWFILEUID:NONE\n\n"
        "<OFX>\n<BANKMSGSRSV1>\n<STMTTRNRS>\n<TRNUID>1\n"
        "<STATUS><CODE>0<SEVERITY>INFO</STATUS>\n<STMTRS>\n<CURDEF>BRL\n"
        "<BANKACCTFROM>\n<BANKID>0260\n<ACCTID>1\n<ACCTTYPE>CHECKING\n</BANKACCTFROM>\n"
        "<BANKTRANLIST>\n<DTSTART>20260301\n<DTEND>20260331\n"
        f"{rows}"
        "</BANKTRANLIST>\n</STMTRS>\n</STMTTRNRS>\n</BANKMSGSRSV1>\n</OFX>\n"
    ).encode("utf-8")


@pytest.mark.parametrize(
    "memo,expected",
    [
        (
            "Transferência recebida pelo Pix - MARIA SILVA SANTOS - •••.444.777-•• - "
            "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6",
            "MARIA SILVA SANTOS",
        ),
        (
            "Transferência enviada pelo Pix - Loja Exemplo LTDA - 11.222.333/0001-81 - "
            "BANCO EXEMPLO S.A. Agência: 1 Conta: 9876-5",
            "Loja Exemplo LTDA",
        ),
        # The bank part has its own " - "; the name is still the second part.
        (
            "Transferência Recebida - Ana Exemplo Costa - •••.444.777-•• - "
            "NU PAGAMENTOS - IP (0260) Agência: 1 Conta: 1111-1",
            "Ana Exemplo Costa",
        ),
        ("Transferência enviada - JOAO EXEMPLO - ***.444.777-** - BANCO EXEMPLO", "JOAO EXEMPLO"),
        # An unmasked CPF, an x mask, and stray spaces around the parts.
        (
            "Transferência recebida pelo Pix - FULANO EXEMPLO - 111.444.777-35 - BANCO",
            "FULANO EXEMPLO",
        ),
        (
            "Transferência recebida pelo Pix - FULANO EXEMPLO - xxx.444.777-xx - BANCO",
            "FULANO EXEMPLO",
        ),
        (
            "Transferência  recebida pelo Pix - FULANO EXEMPLO - 111.444.777-35 - BANCO",
            "FULANO EXEMPLO",
        ),
        (
            "Transferência recebida pelo Pix -  FULANO EXEMPLO  - 111.444.777-35 - BANCO",
            "FULANO EXEMPLO",
        ),
    ],
)
def test_counterparty_of_a_transfer_memo_becomes_the_payee(memo, expected):
    [row] = parse_ofx(_ofx(memo))
    assert row.payee_raw == expected
    # The description keeps the whole memo, as before.
    assert row.description == memo


@pytest.mark.parametrize(
    "memo",
    [
        # Not a transfer, or not this layout: nothing to read.
        "Compra no débito - PADARIA EXEMPLO - •••.444.777-•• - BANCO EXEMPLO",
        "PIX ENVIADO - FULANO",
        "Transferência recebida pelo Pix - MARIA SILVA SANTOS",
        # The third part must be a document, or the second part may not be a name.
        "Transferência recebida pelo Pix - MARIA SILVA SANTOS - BANCO EXEMPLO - Agência 1",
        # No name between the kind and the document.
        "Transferência recebida pelo Pix -  - •••.444.777-•• - BANCO EXEMPLO",
        "Transferência recebida pelo Pix - •••.444.777-•• - •••.444.777-•• - BANCO EXEMPLO",
        # Only ASCII digits make a document.
        "Transferência recebida pelo Pix - MARIA SILVA SANTOS - ١١١.٤٤٤.٧٧٧-٣٥ - BANCO EXEMPLO",
        # A document with anything after it, or a digit short, is not one.
        "Transferência recebida pelo Pix - FULANO EXEMPLO - 111.444.777-35x - BANCO EXEMPLO",
        "Transferência recebida pelo Pix - FULANO EXEMPLO - •••.444.777-•• extra - BANCO EXEMPLO",
        "Transferência recebida pelo Pix - FULANO EXEMPLO - 11.222.333/0001-8 - BANCO EXEMPLO",
    ],
)
def test_other_memos_leave_the_payee_empty(memo):
    [row] = parse_ofx(_ofx(memo))
    assert row.payee_raw is None


@pytest.mark.parametrize("memo", [None, "", "-", "n/a"])
def test_no_memo_has_no_counterparty(memo):
    assert _memo_counterparty(memo) is None


def test_a_name_tag_wins_over_the_memo():
    memo = "Transferência recebida pelo Pix - MARIA SILVA SANTOS - •••.444.777-•• - BANCO EXEMPLO"
    [row] = parse_ofx(_ofx(memo, payee="Payee From Tag"))
    assert row.payee_raw == "Payee From Tag"


@pytest.mark.asyncio
async def test_statement_skips_the_pix_a_connection_already_synced(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The bank's statement and its connection describe one Pix differently;
    the counterparty they share is what tells the statement row is the same."""
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="provider-pix-1",
            description="Transferência Recebida|MARIA SILVA SANTOS",
            payee="MARIA SILVA SANTOS",
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            source="sync",
            status="posted",
        )
    )
    await session.commit()

    rows = parse_ofx(
        _ofx(
            "Transferência recebida pelo Pix - MARIA SILVA SANTOS - •••.444.777-•• - "
            "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6",
            # Same amount and day, someone else: a different Pix, imported.
            "Transferência recebida pelo Pix - CARLOS EXEMPLO - •••.444.777-•• - "
            "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6",
        )
    )
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (1, 1)
    landed = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == test_account.id, Transaction.source != "sync"
            )
        )
    ).scalar_one()
    # The imported Pix carries its counterparty as payee and keeps the memo.
    assert landed.payee == "CARLOS EXEMPLO"
    assert landed.payee_id is not None
    assert landed.description.startswith("Transferência recebida pelo Pix - CARLOS EXEMPLO - ")


def _synced_pix(test_user, test_workspace, test_account, day: int) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        external_id=f"provider-pix-{day}",
        description="Transferência Recebida|COLEGA EXEMPLO",
        payee="COLEGA EXEMPLO",
        amount=Decimal("125.40"),
        date=date(2026, 3, day),
        type="credit",
        source="sync",
        status="posted",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "file_days,synced_days,expected_imported",
    [
        # Only the later day is synced: the earlier row is not its copy.
        ((4, 6), (6,), [4]),
        # The nearer file row claims the synced one, whatever the file order.
        ((4, 5), (6,), [4]),
        ((5, 4), (6,), [4]),
        # Both synced: each file row is the copy of its own day.
        ((4, 6), (6, 4), []),
    ],
)
async def test_same_counterparty_and_amount_on_nearby_days_match_their_own_day(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_account: Account,
    file_days,
    synced_days,
    expected_imported,
):
    for day in synced_days:
        session.add(_synced_pix(test_user, test_workspace, test_account, day))
    await session.commit()

    memo = (
        "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - "
        "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6"
    )
    rows = parse_ofx(_ofx(*(memo for _ in file_days), days=file_days))
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (len(expected_imported), len(file_days) - len(expected_imported))
    landed = (
        (
            await session.execute(
                select(Transaction.date).where(
                    Transaction.account_id == test_account.id, Transaction.source != "sync"
                )
            )
        )
        .scalars()
        .all()
    )
    assert sorted(d.day for d in landed) == expected_imported


@pytest.mark.asyncio
async def test_a_row_already_imported_does_not_take_the_synced_copy_of_another(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The file's first row is in the account from an earlier import (same
    FITID); the second is the synced Pix. The first may not reserve the synced
    row, or the second finds it taken and lands twice."""
    memo = (
        "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - "
        "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6"
    )
    session.add(_synced_pix(test_user, test_workspace, test_account, 4))
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="fit-0",
            description=memo,
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            source="import",
            status="posted",
        )
    )
    await session.commit()

    rows = parse_ofx(_ofx(memo, memo))
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (0, 2)
    count = (
        (
            await session.execute(
                select(Transaction.id).where(Transaction.account_id == test_account.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(count) == 2


@pytest.mark.asyncio
async def test_a_synced_row_held_by_its_fields_is_no_other_rows_copy(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The first file row repeats the day-5 synced row by its fields; the
    second, by counterparty, must take the day-6 one, not the held row."""
    session.add(_synced_pix(test_user, test_workspace, test_account, 5))
    session.add(_synced_pix(test_user, test_workspace, test_account, 6))
    await session.commit()

    rows = [
        TransactionImport(
            description="Transferência Recebida|COLEGA EXEMPLO",
            amount=Decimal("125.40"),
            date=date(2026, 3, 5),
            type="credit",
        ),
        TransactionImport(
            description="Pix recebido COLEGA EXEMPLO",
            amount=Decimal("125.40"),
            date=date(2026, 3, 5),
            type="credit",
            external_id="fit-b",
            payee_raw="COLEGA EXEMPLO",
        ),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (0, 2)


@pytest.mark.asyncio
async def test_two_rows_repeating_one_imported_row_leave_the_synced_copy_to_the_second(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """Without a FITID, one earlier row is repeated by one file row only; the
    other file row is the synced row's copy."""
    description = "Pix recebido COLEGA EXEMPLO"
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            description=description,
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            source="import",
            status="posted",
        )
    )
    session.add(_synced_pix(test_user, test_workspace, test_account, 4))
    await session.commit()

    def row() -> TransactionImport:
        return TransactionImport(
            description=description,
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            payee_raw="COLEGA EXEMPLO",
        )

    imported, skipped, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [row(), row()],
        "ofx",
    )

    assert (imported, skipped) == (0, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("synced", [False, True])
async def test_a_fitid_the_file_repeats_lands_once_with_or_without_a_synced_copy(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account, synced
):
    """The bank repeats one entry under one FITID; a synced copy of it must
    not turn the repeat into a second row."""
    if synced:
        session.add(_synced_pix(test_user, test_workspace, test_account, 4))
        await session.commit()
    memo = (
        "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - "
        "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6"
    )
    rows = parse_ofx(_ofx(memo, memo))
    rows[1].external_id = rows[0].external_id

    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == ((0, 2) if synced else (1, 1))
    ids = (
        (
            await session.execute(
                select(Transaction.id).where(Transaction.account_id == test_account.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(ids) == 1


@pytest.mark.asyncio
async def test_a_fitid_repeat_takes_no_synced_copy_from_a_later_row(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """A repeat of an entry (same FITID, day, amount and text) is skipped as
    that entry. Taken as an entry of its own, it would land next to the row
    that took the synced copy."""
    session.add(_synced_pix(test_user, test_workspace, test_account, 5))
    await session.commit()

    def row(fitid: str, day: int, payee: str) -> TransactionImport:
        return TransactionImport(
            description=f"Pix recebido {payee}",
            amount=Decimal("125.40"),
            date=date(2026, 3, day),
            type="credit",
            external_id=fitid,
            payee_raw=payee,
        )

    rows = [
        row("fit-f", 4, "COLEGA EXEMPLO"),
        row("fit-f", 4, "COLEGA EXEMPLO"),
        row("fit-g", 7, "COLEGA EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (1, 2)
    landed = (
        (
            await session.execute(
                select(Transaction.date).where(
                    Transaction.account_id == test_account.id, Transaction.source != "sync"
                )
            )
        )
        .scalars()
        .all()
    )
    assert [d.day for d in landed] == [7]


@pytest.mark.asyncio
async def test_reimporting_a_statement_a_sync_adopted_skips_its_rows(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """A sync that adopts an imported row (now possible, the row has a payee)
    puts the provider's id in place of the FITID; importing the statement
    again must still recognise the row by its fields."""
    memo = (
        "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - "
        "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6"
    )
    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    row = (
        await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))
    ).scalar_one()
    _merge_sync_metadata(
        row,
        TransactionData(
            external_id="provider-1",
            description="Pix recebido COLEGA EXEMPLO",
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            raw_data={"id": "provider-1"},
        ),
    )
    await session.commit()
    assert (row.external_id, row.import_id) == ("provider-1", None)

    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )

    assert (imported, skipped) == (0, 1)


@pytest.mark.asyncio
async def test_an_exact_fitid_wins_over_an_adopted_row_matched_by_its_fields(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """Two equal Pix on one day; a sync adopted only the first. Imported again
    with the second listed first, the second must find its own FITID and leave
    the adopted row to the first."""
    memo = (
        "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - "
        "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6"
    )
    await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        parse_ofx(_ofx(memo, memo)),
        "ofx",
    )
    first = (
        await session.execute(
            select(Transaction).where(
                Transaction.account_id == test_account.id, Transaction.external_id == "fit-0"
            )
        )
    ).scalar_one()
    _merge_sync_metadata(
        first,
        TransactionData(
            external_id="provider-1",
            description="Pix recebido COLEGA EXEMPLO",
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            raw_data={"id": "provider-1"},
        ),
    )
    await session.commit()

    rows = list(reversed(parse_ofx(_ofx(memo, memo))))
    assert [r.external_id for r in rows] == ["fit-1", "fit-0"]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (0, 2)


@pytest.mark.asyncio
async def test_a_reserved_copy_left_unused_goes_to_the_row_that_repeats_it(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The second file row has no FITID and reserves the synced row by its
    counterparty, but it lands as a repeat of the first file row. The synced
    row is then free for the third row, which repeats it."""
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="provider-s",
            description="Bank transfer",
            payee="COLEGA EXEMPLO",
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            source="sync",
            status="posted",
        )
    )
    await session.commit()

    def row(description: str, fitid: str | None, payee: str | None) -> TransactionImport:
        return TransactionImport(
            description=description,
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            external_id=fitid,
            payee_raw=payee,
        )

    rows = [
        row("Invoice 123", "fit-a", None),
        row("Invoice 123", None, "COLEGA EXEMPLO"),
        row("Bank transfer", "fit-c", "COLEGA EXEMPLO"),
        # Another entry like the third: the released copy is taken only once.
        row("Bank transfer", "fit-d", "COLEGA EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (2, 2)
    stored = (
        await session.execute(
            select(Transaction.description, Transaction.source, Transaction.external_id).where(
                Transaction.account_id == test_account.id
            )
        )
    ).all()
    assert sorted(tuple(r) for r in stored) == [
        ("Bank transfer", "ofx", "fit-d"),
        ("Bank transfer", "sync", "provider-s"),
        ("Invoice 123", "ofx", "fit-a"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "near_id,far_id",
    [
        (
            uuid.UUID("ffffffff-0000-0000-0000-000000000001"),
            uuid.UUID("00000000-0000-0000-0000-000000000002"),
        ),
        (
            uuid.UUID("00000000-0000-0000-0000-000000000001"),
            uuid.UUID("ffffffff-0000-0000-0000-000000000002"),
        ),
    ],
)
async def test_a_released_copy_goes_to_the_nearest_row(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account, near_id, far_id
):
    """Two copies are released; each goes to the row of its own day, whatever
    their ids, so the row three days off still finds its copy."""
    for txn_id, day in ((near_id, 4), (far_id, 7)):
        session.add(
            Transaction(
                id=txn_id,
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=test_account.id,
                external_id=f"provider-{day}",
                description="Bank transfer",
                payee="COLEGA EXEMPLO",
                amount=Decimal("125.40"),
                date=date(2026, 3, day),
                type="credit",
                source="sync",
                status="posted",
            )
        )
    await session.commit()

    def row(description: str, day: int, fitid: str | None, payee: str | None) -> TransactionImport:
        return TransactionImport(
            description=description,
            amount=Decimal("125.40"),
            date=date(2026, 3, day),
            type="credit",
            external_id=fitid,
            payee_raw=payee,
        )

    rows = [
        row("Invoice 1", 4, "fit-a1", None),
        row("Invoice 1", 4, None, "COLEGA EXEMPLO"),
        row("Invoice 2", 7, "fit-a2", None),
        row("Invoice 2", 7, None, "COLEGA EXEMPLO"),
        row("Pix j", 5, "fit-j", "COLEGA EXEMPLO"),
        row("Pix k", 9, "fit-k", "COLEGA EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (2, 4)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "description,day",
    [("Pix B", 5), ("Pix B", 4), ("Pix A", 5)],
)
async def test_an_adopted_row_does_not_take_a_fitid_row_of_another_day_or_description(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account, description, day
):
    def row(text: str, on: int, fitid: str) -> TransactionImport:
        return TransactionImport(
            description=text,
            amount=Decimal("125.40"),
            date=date(2026, 3, on),
            type="credit",
            external_id=fitid,
        )

    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, [row("Pix A", 4, "fit-0")], "ofx"
    )
    adopted = (
        await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))
    ).scalar_one()
    _merge_sync_metadata(
        adopted,
        TransactionData(
            external_id="provider-1",
            description="Pix recebido",
            amount=Decimal("125.40"),
            date=date(2026, 3, 4),
            type="credit",
            raw_data={"id": "provider-1"},
        ),
    )
    await session.commit()

    imported, skipped, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [row(description, day, "fit-9")],
        "ofx",
    )

    assert (imported, skipped) == (1, 0)


@pytest.mark.asyncio
async def test_a_reused_fitid_with_another_counterparty_is_not_a_repeat(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """A bank reuses one FITID for two credits of one day and amount, to two
    people; only the first was synced. The second is its own entry."""
    session.add(_synced_pix(test_user, test_workspace, test_account, 4))
    await session.commit()

    memo = (
        "Transferência recebida pelo Pix - {} - •••.444.777-•• - "
        "BANCO EXEMPLO S.A. (0001) Agência: 1 Conta: 12345-6"
    )
    rows = parse_ofx(_ofx(memo.format("COLEGA EXEMPLO"), memo.format("OUTRA PESSOA")))
    rows[1].external_id = rows[0].external_id
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (1, 1)
    landed = (
        await session.execute(
            select(Transaction.payee).where(
                Transaction.account_id == test_account.id, Transaction.source != "sync"
            )
        )
    ).scalar_one()
    assert landed == "OUTRA PESSOA"


@pytest.mark.asyncio
async def test_a_released_copy_nearer_than_the_reserved_one_is_taken_instead(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The day-4 copy is released after the day-5 Pix reserved the day-7 one.
    The day-5 Pix takes the nearer day-4 copy, and the day-7 copy is left for
    the day-10 Pix, the only row it can reach."""
    for day in (4, 7):
        session.add(
            Transaction(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                account_id=test_account.id,
                external_id=f"provider-{day}",
                description="Bank transfer",
                payee="COLEGA EXEMPLO",
                amount=Decimal("125.40"),
                date=date(2026, 3, day),
                type="credit",
                source="sync",
                status="posted",
            )
        )
    await session.commit()

    def row(description: str, day: int, fitid: str | None, payee: str | None) -> TransactionImport:
        return TransactionImport(
            description=description,
            amount=Decimal("125.40"),
            date=date(2026, 3, day),
            type="credit",
            external_id=fitid,
            payee_raw=payee,
        )

    rows = [
        row("Invoice 1", 4, "fit-a", None),
        row("Invoice 1", 4, None, "COLEGA EXEMPLO"),
        row("Pix 5", 5, "fit-p5", "COLEGA EXEMPLO"),
        row("Pix 10", 10, "fit-p10", "COLEGA EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == (1, 3)


def _synced(test_user, test_workspace, test_account, day: int, description: str = "Bank transfer"):
    return Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        external_id=f"provider-{day}-{uuid.uuid4().hex[:6]}",
        description=description,
        payee="COLEGA EXEMPLO",
        amount=Decimal("125.40"),
        date=date(2026, 3, day),
        type="credit",
        source="sync",
        status="posted",
    )


def _pix(description: str, day: int, fitid: str | None, payee: str | None = "COLEGA EXEMPLO"):
    return TransactionImport(
        description=description,
        amount=Decimal("125.40"),
        date=date(2026, 3, day),
        type="credit",
        external_id=fitid,
        payee_raw=payee,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("with_repeat", [False, True])
async def test_every_row_gets_a_copy_when_the_copies_can_go_round(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account, with_repeat
):
    """Copies on days 4 and 7; Pix on days 5 and 1. Day 4 is nearer to day 5,
    but day 1 can reach only day 4, so day 5 takes day 7 and both skip."""
    for day in (4, 7):
        session.add(_synced(test_user, test_workspace, test_account, day))
    await session.commit()

    rows = [_pix("Pix 5", 5, "fit-c"), _pix("Pix 1", 1, "fit-d")]
    if with_repeat:  # CodeRabbit's layout: a row repeated by a row without a FITID first
        rows = [_pix("Invoice 1", 4, "fit-a", None), _pix("Invoice 1", 4, None), *rows]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )

    assert (imported, skipped) == ((1, 3) if with_repeat else (0, 2))


async def _adopt(session, row: Transaction, provider_id: str = "provider-1") -> None:
    _merge_sync_metadata(
        row,
        TransactionData(
            external_id=provider_id,
            description="Pix recebido",
            amount=row.amount,
            date=row.date,
            type=row.type,
            raw_data={"id": provider_id},
        ),
    )
    await session.commit()


@pytest.mark.asyncio
async def test_an_adopted_row_stands_for_its_own_fitid_only(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The adopted row keeps the FITID it was imported with. A later statement
    with another entry of the same day, amount and text imports it; the
    adopted entry itself is still recognised."""
    memo = "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - BANCO EXEMPLO"
    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    adopted = (
        await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))
    ).scalar_one()
    import_id = adopted.import_id
    await _adopt(session, adopted)
    # A sync seeing it again changes nothing of what it stands for.
    await _adopt(session, adopted, "provider-1")
    assert statement_rows_of(adopted.raw_data) == [
        {
            "external_id": "fit-0",
            "date": "2026-03-04",
            "description": memo,
            "import_id": str(import_id),
            "payee": "COLEGA EXEMPLO",
        }
    ]

    other = parse_ofx(_ofx(memo))
    other[0].external_id = "fit-other"
    assert await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, other, "ofx"
    ) == (1, 0, 0, ANY)
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    assert (imported, skipped) == (0, 1)


@pytest.mark.asyncio
async def test_a_row_adopted_before_the_record_is_matched_by_its_fields(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    memo = "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - BANCO EXEMPLO"
    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    adopted = (
        await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))
    ).scalar_one()
    await _adopt(session, adopted)
    adopted.raw_data = {"id": "provider-1"}  # as an adoption before the record left it
    await session.commit()

    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    assert (imported, skipped) == (0, 1)


@pytest.mark.asyncio
async def test_a_synced_row_stands_for_the_statement_row_skipped_against_it(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """One import skips its Pix against the synced row. A later import with
    another Pix of the same counterparty and amount in reach lands it, and
    the first statement imported again is still recognised."""
    synced = _synced(test_user, test_workspace, test_account, 5)
    session.add(synced)
    await session.commit()

    first = [_pix("Pix A", 4, "fit-x")]
    assert (
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, first, "ofx"
        )
    )[:2] == (0, 1)
    assert statement_rows_of(synced.raw_data) == [
        {
            "external_id": "fit-x",
            "date": "2026-03-04",
            "description": "Pix A",
            "payee": "COLEGA EXEMPLO",
        }
    ]

    later = [_pix("Pix B", 7, "fit-y")]
    assert (
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, later, "ofx"
        )
    )[:2] == (1, 0)
    assert (
        await import_transactions(
            session,
            test_workspace.id,
            test_user.id,
            test_account.id,
            [_pix("Pix A", 4, "fit-x")],
            "ofx",
        )
    )[:2] == (0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("utc_dated", "stored_day", "expected"),
    [(True, 5, (0, 1)), (False, 5, (1, 0)), (True, 6, (1, 0))],
)
async def test_an_adopted_row_of_a_utc_dated_import_keeps_its_day_allowance(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_account: Account,
    utc_dated,
    stored_day,
    expected,
):
    """An import whose OFX dates were read in UTC stored the March 4 row on
    March 5. Adopted by a sync, it still repeats the March 4 statement row;
    a row of any other import recorded a day off does not, nor one two days off."""
    memo = "Transferência recebida pelo Pix - COLEGA EXEMPLO - •••.444.777-•• - BANCO EXEMPLO"
    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    stored = (
        await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))
    ).scalar_one()
    log = await session.get(ImportLog, stored.import_id)
    assert log is not None
    log.ofx_utc_dates = utc_dated
    stored.date = date(2026, 3, stored_day)
    await session.commit()
    await _adopt(session, stored)

    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, parse_ofx(_ofx(memo)), "ofx"
    )
    assert (imported, skipped) == expected


@pytest.mark.asyncio
async def test_a_reused_fitid_and_memo_with_another_name_is_not_a_repeat(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """Same FITID, day, amount and memo, but <NAME> Alice and Bob: two entries.
    Only Alice has a synced copy, so Bob lands."""
    alice = _synced(test_user, test_workspace, test_account, 4, "Pix ALICE EXEMPLO")
    alice.payee = "ALICE EXEMPLO"
    session.add(alice)
    await session.commit()

    rows = [
        _pix("Pix recebido", 4, "fit-n", "ALICE EXEMPLO"),
        _pix("Pix recebido", 4, "fit-n", "BOB EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 1)
    payees = (
        (
            await session.execute(
                select(Transaction.payee).where(
                    Transaction.account_id == test_account.id, Transaction.source != "sync"
                )
            )
        )
        .scalars()
        .all()
    )
    assert payees == ["BOB EXEMPLO"]
    await session.refresh(alice)
    assert [r.get("payee") for r in statement_rows_of(alice.raw_data)] == ["ALICE EXEMPLO"]


@pytest.mark.asyncio
async def test_a_row_without_fitid_lands_when_the_fitid_row_it_repeats_was_held(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The FITID row is already in the account, so it does not land; the row
    without a FITID beside it has nothing left to repeat and lands."""
    first = [_pix("Invoice 1", 4, "fit-a", None)]
    await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, first, "ofx"
    )

    rows = [_pix("Invoice 1", 4, "fit-a", None), _pix("Invoice 1", 4, None, None)]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 1)


@pytest.mark.asyncio
async def test_one_identified_row_is_repeated_by_one_row_without_an_id(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    rows = [
        _pix("Deposit", 4, "ref-a", None),
        _pix("Deposit", 4, None, None),
        _pix("Deposit", 4, None, None),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "csv"
    )
    assert (imported, skipped) == (2, 1)


@pytest.mark.asyncio
async def test_a_free_copy_in_reach_is_taken_before_another_row_is_moved(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """Copies on days 3, 4 and 6; Pix on days 5 and 4. Day 5 takes day 6,
    which is as near as day 4, rather than moving day 4 onto day 3."""
    copies = {day: _synced(test_user, test_workspace, test_account, day) for day in (3, 4, 6)}
    session.add_all(copies.values())
    await session.commit()

    rows = [_pix("Pix 5", 5, "fit-5"), _pix("Pix 4", 4, "fit-4")]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (0, 2)
    assert [r["external_id"] for r in statement_rows_of(copies[4].raw_data)] == ["fit-4"]
    assert [r["external_id"] for r in statement_rows_of(copies[6].raw_data)] == ["fit-5"]
    assert statement_rows_of(copies[3].raw_data) == []


@pytest.mark.asyncio
async def test_a_long_chain_of_moves_needs_no_deep_recursion(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """Row k reaches copies k-1 and k and takes k-1; the last row reaches only
    copy 0, so pairing it moves every earlier row one copy along. The chain
    is walked without recursion: the stack here is kept well under its length."""
    import inspect
    import sys
    from datetime import datetime, timedelta, timezone

    count = 300
    created = datetime(2026, 3, 1, tzinfo=timezone.utc)
    for n in range(count):
        copy = _synced(test_user, test_workspace, test_account, 4, f"Ref {n}")
        copy.payee = None
        copy.created_at = created + timedelta(seconds=n)
        session.add(copy)
    await session.commit()
    rows = [_pix(f"Ref {k - 1}", 4, f"fit-{k}", f"Ref {k}") for k in range(1, count)]
    rows.append(_pix("Ref 0", 4, "fit-0", None))

    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack()) + count // 2)
    try:
        imported, skipped, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
        )
    finally:
        sys.setrecursionlimit(limit)
    assert (imported, skipped) == (0, count)


@pytest.mark.asyncio
async def test_a_row_without_fitid_beside_one_that_takes_a_copy_takes_its_own(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The FITID row skips against a synced copy and does not land, so the
    identical row without a FITID is no repeat of it: it takes the second copy."""
    for _ in range(2):
        session.add(_synced(test_user, test_workspace, test_account, 4))
    await session.commit()

    rows = [_pix("Pix", 4, "fit-a"), _pix("Pix", 4, None)]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (0, 2)


@pytest.mark.asyncio
async def test_a_landing_row_is_repeated_once_and_the_next_twin_takes_a_copy(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The identified row has no synced copy and lands; the first identical
    row without an ID repeats it, the second takes the synced copy."""
    session.add(_synced(test_user, test_workspace, test_account, 4))
    await session.commit()

    rows = [
        _pix("Deposit", 4, "ref-a", None),
        _pix("Deposit", 4, None),
        _pix("Deposit", 4, None),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "csv"
    )
    assert (imported, skipped) == (1, 2)


@pytest.mark.asyncio
async def test_a_reused_fitid_and_memo_with_another_name_lands_without_a_copy(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    rows = [
        _pix("Pix recebido", 4, "fit-n", "ALICE EXEMPLO"),
        _pix("Pix recebido", 4, "fit-n", "BOB EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (2, 0)
    again = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert again[:2] == (0, 2)


@pytest.mark.asyncio
async def test_an_adopted_row_does_not_stand_for_another_name_under_its_fitid(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [_pix("Pix recebido", 4, "fit-n", "ALICE EXEMPLO")],
        "ofx",
    )
    row = (
        await session.execute(select(Transaction).where(Transaction.account_id == test_account.id))
    ).scalar_one()
    await _adopt(session, row)
    rows = [
        _pix("Pix recebido", 4, "fit-n", "ALICE EXEMPLO"),
        _pix("Pix recebido", 4, "fit-n", "BOB EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 1)


@pytest.mark.asyncio
async def test_a_row_held_by_a_placeholder_an_earlier_row_took_falls_back_to_its_copy(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The day-5 row repeats a recurring placeholder by its original text, so
    it is left out of the pairing. The day-4 row, whose text differs only in
    case and punctuation, lands first by upgrading that placeholder and
    replaces that text. The day-5 row then still finds its synced copy
    instead of landing next to it."""
    from app.models.recurring_transaction import RecurringTransaction

    day = date(2026, 3, 5)
    recurring = RecurringTransaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Pix 2",
        amount=Decimal("125.40"),
        currency=test_account.currency,
        type="credit",
        frequency="monthly",
        start_date=day,
        next_occurrence=day,
    )
    session.add(recurring)
    await session.flush()
    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        recurring_transaction_id=recurring.id,
        description="Pix 2 (renamed)",
        original_description="PIX 2",
        amount=Decimal("125.40"),
        currency=test_account.currency,
        date=day,
        type="credit",
        source="recurring",
        status="pending",
    )
    copy = _synced(test_user, test_workspace, test_account, 5)
    session.add_all([placeholder, copy])
    await session.commit()

    rows = [_pix("pix 2", 4, "fit-o", None), _pix("PIX 2", 5, None)]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    await session.refresh(placeholder)
    assert placeholder.original_description == "pix 2"  # taken by the day-4 row
    assert (imported, skipped) == (1, 1)


@pytest.mark.asyncio
async def test_a_synced_row_that_records_a_statement_row_is_no_other_rows_by_fields(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The synced row stands for fit-a since a first import. A row without a
    FITID with the same fields, listed before fit-a, is another entry."""
    synced = _synced(test_user, test_workspace, test_account, 5, "Pix A")
    session.add(synced)
    await session.commit()
    first = [_pix("Pix A", 5, "fit-a")]
    assert (
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, first, "ofx"
        )
    )[:2] == (0, 1)

    rows = [_pix("Pix A", 5, None), _pix("Pix A", 5, "fit-a")]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("adopted", [False, True])
async def test_a_counterparty_in_other_letter_case_is_the_same_entry(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account, adopted
):
    await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        test_account.id,
        [_pix("Pix recebido", 4, "fit-n", "ALICE EXEMPLO")],
        "ofx",
    )
    if adopted:
        row = (
            await session.execute(
                select(Transaction).where(Transaction.account_id == test_account.id)
            )
        ).scalar_one()
        await _adopt(session, row)
    rows = [
        _pix("Pix recebido", 4, "fit-n", "Alice Exemplo"),
        _pix("Pix recebido", 4, "fit-n", "BOB EXEMPLO"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("synced_text", ["Pix A", "Bank transfer"])
async def test_a_csv_reimport_still_matches_a_synced_row_an_ofx_import_recorded(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account, synced_text
):
    """The synced row stands for fit-a after the OFX import; a CSV of the same
    period, without FITIDs, still finds it, by its fields or its counterparty."""
    session.add(_synced(test_user, test_workspace, test_account, 5, synced_text))
    await session.commit()
    ofx = [_pix("Pix A", 5, "fit-a")]
    assert (
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, ofx, "ofx"
        )
    )[:2] == (0, 1)
    csv = [_pix("Pix A", 5, None)]
    assert (
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, csv, "csv"
        )
    )[:2] == (0, 1)


async def _placeholder(session, test_user, test_workspace, test_account, original: str, day: int):
    from app.models.recurring_transaction import RecurringTransaction

    on = date(2026, 3, day)
    recurring = RecurringTransaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description=f"{original} (renamed)",
        amount=Decimal("125.40"),
        currency=test_account.currency,
        type="credit",
        frequency="monthly",
        start_date=on,
        next_occurrence=on,
    )
    session.add(recurring)
    await session.flush()
    placeholder = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        recurring_transaction_id=recurring.id,
        description=f"{original} (renamed)",
        original_description=original,
        amount=Decimal("125.40"),
        currency=test_account.currency,
        date=on,
        type="credit",
        source="recurring",
        status="pending",
    )
    session.add(placeholder)
    return placeholder


@pytest.mark.asyncio
async def test_the_fallback_leaves_a_copy_reserved_for_a_later_row(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """Copies on days 6 and 2; the day-6 one is fit-z's. The day-5 row that
    loses its placeholder falls back to the day-2 copy, not fit-z's."""
    await _placeholder(session, test_user, test_workspace, test_account, "PIX 2", 5)
    session.add(_synced(test_user, test_workspace, test_account, 6))
    session.add(_synced(test_user, test_workspace, test_account, 2))
    await session.commit()

    rows = [_pix("pix 2", 4, "fit-o", None), _pix("PIX 2", 5, None), _pix("Pix Z", 6, "fit-z")]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 2)


@pytest.mark.asyncio
async def test_the_fallback_takes_no_copy_another_row_already_matched(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The two day-5 rows are held by the placeholder and the synced row. The
    day-4 row takes the placeholder; the first day-5 row then matches the
    synced row by its fields, and the second, with nothing left, lands."""
    await _placeholder(session, test_user, test_workspace, test_account, "PIX 2", 5)
    session.add(_synced(test_user, test_workspace, test_account, 5, "PIX 2"))
    await session.commit()

    rows = [
        _pix("pix 2", 4, "fit-o", None),
        _pix("PIX 2", 5, None, None),
        _pix("PIX 2", 5, None, None),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (2, 1)


@pytest.mark.asyncio
async def test_a_fitid_row_taking_a_copy_by_the_fallback_records_it(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """fit-x is held by a row a sync adopted, which the row without a FITID
    takes once the day-4 row has taken the placeholder. fit-x falls back to
    the nearest synced copy, and that copy records it: a Pix of the next days
    takes the other copy."""
    await _placeholder(session, test_user, test_workspace, test_account, "PIX 2", 5)
    session.add(
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="provider-adopted",
            description="PIX 2",
            original_description="PIX 2",
            amount=Decimal("125.40"),
            date=date(2026, 3, 5),
            type="credit",
            source="ofx",
            status="posted",
        )
    )
    await session.flush()
    near = _synced(test_user, test_workspace, test_account, 5)
    far = _synced(test_user, test_workspace, test_account, 8)
    session.add_all([near, far])
    await session.commit()

    rows = [
        _pix("pix 2", 4, "fit-o", None),
        _pix("PIX 2", 5, None, None),
        _pix("PIX 2", 5, "fit-x"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 2)
    assert [r["external_id"] for r in statement_rows_of(near.raw_data)] == ["fit-x"]
    assert statement_rows_of(far.raw_data) == []
    later = [_pix("Pix B", 6, "fit-y")]
    assert (
        await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, later, "ofx"
        )
    )[:2] == (0, 1)
    assert [r["external_id"] for r in statement_rows_of(far.raw_data)] == ["fit-y"]


@pytest.mark.asyncio
async def test_a_fitid_row_falling_back_takes_no_copy_of_another_fitid(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """As above, but the nearest copy already stands for fit-other: fit-x
    falls back to the farther copy."""
    from app.models.transaction import with_statement_row

    await _placeholder(session, test_user, test_workspace, test_account, "PIX 2", 5)
    session.add(
        Transaction(
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            external_id="provider-adopted",
            description="PIX 2",
            original_description="PIX 2",
            amount=Decimal("125.40"),
            date=date(2026, 3, 5),
            type="credit",
            source="ofx",
            status="posted",
        )
    )
    await session.flush()
    near = _synced(test_user, test_workspace, test_account, 5)
    near.raw_data = with_statement_row(None, "fit-other", date(2026, 3, 5), "Other")
    far = _synced(test_user, test_workspace, test_account, 8)
    session.add_all([near, far])
    await session.commit()

    rows = [
        _pix("pix 2", 4, "fit-o", None),
        _pix("PIX 2", 5, None, None),
        _pix("PIX 2", 5, "fit-x"),
    ]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 2)
    assert [r["external_id"] for r in statement_rows_of(near.raw_data)] == ["fit-other"]
    assert [r["external_id"] for r in statement_rows_of(far.raw_data)] == ["fit-x"]


@pytest.mark.asyncio
async def test_a_row_without_fitid_takes_no_copy_a_later_fitid_row_owns(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The day-6 copy stands for fit-z, which the file lists: the day-5 row
    without a FITID is another entry and lands, fit-z is skipped."""
    from app.models.transaction import with_statement_row

    owned = _synced(test_user, test_workspace, test_account, 6)
    owned.raw_data = with_statement_row(None, "fit-z", date(2026, 3, 6), "Pix Z")
    session.add(owned)
    await session.commit()

    rows = [_pix("Pix", 5, None), _pix("Pix Z", 6, "fit-z")]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (1, 1)


@pytest.mark.asyncio
async def test_the_fallback_takes_no_copy_a_later_fitid_row_owns(
    session: AsyncSession, test_user: User, test_workspace, test_account: Account
):
    """The day-5 row loses its placeholder to the day-4 row; the only copy in
    reach stands for fit-z, listed later, so the day-5 row lands."""
    from app.models.transaction import with_statement_row

    await _placeholder(session, test_user, test_workspace, test_account, "PIX 2", 5)
    owned = _synced(test_user, test_workspace, test_account, 6)
    owned.raw_data = with_statement_row(None, "fit-z", date(2026, 3, 6), "Pix Z")
    session.add(owned)
    await session.commit()

    rows = [_pix("pix 2", 4, "fit-o", None), _pix("PIX 2", 5, None), _pix("Pix Z", 6, "fit-z")]
    imported, skipped, _, _ = await import_transactions(
        session, test_workspace.id, test_user.id, test_account.id, rows, "ofx"
    )
    assert (imported, skipped) == (2, 1)
