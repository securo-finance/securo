# 0094. A holding's payouts live in their own table and can be linked to the credits that brought them in

- Status: Proposed
- Date: 2026-12-15
- Origin: issue #2457 (related: #700, #828, #1334)

## Context

A dividend, interest on equity or a coupon reaches Securo as a credit in an account, and nothing ties it to the holding that paid it, so a holding's return leaves out what it paid and there is no record of income per holding. The holding's ledger, `asset_transactions`, holds buys, sells and splits, and about a hundred readers (position replay, sold detection, sync reconciliation, price history, performance, the "Invested" line, import, backups) assume every row is a trade: a non-empty ledger with no buy would read as a holding with no units.

## Decision

- A payout is a row of `asset_incomes` (`backend/app/models/asset_income.py`), not of `asset_transactions`. It moves no units, cost or average price, and no reader of the trade ledger sees it; the holding shows the two side by side.
- Its type is `dividend`, `interest_on_equity`, `interest`, `distribution` (a fund's or a distributing ETF's payout), `return_of_capital` (amortization, principal installments, capital given back) or `other`. Its figures are its own record, in its `currency` (the holding's when first recorded, kept afterwards): `amount` is the gross, the cash paid before the tax withheld at source, never a tax-slip gross-up or a franking credit; `tax_withheld` is that tax; an optional `ex_date`.
- A payout is entered on the holding, with its own `date`, or made by linking a credit to one or more holdings. A linked payout keeps no date: it is paid on its credit's date, read through the credit, so an edit, a sync or "posted today" moves it with nothing to follow. The credit supplies the part (`cash_amount`, in the credit's currency, capped by the credit), the date and whether the money is in; the table's check keeps the two shapes apart.
- `cash_basis` says what the credit is: `net` when the tax was already withheld (gross = the part plus the tax) or `gross` when the broker posts the tax as its own debit (the part is the gross). In another currency the part is converted at the market rate of the credit's date, unless the user states the broker's own figure; a kept link keeps its recorded figure while its part and basis stay the same, so a rate refreshed later never reconverts it by itself; changing either converts again at the rate stored for the credit's date, unless the broker's figure is stated. No rate refuses the link and asks for the figure.
- Received means: an entered payout once its date is reached (today or earlier), a linked one once its credit is posted, dated by today and not ignored. A pending or future credit can be linked and shows as not received yet. Received income leaves out `return_of_capital`; performance (a later change) counts it as a payout.
- What may be linked: a credit outside a transfer, with an amount, in the holding's workspace, not ignored, not a bookkeeping row (opening balance, settlement, mortgage principal: the sources reimbursements refuse too) and not part of a reimbursement; a reimbursement refuses a credit a payout is linked to. Each holding once per credit. `backend/app/services/asset_income_service.py` is the only writer of links.
- Several credits can be linked to one holding at once (`POST /api/assets/{asset_id}/income-links`): each becomes a payout of its own for its whole amount, with one type, basis and optional tax rate for all of them. A credit already linked, or that may not be linked, is skipped and counted, never overwritten, and does not stop the others. A pending credit is linked, as by hand; only a rule waits for it to post (ADR 0099). Missing exchange rates are fetched before any row is locked.
- Linking never changes the credit: cash reports read it by its category, asset reports read the payout, so nothing is counted twice. A linked credit is never paired as a transfer nor offered as one, and a manual edit that would flip it, change its currency or shrink it below its links is refused. When a bank charge takes over a recurring placeholder, or a sync corrects a credit, its payouts follow: parts above the new amount are shared out over it in whole cents, each keeping at least a cent and none growing; a changed currency or direction lets the payouts go, kept on their holdings on the credit's date. A sync that moves an account's credits to its connection's workspace releases their payouts the same way, since a link never crosses workspaces. Deleting the credit deletes the payouts it backed; a sync that drops a row, or removes one as a duplicate, keeps one a payout is linked to, and undoing an asset import keeps a holding that has payouts.
- Writers lock the row they write before reading it: an edit or delete reselects the payout `FOR UPDATE`; relinking locks the credit and the payouts it keeps and holds the holdings `FOR KEY SHARE`. An on-demand rate fetch never commits the caller's transaction.
- The chip naming a credit's holdings belongs to the assets module: the transactions routes attach it only when the workspace has the module. The guards above run whatever the module state, since a module turned off keeps its data.
- Holdings synced from a connection accept payouts: the provider owns the units, and a payout moves none.
- Routes in `backend/app/api/asset_incomes.py`, all under `/api/assets` so the assets module gate and the `assets` access-token scope cover them, the link routes (`GET`/`PUT /api/assets/income-links/{transaction_id}`) included. What a response says of a credit (its amount, its parts) is a transaction's data: a token needs the `transactions` scope too to read it, and a transaction names the holdings it pays out for only to a token with the `assets` scope. The links read carries a version; a save made from a form opened on another one, or with figures typed in a currency the payout is no longer recorded in, is refused with 409. Refusals carry a code (`asset_income_*`) the interface translates.

## Consequences

- Until performance counts payouts (a later change in #2457), a holding shows the income it received next to its return, not a total return.
- A reader that wants a holding's whole history (performance, an income report) reads two tables, and a linked payout's date through its credit.
- A credit is either a holding's income or money paid back, never both.
- Not covered yet: fees withheld from a payout, and a link spread over several lines (a payout reversed or refunded by the broker).
- Backups carry `asset_incomes` with its links, in format 1.3; a release refuses to restore a format newer than its own instead of leaving out the tables it does not know.

## Enforced by

`tests/test_asset_income.py` covers the rules, the refused edits, the write gate, the cascade, received, eligibility and the placeholder takeover; `tests/test_asset_income_bulk_link.py` linking several credits at once; `tests/test_backup_money_tables.py` the round trip through a backup.
