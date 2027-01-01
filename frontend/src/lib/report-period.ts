/**
 * Period window math for the Reports date range selector.
 *
 * Presets (6M, YTD, 1Y, ...) and the custom range are normally anchored to
 * today: the API derives the start from `months` / `period` / `days` (or the
 * page sends the picked custom dates). Period navigation (issue #519) steps
 * the same window back by its own length: the window keeps its shape and every
 * date inside it moves back together. Shifted windows are sent to the API as
 * explicit `start_date` / `end_date`.
 *
 * "Month" means the workspace's financial month (ADR 0105); every function
 * that needs it takes the table of spans and defaults to the calendar month.
 */

import { CALENDAR_TABLE, monthOf, shiftKey, spanOfKey, type FinancialMonthTable } from './financial-month'

/** Explicit report window as timezone-naive `YYYY-MM-DD` strings. */
export interface PeriodWindow {
  from: string
  to: string
}

/** The five shapes a range preset can have. */
export type PeriodPreset =
  | { kind: 'month'; anchorDelta: number } // This Month (0) / Last Month (-1)
  | { kind: 'ytd'; fyStartMonth?: number } // YTD, start of the financial year (1 = January)
  | { kind: 'rolling'; months: number } // 6M / 1Y / 2Y ...
  | { kind: 'days'; days: number } // 30D rolling window
  | { kind: 'custom' } // user-picked from/to

function parseIso(iso: string): { y: number; m: number; d: number } {
  const [y, m, d] = iso.split('-').map(Number)
  return { y, m, d }
}

function iso(y: number, m: number, d: number): string {
  return `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`
}

/** Shift a date by whole days (calendar math, DST safe). */
export function addDaysIso(isoDate: string, delta: number): string {
  const { y, m, d } = parseIso(isoDate)
  const t = new Date(y, m - 1, d + delta)
  return iso(t.getFullYear(), t.getMonth() + 1, t.getDate())
}

/** Shift a date by whole months, clamping the day to the target month's end. */
export function addMonthsIso(isoDate: string, delta: number): string {
  const { y, m, d } = parseIso(isoDate)
  const target = new Date(y, m - 1 + delta, 1)
  const lastDay = new Date(target.getFullYear(), target.getMonth() + 1, 0).getDate()
  return iso(target.getFullYear(), target.getMonth() + 1, Math.min(d, lastDay))
}

/** Whole days from `from` to `to` (negative when `to` is earlier). */
export function daysBetween(fromIso: string, toIso: string): number {
  const f = parseIso(fromIso)
  const t = parseIso(toIso)
  return Math.round((Date.UTC(t.y, t.m - 1, t.d) - Date.UTC(f.y, f.m - 1, f.d)) / 86_400_000)
}

/** Months from one `YYYY-MM` key to another. */
function keysBetween(from: string, to: string): number {
  const f = parseIso(`${from}-01`)
  const t = parseIso(`${to}-01`)
  return (t.y - f.y) * 12 + (t.m - f.m)
}

/**
 * Start of the rolling window for a `months` preset. Mirrors the backend: the
 * start of the financial month `months` keys before the current one. The
 * calendar month goes back `months * 30` days from its 1st instead, and takes
 * the month it lands in (so 6M today means "since a month start, ~6 months
 * back").
 */
export function rollingStart(today: string, months: number, table: FinancialMonthTable = CALENDAR_TABLE): string {
  const { key } = monthOf(table, today)
  const { mode, day, shiftToBankingDay } = table.rule
  if (mode !== 'fixed_day' || day !== 1 || shiftToBankingDay) {
    return spanOfKey(table, shiftKey(key, -months)).start
  }
  return spanOfKey(table, addDaysIso(`${key}-01`, -(months * 30)).slice(0, 7)).start
}

/** The whole months `count` keys long that start at `firstKey`. */
function keyWindow(table: FinancialMonthTable, firstKey: string, count: number): PeriodWindow {
  return {
    from: spanOfKey(table, firstKey).start,
    to: spanOfKey(table, shiftKey(firstKey, count - 1)).end,
  }
}

/** Key of the first month of the financial year `today` is in. */
function financialYearKey(table: FinancialMonthTable, today: string, fyStartMonth: number): string {
  const { y, m } = parseIso(`${monthOf(table, today).key}-01`)
  return `${y - (m < fyStartMonth ? 1 : 0)}-${String(fyStartMonth).padStart(2, '0')}`
}

/**
 * Whole months a range covers, or null when it does not line up with month
 * boundaries. A range that starts on a month's first day and ends on a month's
 * last has an exact width in months; the day-based estimate below does not,
 * because a calendar year is 364 or 365 days and rounds up to thirteen.
 */
export function alignedSpanMonths(window: PeriodWindow, table: FinancialMonthTable = CALENDAR_TABLE): number | null {
  const first = monthOf(table, window.from)
  const last = monthOf(table, window.to)
  if (first.start !== window.from || last.end !== window.to) return null
  return keysBetween(first.key, last.key) + 1
}

/**
 * Window width in months: ceil of the span in days / 30, clamped to 1..24.
 * Same rule the page uses when it sends a custom range, so shifted windows
 * keep the `months` parameter the API expects.
 */
export function windowMonths(window: PeriodWindow): number {
  return Math.max(1, Math.min(24, Math.ceil(daysBetween(window.from, window.to) / 30)))
}

/**
 * Explicit window for a preset at a period offset.
 *
 * - Month presets (This Month / Last Month) always return dates: the API has
 *   no equivalent preset. `This Month` at offset 0 ends on `today`; every
 *   other combination is a full month.
 * - `ytd` at offset 0 returns null (the API's `period=ytd` path); other
 *   offsets span whole previous financial years.
 * - `rolling` / `days` at offset 0 return null (the API's `months` / `days`
 *   path); negative offsets step back by whole windows of the same number
 *   of months, each ending the day before the next one starts.
 *
 * `offset` counts periods of the preset (months, financial years, the
 * rolling length or the custom span), not calendar months.
 * - `custom` at offset 0 returns null (the page already sends the picked
 *   dates); negative offsets step the picked range back by its own length,
 *   in whole months when the range covers whole months, otherwise by its
 *   rounded span.
 */
export function periodWindow(
  preset: PeriodPreset,
  today: string,
  offset: number,
  customRange?: PeriodWindow,
  table: FinancialMonthTable = CALENDAR_TABLE,
): PeriodWindow | null {
  switch (preset.kind) {
    case 'month': {
      const anchor = shiftKey(monthOf(table, today).key, preset.anchorDelta + offset)
      const full = keyWindow(table, anchor, 1)
      if (offset === 0 && preset.anchorDelta === 0) {
        return { from: full.from, to: today }
      }
      return full
    }
    case 'ytd': {
      if (offset === 0) return null
      const first = financialYearKey(table, today, preset.fyStartMonth ?? 1)
      return keyWindow(table, shiftKey(first, 12 * offset), 12)
    }
    case 'rolling': {
      if (offset === 0) return null
      // The current window runs from the start of its first month to today,
      // so it spans whole months. Earlier windows are that many full months
      // each and end the day before the next one starts: no overlap.
      const firstKey = monthOf(table, rollingStart(today, preset.months, table)).key
      const span = keysBetween(firstKey, monthOf(table, today).key) + 1
      return keyWindow(table, shiftKey(firstKey, span * offset), span)
    }
    case 'days': {
      if (offset === 0) return null
      const step = preset.days * offset
      return {
        from: addDaysIso(today, -(preset.days - 1) + step),
        to: addDaysIso(today, step),
      }
    }
    case 'custom': {
      if (offset === 0 || !customRange) return null
      // A range that covers whole months (the year picker sends one, and so
      // does any month-to-month pick) steps by exactly that many months, each
      // window ending the day before the next one starts. Rounding its day
      // span instead would move a year back by thirteen months.
      // Custom ranges are real dates, so whole calendar months step as such,
      // also when a financial month happens to share both its ends. A whole
      // financial year, which is what the year picker sends, stays one.
      const aligned = alignedSpanMonths(customRange, table)
      if (aligned === 12 && monthOf(table, customRange.from).key.endsWith('-01')) {
        return keyWindow(table, shiftKey(monthOf(table, customRange.from).key, 12 * offset), 12)
      }
      const calendar = alignedSpanMonths(customRange)
      if (calendar !== null) {
        return keyWindow(CALENDAR_TABLE, shiftKey(customRange.from.slice(0, 7), calendar * offset), calendar)
      }
      if (aligned !== null) {
        return keyWindow(table, shiftKey(monthOf(table, customRange.from).key, aligned * offset), aligned)
      }
      const spanMonths = Math.max(1, Math.ceil(daysBetween(customRange.from, customRange.to) / 30))
      return {
        from: addMonthsIso(customRange.from, spanMonths * offset),
        to: addMonthsIso(customRange.to, spanMonths * offset),
      }
    }
  }
}

/**
 * The dates a period covers, always: the stepped window when there is one,
 * else the current one the API would anchor on its own (a preset's window
 * up to today, or the custom range). For reports that only take dates, such
 * as a plugin's (ADR 0028).
 */
export function explicitWindow(
  preset: PeriodPreset,
  today: string,
  offset: number,
  customRange?: PeriodWindow,
  table: FinancialMonthTable = CALENDAR_TABLE,
): PeriodWindow | null {
  const stepped = periodWindow(preset, today, offset, customRange, table)
  if (stepped) return stepped
  switch (preset.kind) {
    case 'ytd': {
      const first = financialYearKey(table, today, preset.fyStartMonth ?? 1)
      return { from: spanOfKey(table, first).start, to: today }
    }
    case 'rolling':
      return { from: rollingStart(today, preset.months, table), to: today }
    case 'days':
      return { from: addDaysIso(today, -(preset.days - 1)), to: today }
    case 'custom':
      return customRange?.from && customRange.to ? customRange : null
    default:
      return null
  }
}

/** The longest period a plugin report reads: the API's own cap (ADR 0028). */
export const PLUGIN_REPORT_MAX_DAYS = 731

/**
 * A window trimmed to `maxDays` at most, keeping its end.
 *
 * A plugin's report reads at most two years, while the presets and the custom
 * picker can ask for more: the 2Y preset starts on the 1st of the month 720
 * days back, so its window runs up to 781 days, and the custom picker takes
 * any range up to ten years. Trimming the start here keeps the report on the
 * right period instead of handing the API a window it refuses outright.
 */
export function clampPeriodWindow(window: PeriodWindow, maxDays = PLUGIN_REPORT_MAX_DAYS): PeriodWindow {
  if (daysBetween(window.from, window.to) <= maxDays) return window
  return { from: addDaysIso(window.to, -maxDays), to: window.to }
}

