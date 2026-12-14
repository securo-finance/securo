# 0091. Asset classes are independent of wallets

Status: accepted

## Context

A wallet says where a holding is kept. It cannot also describe the strategy a
holding belongs to: one brokerage wallet can contain fixed income, equities and
funds, and the same holding can move between brokers without changing its role
in the portfolio. Allocation targets therefore need a separate workspace-owned
dimension.

## Decision

Add `asset_classes`, scoped to one workspace, with a name, icon, colour,
position, optional target percentage and provider-facing source keys.
`assets.asset_class_id` is nullable and uses `ON DELETE SET NULL`.

- Wallet and class are independent. An asset can have either, both or neither.
- Class targets are optional. Their workspace total cannot exceed 100%.
- Deleting a class leaves every holding untouched and explicitly unclassified.
- `assets.asset_class_source` distinguishes a user decision from future
  provider-managed classification. Setting a class, including setting no
  class, through the asset API stamps the assignment as `manual`; provider sync
  must never overwrite that mark.
- The first version applies current class membership to historical charts.
  Temporal class-assignment history is a separate feature.
- Actual allocation uses current primary-currency values, the same excluded
  archived/sold rules and dated FX conversion as net worth. A missing rate
  leaves that holding out instead of inventing a 1:1 conversion.

Wallets remain the collection-filter dimension. Class grouping and targets do
not alter transaction history, provider ownership, or wallet totals.

## Consequences

- A workspace starts with no classes and no imposed taxonomy.
- Empty manual classes remain visible so their targets can be edited.
- The API can expose allocation to the UI, agents and reports without
  duplicating portfolio arithmetic in the frontend.
- A later provider classifier can reuse `external_key` and
  `asset_class_source` without changing the asset model again.

## Enforced by

The rules live in `backend/app/services/asset_class_service.py`:
`_validate_total` and the workspace lock in `create_class`/`update_class`
enforce the 100% target cap; `get_classes` builds the allocation rollup;
`ensure_class_in_workspace` keeps assignments inside the workspace; and
`delete_class` clears the link without deleting a holding.

`backend/tests/test_asset_classes.py` covers target validation, workspace
isolation, independent wallet/class assignment, explicit unclassification,
deletion and allocation rollups. API contract and backup coverage are enforced
by their repository-wide suites.
