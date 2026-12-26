# 0100. A read can ask for the other card accounting mode

- Status: Accepted
- Date: 2026-12-12
- Amends: 0018

## Context

The card accounting mode (ADR 0018) is one setting for the whole instance, changed by an administrator. The dashboard's detailed view puts a month's spending beside what left the accounts, and the two differ by exactly that mode: a purchase counts on its day, or when its bill is due. A person comparing them needs to see both, and should not have to change everyone's reports to do it.

## Decision

- `GET /api/dashboard/summary`, `GET /api/dashboard/projected-transactions` and `GET /api/transactions` take an optional `accounting_mode` (`cash` or `accrual`). It applies to that response only and is never stored on the server. Without it, the instance's setting decides, as before. In the summary it applies to every part of a total, the viewer's shares of other workspaces' rows included, in the nominal and the converted figure alike.
- The month sheet (`backend/app/services/month_sheet_service.py`) does not read the mode at all. It follows the accounts: a card counts once, by the bill due in the month.
- In that sheet a month's result holds only what left the accounts in the month: a bill paid earlier or later stays listed by its due date, and the payment is named in the month it was made. What a card still owes from bills due before the current month is carried into the current month only, since the months ahead open without it.
- The choice made on the dashboard is remembered in the browser. Reports, budgets and every other reader keep the instance's mode.

## Consequences

- A total opened from the dashboard's detailed view passes the same mode to its drill-down, so the list adds up to the figure that was clicked.
- A cached response is keyed by the mode it was asked in.

## Enforced by

`tests/test_month_sheet.py`, `tests/test_credit_card_accounting_mode.py`.
