# 0088. A removed payee is recorded on the synced row, so a newer parser links only rows nobody emptied

- Status: Accepted
- Date: 2026-12-10
- Origin: #2413 (issue #2409)

## Context

A bank sync stores each row with the provider's payload in `raw_data`. When a provider's parser improves, a re-sync reads the stored payload again and corrects the row, but only while the row still holds what the provider gave it: a payee the user picked must stay (`_refresh_provider_values` and `_refresh_payee` in `backend/app/services/connection_service.py`).

Only the sync writes a synced row's payee name (`Transaction.payee`); people change the link (`payee_id`) and never the name. A row with no name whose payload now reads one was therefore stored by a parser that read none. Pluggy card purchases that name the shop only in `operationTypeAdditionalInfo` are such rows (#2369).

The link is the ambiguous part. A row with no name and no link is what an older parser left behind, but it is also what remains when a rule or a person gave the row a payee and someone took it off, by editing the row or by deleting the payee. The value alone cannot tell the two apart. The existing records do not either: `SYNC_PAYEE_KEY` and `USER_EDITED_KEY` are kept for pending rows only, and a record of an empty payee still matches after a payee is linked and then removed. A record of what the sync gave each row would not reach the rows the issue is about either, since those were stored before any such record existed.

## Decision

We record the removal instead of what the sync gave.

- `PAYEE_REMOVED_KEY` (`securo_payee_removed`) in `backend/app/models/transaction.py`, written by `mark_payee_removed` on rows with `source == "sync"`, whatever their status.
- `update_transaction` in `backend/app/services/transaction_service.py` writes it when an edit replaces a linked payee with none. `delete_payee` and `bulk_delete_payees` in `backend/app/services/payee_service.py` write it on the synced rows they unlink (`_unlink_transactions`). Merging payees moves rows to another payee and writes nothing.
- `_refresh_provider_values` reads a synced row with no name, whose stored payload now reads one, as the older parser's reading. `_refresh_payee` then gives the row the new name and links the payee it resolves to, unless the row links a payee already (a rule's or a person's choice, which stays) or carries `PAYEE_REMOVED_KEY`.
- Before that, `_refresh_provider_values` locks the row and reads its name, link and `raw_data` again, since the sync loaded it without a lock: an edit saved in between stands, and the removal record it wrote is not overwritten by the sync's older copy.
- The key is one of `_SECURO_RAW_KEYS`: it is Securo's, never compared as part of the provider's payload, and no later sync removes it.

## Consequences

- A parser that starts naming a payee reaches the rows an older version left empty, on any provider, without the parser declaring its older reading.
- A payee removed before this decision left no record. Such a row, if an older parser also left it without a name, looks like one nobody touched, and a re-sync can link it once. The person can remove the payee again, and from then on the record keeps it off.
- Any new path that takes a payee off a synced row (a bulk action, a rule action that clears the payee, an agent tool that does not go through `update_transaction`) has to call `mark_payee_removed`, or the next correction may link the row again.

## Enforced by

`backend/tests/test_pluggy_payee_refresh.py`: a row an older parser left without a payee takes the shop; a payee someone gave it stays; a payee removed by an edit, or by deleting the payee, does not come back; bulk deletion marks only synced rows. `backend/tests/test_payee_removal_race_postgres.py`: a payee picked, or picked and taken off again, while a sync runs stands.
