# 0100. A read can ask for the other card accounting mode

- Status: Accepted
- Date: 2026-12-12
- Amends: 0018, 0085

## Context

The card accounting mode (ADR 0018) is one setting for the whole instance, changed by an administrator. The dashboard's detailed view puts a month's spending beside what left the accounts, and the two differ by exactly that mode: a purchase counts on its day, or when its bill is due. A person comparing them needs to see both, and should not have to change everyone's reports to do it.

## Decision

- `GET /api/dashboard/summary`, `GET /api/dashboard/projected-transactions` and `GET /api/transactions` take an optional `accounting_mode` (`cash` or `accrual`). It applies to that response only and is never stored on the server. Without it, the instance's setting decides, as before. In the summary it applies to every part of a total, the viewer's shares of other workspaces' rows included, in the nominal and the converted figure alike.
- The month sheet (`backend/app/services/month_sheet_service.py`) does not read the mode at all. It follows the accounts: a card counts once, by the bill due in the month.
- In that sheet a month's result holds only what left the accounts in the month: a bill paid earlier or later stays listed by its due date, and the payment is named in the month it was made. What a card still owes from bills due before the current month is carried into the current month only, since the months ahead open without it.
  A bill is carried for as long as the account's page shows a published one (`RECENT_BILL_DAYS` from its due date), and a closed card carries none.
- The part of a row linked as a reimbursement (ADR 0033) is listed among the sheet's other movements, not as income or money back on spending; the spending it paid back stays whole, since the sheet follows what left the accounts. No balance or forecast changes with a link.
- A synced card with no published bills (ADR 0085) is read from the rows of its credit line, by the sheet for the whole line and by the account's page card by card. Each payment pays what had been charged by its day, the oldest bill first, and money beyond that paid rows the history lacks. A synthetic opening debt is the bill that closed before the history: it takes payments first for one cycle and is never carried. A synthetic opening credit stands for payments the bank did not list: when a payment arrives, it first covers what is more than 10 days past due, which leaves room for a late payment and stays short of a cycle. What is carried, or read as paid ahead, is never more than the whole ledger, opening balance included, says, so a payment the bank did not list is not asked for again and one for older debt does not pay newer purchases.
- Two limits of that reading are known. On a credit line where some cards have published bills and others do not, what a payment on a card without them pays beyond the rows does not reach the published bills. The ledger limit is the line's and takes off its oldest debt first, on whichever card, so with only some of the line's cards chosen what is left can show on the wrong one.
- A card payment both sides still hold as pending, on a connected account whose balance the bank has already charged, is not taken from the sheet's expected balance again. The account's page still shows it as processing (ADR 0085).
- The choice made on the dashboard is remembered in the browser. Reports, budgets and every other reader keep the instance's mode.

## Consequences

- A total opened from the dashboard's detailed view passes the same mode to its drill-down, so the list adds up to the figure that was clicked.
- A cached response is keyed by the mode it was asked in.

## Enforced by

`tests/test_month_sheet.py`, `tests/test_credit_card_accounting_mode.py`.
