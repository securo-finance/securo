# 0079. Installed built-in rule packs follow their updates, never the user's edits

- Status: Accepted
- Date: 2026-12-09
- Extends: [0015](0015-plugins.md)

## Context

The built-in rule packs (`backend/app/data/rule_packs/*.json`) ship with Securo and are installed per workspace through the plugin sync (`backend/app/plugins/sync.py`), which records each rule's origin and the content it was installed with. Changing a pack file only reached workspaces that installed it afterwards: a workspace that installed the Brazil pack before #1542 kept the rules that filed every Pix as a transfer, after the pack itself had dropped them. Rules run before a bank's category, so those rules kept hiding Pix payments from income and expenses, and fixes to the pack (a merchant read anywhere in the line, a word that only looks like a merchant) never arrived.

## Decision

- **Untouched rules follow the pack.** `refresh_installed_pack` in `backend/app/services/rule_packs.py` syncs a workspace to the pack as it ships, restricted to the rules the workspace still holds from it. A rule never edited takes the pack's new content, or is deleted once the pack dropped it. An edited rule is the user's: kept as it is while the pack still has it, and handed over (its origin cleared) once the pack drops it.
- **New rules arrive once, deleted ones stay deleted.** `RULES_ADDED_IN` in `backend/app/services/rule_packs.py` records the version that added each rule after 1.1.0, and `app_settings` keeps, per pack, the version this instance last applied everywhere (`rule_pack_applied_version:<pack id>`). A refresh creates a rule added after that version where the workspace has none by its key or name; once the version is applied, those rules are never created again, so one the user deletes stays deleted. Any other rule missing from a workspace is not created.
- **Once per shipped version.** `backend/app/tasks/rule_pack_tasks.py` runs the refresh over every workspace that holds rules from a built-in pack, one workspace per session under row security, committing each on its own. The API dispatches it at startup (`backend/app/main.py`), and beat sends it hourly (`backend/app/worker.py`), so a start whose message reached a worker still on the previous version is covered. Once every workspace went through without a failure, a checksum of the packs this version ships (`packs_fingerprint`) is stored in Redis, and later starts with the same packs read that key and stop. A Redis lock keeps two runs from going at once, since both could create the same new rule. A workspace that fails is rolled back and logged, and the next run tries again.

## Consequences

- A pack change reaches every install on its next start: changing a pack rule is a change to rules in users' workspaces, reviewed as such.
- Rules installed before packs recorded their origin carry none and are never touched.
- A pull request that adds a rule to a built-in pack also records it in `RULES_ADDED_IN` with the pack's new version, or it reaches only new installs.
- Transactions keep the categories they have: a refresh changes rules, not history.

## Enforced by

`backend/tests/test_rule_pack_refresh.py` (untouched rules updated or deleted, edited rules kept or handed over, a rule added since the applied version created and an older deleted one not, every added rule recorded against its pack, a second refresh changing nothing, a workspace without the pack left alone, every workspace walked, the version marked only without failures and skipped once marked, a second run stepping aside while one holds the lock).
