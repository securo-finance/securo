# 0116. A plugin's widget asks the plugin's code on the server, only after something the person did

- Status: Proposed
- Date: 2027-01-01
- Origin: #2745, part of the epic #2747
- Extends: [0114](0114-plugin-widgets-run-locked-in-the-browser.md), [0015](0015-plugins.md), [0028](0028-plugin-reports.md)

## Context

A plugin's widget can calculate in the browser (ADR 0114). It can't answer what only the server knows: a balance as it is right now, or what an outside service says. So far nothing someone types in a widget leaves the browser. Letting it reach the plugin's code is the first way out, and it must not open by itself: a widget that sends whenever it likes could report what people do, or keep the server busy.

The plugin runner let a plugin make one call at a time. A click would have waited for that plugin's sync, which can take a minute.

## Decision

- **The manifest declares `actions`** (`WidgetAction` in `backend/app/plugins/manifest.py`), each with a name and the `inputs` it gets, covered by `api_scopes` as a report's are. Not `transactions`: an action has no period. They need a widget's script to run them. The install dialog lists them, marks the new ones on an update, and says that what people type reaches the plugin's code.
- **The script calls `run(action, args)`** (`securo-ui@1`) and gets a promise. Securo's page sends the request, never the script: `POST /api/plugins/{owner}/{name}/actions/{key}`, answered by `backend/app/services/plugin_action_service.py`, which runs the plugin's `action` method.
- **Each thing the person does in the widget is good for one action, within five seconds** (`note` in `frontend/widget-kit/frame.tsx`). The drawing code is what tells a script of a click, a key or a change, so it knows when there was one, and a script can't make one up. A click that goes through several buttons counts once. The browser's own `userActivation` wouldn't do: it opens five seconds in which a script could ask any number of times, it counts clicks elsewhere on the page, and it ends during a long drag.
- **An action only calculates.** It gets no access token and changes nothing in Securo, so viewers run it too. That is why the route is on the write gate's allowlist (ADR 0003). Access tokens can't reach it.
- **It runs where the widget's data came from**: in that workspace, not the one the tab shows by then, and at that release. If another release is installed by now, the widget is told that the plugin was updated. Installed, switched on and the same release is checked again when the answer is there, and without it nothing is shown.
- **What the plugin raises as `Refused` is shown as written.** For everything else Securo has a sentence of its own. The text of a crash stays out of the answer and the backend's log, since it may hold what was typed.
- **Limits:** 64 KB sent, 256 KB back, 15 seconds including the wait and putting lost code back, and three actions of one plugin under way for one person, over all tabs. Past that it is refused at once. That count is in Redis, so it holds for several web processes and doesn't depend on how many runners there are. In the browser a widget's actions run one by one, and when more than five wait the oldest gives way.
- **A plugin has three queues in the runner** (`backend/plugin_runner/store.py`): syncs, views and actions. None waits in another's line. Syncs run one at a time, so two never fetch the same data. Views and actions have `PLUGINS_CALLS_PER_PLUGIN` places each, 1 by default. Every place has a system user of its own, because the end of a call kills what its user still runs. A place for views has a home of its own too. An action gets a new one each time, which is deleted when it ends, by a process that can be stopped: a plugin can nest folders deeper than Python can delete. What takes longer than a few seconds to delete stays until the runner starts again, so that the answer isn't held back.
- Extended by [0118](0118-a-plugin-keeps-data-of-its-own-in-each-workspace.md): an action whose manifest entry says `saves` may keep what it writes in the plugin's store, and runs only behind the write gate.
- **One slot is kept for actions.** All of it stays within `PLUGINS_MAX_CALLS`, over all plugins, of which syncs and views leave one free. Installing and removing wait for every place, and a call still in line when its plugin is removed doesn't start.

## Consequences

- What people type in a widget can reach the hosts the plugin declared, through its code. Someone who installs a plugin with actions trusts it with that.
- "Changes nothing" holds for Securo. A plugin's code could still change something at an outside service, and viewers can run it. The guide tells authors not to, and nothing enforces it.
- A view no longer finds what a sync of the plugin left in its home, and with several places not always what an earlier view left. A plugin that kept something there has to fetch it again.
- One plugin can have a sync, a view and an action running at the same time, and so take three of the four slots. The more slots there are, the fewer processes each call may start, so that all of them fit the container's limit.
- A slow action holds up the next person's, as a plugin has one place for them by default. That is what the limit per person and the setting are for.
- Viewers don't see the install dialog, so they aren't told that what they type reaches the plugin's code.
- With `PLUGINS_MAX_CALLS=1` there is no slot to keep free, so an action waits for whatever runs.
- An action that was already in line when its plugin was switched off may still run. Its answer isn't shown.
- An older Securo refuses a manifest with `actions`, as it does one with `view_scripts`. Remove such plugins, in every workspace, before going back to one.
- `run` is part of `securo-ui@1` and stays.
- The backend image holds Python's own library compiled, about 30 MB more. Without it every call spent about 0.2 s compiling it again, as a plugin's user can't keep what it compiled.

## Enforced by

- `backend/tests/test_plugin_actions.py`: the manifest, who may run an action, another workspace and release, a plugin that changes meanwhile, the limits, and what people read when it fails. It installs `examples/plugins/price-check/`, and `frontend/widget-kit/example.test.tsx` draws it.
- `backend/tests/test_plugin_runner.py`: queues, places, their users and homes, and removing a plugin that is in use.
- `frontend/widget-kit/checks/use.mjs`, in Chromium, Firefox and WebKit: no action when the widget opens, from a timer or after the script took a field away, one for a click, none for the second click of a double click. `frontend/widget-kit/checks/leaks.mjs`: nothing gets out through what is sent or answered.
- `frontend/src/components/reports/CustomBlock.test.tsx`: the order, the sentences, and answers that come too late.
