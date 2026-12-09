# 0079. Installed built-in rule packs follow their updates, never the user's edits

- Status: Accepted
- Date: 2026-12-09
- Extends: [0015](0015-plugins.md)

## Context

The built-in rule packs (`backend/app/data/rule_packs/*.json`) ship with Securo and are installed per workspace through the plugin sync (`backend/app/plugins/sync.py`), which records each rule's origin and the content it was installed with. Changing a pack file only reached workspaces that installed it afterwards: a workspace that installed the Brazil pack before #1542 kept the rules that filed every Pix as a transfer, after the pack itself had dropped them. Rules run before a bank's category, so those rules kept hiding Pix payments from income and expenses, and fixes to the pack (a merchant read anywhere in the line, a word that only looks like a merchant) never arrived.

## Decision

- **Untouched rules follow the pack.** `refresh_installed_pack` in `backend/app/services/rule_packs.py` syncs a workspace to the pack as it ships, restricted to the rules the workspace still holds from it (read under a row lock, so a rule deleted meanwhile is not planned back in). A rule never edited takes the pack's new content, or is deleted once the pack dropped it. An edited rule is the user's: kept as it is while the pack still has it, and handed over (its origin cleared) once the pack drops it.
- **New rules arrive once, deleted ones stay deleted.** `Workspace.rule_packs_applied` records, per pack id, the version and checksum the workspace last got, written by installing the pack and by each refresh in the same transaction as its rule changes, merged under a row lock so two packs written at once keep both entries. `RULES_ADDED_IN` records the version that added each rule after 1.1.0. A refresh creates a rule added after the workspace's recorded version (1.1.0, the last release before refreshes, when none is recorded) where the workspace has none by its key or name. Any other rule missing from a workspace is not created, so one the user deletes is never brought back. A new rule whose default category the workspace no longer has is not created either, and the category is not brought back: as with installing a pack without its missing categories, installing the pack again is how a person gets it.
- **Run at startup and hourly.** `backend/app/tasks/rule_pack_tasks.py` walks every workspace that holds rules from a built-in pack, one workspace per session under row security, committing each on its own. A workspace already at the pack's checksum is left alone without planning. The workspace row is locked before the pack's rules, in installing too, and a suspended workspace is skipped (ADR 0052) and stays pending until it is active again. The API dispatches the task at startup (`backend/app/main.py`) and beat sends it hourly (`backend/app/worker.py`), so a start whose message reached a worker still on the previous version is covered. A Redis lock keeps two runs from going at once, since both could create the same new rule. Once a run leaves nothing pending, a checksum of the packs (`packs_fingerprint`) is stored in Redis, and later runs with the same packs read that key and stop.

## Consequences

- A pack change reaches every install on its next start: changing a pack rule is a change to rules in users' workspaces, reviewed as such.
- A pull request that adds a rule to a built-in pack also records it in `RULES_ADDED_IN` with the pack's new version, or it reaches only new installs.
- Rules installed before packs recorded their origin carry none and are never touched.
- Transactions keep the categories they have: a refresh changes rules, not history.

## Enforced by

`backend/tests/test_rule_pack_refresh.py` (untouched rules updated or deleted, edited rules kept or handed over, a rule added since the workspace's version created once and never again after the user deletes it, an install recording its version, a second refresh changing nothing, a workspace without the pack left alone, every workspace walked, a suspended one left pending, the packs marked only when nothing is pending, a run skipped once marked or while another holds the lock, every added rule recorded against its pack).
