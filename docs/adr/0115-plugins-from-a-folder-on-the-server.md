# 0115. Plugins can come from a folder on the server, standing in for the public version until disabled

- Status: Accepted
- Date: 2026-12-31
- Origin: #2702 (load private plugins without hosting a catalog)
- Extends: [0015](0015-plugins.md), [0089](0089-plugin-catalog-offers-the-newest-release-that-runs.md)

## Context

A plugin could only be installed from the index at `PLUGINS_INDEX_URL`. Someone with a plugin of their own had to build and host an index, which took the place of the public catalog, was readable by anyone who reached it, and needed a made-up GitHub address in the manifest. An author trying out a change rebuilt that index after every edit, and switched the setting to see the public catalog again.

Those are two uses, a private plugin that stays and one still being written, and one design has to serve both. The second one often has a public version installed, with connections set up, that must survive the trial.

## Decision

- **`PLUGINS_LOCAL_DIR` names a directory of plugin folders.** It is blank by default, only the server's operator can set it, and while blank nothing is read (0004). `backend/app/plugins/local.py` reads each direct subfolder with a `securo-plugin.json`. The directory is mounted into the backend and the worker, never into the plugin runner, which gets an archive as for any plugin.
- **A folder is known by its contents.** The first 40 characters of a hash of its files stand where a commit does for a catalog plugin. Any edit is therefore an update, whatever the manifest's `version` says, and an edit after the preview is refused as a changed plan. Nothing is applied without someone confirming it.
- **A folder is read once, into memory**, and its id, manifest and archive come from that read. Links are not followed. Names that start with a dot are left out, since a folder someone works in holds its history, its environment and maybe a file of secrets. The catalog's size limits apply.
- **The same checks as the catalog's:** the manifest's validation, the preview, the owner's consent, the runner with its declared hosts and scopes. `repository` becomes optional in the manifest; the catalog still requires it, because an index entry must name the same one.
- **`GET /api/plugins/local` lists folders apart from the catalog** and makes no request, so they are there with the catalog out of reach. A folder that can't be used is reported with the reason, to an instance administrator only. A local copy a workspace has installed stays in the list when its folder is gone, so it can still be turned off or removed.
- **A local copy stands in for the public version with the same id.** `workspace_plugins` goes on describing the active copy, with its `source`. `public_version`, `public_commit` and `public_manifest` keep the public version it stands in for, whose code, logos and scripts stay on the runner and in the database while remembered (`package_files.in_use`).
- **Disabling goes back to that version**, without asking the catalog. Public updates are then measured from it, so a local copy with a higher version never holds one back. When the runner lost that code and the catalog no longer lists the release, nothing changes, and the catalog's current version can be installed instead.
- **With no public version, disabling turns the plugin off** (`enabled`). Nothing of it runs or is offered: syncs, routines, sign-ins, reports, widgets, themes, MCP servers, notifications. Its connections, their values and its place in people's layouts stay, and its access tokens are revoked until it is used again. Categories and rules stay in use: they were copied into the workspace and are its own.
- **Only an update takes a connection, a routine or an MCP server away**, and only one that the version it replaces had and the new one dropped (`ManifestChange`). What only the other copy has stays with its values and isn't offered. A connection like that waits under its integration's name, kept in `plugin_connections.integration_name`: it raises `PluginOff` before anything is called, which is not a failure, so its status, its back-off and its notifications don't move.

## Consequences

- The data a local copy wrote is not undone. Going back runs the older code over the state the newer one saved; the preview says so.
- While a local copy is in use its workspace isn't offered public updates. The plugin's page names the newer public version.
- A public revocation doesn't stop a local copy: the operator put it there.
- A folder with a public plugin's id shows for every workspace of the instance, marked as local. Each owner decides for their own workspace, and can install the public version instead.
- With row security on, scripts are never dropped (0114), so each edit of a local copy that is confirmed leaves its own behind, 256 KB at most.
- Anything new that is kept per commit has to count `public_commit` as in use, as `package_files.in_use` does.
- Changing a plugin is for the owner while either copy runs code or reaches out, or while it has connections, and removing it also while an MCP server's values wait, even when the copy in use brings only data: removing it would take what waits for the other one.
- Anything new that reads installed plugins has to leave out the ones that are off.

## Enforced by

`backend/tests/test_local_plugins.py`: what a folder's id and archive hold and leave out, folders that can't be used, every move between the copies with its connections, routines, secrets and state, a public version restored with the catalog down, and a plugin that is off never reaching the runner. `backend/tests/test_local_plugins_postgres.py`: a call, or a saved form, that ends beside a change to the plugin keeps the newest token, and neither deadlocks. `frontend/src/pages/plugins-local.test.tsx`: the list, the actions in each state and the previews.
