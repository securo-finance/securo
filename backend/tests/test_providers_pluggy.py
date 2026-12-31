"""Parser tests for the Pluggy provider, focused on the
`creditCardMetadata` → `TransactionData` mapping introduced with the
installment-metadata v1 feature (issue #14).

These tests exercise `PluggyProvider.get_transactions` with an httpx
client stubbed out, so no network traffic happens.
"""

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.providers.base import AccrualRate, HoldingData
from app.providers.pluggy import PluggyProvider, _build_holding_data


def _mock_httpx_client(results: list[dict]) -> MagicMock:
    """Build a MagicMock that behaves like an `httpx.AsyncClient` context
    manager whose `.get()` returns a single page of `results`."""
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value={"results": results, "totalPages": 1})

    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


async def _fetch(txns: list[dict]):
    provider = PluggyProvider()
    fake_client = _mock_httpx_client(txns)
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=fake_client):
        return await provider.get_transactions({"item_id": "i"}, "acc-ext-1")


def test_holding_keeps_gross_and_withdrawable_values_separate():
    holding = _build_holding_data(
        {
            "id": "investment-1",
            "name": "CDI deposit",
            "type": "FIXED_INCOME",
            "currencyCode": "BRL",
            "balance": 5160.10,
            "amount": 5206.57,
            "amountOriginal": 5000,
            "issueDate": "2026-05-25",
            "status": "ACTIVE",
            "taxes": 46.47,
        }
    )
    assert holding.current_value == Decimal("5160.1")
    assert holding.gross_value == Decimal("5206.57")
    assert holding.purchase_price == Decimal("5000")


@pytest.mark.parametrize(
    ("terms", "rate"),
    [
        ({"rate": 0, "rateType": None, "fixedAnnualRate": 15.05}, AccrualRate(Decimal("15.05"))),
        ({"rateType": "", "fixedAnnualRate": "15.2"}, AccrualRate(Decimal("15.2"))),
        ({"rate": 90, "rateType": "CDI", "fixedAnnualRate": 0}, AccrualRate(Decimal(0), "CDI", Decimal(90))),
        ({"rate": "102", "rateType": "CDI", "fixedAnnualRate": None}, AccrualRate(Decimal(0), "CDI", Decimal(102))),
        ({"rate": 100, "rateType": "CDI", "fixedAnnualRate": 1.5}, AccrualRate(Decimal("1.5"), "CDI")),
        ({"rate": 100, "rateType": "SELIC"}, AccrualRate(Decimal(0), "SELIC")),
        ({"rate": 100, "rateType": "IPCA", "fixedAnnualRate": 8.7}, AccrualRate(Decimal("8.7"), "IPCA")),
        ({"rateType": "IPCA", "fixedAnnualRate": 6}, AccrualRate(Decimal(6), "IPCA")),
        # A rate on top of the IPCA reported as `rate`: not a percentage of it.
        ({"rate": 8, "rateType": "IPCA"}, None),
        ({"rate": 0, "rateType": "IPCA", "fixedAnnualRate": 0}, None),
        ({"rate": 0, "rateType": "CDI"}, None),
        ({"rate": "abc", "rateType": "CDI"}, None),
        ({"rate": 100, "rateType": "CDI", "fixedAnnualRate": "abc"}, None),
        ({"rateType": {}, "fixedAnnualRate": 6}, None),
        ({"rate": "abc", "rateType": "IPCA", "fixedAnnualRate": 6}, None),
        ({}, None),
    ],
)
def test_a_deposit_grows_at_the_rate_its_terms_state(terms, rate):
    holding = _build_holding_data({"id": "cdb", "type": "FIXED_INCOME", "subtype": "CDB", **terms})
    assert holding.accrual_convention == "BR"
    assert holding.accrual_rate == rate


@pytest.mark.parametrize("subtype", ["CDB", "LC", "LCI", "LCA", "LF", "LIG"])
def test_what_a_bank_issues_grows_at_its_rate(subtype):
    assert _build_holding_data({"id": "note", "type": "FIXED_INCOME", "subtype": subtype}).accrual_convention == "BR"


@pytest.mark.parametrize(
    "kind",
    [
        {"type": "FIXED_INCOME", "subtype": "TREASURY"},
        {"type": "FIXED_INCOME", "subtype": "DEBENTURES"},
        {"type": "FIXED_INCOME", "subtype": "CRI"},
        {"type": "FIXED_INCOME", "subtype": "CRA"},
        {"type": "FIXED_INCOME"},
        {"type": "MUTUAL_FUND", "subtype": "CDB"},
    ],
)
def test_what_the_market_prices_grows_at_no_rate(kind):
    holding = _build_holding_data({"id": "bond", "rateType": "IPCA", "fixedAnnualRate": 6, **kind})
    assert holding.accrual_convention is None
    assert holding.accrual_rate is None


def _transfer(counterparty: str, description: str, *, name=None, document=None) -> dict:
    party: dict = {"name": name}
    if document is not None:
        party["documentNumber"] = document
    return {"description": description, "paymentData": {counterparty: party}}


@pytest.mark.parametrize(
    ("txn_type", "counterparty", "description", "expected_name"),
    [
        ("credit", "payer", "Transferência Recebida|PESSOA TESTE UM", "PESSOA TESTE UM"),
        ("debit", "receiver", "Transferência enviada|PESSOA TESTE DOIS", "PESSOA TESTE DOIS"),
        # Unaccented, upper case, spaced and with doubled inner spaces.
        ("credit", "payer", "TRANSFERENCIA  RECEBIDA | PESSOA   TRES ", "PESSOA TRES"),
    ],
)
def test_pluggy_reads_transfer_counterparty_from_description(
    txn_type, counterparty, description, expected_name
):
    txn = _transfer(
        counterparty, description, document={"type": "CPF", "value": "123.456.789-09"}
    )

    choice = PluggyProvider._choose_payee(txn, txn_type)

    assert choice.name == expected_name
    # The document belongs to the same counterparty the name was read for.
    assert (choice.tax_id_kind, choice.tax_id_value) == ("cpf", "123.456.789-09")
    # Before descriptions were read, the parser stored the bare document.
    assert choice.legacy_aliases == ("123.456.789-09",)


def test_pluggy_ignores_a_description_of_the_other_direction():
    """A credit described as sent names the account holder's own transfer,
    not the payer: the document stands in for the name instead."""
    txn = _transfer(
        "payer",
        "Transferência enviada|SOMEONE ELSE",
        document={"type": "CPF", "value": "12345678909"},
    )

    choice = PluggyProvider._choose_payee(txn, "credit")

    assert choice.name == "12345678909"
    assert choice.tax_id_value == "12345678909"
    assert choice.legacy_aliases == ()


@pytest.mark.parametrize(
    "payment_data",
    [None, "garbage", {}, {"payer": None}, {"payer": "garbage"}],
)
def test_pluggy_reads_the_description_without_a_counterparty(payment_data):
    txn = {"description": "Transferência recebida|Alice", "paymentData": payment_data}

    choice = PluggyProvider._choose_payee(txn, "credit")

    assert choice.name == "Alice"
    assert (choice.tax_id_kind, choice.tax_id_value) == (None, None)
    assert choice.legacy_aliases == ()


def test_pluggy_prefers_counterparty_name_and_ignores_unrelated_pipe_description():
    txn = _transfer(
        "payer",
        "PIX|NAME THAT IS NOT THE PAYEE",
        name="  Bank provided name ",
        document={"type": "CPF", "value": "12345678909"},
    )

    choice = PluggyProvider._choose_payee(txn, "credit")

    assert choice.name == "Bank provided name"
    assert choice.tax_id_value == "12345678909"
    # The untrimmed name an older parser stored is still recognised.
    assert choice.legacy_aliases == ("  Bank provided name ",)


@pytest.mark.parametrize(
    ("info", "expected_name"),
    [
        ("                06/12 10:08 PESSOA TESTE UM", "PESSOA TESTE UM"),
        # A scheduled transfer: no time, and the installment after the name.
        ("                05/12 Pessoa Teste Dois  003/003", "Pessoa Teste Dois"),
        # The bare document before the name is not part of it.
        ("                06/12 11:02 12345678909 PESSOA TESTE TRES", "PESSOA TESTE TRES"),
    ],
)
def test_pluggy_reads_pix_counterparty_from_operation_info(info, expected_name):
    """Some banks send the PIX receiver with a document but no name, and
    write the name in operationTypeAdditionalInfo instead."""
    txn = {
        **_transfer(
            "receiver", "Pix - Enviado", document={"type": "CPF", "value": "123.456.789-09"}
        ),
        "operationTypeAdditionalInfo": info,
    }

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert choice.name == expected_name
    assert (choice.tax_id_kind, choice.tax_id_value) == ("cpf", "123.456.789-09")
    # Before this field was read, the parser stored the bare document.
    assert choice.legacy_aliases == ("123.456.789-09",)


def test_pluggy_reads_card_shop_from_operation_info():
    txn = {
        "description": "Compra com Cartão",
        "merchant": None,
        "paymentData": {"payer": {"name": None}, "receiver": None},
        "operationTypeAdditionalInfo": "                07/12 09:10 SHOP TEST*TRIP",
    }

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert (choice.name, choice.tax_id_kind, choice.tax_id_value) == (
        "SHOP TEST*TRIP",
        None,
        None,
    )


def test_pluggy_card_shop_from_operation_info_drops_the_acquirer_document():
    """The receiver of a card purchase is often the acquirer: its CNPJ must
    not go with the shop's name, or every shop it serves would match the
    first one's payee, and a payee named after that CNPJ would be renamed.
    The CNPJ stays an alias, so a row synced with it as its payee moves to
    the shop."""
    txn = {
        "description": "Compra com Cartão",
        "merchant": None,
        "paymentData": {
            "receiver": {"documentNumber": {"type": "CNPJ", "value": "12.345.678/0001-95"}},
        },
        "operationTypeAdditionalInfo": "                07/12 09:10 SHOP TEST*TRIP",
    }

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert choice == ("SHOP TEST*TRIP", None, None, ("12.345.678/0001-95",))


@pytest.mark.parametrize(
    ("description", "operation_type"),
    [
        ("TED BAKER", None),
        ("DOC MARTENS", None),
        ("TED", None),
        # Pluggy says it is a card purchase: the first word is the shop's.
        ("PIX BURGER", "CARTAO"),
        ("TED ENVIADA", "CARTAO"),
    ],
)
def test_pluggy_shop_named_like_a_transfer_keeps_the_document_off(description, operation_type):
    txn = {
        "operationType": operation_type,
        "description": description,
        "merchant": None,
        "paymentData": {
            "receiver": {"documentNumber": {"type": "CNPJ", "value": "12.345.678/0001-95"}},
        },
        "operationTypeAdditionalInfo": f"07/12 09:10 {description}",
    }

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert (choice.name, choice.tax_id_kind, choice.tax_id_value) == (description, None, None)


@pytest.mark.parametrize(
    "marker",
    [
        {"description": "Transferência enviada"},
        {"description": "Compra", "operationType": "PIX"},
        {"description": "Compra", "paymentData_method": "TED"},
        {"description": "TED ENVIADA"},
        {"description": "Doc - Recebido"},
        {"description": "Compra", "operationType": "TRANSFERENCIA_MESMA_INSTITUICAO"},
    ],
)
def test_pluggy_transfer_from_operation_info_keeps_the_document(marker):
    party = {"documentNumber": {"type": "CNPJ", "value": "12.345.678/0001-95"}}
    payment_data: dict = {"receiver": party}
    if "paymentData_method" in marker:
        payment_data["paymentMethod"] = marker["paymentData_method"]
    txn = {
        "description": marker["description"],
        "paymentData": payment_data,
        "operationTypeAdditionalInfo": "06/12 10:08 EMPRESA TESTE",
    }
    if "operationType" in marker:
        txn["operationType"] = marker["operationType"]

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert (choice.name, choice.tax_id_kind, choice.tax_id_value) == (
        "EMPRESA TESTE",
        "cnpj",
        "12.345.678/0001-95",
    )


@pytest.mark.parametrize(
    "info",
    [None, 42, "", "   ", "SEM DATA NO INICIO", "06/12 10:08", "05/12 003/003", "06/12 10:08 123"],
)
def test_pluggy_ignores_operation_info_without_a_dated_name(info):
    txn = {
        **_transfer("receiver", "Pix - Enviado", document={"type": "CPF", "value": "12345678909"}),
        "operationTypeAdditionalInfo": info,
    }

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert choice.name == "12345678909"


def test_pluggy_prefers_payment_data_name_over_operation_info():
    txn = {
        **_transfer("receiver", "Pix - Enviado", name="Bank Name", document=None),
        "operationTypeAdditionalInfo": "06/12 14:22 OTHER NAME",
    }

    assert PluggyProvider._choose_payee(txn, "debit").name == "Bank Name"


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"type": "cnpj", "value": "11.222.333/0001-81"}, ("cnpj", "11.222.333/0001-81")),
        # No type: the digit count tells a CPF from a CNPJ.
        ({"value": "11222333000181"}, ("cnpj", "11222333000181")),
        ({"type": None, "value": "123.456.789-09"}, ("cpf", "123.456.789-09")),
        ({"type": "PASSPORT", "value": "AB123456"}, (None, None)),
        ({"type": "CPF", "value": "   "}, (None, None)),
        ("12345678909", (None, None)),
    ],
)
def test_pluggy_reads_only_cpf_or_cnpj_documents(document, expected):
    txn = _transfer("receiver", "Pagamento", name="Someone", document=document)

    choice = PluggyProvider._choose_payee(txn, "debit")

    assert (choice.tax_id_kind, choice.tax_id_value) == expected


@pytest.mark.parametrize("payee_source", ["auto", "merchant"])
def test_pluggy_does_not_attach_receiver_tax_id_to_a_selected_merchant(payee_source):
    """The receiver of a card charge is often the acquirer, shared by
    unrelated shops: its CNPJ must not become the merchant's identity."""
    txn = {
        "merchant": {"name": "Merchant Test"},
        **_transfer(
            "receiver",
            "Compra",
            name="Processor Test",
            document={"type": "CNPJ", "value": "11222333000181"},
        ),
    }

    choice = PluggyProvider._choose_payee(txn, "debit", payee_source)

    assert (choice.name, choice.tax_id_kind, choice.tax_id_value) == ("Merchant Test", None, None)


def test_pluggy_payment_data_source_takes_the_receivers_document():
    txn = {
        "merchant": {"name": "Merchant Test"},
        **_transfer(
            "receiver",
            "Compra",
            name="Processor Test",
            document={"type": "CNPJ", "value": "11222333000181"},
        ),
    }

    choice = PluggyProvider._choose_payee(txn, "debit", "payment_data")

    assert (choice.name, choice.tax_id_kind) == ("Processor Test", "cnpj")


@pytest.mark.parametrize("payee_source", ["none", "description"])
def test_pluggy_sources_without_a_counterparty_carry_no_document(payee_source):
    txn = _transfer(
        "payer", "Transferência recebida|X", document={"type": "CPF", "value": "12345678909"}
    )

    choice = PluggyProvider._choose_payee(txn, "credit", payee_source)

    assert choice.tax_id_kind is None and choice.tax_id_value is None


def test_pluggy_raw_snapshot_matches_what_the_listing_sent():
    raw = {
        "id": "transaction-test-1",
        "description": "Transferência Recebida|PESSOA TESTE UM",
        "amount": -12.34,
        "date": "2026-01-02T00:00:00Z",
        "type": "CREDIT",
        "status": "POSTED",
        "paymentData": {
            "payer": {
                "name": None,
                "documentNumber": {"type": "CPF", "value": "12345678909"},
            }
        },
    }
    provider = PluggyProvider()

    previous = provider.parse_raw_transaction(raw)

    assert previous == provider._parse_transaction(raw, "auto")
    assert previous is not None
    assert (previous.amount, previous.type) == (Decimal("12.34"), "credit")
    assert previous.payee == "PESSOA TESTE UM"
    assert (previous.payee_tax_id_kind, previous.payee_tax_id_value) == ("cpf", "12345678909")
    assert previous.previous_payee_aliases == ("12345678909",)


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"id": "x", "amount": 1, "date": None},
        {"id": "x", "amount": 1, "date": "not a date"},
        {"id": "x", "amount": "abc", "date": "2026-01-02"},
        {"id": "x", "amount": None, "date": "2026-01-02"},
    ],
)
def test_pluggy_raw_snapshot_gives_up_on_a_payload_it_cannot_read(raw):
    assert PluggyProvider().parse_raw_transaction(raw) is None


@pytest.mark.asyncio
async def test_parser_captures_full_installment_metadata():
    """Happy path: all 4 creditCardMetadata fields flow into TransactionData."""
    result = await _fetch([
        {
            "id": "tx-1",
            "description": "AMAZON PARCELADO",
            "amount": -120.50,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {
                "installmentNumber": 3,
                "totalInstallments": 12,
                "totalAmount": 1446.00,
                "purchaseDate": "2026-02-10",
            },
        }
    ])
    assert len(result) == 1
    tx = result[0]
    assert tx.installment_number == 3
    assert tx.total_installments == 12
    assert tx.installment_total_amount == Decimal("1446.00")
    assert tx.installment_purchase_date == date(2026, 2, 10)


@pytest.mark.asyncio
async def test_parser_captures_only_masked_card_number():
    """The transaction keeps only the card tail, never the provider PAN."""
    result = await _fetch([
        {
            "id": "tx-card-1",
            "description": "RESTAURANT",
            "amount": -42,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {"cardNumber": "**** **** **** 8172"},
        }
    ])

    assert result[0].card_masked_number == "8172"
    assert len(result[0].card_masked_number) == 4


@pytest.mark.asyncio
async def test_parser_missing_or_short_card_number_leaves_field_none():
    result = await _fetch([
        {
            "id": "tx-card-none",
            "description": "NO CARD",
            "amount": -42,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {"cardNumber": "123"},
        }
    ])

    assert result[0].card_masked_number is None


@pytest.mark.asyncio
async def test_parser_ignores_a_card_number_that_is_not_a_string():
    result = await _fetch([
        {
            "id": "tx-card-bool",
            "description": "ODD PAYLOAD",
            "amount": -42,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {"cardNumber": True},
        }
    ])

    assert result[0].card_masked_number is None


@pytest.mark.asyncio
async def test_parser_no_credit_card_metadata_leaves_fields_none():
    """Non-CC txns (no creditCardMetadata) get null installment fields."""
    result = await _fetch([
        {
            "id": "tx-2",
            "description": "GROCERIES",
            "amount": -30.00,
            "date": "2026-04-11",
            "type": "DEBIT",
        }
    ])
    tx = result[0]
    assert tx.installment_number is None
    assert tx.total_installments is None
    assert tx.installment_total_amount is None
    assert tx.installment_purchase_date is None


@pytest.mark.asyncio
async def test_parser_empty_credit_card_metadata():
    """`creditCardMetadata: {}` should yield all-null installment fields."""
    result = await _fetch([
        {
            "id": "tx-3",
            "description": "SINGLE CHARGE",
            "amount": -50.00,
            "date": "2026-04-11",
            "type": "DEBIT",
            "creditCardMetadata": {},
        }
    ])
    tx = result[0]
    assert tx.installment_number is None
    assert tx.total_installments is None
    assert tx.installment_total_amount is None
    assert tx.installment_purchase_date is None


@pytest.mark.asyncio
async def test_parser_null_credit_card_metadata():
    """`creditCardMetadata: null` should be handled like missing."""
    result = await _fetch([
        {
            "id": "tx-4",
            "description": "NULL META",
            "amount": -10,
            "date": "2026-04-12",
            "type": "DEBIT",
            "creditCardMetadata": None,
        }
    ])
    tx = result[0]
    assert tx.installment_number is None
    assert tx.installment_total_amount is None


@pytest.mark.asyncio
async def test_parser_invalid_installment_number_types_coerce_to_none():
    """Non-integer installmentNumber/totalInstallments must not break parsing."""
    result = await _fetch([
        {
            "id": "tx-5",
            "description": "BAD TYPES",
            "amount": -1,
            "date": "2026-04-12",
            "type": "DEBIT",
            "creditCardMetadata": {
                "installmentNumber": "3",  # string, not int
                "totalInstallments": 12.0,  # float, not int
                "totalAmount": 100,
                "purchaseDate": "2026-04-01",
            },
        }
    ])
    tx = result[0]
    assert tx.installment_number is None
    assert tx.total_installments is None
    assert tx.installment_total_amount == Decimal("100")
    assert tx.installment_purchase_date == date(2026, 4, 1)


@pytest.mark.asyncio
async def test_parser_malformed_purchase_date_falls_back_to_none():
    """Invalid purchaseDate strings should not raise — silently drop."""
    result = await _fetch([
        {
            "id": "tx-6",
            "description": "BAD DATE",
            "amount": -1,
            "date": "2026-04-12",
            "type": "DEBIT",
            "creditCardMetadata": {
                "installmentNumber": 1,
                "totalInstallments": 2,
                "totalAmount": 2,
                "purchaseDate": "not-a-date",
            },
        }
    ])
    tx = result[0]
    assert tx.installment_purchase_date is None
    assert tx.installment_number == 1
    assert tx.total_installments == 2


@pytest.mark.asyncio
async def test_parser_purchase_date_with_time_suffix():
    """ISO datetime strings (with time) should be truncated to date cleanly."""
    result = await _fetch([
        {
            "id": "tx-7",
            "description": "WITH TIME",
            "amount": -1,
            "date": "2026-04-12",
            "type": "DEBIT",
            "creditCardMetadata": {
                "installmentNumber": 1,
                "totalInstallments": 1,
                "totalAmount": 10,
                "purchaseDate": "2026-01-15T12:34:56.000Z",
            },
        }
    ])
    tx = result[0]
    assert tx.installment_purchase_date == date(2026, 1, 15)


@pytest.mark.asyncio
async def test_parser_negative_total_amount_is_stored_as_absolute():
    """Pluggy may report negative totalAmount for debits; we store absolute."""
    result = await _fetch([
        {
            "id": "tx-8",
            "description": "NEG TOTAL",
            "amount": -10,
            "date": "2026-04-12",
            "type": "DEBIT",
            "creditCardMetadata": {
                "installmentNumber": 2,
                "totalInstallments": 6,
                "totalAmount": -600.00,
                "purchaseDate": "2026-01-01",
            },
        }
    ])
    tx = result[0]
    assert tx.installment_total_amount == Decimal("600.00")


@pytest.mark.asyncio
async def test_parser_captures_bill_external_id():
    """`creditCardMetadata.billId` flows into TransactionData.bill_external_id —
    the sync layer resolves it to a credit_card_bills FK (issue #92)."""
    result = await _fetch([
        {
            "id": "tx-bill-1",
            "description": "RESTAURANT",
            "amount": -50.00,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {"billId": "bill-abc-123"},
        }
    ])
    assert result[0].bill_external_id == "bill-abc-123"


@pytest.mark.asyncio
async def test_parser_no_bill_id_leaves_field_none():
    result = await _fetch([
        {
            "id": "tx-no-bill",
            "description": "X",
            "amount": -10,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {"installmentNumber": 1, "totalInstallments": 1},
        }
    ])
    assert result[0].bill_external_id is None


@pytest.mark.asyncio
async def test_parser_bill_id_coerced_to_string():
    """Defensive: providers may emit numeric bill ids; column is String(255)."""
    result = await _fetch([
        {
            "id": "tx-num-bill",
            "description": "X",
            "amount": -10,
            "date": "2026-04-10",
            "type": "DEBIT",
            "creditCardMetadata": {"billId": 999},
        }
    ])
    assert result[0].bill_external_id == "999"


@pytest.mark.asyncio
async def test_parser_missing_purchase_date_only():
    """Some connectors omit purchaseDate even when counts are present."""
    result = await _fetch([
        {
            "id": "tx-9",
            "description": "NO PURCHASE DATE",
            "amount": -25,
            "date": "2026-04-12",
            "type": "DEBIT",
            "creditCardMetadata": {
                "installmentNumber": 4,
                "totalInstallments": 10,
                "totalAmount": 250,
            },
        }
    ])
    tx = result[0]
    assert tx.installment_number == 4
    assert tx.total_installments == 10
    assert tx.installment_total_amount == Decimal("250")
    assert tx.installment_purchase_date is None


# ---------------------------------------------------------------------------
# Future installments reported at the purchase date (Mercado Pago)
# ---------------------------------------------------------------------------


def _installment(number: int, total: int, txn_date: str, purchase_date: str) -> dict:
    return {
        "id": f"tx-{number}",
        "description": "MERCADOLIVRE*MERCADOLIVRE",
        "amount": -56.99,
        "date": txn_date,
        "type": "DEBIT",
        "status": "PENDING",
        "creditCardMetadata": {
            "installmentNumber": number,
            "totalInstallments": total,
            "purchaseDate": purchase_date,
        },
    }


async def test_future_installment_at_purchase_date_moves_to_its_month():
    """Installment 5 of a 6 June purchase belongs in October, not June."""
    result = await _fetch([
        _installment(5, 10, "2026-06-06T13:26:40.000Z", "2026-06-06T13:26:40.000Z"),
    ])
    assert result[0].date == date(2026, 10, 6)
    assert result[0].installment_purchase_date == date(2026, 6, 6)


async def test_future_installment_crosses_into_the_next_year():
    result = await _fetch([
        _installment(18, 18, "2025-11-01T14:49:23.000Z", "2025-11-01T14:49:23.000Z"),
    ])
    assert result[0].date == date(2027, 4, 1)


async def test_future_installment_day_is_clamped_to_a_shorter_month():
    result = await _fetch([
        _installment(2, 3, "2026-01-31", "2026-01-31"),
    ])
    assert result[0].date == date(2026, 2, 28)


async def test_first_installment_keeps_the_purchase_date():
    result = await _fetch([
        _installment(1, 10, "2026-06-06T13:26:40.000Z", "2026-06-06T13:26:40.000Z"),
    ])
    assert result[0].date == date(2026, 6, 6)


async def test_installment_the_connector_already_dated_is_kept():
    """A date of the connector's own is left alone, even when it is not
    exactly the purchase day N-1 months on."""
    result = await _fetch([
        _installment(2, 10, "2026-07-12T03:00:00.000Z", "2026-06-06T13:26:40.000Z"),
    ])
    assert result[0].date == date(2026, 7, 12)


async def test_scheduled_installment_on_its_purchase_day_is_kept():
    """Nubank sometimes reports a scheduled installment with a purchaseDate on
    the installment's own day. Same day, different timestamp: it is already
    in its month, and moving it would push it N-1 months too far."""
    result = await _fetch([
        _installment(3, 5, "2026-11-10T03:00:00.000Z", "2026-11-10T00:00:00.001Z"),
    ])
    assert result[0].date == date(2026, 11, 10)


async def test_posted_installment_at_its_purchase_date_is_kept():
    """Itaú sends billed installments with a purchaseDate equal to their own
    charge date. A posted row is the bank's record of when it was charged."""
    installment = _installment(8, 12, "2026-07-09T03:00:00.000Z", "2026-07-09T03:00:00.000Z")
    installment["status"] = "POSTED"
    result = await _fetch([installment])
    assert result[0].date == date(2026, 7, 9)


# ---------------------------------------------------------------------------
# v2 cursor pagination (GET /v2/transactions)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "next_value,expected",
    [
        (None, None),
        ("", None),
        (
            "https://api.pluggy.ai/v2/transactions?accountId=a&after=CURSOR123",
            "CURSOR123",
        ),
        ("/v2/transactions?after=abc%3D%3D&accountId=a", "abc=="),
        # No `after` in the URL → stop (don't loop on a malformed value).
        ("https://api.pluggy.ai/v2/transactions?accountId=a", None),
    ],
)
def test_extract_after(next_value, expected):
    assert PluggyProvider._extract_after(next_value) == expected


def _txn(id_: str) -> dict:
    return {"id": id_, "description": "x", "amount": -1, "date": "2026-01-01", "type": "DEBIT"}


@pytest.mark.asyncio
async def test_get_transactions_follows_cursor_until_next_is_null():
    """Pages via the `after` cursor from `next` until it's null, hitting v2
    and forwarding createdAtFrom."""
    page1 = MagicMock(raise_for_status=MagicMock())
    page1.json = MagicMock(return_value={
        "results": [_txn("t1"), _txn("t2")],
        "next": "https://api.pluggy.ai/v2/transactions?accountId=a&after=CUR2",
    })
    page2 = MagicMock(raise_for_status=MagicMock())
    page2.json = MagicMock(return_value={"results": [_txn("t3")], "next": None})

    client = MagicMock()
    client.get = AsyncMock(side_effect=[page1, page2])
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    provider = PluggyProvider()
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="k")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        txns = await provider.get_transactions(
            {"item_id": "i"}, "acc", since=date(2026, 1, 1)
        )

    assert [t.external_id for t in txns] == ["t1", "t2", "t3"]
    assert client.get.await_count == 2
    first = client.get.await_args_list[0]
    assert first.args[0].endswith("/v2/transactions")
    assert first.kwargs["params"]["createdAtFrom"] == "2026-01-01"
    assert "after" not in first.kwargs["params"]
    assert client.get.await_args_list[1].kwargs["params"]["after"] == "CUR2"


@pytest.mark.asyncio
async def test_get_transactions_by_date_filters_on_transaction_date():
    """The pending re-read (#844) lists by `dateFrom`, never `createdAtFrom`,
    and pages like the regular listing."""
    page1 = MagicMock(raise_for_status=MagicMock())
    page1.json = MagicMock(return_value={
        "results": [_txn("t1")],
        "next": "https://api.pluggy.ai/v2/transactions?accountId=a&after=CUR2",
    })
    page2 = MagicMock(raise_for_status=MagicMock())
    page2.json = MagicMock(return_value={"results": [_txn("t2")], "next": None})

    client = MagicMock()
    client.get = AsyncMock(side_effect=[page1, page2])
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    provider = PluggyProvider()
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="k")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        txns = await provider.get_transactions_by_date(
            {"item_id": "i"}, "acc", date(2026, 3, 5)
        )

    assert [t.external_id for t in txns] == ["t1", "t2"]
    first = client.get.await_args_list[0].kwargs["params"]
    assert first == {"accountId": "acc", "dateFrom": "2026-03-05"}
    second = client.get.await_args_list[1].kwargs["params"]
    assert second == {"accountId": "acc", "dateFrom": "2026-03-05", "after": "CUR2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("second_page", [
    # The same cursor again: the listing would loop or stop early.
    {"results": [_txn("t2")],
     "next": "https://api.pluggy.ai/v2/transactions?accountId=a&after=CUR2"},
    # An empty page that still names a next one.
    {"results": [],
     "next": "https://api.pluggy.ai/v2/transactions?accountId=a&after=CUR3"},
    # A next page named without a cursor to reach it.
    {"results": [_txn("t2")],
     "next": "https://api.pluggy.ai/v2/transactions?accountId=a"},
])
async def test_get_transactions_by_date_raises_on_a_short_read(second_page):
    """A row missing from the re-read is taken as gone (#1735), so a read
    that stops before its last page fails instead of looking complete."""
    page1 = MagicMock(raise_for_status=MagicMock())
    page1.json = MagicMock(return_value={
        "results": [_txn("t1")],
        "next": "https://api.pluggy.ai/v2/transactions?accountId=a&after=CUR2",
    })
    page2 = MagicMock(raise_for_status=MagicMock())
    page2.json = MagicMock(return_value=second_page)

    client = MagicMock()
    client.get = AsyncMock(side_effect=[page1, page2])
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    provider = PluggyProvider()
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="k")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        with pytest.raises(RuntimeError):
            await provider.get_transactions_by_date(
                {"item_id": "i"}, "acc", date(2026, 3, 5)
            )


# ----- masked account number (issue #408) -----


def test_build_account_data_masks_account_number():
    """Brazil has no IBAN; Pluggy's `number` is the branch/account number."""
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "acc-1",
        "name": "Conta Corrente",
        "type": "BANK",
        "number": "1234-56789",
        "balance": 100,
        "currencyCode": "BRL",
    }
    out = _build_account_data(acc, PluggyProvider._map_account_type)
    assert out.masked_number == "6789"


def test_build_account_data_without_number_leaves_mask_none():
    from app.providers.pluggy import _build_account_data

    acc = {"id": "acc-2", "name": "Conta", "type": "BANK", "balance": 0}
    out = _build_account_data(acc, PluggyProvider._map_account_type)
    assert out.masked_number is None


def test_build_account_data_groups_consolidated_credit_line():
    from app.providers.pluggy import _build_account_data

    credit_data = {
        "disaggregatedCreditLimits": [{
            "lineName": "CREDITO_A_VISTA",
            "creditLineLimitType": "LIMITE_CREDITO_TOTAL",
            "consolidationType": "CONSOLIDADO",
            "usedAmount": 250.50,
            "customizedLimitAmount": 1000,
        }]
    }
    visa = _build_account_data(
        {"id": "visa", "name": "Visa", "type": "CREDIT", "balance": 250.50,
         "currencyCode": "BRL", "creditData": credit_data},
        PluggyProvider._map_account_type,
    )
    mastercard = _build_account_data(
        {"id": "mc", "name": "Mastercard", "type": "CREDIT", "balance": 250.50,
         "currencyCode": "BRL", "creditData": credit_data},
        PluggyProvider._map_account_type,
    )

    assert visa.shared_balance_group is not None
    assert visa.shared_balance_group == mastercard.shared_balance_group


def test_build_account_data_does_not_group_individual_credit_line():
    from app.providers.pluggy import _build_account_data

    acc = _build_account_data(
        {"id": "visa", "name": "Visa", "type": "CREDIT", "balance": 250,
         "currencyCode": "BRL", "creditData": {"disaggregatedCreditLimits": [{
             "lineName": "CREDITO_A_VISTA",
             "creditLineLimitType": "LIMITE_CREDITO_TOTAL",
             "consolidationType": "INDIVIDUAL",
             "usedAmount": 250,
             "limitAmount": 1000,
         }]}},
        PluggyProvider._map_account_type,
    )

    assert acc.shared_balance_group is None


def test_build_account_data_maps_bank_savings_subtype_to_savings():
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "acc-savings",
        "name": "Poupança",
        "type": "BANK",
        "subtype": "SAVINGS_ACCOUNT",
        "balance": 0,
        "currencyCode": "BRL",
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.type == "savings"


# ----- issue #843: auto-invested balance must not be double-counted -----
# Pluggy reports the bank's auto-withdrawal investment inside the account
# balance (bankData.automaticallyInvestedBalance) and as an investment
# holding. The mapping keeps the reported balance and exposes the invested
# portion; the sync decides whether to subtract it (see connection tests).


def _bb_account(balance, bank_data):
    return {
        "id": "acc-bb",
        "name": "Conta Corrente",
        "type": "BANK",
        "subtype": "CHECKING_ACCOUNT",
        "number": "1234-5678",
        "currencyCode": "BRL",
        "balance": balance,
        "bankData": bank_data,
    }


def test_build_account_data_exposes_fully_auto_invested_balance():
    """The reported case: the whole available balance is auto-applied to a
    short-term investment, which also appears in /investments."""
    from app.providers.pluggy import _build_account_data

    acc = _bb_account(
        5000.00,
        {
            "transferNumber": "0001/0001/12345678-9",
            "closingBalance": 5000.00,
            "automaticallyInvestedBalance": 5000.00,
        },
    )

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("5000.00")
    assert out.auto_invested_balance == Decimal("5000.00")


def test_build_account_data_exposes_partial_auto_invested_balance():
    from app.providers.pluggy import _build_account_data

    acc = _bb_account(
        1000,
        {
            "transferNumber": "0001/0001/12345678-9",
            "closingBalance": 1000,
            "automaticallyInvestedBalance": 250.50,
        },
    )

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("1000")
    assert out.auto_invested_balance == Decimal("250.50")


def test_build_account_data_ignores_auto_invested_without_positive_balance():
    """An overdraft cannot have money auto-invested; keep the balance as-is
    instead of making it more negative."""
    from app.providers.pluggy import _build_account_data

    acc = _bb_account(
        -50,
        {
            "transferNumber": "0001/0001/12345678-9",
            "closingBalance": -50,
            "automaticallyInvestedBalance": 20,
        },
    )

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("-50")
    assert out.auto_invested_balance == Decimal("0")


def test_build_account_data_caps_auto_invested_at_the_reported_balance():
    """A malformed payload (auto-invested > balance) must never produce a
    negative cash balance."""
    from app.providers.pluggy import _build_account_data

    acc = _bb_account(
        100,
        {
            "transferNumber": "0001/0001/12345678-9",
            "closingBalance": 100,
            "automaticallyInvestedBalance": 500,
        },
    )

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("100")
    assert out.auto_invested_balance == Decimal("100")


@pytest.mark.parametrize(
    "bank_data",
    [
        None,  # no bankData at all
        {},  # bankData without the field
        {"transferNumber": "0001/0001/12345678-9", "closingBalance": 100},
        {"automaticallyInvestedBalance": None},
        {"automaticallyInvestedBalance": "not-a-number"},
        {"automaticallyInvestedBalance": True},
        {"automaticallyInvestedBalance": -10},
    ],
    ids=[
        "no-bank-data",
        "empty-bank-data",
        "field-absent",
        "null-field",
        "non-numeric-field",
        "bool-field",
        "negative-field",
    ],
)
def test_build_account_data_keeps_balance_when_field_missing_or_invalid(
    bank_data,
):
    """Missing or invalid automaticallyInvestedBalance keeps the historical
    behaviour (balance as reported)."""
    from app.providers.pluggy import _build_account_data

    acc = _bb_account(100, bank_data)

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("100")
    assert out.auto_invested_balance == Decimal("0")


def test_auto_invested_balance_accepts_string_numbers():
    """Pluggy documents the field as a number, but some partners send
    strings; both must parse."""
    from app.providers.pluggy import _auto_invested_balance

    assert _auto_invested_balance({"bankData": {"automaticallyInvestedBalance": "100.00"}}) == Decimal("100.00")
    assert _auto_invested_balance({"bankData": {"automaticallyInvestedBalance": 100.00}}) == Decimal("100.00")
    assert _auto_invested_balance({}) == Decimal("0")
    assert _auto_invested_balance({"bankData": "oops"}) == Decimal("0")


# --- reserved balances (bankData.reservedBalances: Mercado Pago cofrinhos) ---


def _band(amount, currency="BRL"):
    return {"amount": amount, "currencyCode": currency}


def _reservation(identification, name, bands):
    entry = {"identification": identification, "availableAmounts": bands}
    if name is not None:
        entry["name"] = name
    return entry


def test_reserved_balances_parse_the_mercado_pago_payload():
    """A representative payload: three cofrinhos, one of them zeroed, reported
    beside the balance the provider sends."""
    from app.providers.pluggy import _build_account_data

    acc = _bb_account(
        1000.00,
        {
            "automaticallyInvestedBalance": 1000.00,
            "hasReservedBalance": True,
            "reservedBalances": [
                _reservation("emergency-fund", "Emergency fund", [_band(0)]),
                _reservation(
                    "round-up",
                    "Round-up savings",
                    [_band(2000)],
                ),
                _reservation("marketplace", "Marketplace savings", [_band(2000)]),
            ],
        },
    )

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    # The reported balance and the auto-invested portion are untouched.
    assert out.balance == Decimal("1000.00")
    assert out.auto_invested_balance == Decimal("1000.00")

    reserved = out.reserved_balances
    assert reserved is not None
    by_id = {r.external_id: r for r in reserved}
    assert set(by_id) == {"emergency-fund", "round-up", "marketplace"}
    assert by_id["emergency-fund"].amount == Decimal("0")
    assert by_id["emergency-fund"].name == "Emergency fund"
    assert by_id["round-up"].amount == Decimal("2000")
    assert by_id["round-up"].currency == "BRL"
    assert by_id["marketplace"].amount == Decimal("2000")
    # Ordered for determinism.
    assert [r.external_id for r in reserved] == sorted(by_id)


def test_reserved_balances_sum_remuneration_bands_per_currency():
    """`availableAmounts` carries one entry per remuneration band, so a
    reservation's bands are summed per currency, not treated as separate
    pockets."""
    from app.providers.pluggy import _reserved_balances

    rows = _reserved_balances(
        {
            "id": "acc-1",
            "bankData": {
                "reservedBalances": [
                    _reservation(
                        "pocket-1",
                        "Cofrinho",
                        [_band(1000.04), _band(500, "BRL"), _band(75, "USD")],
                    )
                ]
            },
        }
    )

    assert rows is not None
    assert [(r.external_id, r.currency, r.amount) for r in rows] == [
        ("pocket-1", "BRL", Decimal("1500.04")),
        ("pocket-1", "USD", Decimal("75")),
    ]


def test_reserved_balances_absent_versus_empty():
    """Absent means the provider did not report the collection (stored rows
    stay); an empty list or `hasReservedBalance: false` means none active."""
    from app.providers.pluggy import _reserved_balances

    assert _reserved_balances({"bankData": {}}) is None
    assert _reserved_balances({"bankData": {"hasReservedBalance": True}}) is None
    assert _reserved_balances({"bankData": "oops"}) is None
    assert _reserved_balances({}) is None
    assert _reserved_balances({"bankData": {"hasReservedBalance": False}}) == []
    assert _reserved_balances({"bankData": {"reservedBalances": []}}) == []
    assert (
        _reserved_balances({"bankData": {"hasReservedBalance": False, "reservedBalances": []}})
        == []
    )


def test_reserved_balances_reject_partial_collections():
    """One unreadable reservation makes the whole collection unknown."""
    from app.providers.pluggy import _reserved_balances

    rows = _reserved_balances(
        {
            "id": "acc-1",
            "bankData": {
                "reservedBalances": [
                    "not-a-dict",
                    {"name": "no identification", "availableAmounts": [_band(10)]},
                    _reservation("", "empty identification", [_band(10)]),
                    _reservation("bool", "b", [_band(True)]),
                    _reservation("nan", "n", [_band(float("nan"))]),
                    _reservation("negative", "neg", [_band(-5)]),
                    _reservation("abc", "a", [_band("abc")]),
                    _reservation("no-bands", "nb", []),
                    _reservation("good", "ok", [_band(12.5)]),
                ]
            },
        }
    )

    assert rows is None

    # Every entry unusable → None, never [] (which would delete stored rows).
    assert (
        _reserved_balances(
            {
                "id": "acc-1",
                "bankData": {
                    "reservedBalances": [
                        {"name": "no identification", "availableAmounts": [_band(10)]},
                        _reservation("abc", "a", [_band("abc")]),
                    ]
                },
            }
        )
        is None
    )


@pytest.mark.parametrize("bands", [10, True, "invalid", {"amount": 10}, None])
def test_reserved_balances_reject_non_list_bands(bands):
    from app.providers.pluggy import _build_account_data

    account = _bb_account(1000, {"reservedBalances": [
        _reservation("good", "Good", [_band(2000)]),
        _reservation("bad", "Bad", bands),
    ]})
    parsed = _build_account_data(account, PluggyProvider._map_account_type)

    assert parsed.balance == Decimal("1000")
    assert parsed.reserved_balances is None


@pytest.mark.parametrize("band", [None, {}, _band(True), _band("NaN"), _band(-1)])
def test_reserved_balances_reject_partially_readable_bands(band):
    from app.providers.pluggy import _reserved_balances

    assert _reserved_balances({"bankData": {"reservedBalances": [
        _reservation("pocket", "Pocket", [_band(2000), band]),
    ]}}) is None


@pytest.mark.parametrize(
    "pluggy_type,pluggy_subtype,expected",
    [
        ("BANK", "CHECKING_ACCOUNT", "checking"),
        ("BANK", "SAVINGS_ACCOUNT", "savings"),
        ("CREDIT", "CREDIT_CARD", "credit_card"),
        # `subtype` is documented as always present, but a payload that omits
        # it must still fall back to the `type` mapping.
        ("BANK", None, "checking"),
        ("CREDIT", None, "credit_card"),
        # Unknown values keep the historical "checking" default.
        ("SOMETHING_NEW", None, "checking"),
    ],
)
def test_map_account_type_covers_pluggy_type_subtype_pairs(
    pluggy_type, pluggy_subtype, expected
):
    """Pluggy's enums are `type` ∈ (BANK, CREDIT) and `subtype` ∈
    (CHECKING_ACCOUNT, SAVINGS_ACCOUNT, CREDIT_CARD). Pin every real pair so
    the savings branch can't swallow the others.
    """
    assert PluggyProvider._map_account_type(pluggy_type, pluggy_subtype) == expected


def test_build_account_data_without_subtype_still_maps_bank_to_checking():
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "acc-checking",
        "name": "Conta Corrente",
        "type": "BANK",
        "balance": 0,
        "currencyCode": "BRL",
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.type == "checking"


# ----- per-account institution hints for banking-group brokerage accounts
# (issue #723) -----


def _bank_account(external_id: str, compe: str) -> dict:
    return {
        "id": external_id,
        "name": "XP",
        "type": "BANK",
        "subtype": "CHECKING_ACCOUNT",
        "balance": 0,
        "currencyCode": "BRL",
        "bankData": {"transferNumber": f"{compe}/0001/00437907-0"},
    }


@pytest.mark.asyncio
async def test_annotate_institutions_resolves_colliding_checking_accounts():
    """Two BANK/CHECKING_ACCOUNT rows in the same connection with different
    COMPE codes (bank vs. its brokerage arm, e.g. XP 348/102) are ambiguous —
    both get institution_* hints resolved."""
    from app.providers.pluggy import _annotate_institutions, _build_account_data

    raw = [_bank_account("acc-bank", "348"), _bank_account("acc-broker", "102")]
    accounts = [_build_account_data(a, PluggyProvider._map_account_type) for a in raw]

    async def fake_lookup(compe):
        return {
            "348": {"name": "Banco XP S.A.", "logo_url": "https://x/348.svg"},
            "102": {"name": "XP Investimentos CCTVM S/A", "logo_url": "https://x/102.svg"},
        }[compe]

    with patch("app.providers.pluggy._lookup_bank_info", side_effect=fake_lookup):
        await _annotate_institutions(raw, accounts)

    by_id = {a.external_id: a for a in accounts}
    assert by_id["acc-bank"].institution_external_id == "348"
    assert by_id["acc-bank"].institution_name == "Banco XP S.A."
    assert by_id["acc-bank"].institution_logo_url == "https://x/348.svg"
    assert by_id["acc-broker"].institution_external_id == "102"
    assert by_id["acc-broker"].institution_name == "XP Investimentos CCTVM S/A"


@pytest.mark.asyncio
async def test_annotate_institutions_leaves_non_colliding_accounts_untouched():
    """Checking + savings at the same bank (identical COMPE code) is the
    common case — no ambiguity, no lookup call, no institution_* hint set."""
    from app.providers.pluggy import _annotate_institutions, _build_account_data

    checking = _bank_account("acc-checking", "237")
    savings = dict(checking, id="acc-savings", subtype="SAVINGS_ACCOUNT")
    raw = [checking, savings]
    accounts = [_build_account_data(a, PluggyProvider._map_account_type) for a in raw]

    with patch("app.providers.pluggy._lookup_bank_info") as fake_lookup:
        await _annotate_institutions(raw, accounts)

    fake_lookup.assert_not_called()
    assert all(a.institution_name is None for a in accounts)
    assert all(a.institution_external_id is None for a in accounts)


@pytest.mark.asyncio
async def test_lookup_bank_info_returns_cached_value_without_http_call():
    from app.providers.pluggy import _lookup_bank_info

    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(
        return_value='{"name": "Banco XP S.A.", "logo_url": "https://x/348.svg"}'
    )

    with patch("app.providers.pluggy.get_settings") as mock_settings, \
         patch("app.core.redis.get_redis", new=AsyncMock(return_value=fake_redis)), \
         patch("app.providers.pluggy.httpx.AsyncClient") as fake_client_cls:
        mock_settings.return_value.brasilapi_institution_lookup_enabled = True
        result = await _lookup_bank_info("348")

    assert result == {"name": "Banco XP S.A.", "logo_url": "https://x/348.svg"}
    fake_client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_bank_info_is_none_and_non_fatal_on_http_failure():
    """A BrasilAPI outage must never break sync — it just means no hint."""
    from app.providers.pluggy import _lookup_bank_info

    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.set = AsyncMock()

    fake_client = MagicMock()
    fake_client.get = AsyncMock(side_effect=RuntimeError("boom"))
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)

    with patch("app.providers.pluggy.get_settings") as mock_settings, \
         patch("app.core.redis.get_redis", new=AsyncMock(return_value=fake_redis)), \
         patch("app.providers.pluggy.httpx.AsyncClient", return_value=fake_client):
        mock_settings.return_value.brasilapi_institution_lookup_enabled = True
        result = await _lookup_bank_info("348")

    assert result is None


@pytest.mark.asyncio
async def test_lookup_bank_info_disabled_by_default_skips_http_call():
    """No BrasilAPI call — not even a cache read — until a deploy opts in."""
    from app.providers.pluggy import _lookup_bank_info

    with patch("app.providers.pluggy.get_settings") as mock_settings, \
         patch("app.core.redis.get_redis") as fake_get_redis, \
         patch("app.providers.pluggy.httpx.AsyncClient") as fake_client_cls:
        mock_settings.return_value.brasilapi_institution_lookup_enabled = False
        result = await _lookup_bank_info("348")

    assert result is None
    fake_get_redis.assert_not_called()
    fake_client_cls.assert_not_called()


# ---------------------------------------------------------------------------
# _build_holding_data: TOTAL_WITHDRAWAL vs. positive balance/quantity (#819)
# ---------------------------------------------------------------------------


def _investment(
    *,
    inv_id: str = "inv-1",
    status: str = "ACTIVE",
    balance=None,
    quantity=None,
    value=None,
) -> dict:
    inv = {
        "id": inv_id,
        "name": "PETR4",
        "type": "EQUITY",
        "currencyCode": "BRL",
        "status": status,
    }
    if balance is not None:
        inv["balance"] = balance
    if quantity is not None:
        inv["quantity"] = quantity
    if value is not None:
        inv["value"] = value
    return inv


def test_holding_total_withdrawal_with_positive_balance_is_not_withdrawn():
    """Contradictory payload: status says TOTAL_WITHDRAWAL but the same
    response still reports a positive balance and quantity. The position
    still holds value, so it must not be treated as sold (issue #819)."""
    from app.providers.pluggy import _build_holding_data

    holding = _build_holding_data(_investment(
        status="TOTAL_WITHDRAWAL", balance=1234.56, quantity=10, value=123.46,
    ))

    assert holding.is_withdrawn is False
    assert holding.current_value == Decimal("1234.56")
    assert holding.quantity == Decimal("10")


def test_holding_total_withdrawal_with_only_positive_quantity_is_not_withdrawn():
    """No balance in the payload, but the quantity is still positive: the
    position is not fully gone."""
    from app.providers.pluggy import _build_holding_data

    holding = _build_holding_data(_investment(
        status="TOTAL_WITHDRAWAL", quantity=10, value=123.46,
    ))

    assert holding.is_withdrawn is False
    assert holding.current_value == Decimal("0")


def test_holding_total_withdrawal_with_negative_balance_is_not_withdrawn():
    """A nonzero balance means the position is not empty, even when it is
    negative; it must not be hidden as sold."""
    from app.providers.pluggy import _build_holding_data

    holding = _build_holding_data(_investment(
        status="TOTAL_WITHDRAWAL", balance=-12.5, quantity=0,
    ))

    assert holding.is_withdrawn is False
    assert holding.current_value == Decimal("-12.5")


def test_holding_total_withdrawal_empty_position_is_withdrawn():
    """A genuinely closed position reports zero balance and zero quantity;
    that one must still be marked withdrawn."""
    from app.providers.pluggy import _build_holding_data

    holding = _build_holding_data(_investment(
        status="TOTAL_WITHDRAWAL", balance=0, quantity=0, value=0,
    ))

    assert holding.is_withdrawn is True


def test_holding_total_withdrawal_without_balance_or_quantity_is_withdrawn():
    """Some payloads omit both figures entirely; status alone is enough to
    mark the position closed."""
    from app.providers.pluggy import _build_holding_data

    holding = _build_holding_data(_investment(status="TOTAL_WITHDRAWAL"))

    assert holding.is_withdrawn is True


def test_holding_active_status_is_never_withdrawn():
    from app.providers.pluggy import _build_holding_data

    holding = _build_holding_data(_investment(
        status="ACTIVE", balance=100, quantity=1,
    ))

    assert holding.is_withdrawn is False


@pytest.mark.asyncio
async def test_holding_trades_leave_out_only_the_investment_whose_request_failed():
    page = MagicMock()
    page.raise_for_status = MagicMock()
    page.json = MagicMock(
        return_value={
            "results": [
                {"id": "t1", "type": "BUY", "tradeDate": "2026-08-01", "quantity": 10, "amount": 100}
            ],
            "totalPages": 1,
        }
    )
    failure = MagicMock()
    failure.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError(
            "Server error", request=MagicMock(), response=MagicMock(status_code=500)
        )
    )
    client = MagicMock()
    client.get = AsyncMock(side_effect=lambda url, **_: failure if "/inv-bad/" in url else page)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    holdings = [
        HoldingData(
            external_id=external_id, name=external_id, currency="BRL", current_value=Decimal("100")
        )
        for external_id in ("inv-ok", "inv-bad")
    ]

    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        trades = await PluggyProvider().get_holding_trades({"item_id": "i"}, holdings)

    assert list(trades) == ["inv-ok"]
    assert [trade.external_id for trade in trades["inv-ok"]] == ["t1"]


@pytest.mark.asyncio
async def test_holding_trades_skip_a_row_without_an_id():
    """One malformed row must not cost the investment its other trades."""
    page = MagicMock()
    page.raise_for_status = MagicMock()
    page.json = MagicMock(
        return_value={
            "results": [
                {"type": "BUY", "tradeDate": "2026-08-01", "quantity": 5, "amount": 50},
                {"id": "t1", "type": "BUY", "tradeDate": "2026-08-01", "quantity": 10, "amount": 100},
            ],
            "totalPages": 1,
        }
    )
    client = MagicMock()
    client.get = AsyncMock(return_value=page)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    holding = HoldingData(
        external_id="inv", name="inv", currency="BRL", current_value=Decimal("100")
    )

    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        trades = await PluggyProvider().get_holding_trades({"item_id": "i"}, [holding])

    assert [trade.external_id for trade in trades["inv"]] == ["t1"]


def test_holding_carries_the_provider_value_date():
    """The investment's `date` is the day its balance refers to. It is the
    only sign that a position stopped updating, so it must survive mapping."""
    from app.providers.pluggy import _build_holding_data

    frozen = _investment(balance=1000)
    frozen["date"] = "2026-03-17T00:00:00.000Z"

    assert _build_holding_data(frozen).value_date == date(2026, 3, 17)
    assert _build_holding_data(_investment(balance=1000)).value_date is None


@pytest.mark.parametrize(
    ("amount", "gross"),
    [
        (999999999.99, Decimal("999999999.99")),
        ("999999999.9999995", None),  # rounds to 1e9 in Numeric(15, 6)
        (1000000000, None),
        (-1500000000.5, None),
    ],
)
def test_holding_leaves_out_a_gross_value_the_column_cannot_hold(amount, gross):
    """`gross_amount` is Numeric(15, 6); a larger gross would fail the sync's flush."""
    holding = _build_holding_data(
        {"id": "inv", "name": "Fund", "balance": 10, "amount": amount, "status": "ACTIVE"}
    )
    assert holding.gross_value == gross
    assert holding.current_value == Decimal("10")


async def _holding_trades_for(payload) -> dict:
    page = MagicMock()
    page.raise_for_status = MagicMock()
    page.json = MagicMock(return_value=payload)
    client = MagicMock()
    client.get = AsyncMock(return_value=page)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    holding = HoldingData(
        external_id="inv", name="inv", currency="BRL", current_value=Decimal("100")
    )
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        return await PluggyProvider().get_holding_trades({"item_id": "i"}, [holding])


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"totalPages": 1}, {"results": None}, {"results": {}}])
async def test_holding_trades_without_a_result_list_leave_the_investment_out(payload):
    """A malformed page is not an empty history: that would be recorded as
    `no_history` and not asked for again until the position moves."""
    assert await _holding_trades_for(payload) == {}


@pytest.mark.asyncio
async def test_holding_trades_with_an_empty_result_list_are_an_empty_history():
    assert await _holding_trades_for({"results": [], "totalPages": 1}) == {"inv": []}


# ---------------------------------------------------------------------------
# Credit card unpublished zero balance detection (issue #1254)
# ---------------------------------------------------------------------------


def test_build_account_data_marks_santander_zero_cc_balance_unpublished():
    """Santander Open Finance sends balance=0 with null creditLimit and
    availableCreditLimit; mark balance_published=False so sync derives the
    open-cycle amount instead of hiding real debt."""
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "cc-santander",
        "name": "Santander Visa Gold",
        "type": "CREDIT",
        "subtype": "CREDIT_CARD",
        "currencyCode": "BRL",
        "balance": 0,
        "creditData": {
            "creditLimit": None,
            "availableCreditLimit": None,
            "balanceCloseDate": None,
            "balanceDueDate": "2026-10-12",
            "minimumPayment": 160.0,
            "status": "ACTIVE",
            "brand": "VISA",
            "level": "GOLD",
        },
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.type == "credit_card"
    assert out.balance == Decimal("0")
    assert out.balance_published is False
    assert out.minimum_payment == Decimal("160.0")
    assert out.payment_due_day == 12
    assert out.statement_close_day is None


def test_build_account_data_marks_null_cc_balance_unpublished():
    """Explicit null balance on a credit card defaults to 0 and is unpublished."""
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "cc-null",
        "name": "Null Balance Card",
        "type": "CREDIT",
        "subtype": "CREDIT_CARD",
        "currencyCode": "BRL",
        "balance": None,
        "creditData": {},
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("0")
    assert out.balance_published is False


def test_build_account_data_confirms_zero_cc_balance_when_full_limit_available():
    """Normal cards that publish creditLimit and availableCreditLimit confirm
    zero debt when availableCreditLimit >= creditLimit > 0."""
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "cc-paid",
        "name": "Nubank",
        "type": "CREDIT",
        "subtype": "CREDIT_CARD",
        "currencyCode": "BRL",
        "balance": 0,
        "creditData": {
            "creditLimit": 5000,
            "availableCreditLimit": 5000,
            "balanceCloseDate": "2026-10-05",
            "balanceDueDate": "2026-10-12",
        },
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("0")
    assert out.balance_published is True


@pytest.mark.parametrize(
    "credit_data",
    [
        {"creditLimit": 5000, "availableCreditLimit": 3800},
        {"creditLimit": 0, "availableCreditLimit": 0},
        {"creditLimit": 5000, "availableCreditLimit": None},
        None,
    ],
    ids=["partial-limit", "placeholder-zeros", "missing-available", "no-credit-data"],
)
def test_build_account_data_leaves_unconfirmed_zero_cc_balance_unpublished(credit_data):
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "cc-unconfirmed",
        "name": "Card",
        "type": "CREDIT",
        "subtype": "CREDIT_CARD",
        "currencyCode": "BRL",
        "balance": 0,
        "creditData": credit_data,
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("0")
    assert out.balance_published is False


@pytest.mark.parametrize("reported", [1200.50, -50.00])
def test_build_account_data_marks_nonzero_cc_balance_published(reported):
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "cc-nonzero",
        "name": "Mercado Pago",
        "type": "CREDIT",
        "subtype": "CREDIT_CARD",
        "currencyCode": "BRL",
        "balance": reported,
        "creditData": {"creditLimit": None, "availableCreditLimit": None},
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal(str(reported))
    assert out.balance_published is True


def test_build_account_data_keeps_checking_zero_balance_published():
    from app.providers.pluggy import _build_account_data

    acc = {
        "id": "chk-zero",
        "name": "Conta Corrente",
        "type": "BANK",
        "subtype": "CHECKING_ACCOUNT",
        "currencyCode": "BRL",
        "balance": 0,
    }

    out = _build_account_data(acc, PluggyProvider._map_account_type)

    assert out.balance == Decimal("0")
    assert out.balance_published is True


# ---------------------------------------------------------------------------
# Pluggy's generic "Transfers" category: own account or someone else's
# ---------------------------------------------------------------------------


def _transfer_txn(
    category: str,
    payer_doc: object,
    receiver_doc: object,
    *,
    type_: str = "CREDIT",
) -> dict:
    def party(value: object) -> dict:
        return {"documentNumber": {"type": "CPF", "value": value}} if value else {}

    return {
        "id": "t1",
        "description": "Transferência Recebida|ALGUEM",
        "amount": 50 if type_ == "CREDIT" else -50,
        "date": "2026-12-04",
        "type": type_,
        "category": category,
        "paymentData": {"payer": party(payer_doc), "receiver": party(receiver_doc)},
    }


@pytest.mark.parametrize(
    "category,payer,receiver,type_,expected",
    [
        # Salary or a Pix from another person: not a transfer between own accounts.
        ("Transfers", "11.222.333/0001-81", "111.444.777-35", "CREDIT", "Third party transfers"),
        ("Transfers", "111.444.777-35", "529.982.247-25", "DEBIT", "Third party transfers"),
        ("Transfer - PIX", "390.533.447-05", "111.444.777-35", "CREDIT", "Third party transfers"),
        # Same document on both sides: money moving between the person's own accounts.
        ("Transfers", "111.444.777-35", "11144477735", "CREDIT", "Same person transfer"),
        # Masked or missing document: nothing to compare, the bank's word stands.
        ("Transfers", "***.444.777-**", "111.444.777-35", "CREDIT", "Transfers"),
        ("Transfers", None, "111.444.777-35", "CREDIT", "Transfers"),
        # Not a CPF or CNPJ: placeholders must not read as "the same person".
        ("Transfers", "n/a", "-", "CREDIT", "Transfers"),
        ("Transfers", "111.444", "111.444.777-35", "CREDIT", "Transfers"),
        ("Transfers", "111.444.777-355", "111.444.777-35", "CREDIT", "Transfers"),
        ("Transfers", "111.444.777-3*", "111.444.777-35", "CREDIT", "Transfers"),
        # Valid only once the extra characters are stripped: still not a document.
        ("Transfers", "111.444.777-35x", "529.982.247-25", "CREDIT", "Transfers"),
        ("Transfers", "111 444 777 35", "529.982.247-25", "CREDIT", "Transfers"),
        ("Transfers", "\u0661\u0661\u0661\u0664\u0664\u0664\u0667\u0667\u0667\u0663\u0665", "529.982.247-25", "CREDIT", "Transfers"),
        # Whitespace around a well-formed document is only padding.
        ("Transfers", " 111.444.777-35 ", "11144477735", "CREDIT", "Same person transfer"),
        # A TED Pluggy files as "Wire transfers" follows the same documents.
        ("Wire transfers", "11.222.333/0001-81", "111.444.777-35", "CREDIT", "Third party transfers"),
        # Other categories are left alone even when the documents differ.
        ("Telecommunications", "111.444.777-35", "45.997.418/0001-53", "DEBIT", "Telecommunications"),
        ("Same person transfer", "111.444.777-35", "111.444.777-35", "CREDIT", "Same person transfer"),
    ],
)
def test_generic_transfer_category_follows_the_documents(
    category, payer, receiver, type_, expected
):
    txn = _transfer_txn(category, payer, receiver, type_=type_)
    parsed = PluggyProvider._parse_transaction(txn, "auto")
    assert parsed.pluggy_category == expected
    # The raw payload keeps what the bank sent.
    assert parsed.raw_data is not None
    assert parsed.raw_data["category"] == category


@pytest.mark.parametrize(
    "payment_data",
    [
        None,
        "not an object",
        {"payer": "111.444.777-35", "receiver": {"documentNumber": {"value": "529.982.247-25"}}},
        {"payer": {"documentNumber": "11144477735"}, "receiver": None},
        {"payer": {"documentNumber": {"value": 4181084124}}, "receiver": {}},
    ],
)
def test_generic_transfer_with_malformed_payment_data_keeps_the_bank_category(
    payment_data,
):
    """A payload Pluggy got wrong never breaks the parse; the bank's word stands."""
    txn = _transfer_txn("Transfers", None, None)
    txn["paymentData"] = payment_data
    assert PluggyProvider._parse_transaction(txn, "auto").pluggy_category == "Transfers"


@pytest.mark.parametrize("category", [5, {"id": "05000000"}, ["Transfers"]])
def test_non_string_category_is_dropped(category):
    """A category that is not text never reaches the category lookup."""
    txn = _transfer_txn("Transfers", "111.444.777-35", "529.982.247-25")
    txn["category"] = category
    assert PluggyProvider._parse_transaction(txn, "auto").pluggy_category is None


@pytest.mark.asyncio
async def test_connect_token_carries_the_app_return_address_in_options():
    """Pluggy reads oauthRedirectUri only inside `options`, like clientUserId."""
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value={"accessToken": "tok"})
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    with patch.object(
        PluggyProvider, "_ensure_api_key", new=AsyncMock(return_value="fake-key")
    ), patch("app.providers.pluggy.httpx.AsyncClient", return_value=client):
        token = await PluggyProvider().create_connect_token(
            "user-1", oauth_redirect_uri="com.usesecuro.securoapp://pluggy-oauth"
        )
        await PluggyProvider().create_connect_token("user-1")
    assert token.access_token == "tok"
    with_app, from_web = (call.kwargs["json"] for call in client.post.await_args_list)
    assert with_app == {
        "options": {"clientUserId": "user-1", "oauthRedirectUri": "com.usesecuro.securoapp://pluggy-oauth"}
    }
    assert from_web == {"options": {"clientUserId": "user-1"}}
