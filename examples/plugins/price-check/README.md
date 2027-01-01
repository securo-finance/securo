# Price check: an example plugin whose widget asks the server

Type a price, pick an account and press Check or Enter: the card says what the
price would leave in that account. The plugin's code works it out on the
server, from the balance the account has at that moment.

It shows how a widget runs an action
([Custom widgets](../../../docs/plugins/custom-widgets.md#actions), ADR 0116).
For a widget that does its sums in the browser, and needs no action, see
[savings-time](../savings-time/). Copy this folder into a repository of your
own to start one.

## Files

- `securo-plugin.json`: the manifest. `actions` names the action, what it is
  for and the `inputs` it gets, which `api_scopes` has to cover.
- `price_check.py`: the code on the server. `widget` hands the form its list
  of accounts, without balances. `action` gets what someone typed and answers.
- `widget.js`: the script. It calls `run('check', ...)` and shows the answer,
  or what went wrong, and keeps what was typed.

`backend/tests/test_plugin_actions.py` installs this folder on the plugin
runner and runs its action, and `frontend/widget-kit/example.test.tsx` draws
its script, so it stays in step with Securo.
