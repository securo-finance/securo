# 0075. Controls explain themselves in a styled hint, and stay visible at 3:1

- Status: Proposed
- Date: 2026-12-05
- Origin: #2046 (interaction states and tooltips); first applied to the Reports page in #2285

## Context

Most icon-only and abbreviated controls described themselves through the native `title` attribute. The browser shows it after about a second, in the operating system's own style, and never on touch. The Reports presets (`30D`, `3M`, `YTD`, `1Y`) and intervals (`D`, `W`, `M`, `Y`) carried only the abbreviation, with no full name anywhere.

The app's own tooltip (`frontend/src/components/ui/tooltip.tsx`) was rarely used. It looked different from every other overlay: a dark block with an arrow. Its enter animation never ran, because it keyed on `data-state=open` and Radix marks an open tooltip `delayed-open` or `instant-open`. The chart tooltips, with a card surface, thin border, rounded corners and a soft shadow, were the only ones that matched the rest of the interface.

Some controls were also hard to see. The off track of the Cash Flow "Include estimate" switch was `--muted` on `--card`, about 1.1:1 in the light theme.

## Decision

- **A control's explanation is a styled hint, never `title`.** `Hint` (`frontend/src/components/ui/tooltip.tsx`) wraps one control: `<Hint label={...}>{control}</Hint>`. It works around a Radix trigger rendered `asChild` too, such as a popover's. An icon-only control keeps its own `aria-label`; the hint is the visible part of the same name. `TooltipProvider` is mounted once, in `frontend/src/App.tsx`.
- **Abbreviated labels name themselves in full.** A segment that shows a short form (`3M`, `YTD`, `W`) gives the full name in its hint, worded for the screen it is on: past windows on the historical tabs, coming months on Cash Flow (`RANGE_HINTS` and `FORWARD_RANGE_HINTS` in `frontend/src/pages/reports.tsx`).
- **One look for every tooltip.** `TooltipContent` uses the chart tooltips' surface: `bg-card`, `border-border`, 0.75rem corners, a soft shadow, 12px text, no arrow. It animates on `delayed-open` and `instant-open`, scales from its trigger, and the provider waits 400 ms before the first hint, with a 300 ms skip window so neighbours open at once.
- **Controls hold 3:1 against what surrounds them** (WCAG 1.4.11, non-text contrast). This applies to a control's boundary, and to the parts that show its state, such as a switch's track and knob. It is checked in both themes against the tokens in `frontend/src/index.css`, not by eye. A token pair below 3:1 (`--muted` on `--card`, for example) is not used to draw a control.
- **Hover reads apart from the active state.** Hovering a control changes it visibly, and differently from how it looks when on or selected.
- **No `cursor-help`.** A "?" icon is a hint trigger like any other: it lights up on hover and shows its hint. The pointer stays as it is.

## Consequences

- Existing `title` attributes on interactive elements move to `Hint` area by area. Reports is the first (#2285); the shell (header and sidebar) is next. Until an area moves, both kinds coexist. New code uses `Hint` from the start.
- A control whose text can hide (a label shown only from `sm` up, a collapsed sidebar) keeps its hint at every width, so it still names itself when only the icon is left.
- Changing `TooltipContent` changes every tooltip in the app. Its look, delay and animation are decided here, not per screen.
- A contrast claim in a pull request comes with the computed ratio for both themes.
- Hints do not show on touch. A control whose meaning needs more than its icon on a phone still needs a visible label there. A long-press hint is left for later.
- The rest of #2046 (motion tokens, button press and loading states, an `IconButton` whose `label` is both name and hint, lint rules) builds on this ADR and will extend it when it lands.

## Enforced by

`frontend/src/pages/reports.test.tsx`, with #2285: the Reports presets and intervals show their full names in a hint, Cash Flow words them as coming months, and the period arrows carry a hint and no `title`. `frontend/src/locales/i18n.test.ts` keeps the hint texts in every locale.

Nothing enforces the `title` ban outside Reports, or the contrast and hover rules, yet. The lint rules proposed in #2046 would cover `title` and icon-only controls (`frontend/eslint.config.js`). Contrast is checked by hand against `frontend/src/index.css`.
