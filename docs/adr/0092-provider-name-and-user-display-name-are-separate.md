# 0092. Provider name and user display name are separate

Status: accepted

## Context

Connected providers often return names that identify a product but not the
specific position. Several fixed-income holdings can arrive with the same
institution name and differ only by maturity. Renaming the holding itself is
not durable because the next sync must refresh provider data.

Accounts already solve the same problem with a provider `name` and an optional
user-owned `display_name`.

## Decision

Assets have an optional, user-owned `display_name` alongside the provider
`name`.

- Connection syncs continue to refresh `name` and never write `display_name`.
- The API exposes both values.
- User-facing labels prefer `display_name`; the provider name remains available
  for reconciliation and API clients.
- Clearing `display_name` returns the holding to its provider name.
- A manual asset may use either field, but its normal edit form continues to
  change `name`.

## Consequences

- A renamed synced holding stays recognizable after every sync.
- Provider corrections still arrive under `name` instead of being blocked by a
  user override.
- The UI needs a rename action that is independent of the provider-owned
  fields, which remain read-only.
- Backup, restore and explicit-null update behaviour follow the existing asset
  row rather than introducing a second table.

## Enforced by

The implementation lives in `backend/app/models/asset.py`
(`Asset.display_label`), the `display_name` normalizers in
`backend/app/schemas/asset.py`, and
`backend/app/services/connection_service.py::_upsert_asset_from_holding`,
which refreshes the provider name without touching the display name.

`backend/tests/test_asset_service.py` covers create, update and clearing.
`backend/tests/test_connection_service_coverage.py` proves that a sync updates
the provider name while preserving the display name. Frontend tests cover label
precedence and the rename flow.
