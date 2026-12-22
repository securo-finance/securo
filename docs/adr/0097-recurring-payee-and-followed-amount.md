# 0097. Recurring bills can require a payee and follow confirmed amounts

- Status: Accepted
- Date: 2026-12-09
- Origin: #2342
- Extends: [0008](0008-money-and-currencies.md), [0011](0011-logic-lives-in-services.md), [0077](0077-detected-recurring-records-when-transactions-land.md)

## Context

A recurring bill can have a generic bank description and a variable amount.
The normalized payee identifies the charge more reliably than that description,
and the latest confirmed charge is a useful projection for its next occurrence.
These settings must compose with the workspace's reconciliation rules rather
than introduce a second matching engine.

## Decision

- A bill has an optional workspace-scoped `payee_id` and a `follow_last_amount`
  switch, off by default. Existing bills keep their previous behavior.
- The bill policy adds the expected payee through
  `backend/app/services/reconciliation_rule_service.py`. The existing engine
  remains the decider; enabled rules, account, direction, currency, date and
  explicit workspace limits still apply. Payee identity replaces the shipped
  generic description similarity signal; explicit workspace similarity
  conditions remain authoritative.
- After ordinary matching strategies, an expected-payee bill can suggest an
  amount outside tolerance. This internal any-amount strategy is suggest-only
  and is not an editable workspace rule. Suggesting never rewrites a bill.
- A single service helper in `backend/app/services/recurring_match_service.py`
  follows confirmed, posted, nonignored real charges after a successful link,
  including suggestion acceptance. The latest payment wins: the bill records
  the day the amount it follows was paid (`last_followed_on`), because a
  filled placeholder keeps its occurrence's date. The first follow sets it, and
  an earlier payment never replaces it. Money is rounded at the column's Decimal scale, category
  templates are rescaled and cached primary amount/FX stamps are cleared.
- A sync follows each charge at once, so its later charges are matched
  against the amount the earlier ones moved the bill to. A card's own charges
  are the exception: one may be set aside at the end of the run as the mirror
  of its account's debit, so their follows (and the questions they retire) wait
  until then and run by payment day, without the charges set aside.
- Following runs on bank data for bills that opted in, so a sync follows
  whatever the person running it may write: it is the bank's word on a charge
  already linked, as linking and advancing the schedule were before.
- A charge in another currency is converted into the bill's own currency using
  an available stored rate for the charge date. Without a rate, the projection
  stays unchanged; matching does not invent a rate or fetch one externally.
- A bill with an expected payee is matched to a charge in the account's
  currency only at a stored rate, under its tolerance: its payee stands in for
  the description, so the amount is what tells its charge apart. Without a rate
  the charge is left for a person. Bills without one keep the rate-blind match
  of #1073.
- Accepting a suggested real charge suppresses a generated placeholder for the
  same occurrence by marking it ignored. Its notes and references remain, while
  balances and reports count the accepted real charge once. Acceptance answers
  the question as it was shown: a charge whose amount or currency changed since is
  `suggestion_stale`, and one still pending at the bank waits until it posts,
  since a withdrawn hold would leave the occurrence paid with no entry.
- Generation takes the bill's lock, as acceptance does, skipping a bill or a
  charge another request holds rather than waiting, so a placeholder never
  lands beside a charge accepted for its occurrence and a pointer never moves
  back behind one, whether the bill generates or only links. It reads the
  account and category from the bill as locked.
- Questions about an occurrence a posted charge pays are retired, skipping a
  sibling whose question or charge another request holds.
- Payee merges move the bill's expected payee to the surviving payee; deletion
  clears it. Read/write permissions and access-token scopes remain those of
  the existing recurring resource.

## Consequences

Forecasts and newly generated occurrences follow the most recent confirmed
amount only when requested. Out-of-tolerance charges require a person to accept
before they affect the projection. Detection still compares against the bill's
current amount band, so following a charge does not create a duplicate record.

## Enforced by

`backend/tests/test_reconciliation_service.py`,
`backend/tests/test_recurring_payee_follow_amount.py`,
`backend/tests/test_recurring_match_sync.py`,
`backend/tests/test_recurring_retire_lock_postgres.py`,
`backend/tests/test_recurring_generation_lock_postgres.py`,
`backend/tests/test_reconciliation_suggestion_scores.py`,
`backend/tests/test_recurring_detection.py`, and
`frontend/src/pages/recurring-form.test.tsx`.
