# 0086. The category decides whether a credit is income or money back

- Status: Accepted
- Date: 2026-12-11
- Extends: [0033](0033-reimbursement-allocations.md)
- Origin: #1177

## Context

Every credit counted as income. A refund into checking, a friend paying back half a dinner, or an employer reimbursing a trip raised income and left the spending it repaid untouched, even when the person filed it under that spending's category. Budgets disagreed with the dashboard: they netted every credit in a category, income categories included, while the dashboard counted only debits. Reimbursement links (ADR 0033) net a credit against chosen expenses, but they take a link per credit.

## Decision

- **A flag on the category says what its credits are.** `Category.is_income`: a credit (or category line) in a category with the flag is income. A credit in any other category is money back on that category's spending and nets against it in the same period. An uncategorised credit stays income, so nothing changes for someone who does not categorise.
- **One definition.** `is_money_back`, `is_income`, `income_amount` and `money_back_amount` in `backend/app/services/_query_filters.py`, with the Python twins `pnl_direction` and `user_pnl_directions` for rows already loaded. The dashboard summary, trend and spending by category, the income and expenses report, budgets and the transaction list totals read them. Money back is summed apart from debits and taken off the expense total, so each keeps its own sign handling.
- **Offsets follow the row.** What comes off a money-back credit (another member's share of it, a settlement it received, the counterpart side of a reimbursement allocation) comes off expenses, with the sign turned. The excess of an anchor paid back more than in full stays income in the anchor's category, as ADR 0033 has it; `NettingPart.row_type` tells it apart.
- **The defaults carry the flag.** New workspaces seed it on the categories of the default income group. Migration 169 sets it on existing categories named as the default salary category, or in a group named as the default income group, in every seeded language. A category made for income elsewhere needs the flag set by hand, from the category dialog.

## Consequences

- Income can go down and expenses with it after the upgrade, for credits filed under spending categories. Income minus expenses does not change.
- A category can net below zero in a month when more came back than was spent. Spending by category still leaves such a category out.
- The category statement still shows each category's credits and debits apart, as before.

## Enforced by

`backend/tests/test_category_income_flag.py`.
