"""A Pix is a transfer only when it reaches the account's own holder.

Pluggy files every Pix under a generic transfer category, the pizza paid by
Pix as much as a move to the person's account at another bank. The sync reads
who is on the other side against the account's holder (Pluggy's ``owner`` and
``taxNumber``): the holder keeps the transfer category, anyone else leaves the
entry to the rules like any other income or expense.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.providers.base import AccountData, AccountHolder
from app.providers.pluggy import (
    PluggyProvider,
    _account_holder,
    _build_account_data,
    _same_person_name,
)
from app.services.connection_service import _for_account, sync_connection

HOLDER = AccountHolder(name="JOANA PEREIRA DA COSTA LIMA", document="111.444.777-35")


def _pix(description: str, *, type_: str = "DEBIT", category: str = "Transfer - PIX",
         payment_data: dict | None = None, ext_id: str = "t1") -> dict:
    raw = {
        "id": ext_id,
        "description": description,
        "amount": -50 if type_ == "DEBIT" else 50,
        "date": date.today().isoformat(),
        "type": type_,
        "category": category,
        "currencyCode": "BRL",
    }
    if payment_data is not None:
        raw["paymentData"] = payment_data
    return raw


def _read(raw: dict, holder: AccountHolder | None = HOLDER, account_type: str = "checking"):
    provider = PluggyProvider()
    return provider.for_account(
        provider._parse_transaction(raw, "auto"), account_type, holder=holder
    )


# --- who is on the other side ----------------------------------------------


@pytest.mark.parametrize(
    "description,type_,expected",
    [
        # Inter names the other side in the description only.
        ("PIX ENVIADO - Cp :12345678-Joana Pereira da Costa Lima", "DEBIT", "Same person transfer"),
        ("PIX ENVIADO - Cp :12345678-JOANA PEREIRA DA COS", "DEBIT", "Same person transfer"),
        ("PIX RECEBIDO - Cp :12345678-Joana Pereira da Cósta Lima", "CREDIT", "Same person transfer"),
        ("PIX ENVIADO - Cp :12345678-IFOODCOM AGENCIA DE RESTAURANTES ONLINE ", "DEBIT", "Third party transfers"),
        ("PIX RECEBIDO - Cp :00000000-ACME SERVICOS LTDA", "CREDIT", "Third party transfers"),
        ("PIX ENVIADO INTERNO - 00001 123456789 MARTA PEREIRA", "DEBIT", "Third party transfers"),
        # A relative shares a surname, not the person.
        ("PIX ENVIADO - Cp :1-Rafael Souza Pereira", "DEBIT", "Third party transfers"),
        # Nubank's "Transferência enviada|NAME".
        ("Transferência enviada|PIZZARIA BELLA NAPOLI LTDA", "DEBIT", "Third party transfers"),
        # Nobody named: a bill payment or a move to investments stays a transfer.
        ("Pagamento de fatura", "DEBIT", "Transfer - PIX"),
        ("Valor transferido para Investimentos", "DEBIT", "Transfer - PIX"),
    ],
)
def test_generic_transfer_reads_the_other_side_against_the_holder(description, type_, expected):
    assert _read(_pix(description, type_=type_)).pluggy_category == expected


def test_one_document_is_compared_with_the_holder_document():
    """Only the receiver's CPF came: the holder's own CPF tells whose it is."""
    to_self = _pix("Pix", payment_data={
        "receiver": {"documentNumber": {"type": "CPF", "value": "11144477735"}},
    })
    to_other = _pix("Pix", payment_data={
        "receiver": {"documentNumber": {"type": "CPF", "value": "529.982.247-25"}},
    })
    assert _read(to_self).pluggy_category == "Same person transfer"
    assert _read(to_other).pluggy_category == "Third party transfers"


def test_the_account_side_document_counts_as_the_holder():
    """The payer's CPF on a debit is the holder's, even when Pluggy sent no taxNumber."""
    raw = _pix("Pix", payment_data={
        "payer": {"documentNumber": {"type": "CPF", "value": "111.444.777-35"}},
        "receiver": {"name": "Corretora Exemplo", "documentNumber": {"type": "CNPJ", "value": "***"}},
    })
    holder = AccountHolder(name="Someone Else Entirely")
    # The receiver's document is masked: the name decides.
    assert _read(raw, holder).pluggy_category == "Third party transfers"


def test_a_document_wins_over_a_name_that_looks_alike():
    raw = _pix("PIX ENVIADO - Cp :1-Joana Pereira da Costa Lima", payment_data={
        "receiver": {"documentNumber": {"type": "CPF", "value": "529.982.247-25"}},
    })
    assert _read(raw).pluggy_category == "Third party transfers"


@pytest.mark.parametrize(
    "holder",
    [None, AccountHolder(name="JOANA"), AccountHolder(name=None, document="***.444.777-**")],
)
def test_without_a_holder_to_compare_the_bank_category_stays(holder):
    raw = _pix("PIX ENVIADO - Cp :1-IFOODCOM AGENCIA DE RESTAURANTES")
    assert _read(raw, holder).pluggy_category == "Transfer - PIX"


def test_the_listing_alone_keeps_the_bank_category():
    """The parse does not know the account; `for_account` decides."""
    raw = _pix("PIX ENVIADO - Cp :1-IFOODCOM AGENCIA DE RESTAURANTES")
    assert PluggyProvider._parse_transaction(raw, "auto").pluggy_category == "Transfer - PIX"


def test_other_categories_are_left_alone():
    raw = _pix("PIX ENVIADO - Cp :1-IFOODCOM", category="Food delivery")
    assert _read(raw).pluggy_category == "Food delivery"


def test_card_entries_still_read_by_the_sign_with_a_holder():
    raw = _pix("Pagamento de fatura", type_="DEBIT", category="Transfers")
    raw["amount"] = -1500
    read = _read(raw, account_type="credit_card")
    assert read.type == "credit"
    assert read.pluggy_category == "Transfers"


@pytest.mark.parametrize(
    "left,right,same",
    [
        ("Joana Pereira da Costa Lima", "JOANA PEREIRA DA CÓSTA LIMA", True),
        ("JOANA PEREIRA DA COS", "Joana Pereira da Costa Lima", True),
        ("Joana Pereira", "Joana Pereira da Costa Lima", True),
        # Same word count, either side cut short.
        ("Joana Pereira da Cos", "Joana Pereira da Costa", True),
        ("Joana Pereira da Costa", "Joana Pereira da Cos", True),
        ("Joana", "Joana Pereira da Costa Lima", False),
        ("Marta Pereira", "Joana Pereira da Costa Lima", False),
        ("Joana Oliveira", "Joana Pereira da Costa Lima", False),
        (None, "Joana Pereira", False),
    ],
)
def test_same_person_name(left, right, same):
    assert _same_person_name(left, right) is same


# --- the holder Pluggy sends with the account -------------------------------


def test_account_holder_comes_from_owner_and_tax_number():
    acc = {
        "id": "a1", "name": "Conta Corrente", "type": "BANK", "subtype": "CHECKING_ACCOUNT",
        "balance": 10, "currencyCode": "BRL",
        "owner": " Joana Pereira ", "taxNumber": "111.444.777-35",
    }
    data = _build_account_data(acc, PluggyProvider._map_account_type)
    assert data.holder == AccountHolder(name="Joana Pereira", document="111.444.777-35")
    assert _account_holder({"owner": "", "taxNumber": None}) is None
    assert _account_holder({"owner": 5}) is None


# --- the sync ---------------------------------------------------------------


class _Pluggy(PluggyProvider):
    def __init__(self, listed: list[dict], holder: AccountHolder | None):
        super().__init__()
        self._listed = listed
        self._holder = holder

    async def refresh_credentials(self, credentials):
        return credentials

    async def get_institution_logo(self, credentials):
        return None

    async def get_holding_trades(self, *args, **kwargs):
        return []

    async def get_accounts(self, credentials):
        return [AccountData(
            external_id="acc-1", name="Conta Corrente", type="checking",
            balance=Decimal("0"), currency="BRL", holder=self._holder,
        )]

    async def get_bills(self, credentials, account_external_id):
        return []

    async def get_holdings(self, credentials):
        return []

    async def get_transactions(self, credentials, account_external_id, since=None, payee_source="auto"):
        return [self._parse_transaction(raw, payee_source) for raw in self._listed]

    async def get_transactions_by_date(self, credentials, account_external_id, date_from, payee_source="auto"):
        return []


async def _category(session, user, workspace, name: str, **extra) -> Category:
    cat = Category(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=name,
        icon="tag", color="#000", is_system=False, **extra,
    )
    session.add(cat)
    await session.flush()
    return cat


async def _sync(session, user, workspace, provider) -> dict[str, Transaction]:
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
        external_id=f"item-{uuid.uuid4().hex[:8]}", institution_name="Banco Inter",
        credentials={"item_id": "x"}, status="active", settings={},
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.commit()
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock):
        await sync_connection(session, conn.id, workspace.id, user.id)
    rows = (await session.execute(
        select(Transaction).where(Transaction.workspace_id == workspace.id)
    )).scalars().all()
    return {row.external_id: row for row in rows}


LISTED = [
    _pix("PIX ENVIADO - Cp :12345678-Joana Pereira da Costa Lima", ext_id="self"),
    _pix("PIX ENVIADO - Cp :12345678-IFOODCOM AGENCIA DE RESTAURANTES ONLINE ", ext_id="ifood"),
    _pix("PIX ENVIADO - Cp :12345678-Ana Ribeiro Alves", ext_id="friend"),
    _pix("Pagamento de fatura", category="Transfers", ext_id="bill"),
]


@pytest.mark.asyncio
async def test_sync_files_only_the_holders_pix_as_a_transfer(
    session: AsyncSession, test_user, test_workspace
):
    transfers = await _category(session, test_user, test_workspace, "Transferências", treat_as_transfer=True)
    food = await _category(session, test_user, test_workspace, "Alimentação")
    session.add(Rule(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="iFood", conditions_op="and", priority=10, is_active=True,
        conditions=[{"field": "description", "op": "contains", "value": "IFOOD"}],
        actions=[{"op": "set_category", "value": str(food.id)}],
    ))
    await session.commit()

    rows = await _sync(session, test_user, test_workspace, _Pluggy(LISTED, HOLDER))

    assert rows["self"].category_id == transfers.id
    assert rows["bill"].category_id == transfers.id
    # The Pix to a shop takes its category from the rules, as any purchase.
    assert rows["ifood"].category_id == food.id
    # A Pix to someone no rule knows is left for the person to file.
    assert rows["friend"].category_id is None


@pytest.mark.asyncio
async def test_sync_without_a_holder_keeps_the_bank_category(
    session: AsyncSession, test_user, test_workspace
):
    transfers = await _category(session, test_user, test_workspace, "Transferências", treat_as_transfer=True)
    await session.commit()

    rows = await _sync(session, test_user, test_workspace, _Pluggy(LISTED, None))

    assert {rows[raw["id"]].category_id for raw in LISTED} == {transfers.id}


def test_for_account_helper_passes_the_holder():
    from app.models.account import Account

    provider = PluggyProvider()
    listed = [provider._parse_transaction(_pix("PIX ENVIADO - Cp :1-IFOODCOM LTDA"), "auto")]
    account = Account(id=uuid.uuid4(), type="checking")
    assert _for_account(provider, account, listed)[0].pluggy_category == "Transfer - PIX"
    assert (
        _for_account(provider, account, listed, holder=HOLDER)[0].pluggy_category
        == "Third party transfers"
    )


@pytest.mark.parametrize(
    "description",
    [
        "COMPRA CARTAO - No estabelecimento PADARIA EXEMPLO SALVADOR BRA",
        "Compra no débito - MERCADO EXEMPLO",
        "COMPRA DEBITO LOJA EXEMPLO",
    ],
)
def test_a_card_purchase_filed_as_a_transfer_gets_no_bank_category(description):
    """Even before the holder is known: a purchase is never a transfer."""
    raw = _pix(description, category="Transfers")
    assert PluggyProvider._parse_transaction(raw, "auto").pluggy_category is None
    assert _read(raw).pluggy_category is None


def test_a_card_purchase_keeps_a_specific_bank_category():
    raw = _pix("COMPRA CARTAO - No estabelecimento PADARIA EXEMPLO", category="Bakeries")
    assert _read(raw).pluggy_category == "Bakeries"
