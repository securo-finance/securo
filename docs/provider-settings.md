# Provider settings

Administrators can configure Open Exchange Rates, Pluggy, and Enable Banking in **Admin Settings**: Open Exchange Rates under **Exchange rates**, the bank providers under **Bank connections**. SimpleFIN has an instance enable switch; its setup tokens and access URLs remain specific to each bank connection.

Saved values override environment variables field by field. Leaving a field blank in the form keeps its current value. Removing a saved value restores the environment fallback. Saved credentials are encrypted in `app_settings` using the existing Fernet key derived from `SECRET_KEY`; the API returns only configuration status and source, never a value or ciphertext. Set a unique `SECRET_KEY` of at least 32 characters before saving credentials, and keep it stable. After rotating it, re-enter saved provider credentials.

An in-app Enable Banking private key overrides `ENABLE_BANKING_PRIVATE_KEY_FILE`. If a saved credential can no longer be decrypted, the status reports it as invalid and the provider stays unavailable until an administrator replaces or removes it. An invalid saved value never silently falls back to a different environment credential.

A workspace can use its own Pluggy client: set it under **Admin Settings → Bank connections → Pluggy → Manage**, on the **Workspaces** tab. Workspaces without one use the instance credentials, so set a workspace's client before anyone connects a bank there. A Pluggy connection only exists under the client that created it, so changing a workspace to a different client ID, or removing its client, is refused while the workspace has Pluggy connections; delete those first. Replacing the secret for the same client ID is always allowed. A saved workspace client that can no longer be decrypted makes Pluggy unavailable in that workspace; it never falls back to the instance client. Pluggy's webhook (`PLUGGY_WEBHOOK_SECRET`) serves the instance client only, so a workspace with its own client syncs on the schedule. The connection picker shows each workspace what its own credentials allow. On a managed instance ([ADR 0045](adr/0045-managed-instance.md)) workspace clients are read-only, like the instance credentials. They live in `workspace_provider_credentials` (migration `164`), are not part of workspace backups, and rolling back past `164` drops them (see below). See [ADR 0058](adr/0058-workspace-provider-credentials.md).

A shared workspace opens to a list of its members there, and each can have a Pluggy client of their own in it. Members can also set their own, without an admin, under **Accounts → Connect Bank**, on the line below Pluggy; it needs write access to the workspace, and no access token can do it. Banks that member connects from then on go under their client; banks already connected stay where they are. To move one, disconnect it keeping its accounts, then have the member connect the bank again. A connection keeps its client whoever syncs or reconnects it. Changing a member's client ID, removing their client, or removing them from the workspace is refused until the banks that sync under it are disconnected. A disconnected bank remembers which client it was connected with: it can be reconnected only while that client is the member's, and otherwise is connected again as a new one, which takes over its accounts. A member's client that can no longer be decrypted makes Pluggy unavailable for that member and their connections. Their connections sync on the schedule only. They live in `member_provider_credentials` (migration `187`), are not part of workspace backups, and rolling back past `187` drops them (see below). See [ADR 0118](adr/0118-member-provider-credentials.md).

Workspaces without their own client use the instance one, so changing the instance client ID, or removing it so a different environment client applies, is refused too while any of those workspaces has Pluggy connections. Give those workspaces their own client first, or delete their connections.

Only Pluggy takes credentials per workspace and per member today. To add another provider whose connections live under one account of the instance (Enable Banking's application, for example):

1. Add it to `WORKSPACE_PROVIDERS` in `backend/app/services/provider_settings.py`, with its fields from `PROVIDER_FIELDS` and the field that names the account its connections are created under. The routes under `/api/admin/provider-settings/{provider}/workspaces` then accept it, and changing a workspace with connections to another account is refused the same way.
2. Cache anything derived from credentials per account, not once per process: see the Pluggy API keys in `backend/app/providers/pluggy.py`.
3. Add its texts under `providerSettings.workspaces.<provider>` in every locale. A field that needs more than a one-line input, such as a private key, needs its own input in `frontend/src/components/workspace-provider-credentials.tsx`.

Provider availability and credentials are read for each new operation, including worker jobs. An operation already running may finish with its earlier credentials. Configuration status confirms that required fields are present; it does not verify them with the provider.

Migration `113` changes `app_settings.value` to `TEXT` so an encrypted PEM key fits. The migration does not copy environment credentials into the database.

Rolling back past `113` shrinks `app_settings.value` to 2000 characters again, and the downgrade fails while a longer value is stored; an encrypted Enable Banking private key usually is. Older versions also read providers only from environment variables and return any `app_settings` row to administrators, so saved credentials should not stay behind. Before rolling back:

1. Set the environment variables for every provider configured in the app (for the private key, `ENABLE_BANKING_PRIVATE_KEY_FILE`).
2. Remove each saved value in **Admin Settings**. The status then shows the environment as the source.
3. Check that nothing is left, by key only, so no credential is printed:

   ```sql
   SELECT key FROM app_settings
   WHERE key IN ('openexchangerates_app_id', 'pluggy_client_id', 'pluggy_client_secret',
                 'enable_banking_app_id', 'enable_banking_private_key', 'simplefin_enabled');
   ```

4. Run `alembic downgrade 112`, then deploy the older version.

Rolling back past `187` drops `member_provider_credentials` and the mark of which connections were made under a member's own client. Those connections stay, but older versions sync them with the workspace's or the instance's client, under which they don't exist, so they stop syncing. Before rolling back, find the workspaces that would be affected, by id only:

```sql
SELECT DISTINCT workspace_id FROM bank_connections WHERE member_account_hash IS NOT NULL;
```

For each one, either delete those connections and connect the banks again after the rollback, or don't roll back past `187`. Then run `alembic downgrade 186`.

Rolling back past `164` drops `workspace_provider_credentials`. The connections of a workspace that had its own client stay, but older versions sync every workspace with the instance client, under which those connections don't exist, so they stop syncing. Before rolling back, find the workspaces that would be affected, by id only:

```sql
SELECT DISTINCT c.workspace_id FROM workspace_provider_credentials c
JOIN bank_connections b ON b.workspace_id = c.workspace_id AND b.provider = 'pluggy';
```

For each one, either delete its Pluggy connections and connect the banks again after the rollback, under the instance client, or don't roll back past `164`. Then run `alembic downgrade 163`.
