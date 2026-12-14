# 0087. A plugin's pie or donut is drawn as ranked bars; both stay in the contract

- Status: Accepted
- Date: 2026-12-10
- Origin: #2403
- Refines: [0028](0028-plugin-reports.md)

## Context

ADR 0028 lets a plugin's report or widget ask for a `pie` or a `donut` chart: a query report through `chart: "pie"` in its manifest (`Report` in `backend/app/plugins/manifest.py`), a code report through a chart block with `chart: "pie"` or `"donut"` (`ChartBlock` in `backend/app/plugins/report_view.py`). Securo is replacing its own pies and donuts with bars (#2403): people compare lengths on one baseline much more accurately than angles or arcs, small slices can't be read at all, and a slice's value was only shown on hover. A plugin's pie had all of those problems.

Plugins are published and installed independently of Securo's releases. Removing the two values from the contract would make every plugin that uses them fail validation, which takes its report or widget off the page.

## Decision

- `ReportView` (`frontend/src/components/reports/ReportView.tsx`) draws a `pie` or `donut` chart block as ranked bars (`ShareBars`): each part on its own row, largest first, with its share and value written out and a bar as long as its share of the total, in the color the plugin gave it. Parts at zero or below take no share of a whole and are left out, as the pie left them out.
- A query report with `chart: "pie"` keeps becoming a `donut` block (`frontend/src/lib/plugin-report-view.ts`), and is therefore drawn the same way.
- The contract doesn't change: both values still validate, with the same rules (one series, no second axis; a query pie not by month and not for `net`). The schema docstrings mark them as deprecated in favour of `horizontal_bar` (a view) or `bar` (a query report, which is drawn horizontally when it isn't by month).

## Consequences

- No plugin breaks, and none has to change to get the new drawing.
- A plugin author who wants a part-to-whole chart gets bars whatever they ask for. A pie can't be brought back by a plugin.
- The two values can only be removed by a later ADR that accepts breaking the plugins still using them.

## Enforced by

`backend/tests/test_report_plugins.py::test_a_pie_or_donut_view_still_parses` (both values still parse) and the "ReportView pie and donut charts" tests in `frontend/src/components/reports/ReportView.test.tsx` (drawn as ranked bars with shares and values written out, values masked in privacy mode).
