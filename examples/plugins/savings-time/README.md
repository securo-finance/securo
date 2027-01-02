# Savings time: an example plugin with a custom widget

How long until you have an amount? Type the amount, move the slider for what
you save each month, pick a yearly growth, and the answer changes at once. It
works on the dashboard and as a report, and reads nothing from the workspace.

It shows how a plugin brings a widget of its own
([Custom widgets](../../../docs/plugins/custom-widgets.md), ADR 0114). Copy
this folder into a repository of your own to start one.

## Files

- `securo-plugin.json`: the manifest. `view_scripts` names the script and the
  library it uses. `min_securo_version` is the first Securo with custom
  widgets: people on an older one don't get offered this release.
- `savings_time.py`: the code on the server. Its view has one `custom` block:
  `data` is what the script starts from, and `fallback` the plain table shown
  in privacy mode, under "View as data" and wherever the widget can't run.
- `widget.js`: the script. It draws Securo's own fields and does the sums in
  the browser. It is written without JSX, so there is nothing to build.

`backend/tests/test_custom_widgets.py` installs this folder on the plugin
runner and reads its views, and `frontend/widget-kit/example.test.tsx` draws
its script, so it stays in step with Securo.
