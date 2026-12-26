# 0086. The category decides whether a credit is income or money back

- Status: Accepted
- Date: 2026-12-11
- Extends: [0033](0033-reimbursement-allocations.md)
- Origin: #1177

## Context

Every credit counted as income. A refund into checking, a friend paying back half a dinner, or an employer reimbursing a trip raised income and left the spending it repaid untouched, even when the person filed it under that spending's category. Budgets disagreed with the dashboard: they netted every credit in a category, income categories included, while the dashboard counted only debits. Reimbursement links (ADR 0033) net a credit against chosen expenses, but they take a link per credit.

## Decision

- **A flag on the category says what its credits are.** `Category.is_income`: a credit (or category line) in a category with the flag is income. A credit in any other category is money back on that category's spending and nets against it in the same period. An uncategorised credit stays income, so nothing changes for someone who does not categorise.
- **One definition.** `is_money_back`, `is_income`, `income_amount` and `money_back_amount` in `backend/app/services/_query_filters.py`, with the Python twins `pnl_direction` and `user_pnl_directions` for rows already loaded. The dashboard summary, trend and spending by category, the income and expenses report, budgets, the transaction list totals, the transaction calendar, the recurring month summary, the accountant export, plugin query reports and the assistant's totals read them. Money back is summed apart from debits and taken off the expense total, so each keeps its own sign handling.
- **Offsets follow the row.** What comes off a money-back credit (another member's share of it, a settlement it received, the counterpart side of a reimbursement allocation) comes off expenses, with the sign turned. The excess of an anchor paid back more than in full stays income in the anchor's category, as ADR 0033 has it; `NettingPart.row_type` tells it apart.
- **A share of another workspace's credit follows its owner's category.** The viewer's share of a money-back credit comes off their expenses. Under row security that category is hidden, so `securo_shared_classification` (ADR 0043) also answers whether a shared credit is money back, and how much of its lines is.
- **The defaults carry the flag.** New workspaces seed it on the categories of the default income group. Migration 169 sets it on existing categories named as the default salary category, or in a group named as the default income group, in every seeded language, and on every category whose transactions are all credits, so income kept in a category the person made does not turn into negative spending on the upgrade. A category that mixes credits and debits keeps the design above: it needs the flag set by hand, from the category dialog.

## Consequences

- Income can go down and expenses with it after the upgrade, for credits filed under spending categories. Income minus expenses does not change.
- A category can net below zero in a month when more came back than was spent. Spending by category still leaves such a category out, and its percentages count only the categories it shows. A month's expenses can be negative for the same reason; they are not floored at zero, so income minus expenses keeps the money.
- A category that so far only received refunds, with no spending in it, is marked as income by the upgrade and keeps counting as before until the person clears the flag.
- Restoring a backup from before migration 169 marks its categories the way the migration does.
- The cash flow report and an account's own summary still show money in and money out: a refund does arrive in the account.
- A plugin's query report leaves out a group that netted below zero, but its total counts it, so the total is the dashboard's. A code report still gets each transaction's type and category, not the flag.
- The category statement still shows each category's credits and debits apart, as before.

## Enforced by

`backend/tests/test_category_income_flag.py`, `backend/tests/test_category_is_income_migration.py`, `backend/tests/test_money_back_totals.py`, `backend/tests/test_shared_rows_classification_postgres.py`.
