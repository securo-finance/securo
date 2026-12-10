# 0083. A card credit is a refund or a payment by the bank's word first

- Status: Accepted
- Date: 2026-12-10
- Extends: [0018](0018-transfers-and-card-accounting.md)
- Origin: #848

## Context

A refund and a bill payment both reach a credit card as a credit, and the bill needs them apart: a refund reduces what the cycle owes, a payment settles older debt first. The bill told them apart by the transfer pair and the category. A refund filed in a transfer-like category, or paired with an unrelated debit of the same amount, stopped reducing the bill, and a payment with neither pair nor category reduced the new purchases. Some banks say which one a credit is, and Securo dropped that.

## Decision

- **The provider's classification is stored on the row.** `Transaction.card_credit_kind` is `refund`, `payment` or null. A provider sets it through `TransactionData.card_credit_kind`, and a plugin through the same field of `backend/app/plugins/contract.py`, only from a field where the bank classifies the entry, never from the description or the category. `backend/app/providers/pluggy.py` reads `operationType` on card accounts.
- **It comes before the pair and the category.** In `counts_on_bill` (`backend/app/services/_query_filters.py`) a refund reduces its bill however it was filed or paired, and an unpaired payment stays off the bill even with no category. A paired payment is still netted after older debt. The debt derived when a bank reports a zero balance (`_is_card_payment_credit` in `backend/app/services/connection_service.py`) follows the same order.
- **A refund is never paired automatically.** `backend/app/services/transfer_detection_service.py` leaves it out of the candidates. This is a fact about the row, not a matching preference, so it is not a policy field. A pair already on a refund is kept, since a person may have made it.
- **Null keeps the older reading.** Rows typed by hand, imported from a file, or whose bank doesn't say are read by pair and category, as before. Nothing is backfilled: a synced row takes the mark when the bank lists it again, and keeps it if a later listing leaves it out.

## Consequences

- A bill total can change for a past cycle when a re-listed row takes the mark.
- Income and expense reports are unchanged: they still follow the pair and the category the person chose.

## Enforced by

`backend/tests/test_card_credit_kind.py`.
