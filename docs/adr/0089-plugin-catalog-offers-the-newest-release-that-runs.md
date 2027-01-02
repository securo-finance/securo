# 0089. The plugin catalog offers the newest release this Securo can run

- Status: Accepted
- Date: 2026-12-10
- Origin: #2383 (offer the newest release that supports the running Securo version)
- Extends: [0015](0015-plugins.md)

## Context

The index pinned each plugin to its latest release, and Securo kept only the first entry it found per id. When an author released a version that needs a newer Securo, every instance on an older one lost the plugin: the catalog showed the new release with Install disabled, though the previous release would have run. A workspace that had the old release couldn't add it to another workspace or reinstall it, and an author had to choose between using a new Securo feature and keeping the people on older versions.

A fuller model (release channels such as stable and pre-release, choosing a version) was discussed and left for later. This is the smallest change that fixes the problem.

## Decision

- The index may list several releases of the same plugin, each a full entry with its own `commit`, `version` and `min_securo_version`. An index with one entry per id stays valid.
- `fetch_releases` (`backend/app/plugins/index.py`) reads every valid entry and groups them by id; the first copy of a version wins. `offered` picks the release the catalog shows, installs and updates to: the newest by `version` that this Securo can run, or, when none runs, the newest of all, shown as needing a newer Securo as before.
- When a newer release needs a newer Securo, the offered entry carries `newer_version` and `newer_min_securo_version`, and the plugin page says which version upgrading Securo would bring. Securo sets these itself and clears whatever the index puts in them.
- An update moves only forward: a release older than the installed version (possible after a Securo downgrade) isn't offered as an update.
- A plugin's lost commit is reinstalled on the runner when the index still lists that release, not only when it's the one offered.
- Revoking is for the whole plugin: when any release of an id is revoked, the one offered is shown and refused as revoked with that reason, so an older release can't slip past it. Securo doesn't rely on the indexer marking every entry. `newer_version` and `newer_min_securo_version` are dropped from an index entry before it's read, so a wrong value there can't hide the plugin either.

## Consequences

- Authors can use a new Securo feature in a release without dropping the people on older versions, as long as the indexer keeps the earlier release in the index. That is a change to the indexer ([securo-finance/plugins](https://github.com/securo-finance/plugins)); until it lands, the index has one release per plugin and nothing changes.
- The index grows with every release kept. The indexer decides how many to keep; Securo needs only the newest release for each minimum version.
- There's no way to choose an older release on purpose, nor channels. Those remain the longer-term plan.
- "Can run" means `min_securo_version` only. A newest runnable release that adds code is offered, and shown as needing the plugin runner, even on an instance without one where an older data-only release would install.

## Enforced by

`backend/tests/test_data_plugins.py`: the newest runnable release is offered and noted as having a newer one, install and update stop there, no runnable release shows the newest as needing Securo, release order in the index doesn't matter, the index can't set the newer fields (nor hide the plugin through them), a revoked release revokes the older one offered, the first copy of a version wins, the plugin's page shows the release offered, and an older release isn't an update. `backend/tests/test_code_plugins.py`: a lost commit is reinstalled while the index still lists its release. `frontend/src/pages/plugin-detail-newer-release.test.tsx`: the plugin page shows the note only when there's a newer release.
