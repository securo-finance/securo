# Custom widgets

A plugin with code can draw a widget of its own: people type in it, move a
slider, press a button, and the answer changes at once. It works on the
dashboard and as a report
([ADR 0114](../adr/0114-plugin-widgets-run-locked-in-the-browser.md)).

The widget is a script that runs in the reader's browser, in a web worker
without a page, a session or a network. It sends Securo a list of components,
and Securo draws them with its own buttons and fields. So a widget looks like
Securo in every theme, and the script never touches the page. What it can't work
out in the browser it asks your code on the server, with an [action](#actions).

The working references are
[`examples/plugins/savings-time/`](../../examples/plugins/savings-time/), how
long it takes to save an amount, worked out in the browser, with a plan that
someone can [save](#saving) for the whole workspace, and
[`examples/plugins/price-check/`](../../examples/plugins/price-check/), what a
price would leave in an account, which needs the server. Copy one of the folders
to start. General plugin docs are on the docs site:
[Writing a plugin](https://docs.usesecuro.com/docs/features/plugins/authoring) and
[Writing a plugin with code](https://docs.usesecuro.com/docs/features/plugins/code).

## A small one, whole

Three files. The plugin splits an amount between people.

`securo-plugin.json`, only what a widget adds to a plugin with code:

```json
{
  "min_securo_version": "0.31.0",
  "runtime": { "entrypoint": "split:plugin" },
  "view_scripts": { "split": { "path": "split.js", "libraries": ["securo-ui@1"] } },
  "contributes": {
    "widgets": [{ "key": "split", "name": "Split an amount", "code": true, "width": "third" }]
  }
}
```

An older Securo can't read a manifest with `view_scripts` or `actions`, or an
action that `saves`, and its calls have no `context.store`. So
`min_securo_version` must be at least 0.31.0, the first with custom widgets and
the store. People on an older one are then offered your newest release that
still runs there.

`split.py`, on the server:

```python
class Plugin:
    def widget(self, params, context):
        amount = 120
        return {"blocks": [{
            "type": "custom",
            "script": "split",
            "height": 170,
            "data": {"amount": amount},
            "fallback": {
                "type": "table",
                "columns": [
                    {"key": "amount", "label": "Amount", "format": "currency"},
                    {"key": "people", "label": "People"},
                    {"key": "each", "label": "Each", "format": "currency"},
                ],
                "rows": [{"amount": amount, "people": n, "each": amount / n} for n in (2, 3, 4)],
            },
        }]}


plugin = Plugin()
```

`split.js`, in the browser:

```js
const { React, start, ui, useSecuro } = Securo
const h = React.createElement

function Split({ data }) {
  const { format, parseAmount } = useSecuro()
  const [text, setText] = React.useState(null)
  const [people, setPeople] = React.useState(2)
  const amount = parseAmount(text ?? format.number(data.amount))
  return h('div', { className: 'space-y-3' },
    h(ui.Label, { htmlFor: 'amount' }, 'Amount'),
    h(ui.AmountField, { id: 'amount', className: 'w-full', value: text ?? format.number(data.amount), onChange: setText }),
    h(ui.Label, { htmlFor: 'people' }, `Between ${people}`),
    h(ui.Slider, { id: 'people', min: 1, max: 10, value: people, onChange: (value) => setPeople(Number(value)) }),
    h('p', { className: 'text-xl font-bold', role: 'status' }, amount === null ? '–' : format.currency(amount / people)))
}

start((data) => h(Split, { data }))
```

## The block

`widget` and `report` return it like any other block, at most 4 in one view.
What else they get and return is the same as for any report from code.

| Key | |
|---|---|
| `script` | Which of the manifest's `view_scripts` draws it. Required |
| `fallback` | The plain version: an ordinary block, with the fields in [`report_view.py`](../../backend/app/plugins/report_view.py). Required |
| `data` | What the script starts from: any JSON, up to 256 KB. Everyone who can open the view gets it, viewers too |
| `height` | 40 to 800 pixels, 240 if left out. It holds the place until the script has drawn. From then on the widget is as tall as what it draws |
| `title`, `width` | As in any other block |

**The plain version is a real part of the widget.** People see it when values
are hidden, under "View as data", and when the script fails to draw or stops
answering. The Android app and access tokens get it in place of the widget. The
server makes it before anyone types, so let it say what its numbers are for, as
the column with the amount does above. When values are hidden, only number fields
are: a title, a label and a text cell show as you wrote them, so keep amounts out
of them.

**A `title` says which widget it is.** It belongs to the custom block, not to its
fallback. With the same title for another month the widget stays open, with what
someone typed. With another title it starts afresh. So keep the month out of it,
and when a view has several widgets, give each a title of its own.

## The script

One file in the package, plain JavaScript in UTF-8, up to 256 KB. A plugin can
have ten. `libraries` names what it uses, and `securo-ui@1` is the one there is.

`Securo` holds everything:

| | |
|---|---|
| `React` | React 19 with its hooks |
| `start(view)` | Draws `view(data)`, and again whenever Securo has new `data`, for example for another month. What people typed is kept then, unless your code on the server fails for it or the title is another one. So read `data` where you need it: a copy in a state would stay the old one |
| `ui` | The components below |
| `useSecuro()` | The reader's side, see below |
| `run(action, args)` | Has your code on the server work something out, or [save](#saving), see [Actions](#actions) |
| `jsx` | For a build with JSX, see [With JSX](#with-jsx-and-types) |

### Components

| | Props, beside the common ones |
|---|---|
| `Button` | `variant` (`default`, `secondary`, `outline`, `ghost`, `link`, `destructive`), `size` (`default`, `xs`, `sm`, `lg`, and `icon` sizes), `disabled`, `onClick()` |
| `Label` | `htmlFor`, the `id` of its field |
| `Input` | `value`, `onChange(text)`, `onBlur(text)`, `onEnter()`, `placeholder`, `maxLength`, `disabled` |
| `AmountField` | The same, and `suffix`: a short mark after the number, such as % or USD. Marked as wrong while the number can't be read |
| `Select` | `value`, `options` (up to 500 of `{ value, label }`), `onValueChange(value)`, `placeholder`, `disabled`. Each option is drawn, also while the list is closed, so many long lists reach the [limits](#limits) |
| `Slider` | `value`, `min` (0), `max` (100), `step` (1), `onChange(text)`, `disabled` |

`div`, `section`, `span`, `p`, `strong`, `ul`, `li`, `h3` and `h4` are there too.

Everything takes `id`, `className`, `role`, `dir`, `style` and `aria-` attributes:

- `className` takes Tailwind's layout, text and color classes from a fixed list,
  in [`frame.css`](../../frontend/widget-kit/frame.css). `sm:` and `md:` measure
  the widget, not the window.
- `style` takes `background`, `backgroundColor`, `accentColor`, `color`, `width`
  and `height`. A color can be `var(--primary)`, `var(--chart-1)` and so on.

What isn't on the list is left out, and the browser's console names it. (Firefox's
console also has a line about a blocked `eval` for every widget: that is Securo
checking its own lock.)

### What differs from React in a page

- `onChange`, `onBlur` and `onValueChange` get the value, not an event.
- Only a `Button` can be clicked. A `div` takes no `onClick`.
- Fields need a `value`: there is no `defaultValue`.
- An error while drawing brings the plain version, unless an error boundary of
  yours catches it. Once the widget is on the screen, an error in an event, a
  timer or a promise doesn't: the widget and what someone typed stay, and only
  the browser's console names it. Catch those yourself, and say what went wrong.
- There is no `window`, `document` or `localStorage`, no `fetch`, and a `ref`
  gives no element. What is left is in
  [`prelude.ts`](../../frontend/widget-kit/prelude.ts).

### The reader's side

`useSecuro()` gives:

| | |
|---|---|
| `lang`, `dir` | The language (`en`, `pt-BR`) and its direction. Write your texts in it |
| `locale`, `currency` | The number format, which can differ from the language, and the view's currency |
| `format.currency(value, code?)` | `$1,234.50` |
| `format.percent(value, digits = 2)` | 12.5 is `12.50%` |
| `format.number(value, digits = 2)` | A number to put in a field: no marks between thousands, and up to `digits` decimals |
| `format.date(when, options?)` | A day (`2026-12-30`) or a time. `options` are those of `Intl.DateTimeFormat` |
| `parseAmount(text)` | What someone typed as a number, or null. People write numbers their own way: `1,234.5` or `1.234,5` |
| `dark`, `colors` | The theme, and its colors by name |
| `canSave` | Whether the reader may run the actions that [save](#saving). Turn their buttons off when not: it only hides them |

## Actions

Do a sum in the browser where you can: it is there at once. Ask the server for
what the browser hasn't got, such as a balance as it is right now, or an answer
from a host the plugin may reach. The manifest declares what can be asked:

```json
{
  "api_scopes": [{ "scope": "accounts:read", "purpose": "The balance of the account you pick." }],
  "actions": [{ "key": "check", "name": "Work out what a price leaves in an account", "inputs": ["accounts"] }]
}
```

The `name` is shown to the owner before installing. `inputs` are those of a code
report, each covered by `api_scopes`, without `transactions`, since an action has
no period. They are read when the action runs, for the whole workspace, also when
the dashboard shows only some accounts.

In the script, `run` gives a promise:

```js
const { run } = Securo

async function check() {
  setBusy(true) // turns the button off
  try {
    setAnswer(await run('check', { account, price }))
  } catch (error) {
    setProblem(error.message) // a sentence for the reader
  }
  setBusy(false)
}
```

On the server, your `action` method answers with any JSON. A float that is `NaN` or
infinite arrives as `null`:

```python
class Refused(Exception):
    pass


class Plugin:
    def action(self, params, context):
        sent = params["args"]
        account = next((a for a in params["data"]["accounts"] if a["id"] == sent["account"]), None)
        if account is None:
            raise Refused("This account isn't there any more. Pick another one.")
        return {"left": float(account["balance"]) - sent["price"]}
```

| In `params` | |
|---|---|
| `action` | Which one, by its key |
| `args` | What the script sent. It comes from a browser, so check it |
| `data` | The `inputs` |
| `today`, `currency`, `lang` | As a view gets them |

**An action follows something the person did**: a click, Enter, a picked option, a
change in a field. Each is good for one action, within five seconds. Leaving a field
counts only after a change in it. So an action can't run when the widget opens, long
after a click, or twice for one.

**Turn the button off before you call `run`**, as above. The second click of a
double click then does nothing.

**While someone types or drags a slider, wait until they pause**, for 300 ms say,
and then ask once. Securo runs a widget's actions one after the other. When more
than five wait, the oldest gets an error, so what was asked for last is what shows
in the end.

**An action that doesn't save only answers.** Viewers can run it too, so it must not change
anything at an outside service either. What it writes to its folder is gone for the next one,
and so is what it leaves in `/tmp` or `/dev/shm`. Keep files in `HOME` or `TMPDIR` all
the same: while a call runs, other plugins can see the names in those shared folders.

**When it fails, the promise does too**, and what the person typed stays. The error's
`message` is meant for them, in their language:

- An error of a class named `Refused` is for what they can put right. Its text is
  shown as you wrote it, up to 500 characters.
- For any other error Securo has a sentence of its own. The browser's console names
  the reason, and the backend's log the kind of error. What your code prints is in
  the log of `plugins-runner`.
- The same goes for an action that takes too long, a plugin that was switched off or
  removed, and one that was updated while the widget was open. Then Securo also
  offers to reload the widget.

## Saving

A plugin has a store of its own in each workspace it is installed in: small
JSON values by key ([ADR 0118](../adr/0118-a-plugin-keeps-data-of-its-own-in-each-workspace.md)).
Every call reads it: a view, an action, a sync and a routine. Only a sync, a
routine and an action that saves write to it, never a view: viewers open
views too.

An action saves when the manifest says so:

```json
"actions": [{ "key": "save", "name": "Save the plan for everyone in the workspace", "saves": true }]
```

Only people who can change the workspace can run it. Securo checks that on the
server. `useSecuro().canSave` tells the widget, so that it can turn its button
off, but that only hides the button: whatever is in `data` reaches viewers too.

In your code it is `context.store`:

| | |
|---|---|
| `entry(key)` | `{"value", "version"}`, or `None` when nothing is kept under `key`. An encrypted value also has `"secret": True` |
| `get(key, default=None)` | The value alone, or `default` |
| `list(prefix="", after=None, limit=100, reverse=False)` | `{"items", "next"}`: up to `limit` values, 200 at most, in the order of their keys, or from the last one down. Give `next` as `after` for the next page. Each item has `key`, `value`, `version` and `secret`, and an encrypted value has no `value` here. What the call itself set in that range is in the page too, as it will be kept, so a page can hold more than `limit` |
| `set(key, value, secret=False, version=...)` | Keeps `value` under `key`, encrypted with `secret=True` |
| `delete(key, version=...)` | Deletes what is kept under `key` |

A key has letters, digits and `. _ : / -`, up to 200 of them, so `history/2026-12`
lists by month. A value is any JSON.

**What a call writes is saved all together, once the call succeeded.** Until
then it stays in the call, and the call's own reads already find it. When the
call fails, nothing of it is saved. Right before saving, Securo checks once
more that the person may still change the workspace, and that your plugin is
still installed, on and at the release the widget came from. A sync's writes are
saved together with its `state`, and its new `secrets` are kept even when the
store refuses the rest.

**Nothing is overwritten by accident.** Each value has a `version`, a new one
with every save, never used twice. Give it back when you save, and the save goes
through only while the value still has it. So the view puts the version in
`data`, the widget sends it back with the save, and the action passes it on:

```python
def widget(self, params, context):
    found = context.store.entry("plan")
    plan = found["value"] if found else START
    return {"blocks": [{
        "type": "custom", "script": "plan",
        "data": {"plan": plan, "version": found["version"] if found else None},
        "fallback": {"type": "text", "text": words(plan)},
    }]}

def action(self, params, context):
    sent = params["args"]
    context.store.set("plan", checked(sent["plan"]), version=sent["version"])
    return {"saved": True}
```

`version=None` saves only while nothing is kept under the key. Without a
`version`, a call saves from the version it read itself, and overwrites a value
it never read. When someone saved the value in the meantime, in another tab or
on another screen, nothing of the call is saved, and the person reads that it
was saved elsewhere.

**Save from the version the person's changes started from**, not from the `data`
the widget has when they press Save. Other cards, other tabs and other people's
saves bring new `data` while someone types, and a save from it would go over a
plan they never saw. When `data.version` is no longer the one the changes
started from, say so, and let them start again from what is kept, as
savings-time does.

**After a save, the widget gets the new `data` before `run` gives the answer**:
Securo reads your plugin's views again first, waiting up to 10 seconds for them.
Past that, or when they can't be read, the answer comes first and the new `data`
as soon as Securo has it. The saved plan carries a new version, which is how the
widget knows it came: until then, keep showing what was saved.

```js
const [from, setFrom] = useState(undefined) // the version the changes started from
const [savedOver, setSavedOver] = useState(undefined) // after a save, until the plan just saved comes
const change = (name) => (value) => {
  setTyped((before) => ({ ...before, [name]: value }))
  setFrom((before) => (before === undefined ? data.version : before))
}
if (savedOver !== undefined && data.version !== savedOver) { // it came: the fields follow `data` again
  setTyped({})
  setFrom(undefined)
  setSavedOver(undefined) // and nothing else: "Saved" stays
}
const startAgain = () => { setTyped({}); setFrom(undefined); setSavedOver(undefined); setProblem(null) }
// The fields and Save stay off while this is true: a double click saves once, and nothing typed meanwhile is lost.
const waiting = busy || savedOver !== undefined
// Someone saved while these changes were made: say so, and keep Save off until the person starts again.
const stale = Object.keys(typed).length > 0 && !waiting && from !== data.version

async function save() {
  setBusy(true)
  try {
    await run('save', { version: from, plan })
    setSavedOver(from) // the fields keep showing what was saved until the new plan comes
  } catch (error) {
    setProblem(error.message)
  }
  setBusy(false)
}
```

Your plugin's other cards and reports are read again too, and so are other tabs.
When something goes wrong after the save was sent, or someone saved first, the
widget also gets what is kept by then. When no answer comes back at all, the
message says that it may have been saved.

**Plain values reach everyone in the workspace**, viewers too, through "Export my
data". Keep anything private in an encrypted value.

**Encrypted values**, with `secret=True`, are for a key to an outside service.
Securo opens one only for your plugin's call in the workspace it was saved in. It
is never returned by Securo's API or by `list`, and Securo leaves it out of the
messages it shows, stores or logs. Still, don't print one: what a call prints
before it is killed, out of memory for example, is logged as it was. Don't put
one in what a view or an action returns: everyone who opens it gets that. When
Securo can't open one any more, for example after its `SECRET_KEY` changed,
`entry` gives `"lost": True` and no value: ask for it again, and save it with
its version.

**Read what is kept with care.** An older release of your plugin may have saved
a value without a field the new one expects. Fill in what is missing rather than
failing, as savings-time does.

**The store belongs to your plugin in that workspace.** Another plugin, or yours
in another workspace, can't see it. Updating the plugin keeps it, and so do
switching it off and going between a local copy and the public version. Removing
the plugin deletes it, and the dialog says so first. "Export my data" holds it,
all but the encrypted values, and restoring that brings it back, also where the
plugin isn't installed yet: it finds its values once it is. Restored into a new
workspace, what Securo restores gets new ids, and a text in a value that is one
of those ids changes with it. Keys don't, neither a value's object keys nor the
store's keys: keep an id as a value, as in `[{"account": id, ...}]`, rather than
as a key.

## With JSX and types

[`securo.d.ts`](../../frontend/widget-kit/securo.d.ts) describes all of this. Copy
it into your project, and an editor marks a component or a prop that Securo
doesn't draw. In `tsconfig.json`:

```json
{
  "compilerOptions": {
    "target": "es2022", "lib": ["es2022"], "module": "esnext", "moduleResolution": "bundler",
    "strict": true, "noEmit": true, "skipLibCheck": true, "types": [],
    "jsx": "react-jsx", "jsxImportSource": "securo"
  },
  "include": ["src", "securo.d.ts"]
}
```

Import `react` and `securo` as usual. Securo has both already, so the build points
at them instead of packing them. With `esbuild`, and `@types/react` for the types:

```js
// build.mjs
import { build } from 'esbuild'

const GIVEN = { react: 'Securo.React', securo: 'Securo', 'react/jsx-runtime': 'Securo.jsx', 'securo/jsx-runtime': 'Securo.jsx' }
await build({
  entryPoints: ['src/split.tsx'], outfile: 'split.js', bundle: true, minify: true, format: 'iife', jsx: 'automatic', charset: 'utf8',
  plugins: [{
    name: 'given',
    setup({ onResolve, onLoad }) {
      onResolve({ filter: /^(react|securo)(\/jsx-runtime)?$/ }, ({ path }) => ({ path, namespace: 'given' }))
      onLoad({ filter: /.*/, namespace: 'given' }, ({ path }) => ({ contents: `module.exports = ${GIVEN[path]}` }))
    },
  }],
})
```

Commit the built script: Securo takes it from the package and builds nothing.

## Before a release

[Test your plugin locally](https://github.com/securo-finance/plugins#test-your-plugin-locally)
says how to install it on a Securo of your own, which has to be version 0.31.0 or
newer: an older one refuses the plugin. Or put its folder on your server, where each
edit is offered as an update ([ADR 0115](../adr/0115-plugins-from-a-folder-on-the-server.md)).
Look at the widget:

- on a phone, 320 pixels wide, and in a narrow card on the dashboard
- with the keyboard alone, and by touch
- in a light and a dark theme, and in another language and number format
- as data, and with values hidden

## Limits

| | |
|---|---|
| One drawing | 5,000 elements and texts, 20 levels deep, with 100,000 characters of text, also in fields, and a million in all. A list counts as twelve and each of its options as one, an amount field as three |
| One element | 60 props, 5,000 characters in a text, 1,000 in an attribute, 200 in a style |
| A script | Stopped when it doesn't answer for 5 seconds, sends over 1,500 messages in one, or keeps Securo drawing for most of 3 seconds |
| An action | 64 KB sent, 256 KB back, 15 seconds with the time it waits for others. One person can have three of a plugin under way |
| An open widget | Keeps its release. After an update, Securo offers to reload it |
| The store | 256 KB a value as JSON, 100 values saved by one call (they travel in its answer, which can't pass 16 MB), 5,000 values and 20 MB per plugin and workspace as Securo keeps them (encrypted values and text outside ASCII take more room), 200 values or 4 MB of plain values in a page of `list`, 1,000 reads or 40 MB read in one call: past that the call's store is closed |

What is too long in one element is cut. Past the limits of a drawing or a script,
the plain version takes the widget's place, and the browser's console says why.

**Some boxes inside one another take room from what is in them**: grids, flex
columns, and boxes as tall as what is around them (`h-full`, `min-h-full`, or a
`height` that isn't a plain length). Safari lays out what is in there again and
again. The first four cost next to nothing, or the first two if they are grids
with columns. From then on each one more leaves room for less than half as much.
Grids with columns directly in one another count from the second on, and each
leaves room for a quarter. Nine cards with sixteen tiles each fit well. To stack a
few lines, `space-y-1` does what a `grid gap-1` does and takes nothing.

A widget keeps nothing by itself: what people typed is gone when they leave the page,
or move cards around on the dashboard, unless an action [saved](#saving) it.
