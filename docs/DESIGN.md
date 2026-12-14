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

## Responding to a click

- **A click shows its effect in the next frame.** When what it opens takes long to render (a tab with charts, on a slower machine), the control marks itself from its own state and the rest renders as a transition (`startTransition`). Rendered inside the click, the page stays frozen with the old choice marked, as if the click had not been taken. The report tabs (`ReportTabList` in `frontend/src/pages/reports.tsx`) do this.
- **What a transition defers is checked where it is used, not only where it is set.** Until a transition commits, other clicks still see the state from before it, so a value that must fit the current view (a report's interval) is held to that view's options at render. `reports.tsx` derives `interval` and `rangeKey` from what was picked and what the active tab offers. A fallback range also uses offset 0: an offset belongs to the picked preset, so its dates, navigation and saved range must not carry that offset into a different preset. `frontend/src/pages/reports.test.tsx` covers overlapping tab switches and valid remembered offsets.
- **Animations stay.** A chart's entry animation is not the delay to remove; the delay is the time before anything changes.

## Hover and states

- **Hover reads apart from the active state.** Hovering a control changes it visibly, and differently from how it looks when on or selected. A selected segment that only "gets more selected" on hover is not a hover state.
- **A disabled control looks disabled and does not react to hover.**

## Layout stability

- **The page does not move sideways when its height changes.** The document scrolls and the content is centred, so `html` reserves the scrollbar's gutter (`scrollbar-gutter: stable` in `frontend/src/index.css`). Without it, a page short enough to lose its scrollbar (a tab while it loads, or a short one) sits half a scrollbar to the right of the others.
- **A dialog does not squeeze the page.** Radix stands in for the scrollbar it hides with a `margin-right` on `body[data-scroll-locked]`; with the gutter reserved that would count it twice, so `index.css` sets it back to 0, inside `@supports (scrollbar-gutter: stable)`: a browser that cannot reserve the gutter (Safari before 18.2) keeps Radix's margin.
- **A component that sizes itself from its own width keeps its height until it has measured.** Before the first measurement it reserves the height it will have at least, and it measures in a layout effect, so it never paints an empty frame. An empty frame collapses the page for that moment, and the browser sends a scrolled page back to the top. `CashflowSankey` in `frontend/src/components/reports/CashflowSankey.tsx` does this.

## Keeping this current

Add a section when a pull request settles a new convention: a component's sizes, an icon button's hover, a switch's colours. Remove a line when the code stops doing it. A convention that a test or lint rule enforces names that test or rule here.
