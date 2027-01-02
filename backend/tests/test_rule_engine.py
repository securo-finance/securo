# backend/tests/test_rule_engine.py
import uuid
from decimal import Decimal
from datetime import date


import pytest

from app.models import Transaction
from app.services.rule_engine import NOTES_MAX_LENGTH, apply_rule_actions, evaluate_conditions, merge_notes


def make_tx(**kwargs) -> Transaction:
    defaults = dict(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        payee_id=uuid.uuid4(),
        category_id=None,
        description="UBER TRIP",
        amount=Decimal("25.50"),
        currency="BRL",
        date=date(2026, 2, 10),
        type="debit",
        source="manual",
        notes=None,
    )
    defaults.update(kwargs)
    return Transaction(**defaults)


# --- evaluate_conditions tests ---


def test_contains_match():
    conditions = [{"field": "description", "op": "contains", "value": "UBER"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is True


def test_contains_case_insensitive():
    conditions = [{"field": "description", "op": "contains", "value": "uber"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is True


def test_not_contains():
    conditions = [{"field": "description", "op": "not_contains", "value": "IFOOD"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is True


def test_starts_with():
    conditions = [{"field": "description", "op": "starts_with", "value": "UBER"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is True


def test_ends_with():
    conditions = [{"field": "description", "op": "ends_with", "value": "TRIP"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is True


def test_equals():
    conditions = [{"field": "type", "op": "equals", "value": "debit"}]
    tx = make_tx(type="debit")
    assert evaluate_conditions("and", conditions, tx) is True


def test_equals_no_match():
    conditions = [{"field": "type", "op": "equals", "value": "credit"}]
    tx = make_tx(type="debit")
    assert evaluate_conditions("and", conditions, tx) is False


def test_regex():
    conditions = [{"field": "description", "op": "regex", "value": "PIX.*RECEBIDO"}]
    tx = make_tx(description="PIX RECEBIDO JOAO")
    assert evaluate_conditions("and", conditions, tx) is True


def test_regex_whitespace_class():
    conditions = [{"field": "description", "op": "regex", "value": r"PIX\s+RECEBIDO"}]
    tx = make_tx(description="PIX RECEBIDO JOAO")
    assert evaluate_conditions("and", conditions, tx) is True


def test_regex_digit_class():
    conditions = [{"field": "description", "op": "regex", "value": r"NOTA \d+"}]
    tx = make_tx(description="OPERACOES EM BOLSA NOTA 123884393")
    assert evaluate_conditions("and", conditions, tx) is True


def test_regex_word_boundary():
    conditions = [{"field": "description", "op": "regex", "value": r"\bCDB\b"}]
    tx = make_tx(description="VENCIMENTO CDB BANCO MASTER")
    assert evaluate_conditions("and", conditions, tx) is True


def test_regex_word_boundary_no_match():
    conditions = [{"field": "description", "op": "regex", "value": r"\bCDB\b"}]
    tx = make_tx(description="COMPRA CDB321LQ8I6 RESGATE")
    assert evaluate_conditions("and", conditions, tx) is False


def test_regex_negative_lookahead_with_whitespace():
    conditions = [
        {"field": "description", "op": "regex", "value": r"RESGATE(?!\s+PONTOS)"}
    ]
    assert evaluate_conditions("and", conditions, make_tx(description="RESGATE RDB")) is True
    assert evaluate_conditions("and", conditions, make_tx(description="RESGATE PONTOS")) is False


def test_regex_inline_flag_is_valid():
    conditions = [{"field": "description", "op": "regex", "value": "(?i)uber"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is True


def test_regex_lowercase_pattern_still_matches():
    conditions = [{"field": "description", "op": "regex", "value": "pix.*recebido"}]
    tx = make_tx(description="PIX RECEBIDO JOAO")
    assert evaluate_conditions("and", conditions, tx) is True


def test_regex_accented_pattern_still_matches():
    conditions = [{"field": "description", "op": "regex", "value": "APLICAÇÃO"}]
    tx = make_tx(description="APLICACAO EM CDB")
    assert evaluate_conditions("and", conditions, tx) is True


@pytest.mark.parametrize(
    "pattern",
    ["foo|", "|foo", "(foo|)", "(?:foo|)", "a*", ".*", "^", "$"],
)
def test_unsafe_persisted_regex_does_not_match_unrelated_transaction(pattern):
    conditions = [{"field": "description", "op": "regex", "value": pattern}]
    tx = make_tx(description="UNRELATED TRANSACTION")

    assert evaluate_conditions("and", conditions, tx) is False


def test_empty_only_regex_is_inert_for_empty_transaction_field():
    conditions = [{"field": "description", "op": "regex", "value": "^$"}]
    tx = make_tx(description="")

    # Empty-matching regexes are disallowed for rule safety. Keeping legacy
    # definitions inert aligns runtime behavior with future save-time validation.
    assert evaluate_conditions("and", conditions, tx) is False


def test_safe_alternation_regex_remains_selective():
    conditions = [{"field": "description", "op": "regex", "value": "foo|bar"}]

    assert evaluate_conditions("and", conditions, make_tx(description="foo")) is True
    assert evaluate_conditions("and", conditions, make_tx(description="bar")) is True
    assert (
        evaluate_conditions(
            "and", conditions, make_tx(description="UNRELATED TRANSACTION")
        )
        is False
    )


def test_amount_lt():
    conditions = [{"field": "amount", "op": "lt", "value": 50}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_amount_gt_no_match():
    conditions = [{"field": "amount", "op": "gt", "value": 100}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is False


def test_and_all_match():
    conditions = [
        {"field": "description", "op": "contains", "value": "UBER"},
        {"field": "amount", "op": "lt", "value": 50},
    ]
    tx = make_tx(description="UBER TRIP", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_and_partial_match():
    conditions = [
        {"field": "description", "op": "contains", "value": "UBER"},
        {"field": "amount", "op": "gt", "value": 100},  # fails
    ]
    tx = make_tx(description="UBER TRIP", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is False


def test_or_one_match():
    conditions = [
        {"field": "description", "op": "contains", "value": "IFOOD"},  # fails
        {"field": "description", "op": "contains", "value": "UBER"},  # passes
    ]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("or", conditions, tx) is True


# --- apply_rule_actions tests ---


def test_set_category():
    cat_id = uuid.uuid4()
    actions = [{"op": "set_category", "value": str(cat_id)}]
    tx = make_tx()
    category_set = apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.category_id == cat_id
    assert category_set is True


def test_set_category_skips_if_already_set():
    cat_id1 = uuid.uuid4()
    cat_id2 = uuid.uuid4()
    # First rule sets category
    actions1 = [{"op": "set_category", "value": str(cat_id1)}]
    tx = make_tx()
    apply_rule_actions(actions1, tx, category_already_set=False)
    # Second rule should NOT override
    actions2 = [{"op": "set_category", "value": str(cat_id2)}]
    apply_rule_actions(actions2, tx, category_already_set=True)
    assert tx.category_id == cat_id1  # unchanged


def test_append_notes():
    actions = [{"op": "append_notes", "value": "#work #reimbursable"}]
    tx = make_tx(notes=None)
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.notes == "#work #reimbursable"


def test_append_notes_accumulates():
    actions1 = [{"op": "append_notes", "value": "#work"}]
    actions2 = [{"op": "append_notes", "value": "#small"}]
    tx = make_tx(notes=None)
    apply_rule_actions(actions1, tx, category_already_set=False)
    apply_rule_actions(actions2, tx, category_already_set=False)

    assert tx.notes is not None
    assert "#work" in tx.notes
    assert "#small" in tx.notes


def test_append_notes_no_duplicate():
    actions = [{"op": "append_notes", "value": "#work"}]
    tx = make_tx(notes="#work")
    apply_rule_actions(actions, tx, category_already_set=False)

    assert tx.notes is not None
    assert tx.notes.count("#work") == 1


def test_ignore_action_sets_flag():
    actions = [{"op": "ignore"}]
    tx = make_tx(is_ignored=False)
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.is_ignored is True


@pytest.mark.parametrize("paired", [False, True])
def test_hide_from_dashboard_applies_to_transfer_legs_too(paired):
    """Display only (#2056): unlike ignore, it moves no money, so a leg takes it."""
    tx = make_tx(transfer_pair_id=uuid.uuid4() if paired else None, is_ignored=False)
    apply_rule_actions([{"op": "hide_from_dashboard", "value": ""}], tx, category_already_set=False)
    assert tx.hide_from_dashboard is True
    assert tx.is_ignored is False


def test_ignore_does_not_hide_from_dashboard():
    tx = make_tx(is_ignored=False, hide_from_dashboard=False)
    apply_rule_actions([{"op": "ignore"}], tx, category_already_set=False)
    assert tx.is_ignored is True
    assert tx.hide_from_dashboard is False


@pytest.mark.parametrize("paired", [False, True])
def test_ignore_skips_only_transfer_legs_and_keeps_other_actions(paired):
    category_id = uuid.uuid4()
    payee_id = uuid.uuid4()
    tx = make_tx(transfer_pair_id=uuid.uuid4() if paired else None, is_ignored=False)

    category_set = apply_rule_actions(
        [
            {"op": "ignore"},
            {"op": "set_description", "value": "Card payment"},
            {"op": "set_payee", "value": str(payee_id)},
            {"op": "append_notes", "value": "#reviewed"},
            {"op": "set_category", "value": str(category_id)},
        ],
        tx,
        category_already_set=False,
    )

    assert tx.is_ignored is (not paired)
    assert tx.description == "Card payment"
    assert tx.payee_id == payee_id
    assert tx.notes == "#reviewed"
    assert tx.category_id == category_id
    assert category_set is True


@pytest.mark.parametrize("paired", [False, True])
def test_ignored_category_skips_only_transfer_legs_and_a_later_one_still_applies(paired):
    ignored_category_id = uuid.uuid4()
    safe_category_id = uuid.uuid4()
    tx = make_tx(transfer_pair_id=uuid.uuid4() if paired else None)

    category_set = apply_rule_actions(
        [
            {"op": "set_category", "value": str(ignored_category_id)},
            {"op": "set_category", "value": str(safe_category_id)},
        ],
        tx,
        category_already_set=False,
        ignored_category_ids={ignored_category_id},
    )

    assert tx.category_id == (safe_category_id if paired else ignored_category_id)
    assert category_set is True


def test_skipping_ignore_on_a_transfer_leg_leaves_an_existing_flag_alone():
    tx = make_tx(transfer_pair_id=uuid.uuid4(), is_ignored=True)

    apply_rule_actions([{"op": "ignore"}], tx, category_already_set=False)

    assert tx.is_ignored is True


def test_set_description_preserves_first_original_and_is_idempotent():
    tx = make_tx(description="|fd*f|ood Club", original_description=None)

    apply_rule_actions(
        [{"op": "set_description", "value": "iFood"}],
        tx,
        category_already_set=False,
    )
    assert tx.description == "iFood"
    assert tx.original_description == "|fd*f|ood Club"
    assert tx.description_is_rule_managed is True

    apply_rule_actions(
        [{"op": "set_description", "value": "iFood Delivery"}],
        tx,
        category_already_set=False,
    )
    assert tx.description == "iFood Delivery"
    assert tx.original_description == "|fd*f|ood Club"
    assert tx.description_is_rule_managed is True


def test_raw_payee_condition_is_case_and_accent_insensitive():
    tx = make_tx(payee="IFOOD.COM AGÊNCIA DE RESTAURANTES ONLINE S.A.")
    conditions = [
        {"field": "payee", "op": "contains", "value": "ifood.com agencia"}
    ]

    assert evaluate_conditions("and", conditions, tx) is True


def test_payee_id_condition_remains_compatible():
    payee_id = uuid.uuid4()
    tx = make_tx(payee_id=payee_id)
    conditions = [
        {"field": "payee_id", "op": "equals", "value": str(payee_id)}
    ]

    assert evaluate_conditions("and", conditions, tx) is True


def test_provider_category_condition_matches_raw_data():
    tx = make_tx(raw_data={"category": "Eating out"})
    conditions = [
        {"field": "provider_category", "op": "equals", "value": "Eating out"}
    ]

    assert evaluate_conditions("and", conditions, tx) is True


def test_provider_category_condition_is_case_and_accent_insensitive():
    tx = make_tx(raw_data={"category": "Alimentação"})
    conditions = [
        {"field": "provider_category", "op": "contains", "value": "alimentacao"}
    ]

    assert evaluate_conditions("and", conditions, tx) is True


def test_provider_category_condition_matches_a_numeric_code_as_text():
    """A code the engine already matched as text keeps matching (#353).

    `_match_condition` compares the text form of both sides, so a saved rule on
    `"5411"` matched `{"category": 5411}` before this change and must go on
    matching it now that the property turns the code into a string.
    """
    tx = make_tx(raw_data={"category": 5411})
    for op in ("equals", "contains", "starts_with"):
        conditions = [{"field": "provider_category", "op": op, "value": "5411"}]
        assert evaluate_conditions("and", conditions, tx) is True


def test_provider_category_condition_does_not_match_a_non_label_value():
    """A list, an object, a bool and blank text are no label for a rule.

    The negated operators are the reason the "never labelled" short-circuit
    exists: without it, `not_equals` and `not_contains` would match every one
    of these rows and recategorise the whole ledger.
    """
    for raw_data in (
        {"category": [1, 2]},
        {"category": {"id": 42}},
        {"category": True},
        {"category": ""},
        {"category": "   "},
    ):
        for op in ("equals", "not_equals", "contains", "not_contains"):
            conditions = [{"field": "provider_category", "op": op, "value": "42"}]
            assert evaluate_conditions("and", conditions, make_tx(raw_data=raw_data)) is False


def test_provider_category_condition_without_category_does_not_match():
    tx = make_tx(raw_data={"id": "tx-1"})
    conditions = [
        {"field": "provider_category", "op": "equals", "value": "Eating out"}
    ]

    assert evaluate_conditions("and", conditions, tx) is False


def test_provider_category_negated_conditions_do_not_match_without_category():
    tx = make_tx(source="manual", raw_data=None)
    conditions = [
        {"field": "provider_category", "op": "not_equals", "value": "Eating out"},
        {"field": "provider_category", "op": "not_contains", "value": "eating"},
    ]

    for condition in conditions:
        assert evaluate_conditions("and", [condition], tx) is False


# --- Edge-case: evaluate_conditions ---


def test_not_equals():
    conditions = [{"field": "type", "op": "not_equals", "value": "credit"}]
    tx = make_tx(type="debit")
    assert evaluate_conditions("and", conditions, tx) is True


def test_not_equals_same_value():
    conditions = [{"field": "type", "op": "not_equals", "value": "debit"}]
    tx = make_tx(type="debit")
    assert evaluate_conditions("and", conditions, tx) is False


def test_gte_equal():
    conditions = [{"field": "amount", "op": "gte", "value": 25.50}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_gte_greater():
    conditions = [{"field": "amount", "op": "gte", "value": 20}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_gte_less():
    conditions = [{"field": "amount", "op": "gte", "value": 30}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is False


def test_lte_equal():
    conditions = [{"field": "amount", "op": "lte", "value": 25.50}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_lte_less():
    conditions = [{"field": "amount", "op": "lte", "value": 30}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_lte_greater():
    conditions = [{"field": "amount", "op": "lte", "value": 20}]
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    assert evaluate_conditions("and", conditions, tx) is False


# --- signed amount: debits are negative, credits positive (issue #981) ---


def test_amount_gt_zero_matches_credits_only():
    conditions = [{"field": "amount", "op": "gt", "value": 0}]
    assert evaluate_conditions("and", conditions, make_tx(type="credit", amount=Decimal("100"))) is True
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("100"))) is False


def test_amount_lt_zero_matches_debits_only():
    conditions = [{"field": "amount", "op": "lt", "value": 0}]
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("100"))) is True
    assert evaluate_conditions("and", conditions, make_tx(type="credit", amount=Decimal("100"))) is False


def test_amount_negative_threshold_selects_large_expenses():
    conditions = [{"field": "amount", "op": "lte", "value": -50}]
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("75"))) is True
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("25"))) is False
    assert evaluate_conditions("and", conditions, make_tx(type="credit", amount=Decimal("75"))) is False


def test_amount_positive_threshold_selects_large_income():
    conditions = [{"field": "amount", "op": "gte", "value": 1000}]
    assert evaluate_conditions("and", conditions, make_tx(type="credit", amount=Decimal("1200"))) is True
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("1200"))) is False


def test_amount_equals_compares_numeric_and_signed():
    conditions = [{"field": "amount", "op": "equals", "value": "25.5"}]
    assert evaluate_conditions("and", conditions, make_tx(type="credit", amount=Decimal("25.50"))) is True
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("25.50"))) is False
    negative = [{"field": "amount", "op": "equals", "value": "-25.50"}]
    assert evaluate_conditions("and", negative, make_tx(type="debit", amount=Decimal("25.50"))) is True


def test_amount_not_equals_signed():
    conditions = [{"field": "amount", "op": "not_equals", "value": "-25.50"}]
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("30"))) is True
    assert evaluate_conditions("and", conditions, make_tx(type="debit", amount=Decimal("25.50"))) is False


def test_amount_sign_comes_from_type_even_when_stored_negative():
    # A row saved with an already-negative amount must not flip the sign twice.
    expense = make_tx(type="debit", amount=Decimal("-100"))
    income = make_tx(type="credit", amount=Decimal("-100"))
    gt_zero = [{"field": "amount", "op": "gt", "value": 0}]
    assert evaluate_conditions("and", gt_zero, expense) is False
    assert evaluate_conditions("and", gt_zero, income) is True
    equals = [{"field": "amount", "op": "equals", "value": "-100"}]
    assert evaluate_conditions("and", equals, expense) is True
    assert evaluate_conditions("and", equals, income) is False


def test_date_gt():
    conditions = [{"field": "date", "op": "gt", "value": "2026-02-09"}]
    tx = make_tx(date=date(2026, 2, 10))
    assert evaluate_conditions("and", conditions, tx) is True


def test_date_gte_equal():
    conditions = [{"field": "date", "op": "gte", "value": "2026-02-10"}]
    tx = make_tx(date=date(2026, 2, 10))
    assert evaluate_conditions("and", conditions, tx) is True


def test_date_lt():
    conditions = [{"field": "date", "op": "lt", "value": "2026-02-11"}]
    tx = make_tx(date=date(2026, 2, 10))
    assert evaluate_conditions("and", conditions, tx) is True


def test_date_lte_equal():
    conditions = [{"field": "date", "op": "lte", "value": "2026-02-10"}]
    tx = make_tx(date=date(2026, 2, 10))
    assert evaluate_conditions("and", conditions, tx) is True


def test_invalid_date_comparison_returns_false():
    conditions = [{"field": "date", "op": "gte", "value": "not-a-date"}]
    tx = make_tx(date=date(2026, 2, 10))
    assert evaluate_conditions("and", conditions, tx) is False


def test_empty_conditions_returns_false():
    tx = make_tx()
    assert evaluate_conditions("and", [], tx) is False
    assert evaluate_conditions("or", [], tx) is False


def test_unknown_operator_returns_false():
    conditions = [{"field": "description", "op": "fuzzy_match", "value": "UBER"}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is False


def test_none_field_value_string_op():
    conditions = [{"field": "notes", "op": "contains", "value": "tag"}]
    tx = make_tx(notes=None)
    assert evaluate_conditions("and", conditions, tx) is False


def test_none_field_value_not_contains():
    conditions = [{"field": "notes", "op": "not_contains", "value": "tag"}]
    tx = make_tx(notes=None)
    assert evaluate_conditions("and", conditions, tx) is True


def test_invalid_regex_returns_false():
    conditions = [{"field": "description", "op": "regex", "value": "[invalid("}]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("and", conditions, tx) is False


# --- Edge-case: apply_rule_actions ---


def test_invalid_uuid_set_category_skips():
    actions = [{"op": "set_category", "value": "not-a-uuid"}]
    tx = make_tx()
    result = apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.category_id is None
    assert result is False


def test_empty_append_notes_no_change():
    actions = [{"op": "append_notes", "value": ""}]
    tx = make_tx(notes="existing")
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.notes == "existing"


def test_whitespace_only_append_notes_no_change():
    actions = [{"op": "append_notes", "value": "   "}]
    tx = make_tx(notes="existing")
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.notes == "existing"


def test_multiple_actions_set_category_and_append_notes():
    cat_id = uuid.uuid4()
    actions = [
        {"op": "set_category", "value": str(cat_id)},
        {"op": "append_notes", "value": "#transport"},
    ]
    tx = make_tx()
    result = apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.category_id == cat_id
    assert tx.notes == "#transport"
    assert result is True


def test_or_no_matches_returns_false():
    conditions = [
        {"field": "description", "op": "contains", "value": "IFOOD"},
        {"field": "description", "op": "contains", "value": "RAPPI"},
    ]
    tx = make_tx(description="UBER TRIP")
    assert evaluate_conditions("or", conditions, tx) is False


def test_rule_priority_ordering():
    """Lower priority rules apply first; first category wins."""
    cat_low = uuid.uuid4()
    cat_high = uuid.uuid4()
    tx = make_tx(description="UBER TRIP")

    # Simulate priority ordering: low-priority rule runs first
    actions_low = [{"op": "set_category", "value": str(cat_low)}]
    actions_high = [{"op": "set_category", "value": str(cat_high)}]

    category_set = False
    category_set = apply_rule_actions(actions_low, tx, category_already_set=category_set)
    category_set = apply_rule_actions(actions_high, tx, category_already_set=category_set)

    assert tx.category_id == cat_low


# --- set_payee action tests ---


def test_set_payee_action():
    payee_id = uuid.uuid4()
    actions = [{"op": "set_payee", "value": str(payee_id)}]
    tx = make_tx()
    tx.payee_id = None
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.payee_id == payee_id


# --- payee_id condition tests ---


def test_payee_id_equals_match():
    payee_id = uuid.uuid4()
    conditions = [{"field": "payee_id", "op": "equals", "value": str(payee_id)}]
    tx = make_tx(payee_id=payee_id)
    assert evaluate_conditions("and", conditions, tx) is True


def test_payee_id_equals_no_match():
    payee_id = uuid.uuid4()
    other_payee_id = uuid.uuid4()
    conditions = [{"field": "payee_id", "op": "equals", "value": str(other_payee_id)}]
    tx = make_tx(payee_id=payee_id)
    assert evaluate_conditions("and", conditions, tx) is False


def test_payee_id_not_equals():
    payee_id = uuid.uuid4()
    other_payee_id = uuid.uuid4()
    conditions = [{"field": "payee_id", "op": "not_equals", "value": str(other_payee_id)}]
    tx = make_tx(payee_id=payee_id)
    assert evaluate_conditions("and", conditions, tx) is True


def test_payee_id_none_not_equals_real_payee():
    payee_id = uuid.uuid4()
    conditions = [{"field": "payee_id", "op": "not_equals", "value": str(payee_id)}]
    tx = make_tx(payee_id=None)
    assert evaluate_conditions("and", conditions, tx) is True


def test_set_payee_invalid_uuid_ignored():
    actions = [{"op": "set_payee", "value": "not-a-uuid"}]
    tx = make_tx()
    tx.payee_id = None
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.payee_id is None


def test_set_payee_combined_with_category():
    cat_id = uuid.uuid4()
    payee_id = uuid.uuid4()
    actions = [
        {"op": "set_category", "value": str(cat_id)},
        {"op": "set_payee", "value": str(payee_id)},
    ]
    tx = make_tx()
    tx.payee_id = None
    apply_rule_actions(actions, tx, category_already_set=False)
    assert tx.category_id == cat_id
    assert tx.payee_id == payee_id


# --- blank condition values (issue #438) ---

def test_blank_value_never_matches():
    """A blank value must not turn a condition into a match-everything rule."""
    tx = make_tx(description="UBER TRIP")
    for op in ("contains", "starts_with", "ends_with", "regex", "equals", "not_equals"):
        conditions = [{"field": "description", "op": op, "value": ""}]
        assert evaluate_conditions("and", conditions, tx) is False, op


def test_whitespace_and_none_values_never_match():
    tx = make_tx(description="UBER TRIP")
    for value in ("   ", None):
        conditions = [{"field": "description", "op": "contains", "value": value}]
        assert evaluate_conditions("and", conditions, tx) is False


def test_blank_numeric_value_never_matches():
    """Blank numeric values used to fall back to 0, matching every amount."""
    tx = make_tx(amount=Decimal("25.50"))
    conditions = [{"field": "amount", "op": "gt", "value": ""}]
    assert evaluate_conditions("and", conditions, tx) is False


def test_zero_value_still_matches():
    """0 is a real value, not a blank one — it must keep working."""
    tx = make_tx(type="credit", amount=Decimal("25.50"))
    conditions = [{"field": "amount", "op": "gt", "value": 0}]
    assert evaluate_conditions("and", conditions, tx) is True


# --- nested condition groups (mixing AND and OR) ---

def _group(op, *conditions):
    return {"op": op, "conditions": list(conditions)}


def test_and_of_or_group_matches():
    """`type is debit AND (description contains UBER OR contains 99POP)`."""
    conditions = [
        {"field": "type", "op": "equals", "value": "debit"},
        _group(
            "or",
            {"field": "description", "op": "contains", "value": "UBER"},
            {"field": "description", "op": "contains", "value": "99POP"},
        ),
    ]
    assert evaluate_conditions("and", conditions, make_tx(description="99POP VIAGEM")) is True
    assert evaluate_conditions("and", conditions, make_tx(description="UBER TRIP")) is True


def test_and_of_or_group_outer_condition_fails():
    conditions = [
        {"field": "type", "op": "equals", "value": "debit"},
        _group(
            "or",
            {"field": "description", "op": "contains", "value": "UBER"},
            {"field": "description", "op": "contains", "value": "99POP"},
        ),
    ]
    tx = make_tx(description="UBER TRIP", type="credit")
    assert evaluate_conditions("and", conditions, tx) is False


def test_and_of_or_group_no_leaf_matches():
    conditions = [
        {"field": "type", "op": "equals", "value": "debit"},
        _group(
            "or",
            {"field": "description", "op": "contains", "value": "UBER"},
            {"field": "description", "op": "contains", "value": "99POP"},
        ),
    ]
    assert evaluate_conditions("and", conditions, make_tx(description="IFOOD")) is False


def test_or_of_and_group():
    """`description contains IFOOD OR (contains MERCADO AND amount > 100)`."""
    conditions = [
        {"field": "description", "op": "contains", "value": "IFOOD"},
        _group(
            "and",
            {"field": "description", "op": "contains", "value": "MERCADO"},
            {"field": "amount", "op": "gt", "value": 100},
        ),
    ]
    assert evaluate_conditions("or", conditions, make_tx(description="IFOOD PEDIDO")) is True
    assert evaluate_conditions(
        "or",
        conditions,
        make_tx(type="credit", description="MERCADO X", amount=Decimal("250.00")),
    ) is True
    assert evaluate_conditions(
        "or",
        conditions,
        make_tx(type="credit", description="MERCADO X", amount=Decimal("30.00")),
    ) is False


def test_group_defaults_to_and_without_op():
    conditions = [
        _group(
            None,
            {"field": "description", "op": "contains", "value": "UBER"},
            {"field": "type", "op": "equals", "value": "debit"},
        ),
    ]
    assert evaluate_conditions("and", conditions, make_tx(description="UBER TRIP")) is True
    conditions[0]["conditions"][1]["value"] = "credit"
    assert evaluate_conditions("and", conditions, make_tx(description="UBER TRIP")) is False


def test_empty_group_never_matches():
    """An empty group has nothing to match, like an empty condition list."""
    conditions = [_group("or")]
    assert evaluate_conditions("and", conditions, make_tx()) is False
    assert evaluate_conditions("or", conditions, make_tx()) is False


def test_blank_value_inside_group_never_matches():
    conditions = [
        _group(
            "or",
            {"field": "description", "op": "contains", "value": ""},
            {"field": "description", "op": "contains", "value": "IFOOD"},
        ),
    ]
    assert evaluate_conditions("and", conditions, make_tx(description="UBER TRIP")) is False


def test_flat_conditions_still_evaluate_unchanged():
    """Rules saved before groups existed keep their exact meaning."""
    conditions = [
        {"field": "description", "op": "contains", "value": "UBER"},
        {"field": "type", "op": "equals", "value": "debit"},
    ]
    assert evaluate_conditions("and", conditions, make_tx(description="UBER TRIP")) is True
    assert evaluate_conditions("or", conditions, make_tx(description="IFOOD")) is True


# --- status condition ---


def test_status_equals_pending_matches_only_pending():
    conditions = [{"field": "status", "op": "equals", "value": "pending"}]
    assert evaluate_conditions("and", conditions, make_tx(status="pending")) is True
    assert evaluate_conditions("and", conditions, make_tx(status="posted")) is False


def test_status_not_equals_posted_matches_pending():
    conditions = [{"field": "status", "op": "not_equals", "value": "posted"}]
    assert evaluate_conditions("and", conditions, make_tx(status="pending")) is True
    assert evaluate_conditions("and", conditions, make_tx(status="posted")) is False


def test_set_category_skips_a_category_the_workspace_no_longer_offers():
    """Hidden or deleted, an id that is not on the list is never written.

    A rule keeps its category id inside a JSON action with no foreign key
    behind it, so it can outlive the category. Writing that id would fail the
    insert and take the whole import or sync batch with it.
    """
    gone = uuid.uuid4()
    usable = uuid.uuid4()
    actions = [
        {"op": "set_category", "value": str(gone)},
        {"op": "append_notes", "value": "still applied"},
    ]
    tx = make_tx()

    category_set = apply_rule_actions(
        actions, tx, category_already_set=False, assignable_category_ids={usable}
    )

    assert tx.category_id is None
    assert category_set is False
    # Only the categorization is dropped: the rest of the rule still runs.
    assert tx.notes == "still applied"


def test_set_category_writes_a_category_that_is_on_the_list():
    usable = uuid.uuid4()
    actions = [{"op": "set_category", "value": str(usable)}]
    tx = make_tx()

    category_set = apply_rule_actions(
        actions, tx, category_already_set=False, assignable_category_ids={usable}
    )

    assert tx.category_id == usable
    assert category_set is True


def test_an_empty_list_of_assignable_categories_blocks_every_categorization():
    """Distinct from passing nothing, which means the caller has no list."""
    actions = [{"op": "set_category", "value": str(uuid.uuid4())}]
    tx = make_tx()

    assert (
        apply_rule_actions(
            actions, tx, category_already_set=False, assignable_category_ids=set()
        )
        is False
    )
    assert tx.category_id is None


def test_set_payee_skips_a_payee_that_no_longer_exists():
    """A rule keeps its payee id inside a JSON action too, so it can outlive
    the payee. Writing that id would fail the flush of the whole import or
    sync batch (#1018)."""
    gone = uuid.uuid4()
    kept = uuid.uuid4()
    actions = [
        {"op": "set_payee", "value": str(gone)},
        {"op": "append_notes", "value": "still applied"},
    ]
    tx = make_tx(payee_id=kept)

    apply_rule_actions(
        actions, tx, category_already_set=False, existing_payee_ids={uuid.uuid4()}
    )

    assert tx.payee_id == kept
    assert tx.notes == "still applied"


def test_set_payee_writes_a_payee_that_exists():
    existing = uuid.uuid4()
    actions = [{"op": "set_payee", "value": str(existing)}]
    tx = make_tx()

    apply_rule_actions(actions, tx, category_already_set=False, existing_payee_ids={existing})

    assert tx.payee_id == existing


# --- equals / not_equals on amounts (issue #850) ---
#
# Amounts are stored at a fixed scale (100.00) while the rule form submits
# the number as typed (100); a string comparison of the two forms never
# agrees, so equals on amount must compare numerically. Since issue #981 the
# comparison is also signed, so the examples below pin the direction: a
# credit of 100.00 equals the typed 100.


def test_equals_amount_different_scales():
    conditions = [{"field": "amount", "op": "equals", "value": "100"}]
    tx = make_tx(type="credit", amount=Decimal("100.00"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_equals_amount_value_with_trailing_zeros():
    conditions = [{"field": "amount", "op": "equals", "value": "25.50"}]
    tx = make_tx(type="credit", amount=Decimal("25.5"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_equals_amount_no_match():
    conditions = [{"field": "amount", "op": "equals", "value": "100.01"}]
    tx = make_tx(type="credit", amount=Decimal("100.00"))
    assert evaluate_conditions("and", conditions, tx) is False


def test_not_equals_amount_different_scales():
    conditions = [{"field": "amount", "op": "not_equals", "value": "100"}]
    tx = make_tx(type="credit", amount=Decimal("100.00"))
    assert evaluate_conditions("and", conditions, tx) is False


def test_not_equals_amount_no_match():
    conditions = [{"field": "amount", "op": "not_equals", "value": "100.01"}]
    tx = make_tx(type="credit", amount=Decimal("100.00"))
    assert evaluate_conditions("and", conditions, tx) is True


def test_equals_amount_non_numeric_falls_back_to_text():
    # A value that is not a number keeps the old text comparison: it cannot
    # agree with a stored amount, which is what it did before the fix.
    conditions = [{"field": "amount", "op": "equals", "value": "abc"}]
    tx = make_tx(type="credit", amount=Decimal("100.00"))
    assert evaluate_conditions("and", conditions, tx) is False


def test_merge_notes_cuts_the_incoming_part_to_the_column():
    """A note merged past `Transaction.notes` would fail the write."""
    existing = "x" * 990
    assert merge_notes(existing, "purpose text from the bank") == f"{existing} purpose t"
    assert len(merge_notes(existing, "y" * 50) or "") == NOTES_MAX_LENGTH
    assert merge_notes("x" * NOTES_MAX_LENGTH, "more") == "x" * NOTES_MAX_LENGTH
    assert merge_notes(None, "y" * 1500) == "y" * NOTES_MAX_LENGTH


# --- category_id and category_group_id conditions (#926) ---


def test_category_id_equals_and_not_equals():
    rent_id = uuid.uuid4()
    food_id = uuid.uuid4()
    rent_tx = make_tx(category_id=rent_id)
    food_tx = make_tx(category_id=food_id)
    uncategorized_tx = make_tx(category_id=None)

    eq = [{"field": "category_id", "op": "equals", "value": str(rent_id)}]
    neq = [{"field": "category_id", "op": "not_equals", "value": str(rent_id)}]

    assert evaluate_conditions("and", eq, rent_tx) is True
    assert evaluate_conditions("and", eq, food_tx) is False
    assert evaluate_conditions("and", eq, uncategorized_tx) is False

    assert evaluate_conditions("and", neq, rent_tx) is False
    assert evaluate_conditions("and", neq, food_tx) is True
    assert evaluate_conditions("and", neq, uncategorized_tx) is True


def test_category_id_matches_split_transaction_lines():
    cat_a = uuid.uuid4()
    cat_b = uuid.uuid4()
    cat_c = uuid.uuid4()
    split_tx = make_tx(category_id=None)

    assert evaluate_conditions(
        "and",
        [{"field": "category_id", "op": "equals", "value": str(cat_a)}],
        split_tx,
        split_category_ids=[cat_a, cat_b],
    ) is True
    assert evaluate_conditions(
        "and",
        [{"field": "category_id", "op": "equals", "value": str(cat_c)}],
        split_tx,
        split_category_ids=[cat_a, cat_b],
    ) is False
    assert evaluate_conditions(
        "and",
        [{"field": "category_id", "op": "not_equals", "value": str(cat_b)}],
        split_tx,
        split_category_ids=[cat_a, cat_b],
    ) is False
    assert evaluate_conditions(
        "and",
        [{"field": "category_id", "op": "not_equals", "value": str(cat_c)}],
        split_tx,
        split_category_ids=[cat_a, cat_b],
    ) is True


def test_category_group_id_equals_and_not_equals_with_map():
    housing_group = uuid.uuid4()
    food_group = uuid.uuid4()
    rent_cat = uuid.uuid4()
    groceries_cat = uuid.uuid4()
    ungrouped_cat = uuid.uuid4()
    group_map = {
        rent_cat: housing_group,
        groceries_cat: food_group,
        ungrouped_cat: None,
    }

    eq = [{"field": "category_group_id", "op": "equals", "value": str(housing_group)}]
    neq = [{"field": "category_group_id", "op": "not_equals", "value": str(housing_group)}]

    assert evaluate_conditions("and", eq, make_tx(category_id=rent_cat), category_group_map=group_map) is True
    assert evaluate_conditions("and", eq, make_tx(category_id=groceries_cat), category_group_map=group_map) is False
    assert evaluate_conditions("and", eq, make_tx(category_id=ungrouped_cat), category_group_map=group_map) is False
    assert evaluate_conditions("and", eq, make_tx(category_id=None), category_group_map=group_map) is False

    assert evaluate_conditions("and", neq, make_tx(category_id=rent_cat), category_group_map=group_map) is False
    assert evaluate_conditions("and", neq, make_tx(category_id=groceries_cat), category_group_map=group_map) is True
    assert evaluate_conditions("and", neq, make_tx(category_id=ungrouped_cat), category_group_map=group_map) is True
    assert evaluate_conditions("and", neq, make_tx(category_id=None), category_group_map=group_map) is True


def test_category_group_id_matches_split_lines_and_nested_group():
    housing_group = uuid.uuid4()
    food_group = uuid.uuid4()
    other_group = uuid.uuid4()
    rent_cat = uuid.uuid4()
    groceries_cat = uuid.uuid4()
    group_map = {rent_cat: housing_group, groceries_cat: food_group}

    split_tx = make_tx(category_id=None, type="debit", amount=Decimal("200.00"))
    nested_conditions = [
        {"field": "type", "op": "equals", "value": "debit"},
        {
            "op": "or",
            "conditions": [
                {"field": "category_group_id", "op": "equals", "value": str(housing_group)},
                {"field": "category_group_id", "op": "equals", "value": str(other_group)},
            ],
        },
    ]

    assert evaluate_conditions(
        "and",
        nested_conditions,
        split_tx,
        category_group_map=group_map,
        split_category_ids=[rent_cat, groceries_cat],
    ) is True
    assert evaluate_conditions(
        "and",
        [{"field": "category_group_id", "op": "not_equals", "value": str(other_group)}],
        split_tx,
        category_group_map=group_map,
        split_category_ids=[rent_cat, groceries_cat],
    ) is True


def test_category_conditions_reject_unsupported_ops_and_malformed_uuids():
    cat_id = uuid.uuid4()
    tx = make_tx(category_id=cat_id)

    assert evaluate_conditions(
        "and", [{"field": "category_id", "op": "contains", "value": str(cat_id)}], tx
    ) is False
    assert evaluate_conditions(
        "and", [{"field": "category_id", "op": "equals", "value": "not-a-uuid"}], tx
    ) is False
    assert evaluate_conditions(
        "and", [{"field": "category_group_id", "op": "gt", "value": str(cat_id)}], tx
    ) is False
    assert evaluate_conditions(
        "and", [{"field": "category_group_id", "op": "equals", "value": "not-a-uuid"}], tx
    ) is False


# --- linked_card_id conditions (#2696) ---


def test_linked_card_equals_and_not_equals():
    account_id = uuid.uuid4()
    card_id, other_card_id = uuid.uuid4(), uuid.uuid4()
    linked_cards = {card_id: (account_id, "4242"), other_card_id: (account_id, "1881")}
    tx = make_tx(account_id=account_id, card_masked_number="4242")

    def matches(op, value):
        conditions = [{"field": "linked_card_id", "op": op, "value": str(value)}]
        return evaluate_conditions("and", conditions, tx, linked_cards=linked_cards)

    assert matches("equals", card_id) is True
    assert matches("equals", other_card_id) is False
    assert matches("not_equals", card_id) is False
    assert matches("not_equals", other_card_id) is True


def test_linked_card_is_scoped_to_its_account():
    card_id = uuid.uuid4()
    tx = make_tx(card_masked_number="4242")
    linked_cards = {card_id: (uuid.uuid4(), "4242")}

    conditions = [{"field": "linked_card_id", "op": "equals", "value": str(card_id)}]
    assert evaluate_conditions("and", conditions, tx, linked_cards=linked_cards) is False


@pytest.mark.parametrize("op", ["equals", "not_equals"])
def test_linked_card_never_matches_a_row_without_a_card(op):
    account_id, card_id = uuid.uuid4(), uuid.uuid4()
    tx = make_tx(account_id=account_id, card_masked_number=None)

    conditions = [{"field": "linked_card_id", "op": op, "value": str(card_id)}]
    assert (
        evaluate_conditions("and", conditions, tx, linked_cards={card_id: (account_id, "4242")})
        is False
    )


@pytest.mark.parametrize("op", ["equals", "not_equals"])
def test_linked_card_never_matches_once_the_card_is_gone(op):
    tx = make_tx(card_masked_number="4242")
    conditions = [{"field": "linked_card_id", "op": op, "value": str(uuid.uuid4())}]
    assert evaluate_conditions("and", conditions, tx, linked_cards={}) is False


def test_linked_card_inside_a_nested_group():
    account_id, card_id = uuid.uuid4(), uuid.uuid4()
    tx = make_tx(account_id=account_id, card_masked_number="4242", description="MARKET")
    conditions = [
        {"field": "type", "op": "equals", "value": "debit"},
        {
            "op": "or",
            "conditions": [
                {"field": "description", "op": "contains", "value": "UBER"},
                {"field": "linked_card_id", "op": "equals", "value": str(card_id)},
            ],
        },
    ]
    assert (
        evaluate_conditions("and", conditions, tx, linked_cards={card_id: (account_id, "4242")})
        is True
    )
