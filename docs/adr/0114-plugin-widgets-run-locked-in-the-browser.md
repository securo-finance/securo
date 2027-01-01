# 0114. A plugin's widget runs in the browser, locked away from the page

- Status: Proposed
- Date: 2026-12-31
- Origin: #2745 and #2746, part of the epic #2747
- Extends: [0015](0015-plugins.md), [0028](0028-plugin-reports.md), [0034](0034-plugin-dashboard-widgets.md)

## Context

A plugin's report or dashboard widget is data that Securo draws (ADR 0028, ADR 0034). Nothing of the plugin reaches the interface, so a view can only be looked at: no slider, no field, no answer that changes as someone types.

A widget people use needs code in the browser. That page holds the session, every figure of the workspace and an API that changes them, so code from someone else can't simply run there. A sandboxed frame alone is not enough: it keeps a script from the page, but with the strictest policy a browser takes, Chromium, Firefox and WebKit still looked up host names a script chose, and a name can carry data out.

## Decision

- **A `custom` block is drawn by a script of the plugin's package.** The manifest names scripts in `view_scripts` (`ViewScript` in `backend/app/plugins/manifest.py`), and a code report or widget returns `custom` blocks (`CustomBlock` in `backend/app/plugins/report_view.py`): the script, up to 256 KB of JSON as `data`, the height to hold, and a required `fallback`, which is an ordinary block. A view holds four at most.
- **Scripts are kept as logos are.** Taken from the checked package on install and update, 256 KB each, per plugin and commit (`backend/app/plugins/package_files.py`, `backend/app/plugins/scripts.py`, table `plugin_scripts`), and dropped with the last workspace that runs the commit. With row security on (ADR 0043) a workspace can't see whether another one runs it, so then they stay. `GET /api/plugins/scripts/{sha256}` serves one as plain text, to members of a workspace that has the plugin. Access tokens can't reach it.
- **The plain version goes out as the block itself**, with the widget's details beside it in `custom` (`drawable` in `backend/app/services/plugin_report_service.py`). A client that doesn't know widgets draws an ordinary view. An access token gets the plain version alone: `data` is meant for the plugin's own script, and the token may be another plugin's.
- **The script runs in a web worker, behind three walls**, all of them in `frontend/widget-kit/`:
  1. *The opening lines* (`frontend/widget-kit/prelude.ts`) run before it and take away every global outside a short list. They can't take away `import()`, which is syntax.
  2. *The policy* of the two nested sandboxed frames the worker is made in (`frontend/widget-kit/bundle.mjs`) allows no address at all. That stops `import()`. The opening lines refuse to start a widget where the policy is missing.
  3. *The list* (`frontend/widget-kit/contract.ts`): the script draws nothing. It sends a list of components, and Securo's code (`frontend/widget-kit/draw.tsx`) draws those it knows, with the props, styles and values it knows. A link or a frame would look up a name whatever the policy says, so neither is on it.
- **What a script may use is a library with a major version**, `securo-ui@1`: React, Securo's own button, label, text field, amount field, select and slider, plain text and layout, and the reader's language, number format and theme. Something gets on the list when more than one plugin needs it and it takes no web address and no HTML. A released version only grows; anything else is a new version beside it. Both files are built by `npm run build:kit` and loaded with the first widget on the screen.
- **A widget can't hold up or take over the page.** In some browsers the frame shares the page's thread, and a drawing can't be stopped halfway. So one that would take long is refused before it starts (`frontend/widget-kit/limits.ts`): Securo counts its parts, its text, and how often a browser lays out what is in grids, flex columns and full heights inside one another. In Safari's engine that multiplies, and twelve grids froze the page for good. The size of what a script sends and the time reading and drawing take are bounded too (`frontend/widget-kit/frame.tsx`). A script that breaks while it draws, floods, goes past a limit or doesn't answer for five seconds is stopped, and the plain version takes its place. An error in an event or a timer of a widget that is on the screen is only logged: what someone typed is worth more than a clean stop. The page watches the frame too, for when that one has stopped or never starts. The keyboard goes to a widget only when the person goes there.
- **The page always has the plain version to show** (`frontend/src/components/reports/CustomBlock.tsx`): in privacy mode, since Securo can't mask what a script writes, with a button to show the widget anyway; under "View as data"; and when the script fails or doesn't arrive within thirty seconds.
- **What someone typed or chose to show belongs to one widget.** An open widget takes new `data` for another month and keeps what was typed and chosen. Another report, plugin, workspace or title is another widget, and starts afresh. When the plugin was updated meanwhile, the open one keeps its old version and numbers, says so, and changes only when asked to.
- The install dialog says that the plugin also runs code in the browser.
- Extended by [0116](0116-widget-actions.md): after something a person did in the widget, what they typed can go to the plugin's code on the server.

## Consequences

- The promise is about the script in the browser: it reaches neither the page, nor the session, nor the network. The plugin's code on the server keeps ADR 0015's rule and can call the hosts named at install, so a plugin still needs trust.
- `data` reaches everyone who can open the view, viewers too.
- A script can still use a processor core and memory of the reader's device in its own worker, and draw text that looks like a message of Securo's inside its own block. What someone types there has no way out of the browser.
- An older Securo refuses a manifest with `view_scripts`. The catalog offers people the newest release their version runs (ADR 0089), so such a release sets `min_securo_version`. Remove such plugins, in every workspace, before going back to an older Securo: it can't read their manifest, so its plugin list breaks and it can't remove them either. Undoing the migration also drops the scripts: after coming back, such a plugin shows its plain version until it is removed and installed again.
- How much boxes inside one another count comes from timing hundreds of pairs of them in WebKit 27, and thousands of random ones in WebKit and Firefox 162. It is an estimate, with room for the layouts a widget needs. A nesting nobody has timed may still hold the page up for a few seconds each time the widget is opened: a drawing that takes over two seconds stops it.
- Every browser release can open a new way out. The check in CI pins its browsers through `playwright-core`, so updating that package is what looks at newer ones.
- React's renderer interface (`react-reconciler`) follows React's version, and both are updated together.
- What the frame sends to a browser that has no widget yet is about 690 KB, or 230 KB where the web server compresses it: the components with their styles and font, and React for the worker.

## Enforced by

- `frontend/widget-kit/checks/leaks.mjs`, the "Widget Lock" job in `.github/workflows/ci.yml`: a hostile script and a hostile drawing in the built frame, in Chromium, Firefox and WebKit, over a net that catches every name lookup and request. In the same run an ordinary worker must leak, and the check must fail without each of the three walls. `frontend/widget-kit/checks/use.mjs` covers typing, the keyboard, and scripts that hang, flood, or send something heavy or the heaviest that passes, with the page alive meanwhile.
- `frontend/widget-kit/contract.test.tsx` fails when anything on the list changes, and `frontend/widget-kit/draw.test.tsx` holds what is refused.
- `backend/tests/test_custom_widgets.py`: the manifest, the block's limits, keeping and serving scripts, the plain version for clients and tokens. It installs `examples/plugins/savings-time/`, and `frontend/widget-kit/example.test.tsx` draws it.
- `frontend/src/components/reports/CustomBlock.test.tsx`: when the plain version is shown, new data and new releases.
