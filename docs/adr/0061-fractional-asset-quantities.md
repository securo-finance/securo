# 0061. Asset quantities keep eight decimal places

- Status: Proposed
- Origin: [#2012](https://github.com/securo-finance/securo/issues/2012)
- Updates the asset quantity scale in [ADR 0008](0008-money-and-currencies.md)

## Context

Broker statements can report eight decimal places. Rounding before a split can
make the following sale look larger than the position or leave a residual
holding after it closes.

## Decision

Asset units use `Numeric(17, 8)` and ledger quantities use `Numeric(20, 8)`,
keeping the prior whole-number capacity. Normalize trades to the stored scale
before validation and duplicate matching. Round split results down at that
scale so a sale can close the resulting position.

Split entries already stored at upgrade retain six-decimal replay, including
in portfolio charts. A rounded trade from before the upgrade may match a row
in a reuploaded statement. If the broker ID cannot establish an exact match,
report the old quantity match as a possible duplicate. The upgrade cannot
recover digits discarded by an earlier import.

## Enforced by

`backend/tests/test_asset_import_api.py` exercises preview and import of a buy,
split, and closing sale using the quantities in the issue.
