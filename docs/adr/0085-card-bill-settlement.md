# 0085. A card bill is settled by the payments made after it closes

- Status: Accepted
- Date: 2026-12-10
- Extends: [0018](0018-transfers-and-card-accounting.md), [0083](0083-card-credits-by-the-banks-word.md)
- Origin: #681

## Context

A credit card showed "due in X days" or "overdue" from its due date alone, also after the bill was paid. Some banks list payments on their bills, but not always on the bill they settle: one lists them on the bill that was open when the money arrived, another on the bill it paid. The same payment usually reaches the card as a transaction too. Many cards have no published bills at all.

## Decision

- **The date says which bill a payment settles**, not the bill that lists it: after the bill's close, up to and including the close of the next published bill. Until the bank publishes that one, the newest bill takes every payment that arrives, so a late payment ends its overdue notice. `settle_bills` in `backend/app/services/card_bill_status_service.py` applies it, and the result is computed on read, never stored.
- **Two sources, each payment once.** `CreditCardBill.payments` keeps what the provider lists, in one shape for every provider (`BillPaymentData` in `backend/app/providers/base.py`, `BillPayment` in `backend/app/plugins/contract.py`). Payment credits on the card add what the provider doesn't list; one with the same amount as a listed payment, at most five days apart, is the same payment. A payment only settles bills in its own currency; a credit in a currency the card never had a bill in settles, converted, those in the card's. Refunds never settle a bill: they follow ADR 0083.
- **A bill is paid when its payments reach its own total.** Interest charged for paying late is part of the next bill's total, so it is not asked for twice. Below the total it is `partial`, with what is left.
- **A pending credit is a payment in processing.** It is kept apart from the paid amount, and one that covers what is left removes the due warning. A credit paired with a posted debit counts as paid, since the money already left the payer.
- **The account carries its newest closed bill** (`current_bill`): paid until the next close, overdue while unpaid, also when the next bill closed and the bank has not published it.
- **A card with no published bills is read from its rows.** The closed cycle's charges are the total, and payments go to older debt first, by their own date also when a person moved one to another bill. Past due and not covered, it has no `current_bill` and counts down to the next due date: no statement says it is late.

## Consequences

- Bills stored before this have no `payments` until a sync lists them again; the credits on the card settle them meanwhile.
- A bank that keeps the rows of the open bill as pending can leave an unpaired payment in processing until the next close.
- Two real payments of the same amount within five days, with only one of them listed, count as two only when both reached the card as credits.
- A payment listed in the card's currency that reached the card as a credit in another one counts twice when the converted amounts differ: nothing but the amount tells they are the same.
- One payment settles every card on a shared credit line and lands on one of them, so the others are not called overdue for lack of it.
- A bill whose close is unknown has no settlement and shows its due date only.

## Enforced by

`backend/tests/test_card_bill_settlement.py`, `backend/tests/test_providers_pluggy_bills.py`, `frontend/src/lib/card-bill-status.test.ts`, `frontend/src/pages/account-detail-bill-status.test.tsx`.
