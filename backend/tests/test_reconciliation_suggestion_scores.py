"""The queue describes actual moved money, including payments above a bill."""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.services.reconciliation_engine import Decision, Expectation, Movement, Settlement, evaluate
from app.services.reconciliation_suggestion_service import _signal_scores

DAY = date(2026, 9, 1)


def _expectation(amount: str = "100.00") -> Expectation:
    return Expectation(
        kind="recurring", id=uuid.uuid4(), amount=Decimal(amount), currency="USD",
        direction="debit", when=DAY,
    )


@pytest.mark.parametrize("amount,exact", [("240.00", False), ("80.00", False), ("100.00", True)])
def test_single_bill_scores_compare_the_charge_not_its_capped_allocation(amount, exact):
    movement = Movement(amount=Decimal(amount), currency="USD", direction="debit", when=DAY)
    decision = evaluate(movement, [_expectation()], {
        "strategies": [{
            "id": "expected_payee_amount", "outcome": "suggest",
            "when": {"amount": {"match": "any"}},
        }],
    })
    assert decision.port == "suggested"
    scores = _signal_scores(decision, movement, decision.settlements[0])
    assert scores["amount_expected"] == "100.00"
    assert scores["amount_moved"] == amount
    assert scores["amount_exact"] is exact


def test_set_scores_compare_each_allocated_part_to_its_promise():
    first, second = _expectation(), _expectation("200.00")
    movement = Movement(amount=Decimal("300.00"), currency="USD", direction="debit", when=DAY)
    decision = Decision(port="suggested", settlements=[
        Settlement(expectation=first, amount=first.amount),
        Settlement(expectation=second, amount=second.amount),
    ])
    for settlement in decision.settlements:
        scores = _signal_scores(decision, movement, settlement)
        assert scores["amount_exact"] is True
        assert scores["of_set"] == 2
        assert scores["amount_moved"] == "300.00"
