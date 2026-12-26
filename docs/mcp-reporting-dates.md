# MCP reporting dates for card planning

`aggregate` accepts the same explicit `accounting_mode` as `list_transactions`.
Use `accrual` to attribute a card charge to its effective debit date. Reporting
overrides take priority over bill overrides, which take priority over the base
date. Both the period filter and day/month buckets use that same expression.
Omitting the option preserves the original purchase-date aggregate behavior.

For example, to total recorded card expenses due in a month:

```json
{
  "group_by": "account",
  "accounting_mode": "accrual",
  "from_date": "2027-01-01",
  "to_date": "2027-01-31",
  "tx_type": "expense",
  "status": "all",
  "exclude_transfers": true,
  "exclude_ignored": true,
  "include_opening_balance": false
}
```

Also pass `account_ids` from `list_accounts` to restrict the query to credit
cards. Refunds are credits; an expense-only total does not net refunds off.

`list_accounts` exposes `display_name`, `statement_close_day`, `payment_due_day`
and `shared_balance_group`. `list_transactions` exposes installment position,
series and purchase date, `effective_bill_date`, `bill_id`, `source`, `is_paid`
and `is_ignored`. Its optional `exclude_ignored` filter removes ignored rows
and rows whose category is ignored. It does not change the default ledger view.

These are recorded transactions, not a complete future bill guarantee. A bank
may not have imported every future installment yet; metadata makes that absence
visible. Do not count a card purchase and its checking-account bill payment as
two expenses. Do not interpret the card's total debt as this month's bill or
an estimated income as money already available.
