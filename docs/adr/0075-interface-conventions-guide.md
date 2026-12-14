# 0075. Interface conventions live in a guide that changes with the code

- Status: Proposed
- Date: 2026-12-05
- Origin: #2046 (interaction states and tooltips); first applied to the Reports page in #2285

## Context

The frontend had no written conventions for how controls behave. Most icon-only and abbreviated controls described themselves through the native `title`: slow, unstyled, never shown on touch. The app's own tooltip (`frontend/src/components/ui/tooltip.tsx`) looked unlike every other overlay, and its enter animation never ran. Some controls were nearly invisible: the off track of a switch drawn with `--muted` or `--input` on `--card` is about 1.1:1. Hover states differed from screen to screen.

#2046 proposes fixing this in layers, ending with lint rules, which need a written rule behind them. These conventions also keep moving: a new component, a size, a colour. An ADR is not rewritten once merged, so recording each convention as an ADR would mean a new ADR for every adjustment.

## Decision

- The conventions live in `docs/DESIGN.md`, a guide edited in place. A pull request that changes or adds a convention updates the guide in the same pull request.
- `AGENTS.md` points contributors and their agents to the guide, next to the existing accessibility rule.
- The first conventions in the guide come from #2046 and #2285:
  - hints through `Hint`, never the native `title`;
  - abbreviated labels named in full;
  - one look and one timing for every tooltip;
  - 3:1 non-text contrast for controls in both themes, checked against the tokens;
  - hover distinct from the active state;
  - no `cursor-help`.
- `.github/ci/check_doc_paths.py` checks the paths the guide cites, as it does for `AGENTS.md` and the ADRs.

## Consequences

- A convention can change with a one-line edit and a reason in the pull request, instead of a superseding ADR.
- A reviewer can point at the guide; a contributor can read one page instead of inferring the rules from screens that don't agree.
- Screens that predate a convention move to it area by area, as #2046 proposes; until then, both coexist.
- The guide is only as true as its upkeep. Conventions a test or lint rule enforces say so in the guide; the rest depend on review.

## Enforced by

`.github/ci/check_doc_paths.py` keeps the guide's cited paths real. `frontend/src/pages/reports.test.tsx`, with #2285, covers the Reports hints. Nothing enforces the `title` ban, the contrast or the hover rules yet; the lint rules proposed in #2046 would cover `title` and icon-only controls.
