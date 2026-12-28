from datetime import date
from decimal import Decimal

import pytest

from app.services.loan_schedule import (
    Readjustment,
    add_months,
    build_schedule,
    in_force_readjustments,
    monthly_rate,
    project_payments_between,
    readjustment_deltas,
    summarize,
)


def test_monthly_rate_follows_the_rate_period():
    assert monthly_rate(Decimal("1.5"), "monthly") == Decimal("0.015")
    assert monthly_rate(Decimal("12"), "yearly_nominal") == Decimal("0.01")
    # 12.6825% a year compounded monthly is 1% a month.
    assert monthly_rate(Decimal("12.682503"), "yearly_effective").quantize(Decimal("0.000001")) == Decimal(
        "0.010000"
    )


def test_add_months_clamps_to_the_end_of_a_short_month():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2026, 1, 31), 2) == date(2026, 3, 31)
    assert add_months(date(2026, 11, 15), 3) == date(2027, 2, 15)


def test_price_schedule_has_a_constant_payment_and_pays_off_exactly():
    schedule = build_schedule(
        principal=Decimal("10000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
    )

    assert len(schedule) == 12
    # 10,000 at 1% a month over 12 months: 888.49 a month.
    assert {row.payment for row in schedule[:-1]} == {Decimal("888.49")}
    assert schedule[0].interest == Decimal("100.00")
    assert schedule[0].principal == Decimal("788.49")
    assert schedule[-1].balance == Decimal("0.00")
    assert sum(row.principal for row in schedule) == Decimal("10000.00")
    assert schedule[-1].due_date == date(2026, 12, 10)


def test_sac_schedule_has_constant_principal_and_falling_payments():
    schedule = build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="sac",
    )

    assert {row.principal for row in schedule} == {Decimal("1000.00")}
    assert schedule[0].payment == Decimal("1120.00")
    assert schedule[1].payment == Decimal("1110.00")
    assert schedule[-1].payment == Decimal("1010.00")
    assert schedule[-1].balance == Decimal("0.00")


def test_a_zero_rate_loan_splits_the_principal_evenly():
    schedule = build_schedule(
        principal=Decimal("1000"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=3,
        first_payment_date=date(2026, 1, 1),
        method="price",
    )

    assert [row.payment for row in schedule] == [Decimal("333.33"), Decimal("333.33"), Decimal("333.34")]
    assert schedule[-1].balance == Decimal("0.00")


def _price_12():
    return build_schedule(
        principal=Decimal("10000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
    )


def test_summary_compares_the_contract_with_the_real_balance():
    schedule = _price_12()

    # 6,000 owed against about 7,623 scheduled: more than a full payment ahead.
    summary = summarize(schedule, actual_balance=Decimal("6000"), today=date(2026, 4, 1), method="price", rate=Decimal("0.01"))

    # Three installments were due before April 1st.
    assert summary.payments_due == 3
    assert summary.remaining_payments == 9
    assert summary.next_payment == schedule[3]
    assert summary.scheduled_balance == schedule[2].balance
    # Owing less than the contract says means the loan is ahead of schedule.
    assert summary.ahead_by == schedule[2].balance - Decimal("6000")
    assert summary.total_interest == sum(row.interest for row in schedule)
    assert summary.payoff_date == date(2026, 12, 10)
    assert summary.projected_payoff_date is not None
    assert summary.projected_payoff_date == date(2026, 11, 10)


def test_summary_of_a_paid_off_loan():
    summary = summarize(_price_12(), actual_balance=Decimal("0"), today=date(2026, 6, 1), method="price", rate=Decimal("0.01"))

    assert summary.projected_payoff_date is None
    assert summary.paid_off is True


@pytest.mark.parametrize("method", ["price", "sac"])
def test_projection_from_the_real_balance_keeps_the_contract_payment(method: str):
    schedule = build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method=method,
    )

    # Nothing paid yet and the first installment is next: the projection is the contract.
    summary = summarize(schedule, actual_balance=Decimal("12000"), today=date(2026, 1, 1), method=method, rate=Decimal("0.01"))

    assert summary.projected_payoff_date == summary.payoff_date


def test_a_balance_above_the_contract_is_behind_schedule():
    schedule = _price_12()

    summary = summarize(schedule, actual_balance=Decimal("9500"), today=date(2026, 4, 1), method="price", rate=Decimal("0.01"))

    assert summary.ahead_by < 0


def test_sac_projection_ignores_the_cents_lost_to_rounding():
    # 400,000 over 360 months amortizes 1,111.11 a month, 0.40 short over the
    # contract; one payment behind must project one month late, not two.
    schedule = build_schedule(
        principal=Decimal("400000"),
        rate_percent=Decimal("11.5"),
        rate_period="yearly_effective",
        term_months=360,
        first_payment_date=date(2025, 11, 10),
        method="sac",
    )
    behind_one_payment = schedule[11].balance + schedule[11].principal

    summary = summarize(
        schedule,
        actual_balance=behind_one_payment,
        today=date(2026, 10, 22),
        method="sac",
        rate=monthly_rate(Decimal("11.5"), "yearly_effective"),
    )

    assert summary.payoff_date == date(2055, 10, 10)
    assert summary.projected_payoff_date == date(2055, 11, 10)


def _price_12_readjusted(*readjustments: Readjustment):
    return build_schedule(
        principal=Decimal("10000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
        readjustments=readjustments,
    )


def test_a_readjustment_corrects_the_balance_and_the_payment_from_its_date():
    plain = _price_12_readjusted()
    # An index of 5% applied on the seventh installment's due date.
    schedule = _price_12_readjusted(Readjustment(date=date(2026, 7, 10), percent=Decimal("5")))

    assert schedule[:6] == plain[:6]
    corrected = (plain[5].balance * Decimal("1.05")).quantize(Decimal("0.01"))
    assert schedule[6].readjusted_by == Decimal("5")
    # Interest accrues on the corrected balance, and the payment is corrected by the same factor.
    assert schedule[6].interest == (corrected * Decimal("0.01")).quantize(Decimal("0.01"))
    assert schedule[6].payment == Decimal("932.91")  # 888.49 * 1.05
    assert {row.payment for row in schedule[6:-1]} == {Decimal("932.91")}
    assert all(row.readjusted_by is None for row in schedule[7:])
    assert schedule[-1].balance == Decimal("0.00")


def test_a_readjustment_between_due_dates_applies_to_the_next_installment():
    schedule = _price_12_readjusted(Readjustment(date=date(2026, 3, 20), percent=Decimal("2")))

    assert schedule[2].readjusted_by is None
    assert schedule[3].readjusted_by == Decimal("2")


def test_readjustments_falling_on_one_installment_combine():
    schedule = _price_12_readjusted(
        Readjustment(date=date(2026, 4, 10), percent=Decimal("10")),
        Readjustment(date=date(2026, 4, 1), percent=Decimal("-10")),
    )

    # 1.10 * 0.90 = 0.99, a 1% correction down.
    assert schedule[3].readjusted_by == Decimal("-1")
    assert schedule[3].payment == Decimal("879.61")


def test_a_readjustment_after_the_term_changes_nothing():
    assert _price_12_readjusted(Readjustment(date=date(2027, 6, 1), percent=Decimal("5"))) == _price_12_readjusted()


def test_a_sac_readjustment_corrects_the_fixed_principal():
    schedule = build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="sac",
        readjustments=[Readjustment(date=date(2026, 7, 10), percent=Decimal("10"))],
    )

    assert {row.principal for row in schedule[:6]} == {Decimal("1000.00")}
    assert {row.principal for row in schedule[6:-1]} == {Decimal("1100.00")}
    # 6,000 left, corrected by 10%: 6,600, paid off by the last installment.
    assert sum(row.principal for row in schedule[6:]) == Decimal("6600.00")
    assert schedule[-1].balance == Decimal("0.00")


def test_a_loan_that_follows_its_indexed_contract_is_on_schedule():
    schedule = _price_12_readjusted(Readjustment(date=date(2026, 7, 10), percent=Decimal("5")))
    # The ledger after the seventh payment holds what the corrected contract says.
    owed = schedule[6].balance

    summary = summarize(schedule, actual_balance=owed, today=date(2026, 7, 20), method="price", rate=Decimal("0.01"))

    assert summary.ahead_by == 0
    assert summary.next_payment == schedule[7]
    # Paying the corrected installment ends the loan when the contract does.
    assert summary.projected_payoff_date == summary.payoff_date


def _zero_rate_1200(*readjustments: Readjustment):
    return build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
        readjustments=readjustments,
    )


def test_a_readjustment_not_yet_in_force_leaves_the_projection_alone():
    # 600 owed on June 20 and a +100% correction dated July 10: today the
    # balance still holds no correction, so neither does the payment.
    schedule = _zero_rate_1200(Readjustment(date=date(2026, 7, 10), percent=Decimal("100")))

    summary = summarize(schedule, actual_balance=Decimal("600"), today=date(2026, 6, 20), method="price", rate=Decimal("0"))

    assert summary.projected_payoff_date == date(2026, 12, 10)


def test_a_readjustment_of_the_last_installment_projects_with_the_corrected_payment():
    # On the last due date, a +100% correction doubles both the 100 left and the payment.
    schedule = _zero_rate_1200(Readjustment(date=date(2026, 12, 10), percent=Decimal("100")))
    assert schedule[-1].payment == Decimal("200.00")

    summary = summarize(schedule, actual_balance=Decimal("200"), today=date(2026, 12, 10), method="price", rate=Decimal("0"))

    assert summary.projected_payoff_date == date(2026, 12, 10)


@pytest.mark.parametrize("method", ["price", "sac"])
def test_a_readjustment_already_in_force_stays_when_a_later_one_is_not(method: str):
    # 630 owed on June 20: the July installment carries a +5% correction from
    # June 15, already in the balance, and a +3% one from July 5, not yet.
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method=method,
        readjustments=[
            Readjustment(date=date(2026, 6, 15), percent=Decimal("5")),
            Readjustment(date=date(2026, 7, 5), percent=Decimal("3")),
        ],
    )

    summary = summarize(schedule, actual_balance=Decimal("630"), today=date(2026, 6, 20), method=method, rate=Decimal("0"))

    # Paying 105 a month, the 630 ends with the contract on December 10.
    assert summary.projected_payoff_date == date(2026, 12, 10)


@pytest.mark.parametrize("method", ["price", "sac"])
def test_readjustments_that_cancel_out_still_count_the_one_in_force(method: str):
    # +25% on June 15 is in the 750 owed on June 20; -20% on July 5 is not yet.
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method=method,
        readjustments=[
            Readjustment(date=date(2026, 6, 15), percent=Decimal("25")),
            Readjustment(date=date(2026, 7, 5), percent=Decimal("-20")),
        ],
    )

    summary = summarize(schedule, actual_balance=Decimal("750"), today=date(2026, 6, 20), method=method, rate=Decimal("0"))

    # Paying 125 a month, the 750 ends with the contract on December 10.
    assert summary.projected_payoff_date == date(2026, 12, 10)


@pytest.mark.parametrize("method", ["price", "sac"])
def test_a_readjustment_of_the_first_installment_not_yet_in_force(method: str):
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method=method,
        readjustments=[Readjustment(date=date(2026, 1, 10), percent=Decimal("100"))],
    )

    summary = summarize(schedule, actual_balance=Decimal("1200"), today=date(2026, 1, 1), method=method, rate=Decimal("0"))

    assert summary.projected_payoff_date == date(2026, 12, 10)


@pytest.mark.parametrize("method", ["price", "sac"])
@pytest.mark.parametrize(
    ("readjusted_on", "percent", "today", "owed"),
    [
        # In force since June 15, with the next installment still ahead: 600 * 1.05.
        (date(2026, 6, 15), "5", date(2026, 6, 20), "630"),
        # Dated after today: before the first payment, and between two of them.
        (date(2026, 1, 10), "100", date(2026, 1, 1), "1200"),
        (date(2026, 7, 10), "100", date(2026, 6, 20), "600"),
    ],
)
def test_the_comparison_uses_the_readjustments_in_force_today(method, readjusted_on, percent, today, owed):
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method=method,
        readjustments=[Readjustment(date=readjusted_on, percent=Decimal(percent))],
    )

    summary = summarize(schedule, actual_balance=Decimal(owed), today=today, method=method, rate=Decimal("0"))

    assert summary.scheduled_balance == Decimal(owed)
    assert summary.ahead_by == 0


def _price_12000():
    return build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
    )


def test_a_loan_on_schedule_projects_what_the_contract_says():
    schedule = _price_12000()

    summary = summarize(schedule, actual_balance=schedule[2].balance, today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))

    assert summary.projected_next_payment == summary.next_payment == schedule[3]
    assert summary.projected_remaining_payments == summary.remaining_payments == 9


def test_a_loan_ahead_splits_the_next_payment_on_what_is_really_owed():
    schedule = _price_12000()
    payment = schedule[0].payment  # 1,066.19

    # Half the contract's balance after an extra payment.
    summary = summarize(schedule, actual_balance=Decimal("4000"), today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))
    projected = summary.projected_next_payment
    assert projected is not None

    # The contract still asks the same payment; on 4,000 owed, 40 of it is interest.
    assert summary.next_payment == schedule[3]
    assert projected.number == 4
    assert projected.due_date == date(2026, 4, 10)
    assert projected.payment == payment
    assert projected.interest == Decimal("40.00")
    assert projected.principal == payment - Decimal("40.00")
    assert projected.balance == Decimal("4000") - (payment - Decimal("40.00"))
    # Four payments clear 4,000 at 1,066.19; the contract still counts nine.
    assert summary.remaining_payments == 9
    assert summary.projected_remaining_payments == 4
    assert summary.projected_payoff_date == date(2026, 7, 10)
    # The interest the four payments carry: 40.00 + 29.74 + 19.37 + 8.91.
    assert summary.projected_remaining_interest == Decimal("98.02")


def test_the_last_payment_asks_only_for_what_is_left():
    summary = summarize(_price_12000(), actual_balance=Decimal("500"), today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))
    projected = summary.projected_next_payment
    assert projected is not None

    assert projected.principal == Decimal("500")
    assert projected.payment == Decimal("505.00")
    assert projected.balance == Decimal("0.00")
    assert summary.projected_remaining_payments == 1


def test_a_sac_loan_ahead_keeps_its_principal_and_pays_interest_on_the_real_balance():
    schedule = build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="sac",
    )

    summary = summarize(schedule, actual_balance=Decimal("5000"), today=date(2026, 3, 20), method="sac", rate=Decimal("0.01"))
    projected = summary.projected_next_payment
    assert projected is not None

    assert projected.principal == Decimal("1000.00")
    assert projected.interest == Decimal("50.00")
    assert projected.payment == Decimal("1050.00")
    assert summary.projected_remaining_payments == 5
    assert summary.projected_remaining_interest == Decimal("150.00")  # 50 + 40 + 30 + 20 + 10


def test_no_projection_when_the_payment_does_not_cover_the_interest():
    summary = summarize(_price_12000(), actual_balance=Decimal("200000"), today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))

    assert summary.projected_next_payment is None
    assert summary.projected_remaining_payments is None
    assert summary.projected_payoff_date is None


def test_a_paid_off_loan_projects_no_payment():
    summary = summarize(_price_12000(), actual_balance=Decimal("0"), today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))

    assert summary.projected_next_payment is None
    assert summary.projected_remaining_payments is None


def test_a_sac_projection_beyond_the_horizon_gives_up():
    schedule = build_schedule(
        principal=Decimal("600"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=600,
        first_payment_date=date(2026, 1, 10),
        method="sac",
    )

    # At 1.00 of principal a month, 10,000,000 takes far longer than the horizon.
    summary = summarize(schedule, actual_balance=Decimal("10000000"), today=date(2026, 1, 1), method="sac", rate=Decimal("0.01"))

    assert summary.projected_remaining_payments is None
    assert summary.projected_payoff_date is None


def test_the_projection_and_the_next_payment_round_interest_alike():
    # 125.01 a month on 10,000.40 at 1.25%: the interest rounds to 125.01 and eats the payment.
    schedule = build_schedule(
        principal=Decimal("9995"),
        rate_percent=Decimal("1.25"),
        rate_period="monthly",
        term_months=600,
        first_payment_date=date(2026, 1, 10),
        method="price",
    )
    assert schedule[0].payment == Decimal("125.01")

    summary = summarize(schedule, actual_balance=Decimal("10000.40"), today=date(2026, 1, 1), method="price", rate=Decimal("0.0125"))

    assert summary.projected_next_payment is None
    assert summary.projected_remaining_payments is None


@pytest.mark.parametrize("method", ["price", "sac"])
def test_a_long_loan_on_schedule_counts_the_contracts_payments(method: str):
    # 30 years at 12% a year: the last Price installment takes 13.43 of rounding.
    schedule = build_schedule(
        principal=Decimal("100000"),
        rate_percent=Decimal("12"),
        rate_period="yearly_nominal",
        term_months=360,
        first_payment_date=date(2024, 1, 5),
        method=method,
    )

    summary = summarize(
        schedule,
        actual_balance=schedule[119].balance,
        today=schedule[120].due_date,
        method=method,
        rate=monthly_rate(Decimal("12"), "yearly_nominal"),
    )

    assert summary.projected_remaining_payments == summary.remaining_payments == 240
    assert summary.projected_payoff_date == summary.payoff_date


def test_the_next_payment_takes_the_readjustment_dated_on_it():
    schedule = build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
        readjustments=[Readjustment(date=date(2026, 4, 10), percent=Decimal("10"))],
    )

    # On schedule on March 20, before the 10% readjustment of April 10.
    summary = summarize(schedule, actual_balance=schedule[2].balance, today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))

    assert summary.projected_next_payment == summary.next_payment == schedule[3]
    assert schedule[3].payment == Decimal("1172.81")


def test_a_readjustment_ahead_of_today_leaves_the_last_rounding_alone():
    def summary_with(*readjustments: Readjustment):
        schedule = build_schedule(
            principal=Decimal("10000"),
            rate_percent=Decimal("1.5"),
            rate_period="monthly",
            term_months=600,
            first_payment_date=date(2026, 1, 1),
            method="price",
            readjustments=readjustments,
        )
        return summarize(schedule, actual_balance=Decimal("10000"), today=date(2026, 1, 1), method="price", rate=Decimal("0.015"))

    plain = summary_with()
    readjusted_ahead = summary_with(Readjustment(date=date(2026, 2, 1), percent=Decimal("10")))

    assert plain.projected_remaining_payments == 600
    assert readjusted_ahead.projected_remaining_payments == 600


@pytest.mark.parametrize("method", ["price", "sac"])
def test_the_last_payment_of_a_loan_on_schedule_clears_it(method: str):
    schedule = build_schedule(
        principal=Decimal("100000"),
        rate_percent=Decimal("12"),
        rate_period="yearly_nominal",
        term_months=360,
        first_payment_date=date(2024, 1, 5),
        method=method,
    )
    last = schedule[-1]

    summary = summarize(
        schedule,
        actual_balance=last.balance_before,
        today=last.due_date,
        method=method,
        rate=monthly_rate(Decimal("12"), "yearly_nominal"),
    )

    projected = summary.projected_next_payment
    assert projected is not None
    assert projected.payment == last.payment
    assert projected.balance == Decimal("0.00")
    assert summary.projected_remaining_payments == 1


def test_the_last_payment_clears_a_readjustment_dated_on_it():
    schedule = build_schedule(
        principal=Decimal("100000"),
        rate_percent=Decimal("12"),
        rate_period="yearly_nominal",
        term_months=360,
        first_payment_date=date(2024, 1, 5),
        method="price",
        readjustments=[Readjustment(date=date(2053, 12, 5), percent=Decimal("10"))],
    )
    last = schedule[-1]

    # The day before the last due date, the 10% on it is not in the balance yet.
    summary = summarize(
        schedule,
        actual_balance=Decimal("1026.51"),
        today=date(2053, 12, 4),
        method="price",
        rate=monthly_rate(Decimal("12"), "yearly_nominal"),
    )

    projected = summary.projected_next_payment
    assert projected is not None
    assert projected.payment == last.payment
    assert projected.balance == Decimal("0.00")


@pytest.mark.parametrize("method", ["price", "sac"])
def test_a_loan_on_schedule_projects_the_rest_of_its_contract(method: str):
    # Readjustments behind today and ahead of it: the rows ahead take them as the contract does.
    schedule = build_schedule(
        principal=Decimal("100000"),
        rate_percent=Decimal("9"),
        rate_period="yearly_effective",
        term_months=240,
        first_payment_date=date(2024, 7, 15),
        method=method,
        readjustments=[
            Readjustment(date=date(2025, 6, 15), percent=Decimal("5.32")),
            Readjustment(date=date(2026, 6, 15), percent=Decimal("4.72")),
            Readjustment(date=date(2027, 6, 15), percent=Decimal("4.10")),
        ],
    )

    summary = summarize(
        schedule,
        actual_balance=schedule[29].balance,
        today=date(2026, 12, 20),
        method=method,
        rate=monthly_rate(Decimal("9"), "yearly_effective"),
    )

    assert list(summary.projected_installments) == schedule[30:]
    assert summary.projected_remaining_interest == sum(row.interest for row in schedule[30:])


def test_the_projected_rows_are_the_figures_the_summary_shows():
    schedule = _price_12000()

    summary = summarize(schedule, actual_balance=Decimal("4000"), today=date(2026, 3, 20), method="price", rate=Decimal("0.01"))

    rows = summary.projected_installments
    assert rows[0] == summary.projected_next_payment
    assert [row.number for row in rows] == [4, 5, 6, 7]
    assert len(rows) == summary.projected_remaining_payments
    assert rows[-1].due_date == summary.projected_payoff_date == date(2026, 7, 10)
    assert rows[-1].balance == Decimal("0.00")
    assert sum(row.interest for row in rows) == summary.projected_remaining_interest
    # Each row starts from what the one before left.
    for before, row in zip(rows, rows[1:]):
        assert row.interest == (before.balance * Decimal("0.01")).quantize(Decimal("0.01"))
        assert row.balance == before.balance - row.principal


def test_a_readjustment_ahead_corrects_the_projected_rows_from_its_date():
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
        readjustments=[Readjustment(date=date(2026, 9, 10), percent=Decimal("10"))],
    )

    # 400 owed on June 20 against 600 on the contract: four payments of 100 left.
    summary = summarize(schedule, actual_balance=Decimal("400"), today=date(2026, 6, 20), method="price", rate=Decimal("0"))

    rows = summary.projected_installments
    # July and August pay 100 each; September's +10% turns the 200 left into 220, at 110 a month.
    assert [row.payment for row in rows] == [Decimal("100.00"), Decimal("100.00"), Decimal("110.00"), Decimal("110.00")]
    assert rows[2].readjusted_by == Decimal("10")
    assert summary.projected_payoff_date == date(2026, 10, 10)


def test_a_loan_behind_past_its_term_projects_rows_after_the_last_one():
    schedule = _price_12()
    payment = schedule[0].payment

    summary = summarize(schedule, actual_balance=payment * 2, today=date(2027, 1, 5), method="price", rate=Decimal("0.01"))

    rows = summary.projected_installments
    assert summary.next_payment is None
    assert summary.projected_next_payment == rows[0]
    assert [(row.number, row.due_date) for row in rows] == [(13, date(2027, 1, 10)), (14, date(2027, 2, 10)), (15, date(2027, 3, 10))]
    assert all(row.readjusted_by is None for row in rows)
    assert rows[-1].balance == Decimal("0.00")


@pytest.mark.parametrize("method", ["price", "sac"])
@pytest.mark.parametrize(
    ("today", "first_due"),
    [
        # Two years after the term: the rows start at this month's due date, not the month after the term.
        (date(2026, 12, 18), date(2026, 12, 31)),
        # Past this month's due date: the next one.
        (date(2026, 12, 31), date(2026, 12, 31)),
        (date(2027, 1, 1), date(2027, 1, 31)),
        # A short month keeps the contract's day as far as it goes.
        (date(2027, 2, 1), date(2027, 2, 28)),
    ],
)
def test_long_past_its_term_a_loan_projects_no_date_before_today(method: str, today: date, first_due: date):
    schedule = build_schedule(
        principal=Decimal("5000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2024, 1, 31),
        method=method,
    )

    summary = summarize(schedule, actual_balance=Decimal("1000"), today=today, method=method, rate=Decimal("0.01"))

    rows = summary.projected_installments
    assert rows
    assert rows[0].due_date == first_due
    assert all(row.due_date >= today for row in rows)
    assert summary.projected_payoff_date is not None and summary.projected_payoff_date >= today
    # The number keeps counting the contract's months.
    assert rows[0].number == (first_due.year - 2024) * 12 + first_due.month
    assert rows[-1].balance == Decimal("0.00")


def test_a_loan_owing_its_whole_principal_past_its_term_charges_interest_from_today():
    # The QA case: R$ 5.000 still owed on a 12-month Price loan that ended on 2024-12-31.
    schedule = build_schedule(
        principal=Decimal("5000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2024, 1, 31),
        method="price",
    )

    summary = summarize(
        schedule, actual_balance=Decimal("5000"), today=date(2026, 12, 18), method="price", rate=Decimal("0.01")
    )

    rows = summary.projected_installments
    assert rows[0].due_date == date(2026, 12, 31)
    assert rows[0].interest == Decimal("50.00")
    assert summary.projected_payoff_date == rows[-1].due_date
    # The "next payment" card shows that first row instead of a dash.
    assert summary.next_payment is None
    assert summary.projected_next_payment == rows[0]
    assert summary.projected_remaining_interest == sum((row.interest for row in rows), Decimal("0"))
    assert rows[-1].balance == Decimal("0.00")


@pytest.mark.parametrize("method", ["price", "sac"])
def test_past_its_term_a_loan_keeps_the_readjustment_of_its_last_installment(method: str):
    # +10% on the last installment turns 100 a month into 110.
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method=method,
        readjustments=[Readjustment(date=date(2026, 12, 10), percent=Decimal("10"))],
    )

    summary = summarize(schedule, actual_balance=Decimal("550"), today=date(2027, 1, 1), method=method, rate=Decimal("0"))

    assert [row.payment for row in summary.projected_installments] == [Decimal("110.00")] * 5
    assert summary.projected_payoff_date == date(2027, 5, 10)


def test_no_projected_rows_when_the_payment_does_not_cover_the_interest():
    schedule = _price_12()

    summary = summarize(schedule, actual_balance=Decimal("100000"), today=date(2026, 4, 1), method="price", rate=Decimal("0.01"))

    assert summary.projected_installments == ()
    assert summary.projected_remaining_payments is None


def test_many_readjustments_ahead_rebuild_the_contract_at_most_twice(monkeypatch: pytest.MonkeyPatch):
    from app.services import loan_schedule

    readjustments = [Readjustment(date=add_months(date(2026, 1, 10), i), percent=Decimal("0.1")) for i in range(600)]
    schedule = build_schedule(
        principal=Decimal("1000000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=600,
        first_payment_date=date(2026, 1, 10),
        method="price",
        readjustments=readjustments,
    )
    builds = 0
    real_build = loan_schedule.build_schedule

    def counting_build(**kwargs):
        nonlocal builds
        builds += 1
        return real_build(**kwargs)

    monkeypatch.setattr(loan_schedule, "build_schedule", counting_build)

    summary = summarize(schedule, actual_balance=schedule[0].balance_before, today=date(2025, 12, 1), method="price", rate=Decimal("0.01"))

    # One rebuild per row would be 600 contracts of 600 months on every read.
    assert builds <= 2
    assert list(summary.projected_installments) == schedule


def test_a_paid_off_loan_past_its_term_projects_no_next_payment():
    summary = summarize(_price_12(), actual_balance=Decimal("0"), today=date(2027, 1, 5), method="price", rate=Decimal("0.01"))

    assert summary.next_payment is None
    assert summary.projected_next_payment is None


def test_project_payments_between_matches_contract_installments_when_on_schedule():
    schedule = _price_12()
    # Start right after installment 1 (due 2026-01-10); installments 2, 3, 4 fall in (2026-01-10, 2026-04-10].
    rows = project_payments_between(
        schedule,
        starting_balance=schedule[0].balance,
        balance_date=date(2026, 1, 10),
        today=date(2026, 4, 10),
        method="price",
        rate=Decimal("0.01"),
    )

    assert [row.number for row in rows] == [2, 3, 4]
    assert [row.principal for row in rows] == [schedule[1].principal, schedule[2].principal, schedule[3].principal]
    assert rows[-1].balance == schedule[3].balance


def test_project_payments_between_projects_from_lower_balance_and_stops_at_zero():
    schedule = _price_12()
    # Only 1500 left on 2026-01-01: two installments pay it off before April.
    rows = project_payments_between(
        schedule,
        starting_balance=Decimal("1500"),
        balance_date=date(2026, 1, 1),
        today=date(2026, 6, 1),
        method="price",
        rate=Decimal("0.01"),
    )

    assert len(rows) == 2
    assert rows[0].due_date == date(2026, 1, 10)
    assert rows[0].interest == Decimal("15.00")
    assert rows[0].principal == Decimal("873.49")
    assert rows[1].due_date == date(2026, 2, 10)
    assert rows[1].balance == Decimal("0.00")
    assert sum((row.principal for row in rows), Decimal("0")) == Decimal("1500.00")


def test_project_payments_between_supports_sac_and_edge_cases():
    sac = build_schedule(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="sac",
    )

    rows = project_payments_between(
        sac,
        starting_balance=Decimal("2500"),
        balance_date=date(2026, 1, 1),
        today=date(2026, 5, 1),
        method="sac",
        rate=Decimal("0.01"),
    )
    assert [row.principal for row in rows] == [Decimal("1000.00"), Decimal("1000.00"), Decimal("500.00")]
    assert rows[-1].balance == Decimal("0.00")

    # Balance date on or after today, zero balance, or negative amortization yields nothing.
    assert project_payments_between(
        sac, starting_balance=Decimal("2500"), balance_date=date(2026, 5, 1), today=date(2026, 5, 1), method="sac", rate=Decimal("0.01")
    ) == []
    assert project_payments_between(
        sac, starting_balance=Decimal("0"), balance_date=date(2026, 1, 1), today=date(2026, 5, 1), method="sac", rate=Decimal("0.01")
    ) == []
    assert project_payments_between(
        _price_12(), starting_balance=Decimal("100000"), balance_date=date(2026, 1, 1), today=date(2026, 5, 1), method="price", rate=Decimal("0.01")
    ) == []


def test_project_payments_between_advances_past_term_installments_beyond_balance_date():
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2025, 1, 10),
        method="sac",
    )

    rows = project_payments_between(
        schedule,
        starting_balance=Decimal("250"),
        balance_date=date(2026, 11, 1),
        today=date(2026, 12, 27),
        method="sac",
        rate=Decimal("0"),
    )

    assert [row.due_date for row in rows] == [date(2026, 11, 10), date(2026, 12, 10)]
    assert [row.number for row in rows] == [23, 24]
    assert [row.principal for row in rows] == [Decimal("100.00"), Decimal("100.00")]
    assert rows[-1].balance == Decimal("50.00")

    # On the due date itself, only the following month falls strictly after balance_date.
    after_due = project_payments_between(
        schedule,
        starting_balance=Decimal("250"),
        balance_date=date(2026, 11, 10),
        today=date(2026, 12, 27),
        method="sac",
        rate=Decimal("0"),
    )
    assert [row.due_date for row in after_due] == [date(2026, 12, 10)]
    assert [row.principal for row in after_due] == [Decimal("100.00")]
    assert after_due[-1].balance == Decimal("150.00")


def test_readjustment_deltas_preserve_each_effective_date_and_ending_balance():
    schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="sac",
        readjustments=[
            Readjustment(date=date(2026, 1, 15), percent=Decimal("10")),
            Readjustment(date=date(2026, 1, 20), percent=Decimal("-10")),
        ],
    )

    # Through Feb 10: installment 2 carries both readjustments on their own dates.
    rows = project_payments_between(
        schedule,
        starting_balance=Decimal("1200"),
        balance_date=date(2026, 1, 1),
        today=date(2026, 2, 10),
        method="sac",
        rate=Decimal("0"),
    )
    assert [row.due_date for row in rows] == [date(2026, 1, 10), date(2026, 2, 10)]
    assert readjustment_deltas(rows[1].balance_before, rows[1].readjustments) == [
        (date(2026, 1, 15), Decimal("110.00")),
        (date(2026, 1, 20), Decimal("-121.00")),
    ]

    # Mid-month on Jan 25 (before installment 2): in_force_readjustments also returns both dates.
    in_force = in_force_readjustments(
        schedule,
        balance=Decimal("1100"),
        balance_date=date(2026, 1, 1),
        today=date(2026, 1, 25),
    )
    assert in_force == [
        (date(2026, 1, 15), Decimal("110.00")),
        (date(2026, 1, 20), Decimal("-121.00")),
    ]


def test_projection_distinguishes_coverage_halt_from_projection_limit_and_preserves_readjustments():
    from app.services.loan_schedule import project_payments_between_with_reason

    # 1. Coverage halt: 10,000 @ 1%/mo Price (~888.49/mo) cannot cover interest on 100,000 (1,000/mo).
    schedule = build_schedule(
        principal=Decimal("10000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(2026, 1, 10),
        method="price",
        readjustments=[
            Readjustment(date=date(2026, 1, 5), percent=Decimal("10")),
            Readjustment(date=date(2026, 2, 5), percent=Decimal("-5")),
            Readjustment(date=date(2026, 3, 20), percent=Decimal("3")),
        ],
    )
    rows, reason = project_payments_between_with_reason(
        schedule,
        starting_balance=Decimal("100000"),
        balance_date=date(2026, 1, 1),
        today=date(2026, 3, 15),
        method="price",
        rate=Decimal("0.01"),
    )
    assert rows == []
    assert reason == "payment_below_interest"

    # Passing after_due_date=balance_date preserves all effective readjustments in (balance_date, today].
    in_force = in_force_readjustments(
        schedule,
        balance=Decimal("100000"),
        balance_date=date(2026, 1, 1),
        today=date(2026, 3, 15),
        after_due_date=date(2026, 1, 1),
    )
    assert in_force == [
        (date(2026, 1, 5), Decimal("10000.00")),
        (date(2026, 2, 5), Decimal("-5500.00")),
    ]

    # 2. Projection limit: > _MAX_PROJECTION_MONTHS with remaining balance returns "projection_limit".
    from app.services.loan_schedule import _MAX_PROJECTION_MONTHS

    long_schedule = build_schedule(
        principal=Decimal("1200"),
        rate_percent=Decimal("0"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=date(1900, 1, 10),
        method="sac",
    )
    capped_rows, capped_reason = project_payments_between_with_reason(
        long_schedule,
        starting_balance=Decimal("200000"),
        balance_date=date(1899, 12, 15),
        today=date(2026, 12, 27),
        method="sac",
        rate=Decimal("0"),
    )
    assert len(capped_rows) == _MAX_PROJECTION_MONTHS
    assert capped_reason == "projection_limit"
