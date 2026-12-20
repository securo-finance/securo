"""The data a provider plugin returns from `sync` (contract 1)."""
from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from app.plugins import contract
from app.plugins.contract import PayloadError, parse_payload
from app.providers.base import ReservedBalanceData

ALL = ["accounts", "transactions", "bills", "holdings", "trades"]

PAYLOAD: dict[str, Any] = {
    "contract": 1,
    "accounts": [
        {
            "external_id": "A1:USD",
            "name": "Broker Cash (USD)",
            "type": "investment",
            "balance": "1234.56",
            "currency": "USD",
            "transactions": [
                {"external_id": "t1", "description": "Dividend", "amount": "12.34", "date": "2026-11-14",
                 "type": "credit", "provider_category": "Dividends"},
                {"external_id": "t2", "description": "Fee", "amount": "1", "date": "2026-11-15",
                 "type": "debit", "status": "pending"},
            ],
            "bills": None,
        }
    ],
    "holdings": [
        {
            "external_id": "A1:STK:1", "name": "Example ETF", "currency": "USD", "current_value": "1000.00",
            "quantity": "10", "ticker": "EXMP", "isin": "US0000000001",
            "trades": [
                {"external_id": "trade:1", "kind": "buy", "date": "2026-11-10", "quantity": "10",
                 "price": "98.5", "fee": "1"},
            ],
        }
    ],
}


def _payload(change=None) -> dict[str, Any]:
    data = copy.deepcopy(PAYLOAD)
    if change:
        change(data)
    return data


def test_a_payload_becomes_the_provider_dataclasses():
    payload = parse_payload(_payload(), ALL)
    assert payload is not None and payload.accounts and payload.holdings
    account = payload.accounts[0]
    assert account.transactions and payload.holdings[0].trades
    data = account.to_data()
    assert (data.external_id, data.type, data.balance, data.currency) == ("A1:USD", "investment", Decimal("1234.56"), "USD")
    first, second = (t.to_data() for t in account.transactions)
    assert first.pluggy_category == "Dividends" and first.status == "posted" and first.date == date(2026, 11, 14)
    assert second.status == "pending" and second.amount == Decimal("1")
    holding = payload.holdings[0].to_data()
    assert holding.quantity == Decimal("10") and holding.ticker == "EXMP" and holding.asset_type is None
    assert payload.holdings[0].trades[0].price == Decimal("98.5")
    assert payload.kinds() == {"accounts", "transactions", "holdings", "trades"}


def test_a_transaction_card_ending_reaches_the_provider_data():
    payload = parse_payload(
        _payload(lambda d: d["accounts"][0]["transactions"][0].update(card_masked_number="4242")), ALL
    )
    assert payload is not None and payload.accounts and payload.accounts[0].transactions
    first, second = (t.to_data() for t in payload.accounts[0].transactions)
    assert first.card_masked_number == "4242" and second.card_masked_number is None


def test_what_the_bank_says_a_card_credit_is_reaches_the_provider_data():
    payload = parse_payload(
        _payload(lambda d: d["accounts"][0]["transactions"][0].update(card_credit_kind="refund")), ALL
    )
    assert payload is not None and payload.accounts and payload.accounts[0].transactions
    first, second = (t.to_data() for t in payload.accounts[0].transactions)
    assert first.card_credit_kind == "refund" and second.card_credit_kind is None


def test_reserved_balances_become_provider_data():
    balances = [
        {"external_id": "emergency-fund", "name": "Emergency fund", "currency": "BRL", "amount": "2000"},
        {"external_id": "emergency-fund", "name": None, "currency": "USD", "amount": "0"},
    ]
    payload = parse_payload(_payload(lambda d: d["accounts"][0].update(reserved_balances=balances)), ALL)
    assert payload is not None and payload.accounts
    data = payload.accounts[0].to_data()
    assert data.reserved_balances == [
        ReservedBalanceData(
            external_id="emergency-fund", name="Emergency fund", currency="BRL", amount=Decimal("2000")
        ),
        ReservedBalanceData(external_id="emergency-fund", name=None, currency="USD", amount=Decimal("0")),
    ]


def test_reserved_balances_unreported_and_empty_are_different():
    omitted = parse_payload(_payload(), ALL)
    assert omitted is not None and omitted.accounts
    assert omitted.accounts[0].to_data().reserved_balances is None

    empty = parse_payload(_payload(lambda d: d["accounts"][0].update(reserved_balances=[])), ALL)
    assert empty is not None and empty.accounts
    assert empty.accounts[0].to_data().reserved_balances == []


def test_a_bill_keeps_its_raw_data_but_not_what_only_a_native_provider_may_say():
    bill = {"external_id": "b1", "due_date": "2026-12-10", "total_amount": "150", "currency": "USD",
            "raw_data": {"cycle": "2026-11", "financeCharges": [{"id": "c1", "amount": 9e99}]}}
    payload = parse_payload(_payload(lambda d: d["accounts"][0].update(bills=[bill])), ALL)
    assert payload is not None and payload.accounts and payload.accounts[0].bills
    # The pipeline writes transactions from a native bill's finance charges;
    # a plugin's transactions come from `transactions` only.
    assert payload.accounts[0].bills[0].to_data().raw_data == {"cycle": "2026-11"}


def test_a_transaction_keeps_its_raw_data_but_not_securo_keys():
    raw_data = {
        "bank_ref": "tx-42",
        "my_securo_id": "keep-me",
        "securo_sync_payee": "spoofed",
        "securo_user_edited": True,
        "securo_synced": {"payee": "spoofed"},
        "securo_future_flag": True,
    }
    payload = parse_payload(
        _payload(lambda d: d["accounts"][0]["transactions"][0].update(raw_data=raw_data)), ALL
    )
    assert payload is not None and payload.accounts and payload.accounts[0].transactions
    stored = payload.accounts[0].transactions[0].to_data().raw_data
    assert stored is not None
    assert stored["bank_ref"] == "tx-42"
    assert stored["my_securo_id"] == "keep-me"
    assert [k for k in stored if k.startswith("securo_")] == ["securo_synced"]
    assert stored["securo_synced"] == {"amount": "12.34", "type": "credit", "payee": None, "notes": None}


def test_no_data_means_nothing_was_fetched():
    assert parse_payload(None, ALL) is None


def test_null_lists_are_not_fetched_and_empty_lists_are():
    payload = parse_payload({"contract": 1, "accounts": [], "holdings": None}, ALL)
    assert payload is not None and payload.accounts == [] and payload.holdings is None
    assert payload.kinds() == {"accounts"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d.update(contract=2), "contract 2"),
        (lambda d: d.update(extra=1), "extra"),
        (lambda d: d["accounts"][0].update(type="brokerage"), "type"),
        (lambda d: d["accounts"][0].update(balance=1.1), "floats"),
        (lambda d: d["accounts"][0].update(currency="usd"), "currency"),
        (lambda d: d["accounts"][0].update(masked_number="12345678"), "masked_number"),
        (lambda d: d["accounts"][0]["transactions"][0].update(card_masked_number="12345678"), "card_masked_number"),
        (lambda d: d["accounts"][0]["transactions"][0].update(card_masked_number="42"), "card_masked_number"),
        (lambda d: d["accounts"][0]["transactions"][0].update(card_masked_number="12 4"), "card_masked_number"),
        (lambda d: d["accounts"][0]["transactions"][0].update(card_credit_kind="chargeback"), "card_credit_kind"),
        (lambda d: d["accounts"][0]["transactions"][0].update(amount="-1"), "amount"),
        (lambda d: d["accounts"][0]["transactions"][0].update(type="transfer"), "type"),
        (lambda d: d["accounts"][0]["transactions"][1].update(external_id="t1"), "unique"),
        (lambda d: d["accounts"].append(copy.deepcopy(d["accounts"][0])), "unique"),
        (lambda d: d["accounts"][0].update(reserved_balances=[
            {"external_id": "pocket", "currency": "BRL", "amount": "1"},
            {"external_id": "pocket", "currency": "BRL", "amount": "2"},
        ]), "unique"),
        (lambda d: d["accounts"][0].update(reserved_balances=[
            {"external_id": "pocket", "currency": "BRL", "amount": 1.5},
        ]), "floats"),
        (lambda d: d["accounts"][0].update(reserved_balances=[
            {"external_id": "pocket", "currency": "BRL", "amount": "-1"},
        ]), "amount"),
        (lambda d: d["accounts"][0].update(reserved_balances=[
            {"external_id": "pocket", "currency": "brl", "amount": "1"},
        ]), "currency"),
        (lambda d: d["accounts"][0].update(reserved_balances=[
            {"external_id": "pocket", "currency": "BRL", "balance": "1"},
        ]), "not permitted"),
        (lambda d: d["holdings"][0]["trades"][0].update(quantity="0"), "quantity"),
        (lambda d: d["holdings"][0]["trades"][0].update(kind="short"), "kind"),
        (lambda d: d["holdings"][0]["trades"].append(dict(d["holdings"][0]["trades"][0])), "unique"),
        (lambda d: d["accounts"][0].update(institution_logo_url="http://example.com/x.png"), "institution_logo_url"),
        (lambda d: d["holdings"][0].update(type="real_estate"), "type"),
        (lambda d: d["holdings"][0].update(quantity="1000000000"), "quantity"),
        (lambda d: d["accounts"][0].update(balance="10000000000000"), "balance"),
        (lambda d: d["holdings"][0].update(ticker="X" * 33), "ticker"),
        (lambda d: d["holdings"][0]["trades"][0].update(price="1000000000000"), "price"),
        # Fits as sent, but rounds up past the column once stored with six (or two) decimals.
        (lambda d: d["holdings"][0].update(current_value="9999999999999.9999999"), "current_value"),
        (lambda d: d["accounts"][0].update(balance="9999999999999.995"), "balance"),
        (lambda d: d["holdings"][0]["trades"][0].update(price="999999999999.9999995"), "price"),
    ],
    ids=["contract", "unknown-field", "account-type", "float", "currency", "full-number", "full-card-number", "short-card-number", "spaced-card-number", "card-credit-kind",
         "negative-amount",
         "transaction-type", "duplicate-transaction", "duplicate-account", "duplicate-reserved-balance",
         "reserved-amount-as-float", "negative-reserved-amount", "reserved-currency", "reserved-unknown-field",
         "zero-quantity", "trade-kind",
         "duplicate-trade", "insecure-logo", "holding-type", "units-too-large", "money-too-large",
         "ticker-too-long", "trade-price-too-large", "value-rounds-past-the-column",
         "money-rounds-past-the-column", "trade-price-rounds-past-the-column"],
)
def test_malformed_data_is_refused(change, message):
    with pytest.raises(PayloadError, match=message):
        parse_payload(_payload(change), ALL)


def test_quantities_keep_the_eight_decimals_their_columns_store():
    def change(d):
        d["holdings"][0].update(quantity="999999999.99999999")
        d["holdings"][0]["trades"][0].update(quantity="0.00000001")

    payload = parse_payload(_payload(change), ALL)
    assert payload is not None and payload.holdings is not None
    holding = payload.holdings[0]
    assert holding.quantity == Decimal("999999999.99999999")
    assert (holding.trades or [])[0].quantity == Decimal("0.00000001")


def test_a_holding_worth_a_billion_or_more_is_accepted():
    value = "9999999999999.999999"
    payload = parse_payload(_payload(lambda d: d["holdings"][0].update(current_value=value)), ALL)
    assert payload is not None and payload.holdings is not None
    assert payload.holdings[0].current_value == Decimal(value)


def test_errors_never_carry_the_values_sent():
    secret = "ACCOUNT-U1234567"
    with pytest.raises(PayloadError) as caught:
        parse_payload(_payload(lambda d: d["accounts"][0].update(type=secret)), ALL)
    assert secret not in str(caught.value)


def test_kinds_the_integration_does_not_provide_are_refused():
    with pytest.raises(PayloadError, match="holdings, trades"):
        parse_payload(_payload(), ["accounts", "transactions"])
    only_accounts = _payload(lambda d: (d.pop("holdings"), d["accounts"][0].update(transactions=None)))
    assert parse_payload(only_accounts, ["accounts"]) is not None


def test_replies_over_the_caps_are_refused(monkeypatch):
    monkeypatch.setattr(contract, "MAX_TRANSACTIONS", 1)
    with pytest.raises(PayloadError, match="2 transactions in one reply"):
        parse_payload(_payload(), ALL)


def test_the_reserved_balance_cap_counts_the_reply_and_says_it_cannot_be_split():
    """The cap is the reply's total, and its message must not send the author to
    a next sync: a reported list is the account's whole set, so what is left out
    of it is deleted."""

    def spread(data):
        first = data["accounts"][0]
        first["reserved_balances"] = [
            {"external_id": f"first-{i}", "currency": "BRL", "amount": "1.00"} for i in range(1_000)
        ]
        second = copy.deepcopy(first)
        second["external_id"] = "A2"
        second["reserved_balances"] = [
            {"external_id": f"second-{i}", "currency": "BRL", "amount": "1.00"} for i in range(1_001)
        ]
        data["accounts"].append(second)

    with pytest.raises(PayloadError, match="2001 reserved_balances in one reply") as caught:
        parse_payload(_payload(spread), ALL)
    message = str(caught.value)
    assert "the most is 2000, and a reply over that is refused whole" in message
    assert "whole set" in message and "can't be split across syncs" in message
    assert "next sync" not in message


def test_data_must_be_an_object():
    with pytest.raises(PayloadError, match="object"):
        parse_payload(["accounts"], ALL)


def test_incremental_sync_replacement_removals_and_loan_terms_parse_cleanly():
    data = {
        "contract": 1,
        "accounts": [
            {
                "external_id": "chk-1",
                "name": "Checking",
                "type": "checking",
                "balance": "500.00",
                "currency": "USD",
                "incremental": True,
                "transactions": [
                    {
                        "external_id": "tx-posted",
                        "replaces_external_id": "tx-pending",
                        "description": "Restaurant",
                        "amount": "24.00",
                        "date": "2026-11-18",
                        "type": "debit",
                        "status": "posted",
                        "card_masked_number": "4242",
                    }
                ],
                "removed_transaction_ids": ["tx-cancelled-hold"],
            },
            {
                "external_id": "loan-1",
                "name": "Nelnet Student Loan",
                "type": "loan",
                "balance": "18500.00",
                "currency": "USD",
                "payment_due_day": 15,
                "minimum_payment": "210.50",
                "loan_kind": "student",
                "loan_original_amount": "25000.00",
                "loan_interest_rate": "5.25",
                "loan_rate_period": "yearly_nominal",
                "loan_term_months": 120,
                "loan_first_payment_date": "2022-09-01",
                "loan_amortization": "price",
                "incremental": True,
                "transactions": [],
            },
            {
                "external_id": "cc-1",
                "name": "Card",
                "type": "credit_card",
                "balance": "100.00",
                "credit_limit": "1000.00",
                "available_credit": "900.00",
                "currency": "USD",
                "transactions": [],
            },
        ],
    }
    payload = parse_payload(data, ["accounts", "transactions"])
    assert payload is not None and payload.accounts is not None
    chk, loan, cc = payload.accounts
    assert chk.incremental is True
    assert chk.removed_transaction_ids == ["tx-cancelled-hold"]
    assert chk.transactions is not None
    tx_data = chk.transactions[0].to_data()
    assert tx_data.replaces_external_id == "tx-pending"
    assert tx_data.card_masked_number == "4242"

    loan_data = loan.to_data()
    assert loan_data.loan_kind == "student"
    assert loan_data.loan_original_amount == Decimal("25000.00")
    assert loan_data.loan_interest_rate == Decimal("5.25")
    assert loan_data.loan_rate_period == "yearly_nominal"
    assert loan_data.loan_term_months == 120
    assert loan_data.loan_first_payment_date == date(2022, 9, 1)
    assert loan_data.loan_amortization == "price"
    assert loan_data.payment_due_day == 15
    assert loan_data.minimum_payment == Decimal("210.50")

    assert cc.to_data().available_credit == Decimal("900.00")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda d: d["accounts"][0]["transactions"][1].update(replaces_external_id="tx-old"),
            "posted transactions",
        ),
        (
            lambda d: d["accounts"][0]["transactions"][0].update(replaces_external_id="t1"),
            "cannot equal external_id",
        ),
        (
            lambda d: d["accounts"][0].update(transactions=None, removed_transaction_ids=["old-1"]),
            "requires transactions to be a list",
        ),
        (
            lambda d: d["accounts"][0].update(removed_transaction_ids=["old-1", "old-1"]),
            "unique",
        ),
        (
            lambda d: d["accounts"][0].update(removed_transaction_ids=["t1"]),
            "overlap",
        ),
        (
            lambda d: d["accounts"][0].update(loan_kind="payday"),
            "loan_kind",
        ),
        (
            lambda d: d["accounts"][0].update(loan_original_amount="0"),
            "loan_original_amount",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate=5.25),
            "floats",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate="101"),
            "loan_interest_rate",
        ),
        (
            lambda d: d["accounts"][0].update(loan_term_months=601),
            "loan_term_months",
        ),
        (
            lambda d: d["accounts"][0]["transactions"][0].update(external_id="   "),
            "blank",
        ),
        (
            lambda d: d["accounts"][0]["transactions"][0].update(replaces_external_id="   "),
            "blank",
        ),
        (
            lambda d: d["accounts"][0].update(removed_transaction_ids=["   "]),
            "blank",
        ),
        (
            lambda d: d["accounts"][0].update(incremental=True, transactions=None),
            "incremental requires transactions to be a list",
        ),
        (
            lambda d: d["accounts"][0]["transactions"].extend([
                {
                    "external_id": "p1",
                    "replaces_external_id": "hold-dup",
                    "description": "Charge 1",
                    "amount": "10.00",
                    "date": "2026-11-16",
                    "type": "debit",
                    "status": "posted",
                },
                {
                    "external_id": "p2",
                    "replaces_external_id": "hold-dup",
                    "description": "Charge 2",
                    "amount": "12.00",
                    "date": "2026-11-16",
                    "type": "debit",
                    "status": "posted",
                },
            ]),
            "replaces_external_id must be unique",
        ),
        (
            lambda d: d["accounts"][0]["transactions"].append({
                "external_id": "p-bad",
                "replaces_external_id": "t1",
                "description": "Refers to posted tx",
                "amount": "12.34",
                "date": "2026-11-16",
                "type": "credit",
                "status": "posted",
            }),
            "cannot reference a posted transaction",
        ),
        (
            lambda d: d["accounts"][0].update(loan_original_amount="0.001"),
            "0.01",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate="-0.01"),
            "loan_interest_rate",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate="NaN"),
            "loan_interest_rate",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate="Infinity"),
            "loan_interest_rate",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate="5.1234567"),
            "loan_interest_rate",
        ),
        (
            lambda d: d["accounts"][0].update(loan_interest_rate=True),
            "booleans",
        ),
        (
            lambda d: d["accounts"][0].update(loan_term_months=True),
            "boolean",
        ),
        (
            lambda d: d["accounts"][0].update(payment_due_day=True),
            "boolean",
        ),
        (
            lambda d: d["accounts"][0].update(minimum_payment=True),
            "booleans",
        ),
        (
            lambda d: d.update(contract=True),
            "boolean",
        ),
    ],
    ids=[
        "replace-on-pending",
        "self-replace",
        "removed-without-transactions-list",
        "duplicate-removed",
        "removed-overlaps-transactions",
        "bad-loan-kind",
        "zero-loan-original-amount",
        "float-loan-rate",
        "loan-rate-over-100",
        "loan-term-over-600",
        "blank-external-id",
        "blank-replaces-external-id",
        "blank-removed-id",
        "incremental-without-transactions",
        "duplicate-replaces-external-id",
        "replace-references-posted-in-batch",
        "subcent-loan-original-amount",
        "negative-loan-rate",
        "nan-loan-rate",
        "inf-loan-rate",
        "excess-precision-loan-rate",
        "bool-loan-rate",
        "bool-loan-term",
        "bool-payment-due-day",
        "bool-minimum-payment",
        "bool-contract",
    ],
)
def test_invalid_incremental_and_loan_fields_are_refused(change, message):
    with pytest.raises(PayloadError, match=message):
        parse_payload(_payload(change), ALL)


def test_blank_masked_numbers_normalize_to_none_and_zero_loan_rate_is_valid():
    payload = parse_payload(
        _payload(
            lambda d: (
                d["accounts"][0].update(
                    masked_number="   ",
                    loan_interest_rate="0",
                    removed_transaction_ids=["pending-old"],
                ),
                d["accounts"][0]["transactions"][0].update(
                    card_masked_number="  ",
                    replaces_external_id="pending-old",
                ),
            )
        ),
        ALL,
    )
    assert payload is not None and payload.accounts and payload.accounts[0].transactions
    assert payload.accounts[0].masked_number is None
    assert payload.accounts[0].loan_interest_rate == Decimal("0")
    assert payload.accounts[0].transactions[0].card_masked_number is None
    assert payload.accounts[0].transactions[0].replaces_external_id == "pending-old"


def test_removed_transaction_ids_require_transactions_in_provides_and_respect_cap(monkeypatch):
    with pytest.raises(PayloadError, match="transactions"):
        parse_payload(
            {
                "contract": 1,
                "accounts": [
                    {
                        "external_id": "a1",
                        "name": "Checking",
                        "type": "checking",
                        "balance": "10.00",
                        "currency": "USD",
                        "transactions": [],
                        "removed_transaction_ids": ["old-1"],
                    }
                ],
            },
            ["accounts"],
        )
    monkeypatch.setattr(contract, "MAX_REMOVED_TRANSACTIONS", 1)
    with pytest.raises(PayloadError, match="2 removed_transactions in one reply"):
        parse_payload(
            _payload(lambda d: d["accounts"][0].update(removed_transaction_ids=["r1", "r2"])),
            ALL,
        )
