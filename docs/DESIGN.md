# Interface conventions

How Securo's screens behave, for anyone changing the frontend. This is a living guide (ADR 0075): when a pull request changes one of these conventions, it updates this file in the same pull request. Colours, fonts and radii come from the theme tokens in `frontend/src/index.css` and `frontend/src/lib/themes.ts`; the components are in `frontend/src/components/ui/`.

## Hints

- **A control's explanation is a styled hint, never the native `title`.** The native one shows after about a second, in the operating system's style, and never on touch. Wrap the control in `Hint` from `frontend/src/components/ui/tooltip.tsx`: `<Hint label={t('...')}>{control}</Hint>`. It also works around a Radix trigger rendered `asChild`, such as a popover's.
- **An icon-only control keeps its own `aria-label`.** The hint is the visible part of the same name, not a replacement for it.
- **A control whose text can hide keeps its hint at every width.** This covers a label shown only from `sm` up, and a collapsed sidebar. With the text gone, the hint is what still names the control.
- **An abbreviated label names itself in full** in its hint (`3M` → "Last 3 months", `W` → "Weekly"), worded for the screen it is on. On a forward-looking screen, `3M` means the coming months.
- **One look for every tooltip.** `TooltipContent` uses the chart tooltips' surface: card background, thin border, 0.75rem corners, a soft shadow, 12px text, no arrow. A screen does not restyle it, and its contents assume that surface (no classes drawn for a dark block).
- **One timing.** `TooltipProvider` is mounted once in `frontend/src/App.tsx`. It waits 400 ms before the first hint, with a 300 ms skip window so neighbours open at once. The enter animation keys on `delayed-open` / `instant-open`, which is how Radix marks an open tooltip.
- **No `cursor-help`.** A "?" icon is a hint trigger like any other: it lights up on hover and shows its hint. The pointer stays as it is.
- Hints do not show on touch. A control that needs more than its icon on a phone needs a visible label there.

## Dropdowns and selectors

- **Use the shared kit for new or changed dropdowns.** A form value uses `Select` from `frontend/src/components/ui/select.tsx`; a list of actions uses `DropdownMenu` from `frontend/src/components/ui/dropdown-menu.tsx`. Category, payee and other searchable pickers keep their existing shared components. Do not build another menu or add a native `<select>` for the same interaction. Migrate older controls when their screen is changed, rather than restyling unrelated pages.
- **Every dropdown except a date picker is searchable.** With the list open, typing locates options without requiring a visible search field; preserve the shared Radix type-ahead in selects and action menus, with a meaningful `textValue` when icons or flags precede the label. Searchable category/payee pickers keep their existing search field. Calendar/date pickers are exempt.
- **One surface and alignment.** Use the theme’s popover surface and foreground, a thin border, 0.75rem corners and a soft shadow. A select opens by its trigger, at least as wide as it, with its height bounded by the available viewport; the options scroll inside it. Keep labels readable on narrow screens and the chevron separate from the value.
- **Selection stays visible while another option is hovered.** Keep the selected item’s checkmark and a selected background; hover and keyboard focus use the accent surface. A disabled item cannot be picked or gain a hover state. Triggers keep the shared kit's border (`border-input` on `Select`, `border-border` on calendar and month controls).
- **Keyboard and focus behavior comes from the shared kit.** Give every trigger a visible, associated label (or an accessible name for an icon action). Preserve arrows, type-ahead, Enter/Space on triggers, Enter to select and Escape to close; text inputs keep Space for the search query. Closing returns focus to the trigger. Opening a menu inside a modal does not close the form or discard its fields.
- **Currency options start with their international code.** Show the code before the name (for example, `BRL — Brazilian Real`); a flag is decorative. Sort currency options alphabetically by code, including a saved currency temporarily missing from the loaded list. The shared `CurrencySelect` in `frontend/src/components/currency-select.tsx` uses a visible search field: typing any part of a code or name filters the list immediately, ignoring case and accents. Preserve the names supplied by the currency catalogue; platform-localized names are a fallback when no catalogue name is available and may also serve as search aliases. Filtering keeps alphabetical order and the panel’s height so the search field does not jump. The currency list hides its scrollbar while keeping wheel, touch and keyboard scrolling; it does not disable overflow.
- **Optional means a visible way to choose none.** An optional selector offers a translated “None” option; a required selector shows a placeholder until a value is chosen and keeps form validation. Long searchable lists reuse a searchable picker rather than shrinking or clipping the menu.

## Contrast

- **A control holds 3:1 against what surrounds it** (WCAG 1.4.11, non-text contrast). This applies to its boundary, and to the parts that show its state: a switch's track and knob, a checkbox's box, a selected segment.
- **Check it in both themes against the tokens, not by eye.** A pull request that claims a contrast gives the computed ratio for each theme. Light-theme pairs that fail for controls:

  | Pair | Ratio |
  |------|-------|
  | `--muted` on `--card` | 1.10:1 |
  | `--input` / `--border` on `--card` | 1.19:1 |

  These pass:

  | Pair | Light | Dark |
  |------|-------|------|
  | `--muted-foreground` on `--card` | 4.76:1 | 5.53:1 |
  | `--primary` on `--card` | 4.47:1 | 5.98:1 |

- Text follows WCAG's text contrast (4.5:1 for body text).
- **Outlined controls keep the theme's light border.** Buttons, inputs, selects, date and month pickers draw their boundary with `--input` / `--border`, as the shared kit sets it; do not recolor it to `--muted-foreground` to reach 3:1. The dark outline changed the look of every screen that uses the shared controls and was reverted.

## Responding to a click

- **A click shows its effect in the next frame.** When what it opens takes long to render (a tab with charts, on a slower machine), the control marks itself from its own state and the rest renders as a transition (`startTransition`). Rendered inside the click, the page stays frozen with the old choice marked, as if the click had not been taken. The report tabs (`ReportTabList` in `frontend/src/pages/reports.tsx`) do this.
- **What a transition defers is checked where it is used, not only where it is set.** Until a transition commits, other clicks still see the state from before it, so a value that must fit the current view (a report's interval) is held to that view's options at render. `reports.tsx` derives `interval` and `rangeKey` from what was picked and what the active tab offers. A fallback range also uses offset 0: an offset belongs to the picked preset, so its dates, navigation and saved range must not carry that offset into a different preset. `frontend/src/pages/reports.test.tsx` covers overlapping tab switches and valid remembered offsets.
- **Animations stay.** A chart's entry animation is not the delay to remove; the delay is the time before anything changes.

## Touch targets

- **A control on a phone is at least 44 × 44 px to tap, whatever the size of its icon.** The phone header's buttons (menu, search, notifications, assistant, privacy, user menu) are 44 px boxes around icons that keep their 18–20 px (`MOBILE_HEADER_BUTTON` in `frontend/src/components/app-layout.tsx`). Negative margins on the first and last keep the icons where the bar's padding puts them, and the bar keeps its 56 px height.
- **A badge sits on the icon, not on the target's corner.** A count anchored to a 44 px box floats away from the icon it belongs to; `NotificationBell` takes `badgeOnIcon` for that.
- **When the targets don't fit, text goes before the targets shrink.** The app's name next to the logo is hidden under 336 px, or under 384 px when the assistant's button makes five targets; the link keeps its accessible name.
- **A row of segments that can't fit wraps, it doesn't squeeze.** Each segment keeps its 44 px target and its label on one line. The Performance period buttons (`frontend/src/components/portfolio-performance.tsx`) wrap four to a row on a phone, a label longer than a quarter of the row taking the room it needs, and sit seven in a row from `sm` up, where a long label wraps inside its button. The return method toggle next to them takes its own row on a phone, and when one label doesn't fit half of it ("Ponderado pelo dinheiro" at 390 px) the two buttons stack.
- **On a phone, a page's tabs stay on one row.** The row fills the width, and when a language's labels don't fit it scrolls by swipe inside itself, as on Reports and Notifications. The Assets tabs (`frontend/src/pages/assets.tsx`) also bring the open tab into view, by scrolling the bar and never the page. A tab's decorative icon goes before its label does.

## Hover and states

- **Hover reads apart from the active state.** Hovering a control changes it visibly, and differently from how it looks when on or selected. A selected segment that only "gets more selected" on hover is not a hover state.
- **A disabled control looks disabled and does not react to hover.**

## Layout stability

- **The page does not move sideways when its height changes.** The document scrolls and the content is centred, so `html` reserves the scrollbar's gutter (`scrollbar-gutter: stable` in `frontend/src/index.css`). Without it, a page short enough to lose its scrollbar (a tab while it loads, or a short one) sits half a scrollbar to the right of the others.
- **A dialog does not squeeze the page.** Radix stands in for the scrollbar it hides with a `margin-right` on `body[data-scroll-locked]`; with the gutter reserved that would count it twice, so `index.css` sets it back to 0, inside `@supports (scrollbar-gutter: stable)`: a browser that cannot reserve the gutter (Safari before 18.2) keeps Radix's margin.
- **Text that changes while the user drags does not move the layout.** Whether a control wraps onto its own line must not depend on text that a drag changes (dates, a figure); otherwise it wraps on and off as the text changes and moves what is under the pointer or finger. The performance chart's "Clear selection" sits on the label line above the figure, with a negative margin so it doesn't make that line taller. It stays laid out with no period, only hidden, and the label reserves the width of its other state's text, so the button wraps (on a narrow phone) or doesn't the same way whether a period is selected or not (`frontend/src/components/portfolio-performance.tsx`).
- **A form in a dialog keeps its size while it is filled in.** Build it with `FormDialogContent`, `FormDialogBody` and `FormField` from `frontend/src/components/form-dialog.tsx`. The width is one class for the life of the form, never one that depends on what was typed or added; the title and the buttons stay put and only the body scrolls, with the room of its scrollbar kept. A form that grows (line items, installments, prices) is `steady`: it opens at its full height. Fields share a grid whose columns are `minmax(0, 1fr)`, and a picker fills its column, so a long name is cut short instead of widening it. A field that can show an error keeps the line under it from the start, for its hint or for the error, so nothing beside or below moves. The invoice, recurring invoice, product and fiscal document forms do this.
- **A component that sizes itself from its own width keeps its height until it has measured.** Before the first measurement it reserves the height it will have at least, and it measures in a layout effect, so it never paints an empty frame. An empty frame collapses the page for that moment, and the browser sends a scrolled page back to the top. `CashflowSankey` in `frontend/src/components/reports/CashflowSankey.tsx` does this.

- **A calendar reserves room for six weeks.** Changing between five- and six-week months keeps the day grid’s height, so the navigation arrows stay in place and a constrained popup does not switch sides just because the month changed. `frontend/src/components/ui/calendar.tsx` reserves this space. Date-picker popups are bounded by the available viewport height and scroll internally on short windows.

## Optional dates

- **An optional date can be cleared without closing its form.** Opt into `DatePickerInput`’s `clearable` action for nullable dates. Clearing closes the calendar and returns an empty value; the form stays open. Required dates do not offer this action. The recurring form uses it for its end date.

## Recurring screens

- The recurring page and its create/edit, price-history and delete dialogs use styled hints for icon actions, associated form labels and the shared `Switch` for on/off settings. Card-detected recurring items show their last charge as text, including on touch, and keep full merchant names readable on a phone.
- Measured in the default theme’s light/dark modes: selected calendar text (`card` on `foreground`) holds 17.85:1 / 15.71:1; primary recurring actions (`card` on `accent-foreground`) hold 6.29:1 / 8.95:1. Income/expense text uses emerald/rose 700 in light mode and 400 in dark mode (at least 5.36:1 / 6.24:1 against the card).
- Shared calendar/month controls keep a distinct selected state and full month names in hints. Their navigation and modal close actions retain accessible names. Focusing a dialog’s close button or a calendar/month navigation button does not automatically open its hint: that extra layer would consume the first Escape instead of closing the dialog or picker. Hover still shows the hint. `frontend/src/components/month-stepper.test.tsx` and the recurring page/component tests cover the existing interactions.

## Dashboard widgets

- **A credit card's figure is what it asks for on its next due date.** The card's open bill (`open_bill_total`, the figure the card's page shows for that bill) leads, and the widget's total and what is left after paying add up those bills. The card's balance is a second line in `text-muted-foreground` (4.76:1 light, 5.53:1 dark on `--card`), shown only when it differs from the bill. It is labelled as the balance, not as the used limit: a connected card's balance is its used limit, installments due on later bills included, but a manual card's leaves out charges dated after today. A card with no known bill shows its balance. A shared credit line is one row: it owes what is left of its cards' open bills once the line's payments are counted (`line_open_bill_total`), and its balance while that is unknown. `CreditCardsWidget` in `frontend/src/components/dashboard-widgets.tsx` does this, covered by `frontend/src/components/dashboard-widgets.test.tsx`.

## Transaction cards on a phone

Below 768 px a transaction is a card (`frontend/src/components/mobile-transaction-row.tsx`) of three columns: category icon, name and account, and the amount. The amount column is 108 px; a long amount or reimbursement tag widens it, and any other tag is cut at 109 px.

- **Each day is a block of its own** (`frontend/src/components/mobile-day-group.tsx`): its title outside, "Today, Dec 29" or "Sun, Dec 27" with the year only when it is not the current one, and its rows in one card. "Today" is the workspace's day. The title is in the interface's language; the date format only orders it within that language.
- **The amount column reads tags, amount, what it was before.** A foreign amount leads with the server's conversion and shows the original under it; a reimbursed one leads with what is left, in its own currency, over "of …". Without a real conversion the original leads, and so does an amount in the account's own currency on that account's page. A reimbursed row or a viewer's share shows no conversion, which would be of the whole amount.
- **Tags are written out**, each with an icon, one per line above the amount (`frontend/src/components/mobile-transaction-tags.tsx`). The installment tag shows its number and is named "Installment 3 of 10".
- **The order goes from what asks for action to what changes the amount:** reminder or flag, unpaid, pending; recurring, installment, split by category; group, settlement, projected, ignored, reimbursement. The tag nearest the figure is the one that explains it.
- **A group tag says which group.** A transaction split with a group shows its name. Money a group paid back shows, with its own icon, the name of that group, or "2 groups" when it pays back several, and is named "Payback from the group X" or "Payback from 2 groups: X and Y". While a name is not loaded, or for a group the list does not have, it reads "Settlement" and is named "Payback (settlement)".
- **Grey means money that does not count or has not happened:** ignored (also struck through, shown in full with its sign), projected, and fully reimbursed.
- **An amount never wraps and is never cut.** It steps down from 15 px to 13, 12 and 11 px as it gets longer.
- **The icon selects, and so does holding the card.** The icon's button covers the card's left corner; while anything is selected a tap anywhere on a card toggles it (Shift+click selects the range), and the selected card shows a round check in place of its icon, over a `primary` tint. Grey text on that tint takes 30% of `foreground`, which keeps it at 6.03:1 or more in every built-in theme. In light mode the income amount (emerald-800) and the savings (emerald-700), holding (emerald-700) and investment (amber-700) icons take a darker tone there, for 4.5:1 on text and 3:1 on icons.
- **The description takes three lines at most** and ends in "…"; the whole text stays in the DOM for a screen reader.
- **The account takes one line, a transfer two:** the account the money leaves over the one that receives it, which follows ⇄. A card with known digits reads "Bank ••1234", the digits being those of the card the purchase was made with, else the account's: "Cartão de Crédito" at the end of its name is dropped, whoever named it. A long name ends in "…"; the digits are never cut.

- **A linked transfer is one card** (`frontend/src/components/mobile-transfer-row.tsx`) in the transactions list: the outgoing side over the incoming one, a blue arrow between their account icons and a thin line between their texts. Each side shows the account as its title, which wraps when long, the bank's text on one line and the signed amount in a dark grey, as money moved between one's own accounts is neither income nor expense. The icons stay by the arrow; tags, the new dot, the group and the original currency stay on their side. The card sits on the day the money left, and the incoming side says "Arrived on Dec 12" when the money arrived on another day than that one.
- **The pair is selected and counted as one.** Either icon selects both sides and bulk actions take both, while counts in the selection bar, the delete dialog and the export button say one. A tap on a side's text opens that side. A filter that keeps only one side shows it as a common card, and page totals still count transactions.
- **The top of the page is fixed, and only the list scrolls** (`frontend/src/components/mobile-transactions-header.tsx`): the month written out with its two arrows and the menu, then search, Filters and add, then the totals. It sticks under the app bar, and shows a line and shadow once the list passes behind. On a screen under 30rem tall (a phone on its side, a zoomed page) it scrolls away with the list, which it would otherwise nearly cover. The chips of active filters are outside it, at the start of the list, so filtering or selecting never changes its height. While it is fixed, whatever below it is brought into view (a row opened by a link, a control reached with the keyboard) stops under it.
- **The totals are a 44 px strip in that header** (`frontend/src/components/mobile-summary-strip.tsx`): income, expenses and net in three columns, not a block at the end of the list. A long value gets smaller type, never cut, and the height stays. Tapping shows the transaction count and, when above zero, the excluded total; a second tap, a tap outside or a scroll closes it, and the tap outside does nothing else. It is gone when there are no transactions and in the calendar. Income, expenses and net are signed by where the money went.

`frontend/src/components/mobile-transaction-row.test.tsx` covers the order, the amounts and the account names, `frontend/src/components/mobile-transfer-row.test.tsx` and `frontend/src/pages/transactions-transfer-card.test.tsx` the transfer card, and `frontend/src/lib/date-utils.test.ts` the day titles.

## Plugin widgets

A plugin can draw its own widget (ADR 0114), with the parts in `frontend/widget-kit/draw.tsx`. They are Securo's own components, so what this guide says of a control holds there too.

- **The page says whose it is before someone types.** On the dashboard, "From ..." sits above a widget the plugin draws, and below everything else.
- **What replaces a widget is never silent.** A short notice says why the plain version is there and has the one button that changes it. "View as data" and "View as widget" stay below the block.
- **A bar that sticks to the top of the page carries `data-top-bar`.** A widget asks the page which part of it can be seen, to open a list where the reader looks, and the page counts what such a bar covers. The bars in `frontend/src/components/app-layout.tsx` have it.
- **The slider** is the browser's own `range` input in Securo's look. The thumb carries a ring in `--muted-foreground` (4.76:1 light, 5.53:1 dark), whatever color the plugin gives it. A touch that turns out to scroll the page puts the value back.

## Fiscal documents

- **One place says how a document is.** The card on the invoice shows a single state (on its way, waiting, being checked, issued, refused, cancelled) with one main action. Earlier documents stay folded under it.
- **A test never looks real.** The button that issues a test says so, and the card of a test document carries the test badge in every state.
- **What is missing is asked where it is missing.** The issue dialog opens with the missing fields in sight and the rest folded under what is already known. A failed submit moves the focus to the first field to fix, and nothing typed is lost.
- **A refusal is a sentence and a next step.** The issuer's own message stays available, folded.
- **A fiscal document is read on the page and goes by its number.** "View document" opens it among the invoice's files, without a download. Each of its files is titled with the document's number, never with the file's name, and carries the test and cancelled marks there too. A file made for the accountant (the XML) says so and offers its download, and none of them offers remove. `frontend/src/pages/invoice-fiscal-files.test.tsx` covers this.

## Plugins

- **Paused is not a failure.** A connection whose plugin is off, or that only the other copy of the plugin supports, shows a muted "Paused" and why, on the plugin's page and on Accounts. It keeps no error colour from its last sync and offers no sync, sign-in or edit, only its removal (`connectionPause` in `frontend/src/lib/plugin-connectors.ts`).
- **A plugin from a folder on the server says so** wherever it is offered or installed, with the "Local" mark (`LocalMark` in `frontend/src/components/plugin-meta.tsx`) and its hint. It has no stars or dates to show, and a source link only when its manifest names a repository.

## Keeping this current

Add a section when a pull request settles a new convention: a component's sizes, an icon button's hover, a switch's colours. Remove a line when the code stops doing it. A convention that a test or lint rule enforces names that test or rule here.
