# Importing Pluggy items that already exist

Use this when a bank is already connected in Pluggy (for example in Meu Pluggy,
or through another app on the same Pluggy client) and you want Securo to read it
without connecting the bank again.

Securo normally creates a connection through the Pluggy Connect widget. The
widget returns the Pluggy **item ID**, and Securo's callback fetches that item
and its accounts. An existing item can go through the same callback, so you
only need its ID.

## Requirements

- **Same Pluggy client.** A Pluggy item exists only under the client that
  created it. The item must belong to the client Securo uses for the workspace:
  the instance client (`PLUGGY_CLIENT_ID` / `PLUGGY_CLIENT_SECRET`), or the
  workspace's own client under **Admin Settings → Bank connections → Pluggy**
  (see [provider-settings.md](provider-settings.md)). If the item was created
  under a different client, the import fails (see Errors).
- **A writable workspace.** You need a role that can write to the workspace,
  such as owner or editor. Viewers cannot import.
- **A healthy item.** Pluggy must still have the item and its accounts. An item
  that needs the user to log in again must be fixed in Pluggy first.

## Find the item ID

The item ID is a UUID (the shape is 8-4-4-4-12 hexadecimal characters). Get it
from the Pluggy source you already use. Its `id` field is the item ID.

Check the value once: the `external_id` that Securo stores for the connection is
the same string.

## Import the item

Send the ID to the same endpoint the widget uses. The item ID goes in `code`:

```bash
curl -s -X POST "https://<your-securo>/api/connections/oauth/callback" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"provider": "pluggy", "code": "<ITEM_ID>"}'
```

### Get an access token

Create a personal access token in Securo; you don't need your browser session:

1. In the user menu, open **Access tokens**.
2. Create a token with the scope `connections:write`.
3. Copy the token once. It starts with `sct_`, and Securo won't show it again.

Use that token as `<ACCESS_TOKEN>`. The token belongs to one workspace, so no
workspace header is needed: the import goes to the workspace where the token
was created. Requests use your current role in that workspace, and the token
stops working if you leave it.

`state` is not needed for Pluggy.

On success the response is the connection, with `provider: "pluggy"`,
`external_id` equal to the item ID, `status: "active"`, and one entry in
`account_links` for each account. The first sync runs in the same request.

## Result and what to check

- **Existing connection for the same accounts.** If an account of the item is
  already linked to a connection in the workspace, Securo reuses that connection
  instead of creating a second one. The response then describes the existing
  connection.
- **Account names.** The name Securo shows is the bank's name. Rename an account
  in Securo if you want a different one; the bank's name comes back on every
  sync.
- **Several banks.** Repeat the call with each item ID.
- **Transactions entered by hand.** After the first sync, check the period you
  entered by hand for entries that now appear twice.

## Errors

| Status | Usual cause |
| --- | --- |
| `400` | Securo could not fetch the item: wrong ID, or an item from another Pluggy client. Pluggy's message is in `detail`. |
| `403` | The workspace is suspended, or the user cannot write to it. |
| `409` | Pluggy needs the user to act on the bank side (for example, a new login). Fix it in Pluggy, then try again. The `code` in the body says which case. |
| `410` | The Pluggy session has expired. Log in to the bank in Pluggy and try again. |

If the error is not one of these, check the backend logs for the `oauth callback`
entry.

## Reconnect later

When the bank asks for a new login, you do not need to import again. Use the
reconnect action on the connection. It runs the Pluggy widget in update mode
for the same item (the `reconnect-token` route).

## Related

- [automatic-bank-sync.md](automatic-bank-sync.md): how synced connections are
  scheduled.
- [ADR 0006](adr/0006-bank-sync-providers.md): bank sync providers.
- [ADR 0058](adr/0058-workspace-provider-credentials.md): per-workspace Pluggy
  clients.
