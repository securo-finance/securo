import { describe, expect, it } from 'vitest'

import { monthRange, shiftMonth } from './month-utils'
import { pluginWidgetWindow, queryReportView } from './plugin-report-view'
import type { PluginReportDefinition, PluginReportResponse } from '@/types'

const t = ((key: string) => key) as never

describe('pluginWidgetWindow', () => {
  it("counts a widget's period back from the month on screen", () => {
    expect(pluginWidgetWindow('2026-02', 'month', monthRange)).toEqual({ from: '2026-02-01', to: '2026-02-28' })
    expect(pluginWidgetWindow('2026-05', 'year_to_date', monthRange)).toEqual({ from: '2026-01-01', to: '2026-05-31' })
    expect(pluginWidgetWindow('2026-03', 'last_12_months', monthRange)).toEqual({ from: '2025-04-01', to: '2026-03-31' })
  })

  it('counts in the months `range` gives, so a financial month starts where its rule says', () => {
    // A month keyed by the 21st of the month before.
    const range = (key: string) => ({ from: `${shiftMonth(key, -1)}-21`, to: `${key}-20` })
    expect(pluginWidgetWindow('2026-03', 'month', range)).toEqual({ from: '2026-02-21', to: '2026-03-20' })
    expect(pluginWidgetWindow('2026-03', 'year_to_date', range)).toEqual({ from: '2025-12-21', to: '2026-03-20' })
    expect(pluginWidgetWindow('2026-03', 'last_12_months', range)).toEqual({ from: '2025-03-21', to: '2026-03-20' })
  })
})

describe('queryReportView', () => {
  const report: PluginReportDefinition = { key: 'r', name: { en: 'R' }, measure: 'expenses', group_by: 'category', chart: 'bar' }
  const data: PluginReportResponse = {
    key: 'r', code: false, measure: 'expenses', group_by: 'category', chart: 'bar', currency: 'USD', total: 10,
    rows: [{ key: 'a', label: 'A', value: 10, color: null }],
  }

  it('shows the total, the chart and the table on the reports page', () => {
    expect(queryReportView(report, data, t).blocks.map((block) => block.type)).toEqual(['kpi', 'chart', 'table'])
  })

  it('leaves the table out of a widget that has a chart, and keeps it when the table is the chart', () => {
    expect(queryReportView(report, data, t, { card: true }).blocks.map((block) => block.type)).toEqual(['kpi', 'chart'])
    const table = { ...report, chart: 'table' as const }
    expect(queryReportView(table, data, t, { card: true }).blocks.map((block) => block.type)).toEqual(['kpi', 'table'])
  })
})
