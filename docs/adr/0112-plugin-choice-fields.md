# 0112. A plugin's connection form can offer a choice, and the plugin only gets one it offers

- Status: Accepted
- Date: 2026-12-31
- Origin: #2757 (a dropdown field in the connection form)
- Extends: [0035](0035-plugin-file-fields-and-routines.md), [0038](0038-plugin-connection-recovers-with-new-values.md)

## Context

A form field took text or a file ([0035](0035-plugin-file-fields-and-routines.md)). A setting with a few valid values, such as a region or which accounts to sync, was typed by hand: a typo was accepted on save and failed later, in the plugin's sync, and each plugin listed and checked the values on its own. A text field left blank on Edit keeps its value, so an optional setting could not be emptied either.

## Decision

- **A form field can be `"type": "choice"`**, with `options` (1 to 100, each a `value` and a translatable `label`) and, optionally, a `default`. One option per field. A value is an id (`OPTION_VALUE_PATTERN`), unique in its field; the label is what people read. The manifest is refused when a choice has no options, repeats a value, names a default it doesn't offer, or is `secret`: the form shows the current choice, which a secret never allows. MCP server fields stay text ([0069](0069-mcp-servers-for-the-agents.md)).
- **The value lives in `config`** and reaches the plugin in `context.config`, as a text setting does.
- **The default only preselects.** The form sends what it shows. The API doesn't fill a default in for a client that leaves the field out: a required one is refused, an optional one stays unset.
- **Blank means none.** An optional choice offers "None", and a choice sent blank in an update is cleared. Text and file fields still keep their value when blank, since their form doesn't show it as one to keep or drop.
- **Checked on save and before every call.** `connections._split` refuses a value that isn't offered. `connections._call`, the one place a plugin is called for a connection, refuses a stored value the installed version doesn't offer (an update removed the option, or turned a text field into a choice), and one left among the secrets by a field that was secret text, so the plugin doesn't run with it: the sync or routine fails with a message to choose again, and backs off as any failure does.
- **The person is asked to choose again** as soon as the update is in: the connection list compares the stored choice with the installed options and says so, and Edit opens with nothing selected and can't be saved until an option is picked. Saving is a change of values, which runs the connection at once (0038).
- **A sign-in (`oauth`) integration with a choice offers Edit too.** It had none, because signing in again was the only thing to fix. A new name or choice alone is saved without signing in again, and a changed choice runs the connection at once. New values in other fields, or a connection that needs signing in or failed, still go on to the sign-in.

## Consequences

- A plugin that uses a choice sets `min_securo_version` to the release that brings it; an older Securo can't read its manifest. Plugins without one don't change.
- A plugin can turn a text field into a choice: values that match an option carry on, the others are asked for again. A secret field's value is always asked for again.
- A required choice added by an update is not filled in for existing connections, as with any new field, even when it has a default: the plugin has to handle its absence until someone saves the form.
- Removing an option stops the connections that use it until someone chooses. A plugin that can map the old value to a new one should keep the option.

## Enforced by

`backend/tests/test_plugin_choice_fields.py`: the manifest's rules, a value refused on save, a choice changed, kept and cleared, and an update that removes the option in use, which never reaches the plugin (sync, routine or sign-in) until chosen again. `frontend/src/components/plugin-choice-field.test.tsx`: the dropdown with its default, the current choice on Edit, "None", and choosing again.
