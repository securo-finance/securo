# 0094. A holding's payouts live in their own table and can be linked to the credits that brought them in

- Status: Proposed
- Date: 2026-12-15
- Origin: issue #2457 (related: #700, #828, #1334)

## Context

A dividend, interest on equity or a coupon reaches Securo as a credit in an account, and nothing ties it to the holding that paid it, so a holding's return leaves out what it paid and there is no record of income per holding. The holding's ledger, `asset_transactions`, holds buys, sells and splits, and about a hundred readers (position replay, sold detection, sync reconciliation, price history, performance, the "Invested" line, import, backups) assume every row is a trade: a non-empty ledger with no buy would read as a holding with no units.

## Decision

- A payout is a row of `asset_incomes` (`backend/app/models/asset_income.py`), not of `asset_transactions`: its type (`dividend`, `interest_on_equity`, `interest`, `other`), gross `amount` and `tax_withheld` in the asset's currency, the payment `date` and an optional `ex_date`. It moves no units, cost or average price, and no reader of the trade ledger sees it. The holding shows the two side by side.
- A payout can be entered on the holding, or made by linking a credit to one or more holdings (`cash_transaction_id`, and `cash_amount`, the part of the credit in its currency). `backend/app/services/asset_income_service.py` is the only writer of links. Its rules: only a credit outside a transfer, holdings of the credit's own workspace, each holding once per credit, and the parts never above the credit. What reached the account is the part converted to the asset's currency on the credit's date; the gross is that plus the tax the user adds.
- Linking never changes the credit: cash reports go on reading it by its category, and asset reports read the payout, so nothing is counted twice.
- A linked credit is never paired as a transfer, and a manual edit that would flip it or shrink it below its links is refused. A sync is not refused; the link then shows more linked than the credit holds. Deleting the credit deletes the payouts it backed.
- Holdings synced from a connection accept payouts: the provider owns the units, and a payout moves none.
- Routes in `backend/app/api/asset_incomes.py`, all under `/api/assets` so the assets module gate and the `assets` access-token scope cover them, the link routes (`GET`/`PUT /api/assets/income-links/{transaction_id}`) included.

## Consequences

- Until performance counts payouts (a later change in #2457), a holding shows the income it received next to its return, not a total return.
- A reader that wants a holding's whole history (performance, an income report) reads two tables.
- Backups carry `asset_incomes` with its links.

## Enforced by

`tests/test_asset_income.py` covers the rules, the refused edits, the write gate and the cascade; `tests/test_backup_money_tables.py` the round trip through a backup.
