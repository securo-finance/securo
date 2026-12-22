# 0099. A rule can link a credit to a holding

- Status: Proposed
- Date: 2026-12-21
- Origin: issue #2457 (part 2; part 1 is ADR 0094)

## Context

ADR 0094 lets a credit be linked to the holding that paid it, by hand. Payouts arrive every month from a sync or an import, worded the same way each time by the same broker, so linking them by hand does not last. A rule can say which credits they are, but a rule's actions only wrote columns of the row itself; a link is a row of `asset_incomes`, written through `asset_income_service`.

## Decision

- A rule action `link_to_asset` (`RuleAssetLink` in `backend/app/schemas/rule.py`) names a holding (`asset_id`) and the payout's type. Which credits go to it is decided by the rule's ordinary conditions: description contains `JUROS S/ CAPITAL` and description contains `BBAS3` links to that holding. The action never looks a holding up in the text: a rule sorts by conditions the user can see, and no other action reads a value out of a description.
- `cash_basis` says what the credit is, as in the link dialog: the net (the tax was withheld before the cash arrived) or the gross (the broker posts the tax as a debit of its own). With `withholding_rate` the tax is worked out in the payout's currency, to the cent: net ÷ (1 − rate) − net, or gross × rate (`tax_for_rate` in `backend/app/services/asset_income_service.py`); without it no tax is recorded. The link dialog accepts a rate typed as "15%" and works it out the same way, in whole numbers so both record the same cent (`frontend/src/lib/withholding.ts`), saving only the amount.
- The action links the whole credit, and only a posted credit with no links yet. A pending row may still be changed or dropped by the bank, and a sync keeps a linked one, so it waits until it posts: by a sync, or confirmed by the user (`rule_service.link_posted_row`). A link made by hand or by an earlier rule is never replaced, as `set_category` leaves a chosen category.
- The link is written by `asset_income_service.link_whole_credit`, through `replace_links`, so a rule is refused everything a link made in the dialog is (ADR 0094), and `asset_income_service` stays the only writer of links.
- It runs once the rows are settled, after transfer detection, like `add_to_group`: a rules pass keeps the matching rules' link actions on the row, and `rule_service.settle_rows_by_rule` (which replaces `share_rows_by_rule` and also shares) links it through `rule_asset_links.link_rows`. The first matching rule, by priority, whose holding is still there and whose link is not refused links it. "Apply to existing" and "apply all rules" link the rows they match; neither removes a link.
- A batch locks the holdings it links to first, in id order (FOR KEY SHARE), as every write that locks several does, so the links of one batch cannot deadlock with a price refresh. A credit whose link is refused stays unlinked and the batch goes on.
- The action needs the assets module: a rule cannot be saved with it while the module is off, and a rule saved before links nothing while it is off. An access token needs `assets:write` to save, change, import or run a rule that links, and `assets:read` for the preview to name holdings, as for the link routes (ADR 0094).
- Restoring a backup checks only the action's shape, so a rule whose holding is not there restores and links nothing, and an edit checks a rule only when it changes what the rule does or switches it on.

## Consequences

- Each holding needs a rule of its own for each type of payout. The preview shows, row by row, the link each credit would get, with its gross and tax, or why it would get none.
- A recurring occurrence written as posted (a manual account) is linked at its expected amount; if a larger real credit takes it over, the payout keeps that amount, as any link does (ADR 0094), and the user raises it.
- An exported rule is skipped when imported into a workspace that does not have that holding, as any rule naming something missing is.

## Enforced by

`backend/tests/test_rule_link_to_asset.py` covers the rate on a net and a gross credit, credits refused, every path a rules pass runs on and the order after transfer detection, preview, apply to existing, apply all, access tokens, restore and validation; `backend/tests/test_rule_link_lock_order_postgres.py` the lock order; `frontend/src/lib/withholding.test.ts` the same rate cases on the frontend; `frontend/src/components/rule-dialog-link-to-asset.test.tsx` the dialog.
