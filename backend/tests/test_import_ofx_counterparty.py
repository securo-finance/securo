"""The counterparty a Brazilian bank prints inside an OFX memo.

Nubank (and banks with the same layout) put no <PAYEE> on a Pix: the memo
reads "<kind> - <name> - <document> - <bank, branch and account>". The name
becomes the row's payee, which lets an imported statement recognise the rows
a bank connection already brought in. Every name and document here is made up.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.services.import_service import import_transactions, parse_ofx


def _ofx(*memos: str, payee: str | None = None) -> bytes:
    rows = "".join(
        "<STMTTRN>\n"
        "<TRNTYPE>CREDIT\n"
        "<DTPOSTED>20260304000000[-3:BRT]\n"
        "<TRNAMT>125.40\n"
        f"<FITID>fit-{index}\n"
        + (f"<NAME>{payee}\n" if payee else "")
        + f"<MEMO>{memo}\n"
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
    ],
)
def test_other_memos_leave_the_payee_empty(memo):
    [row] = parse_ofx(_ofx(memo))
    assert row.payee_raw is None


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
