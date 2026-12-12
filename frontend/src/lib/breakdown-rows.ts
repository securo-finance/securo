/**
 * How many rows of a ranked breakdown fit in a given height, and which rows
 * to show when they don't all fit: the largest ones, with the rest folded into
 * one "Other" row that always comes last.
 */

export interface FitOptions {
  /** The height of one row, in pixels. */
  rowHeight: number
  /** The space between two rows, in pixels. */
  gap?: number
  /** Never fewer rows than this, even when they would overflow. */
  min?: number
  /** Never more rows than this, however much room there is. */
  max?: number
}

/** The number of rows that fit in `height`, between `min` and `max`. */
export function rowsThatFit(height: number, { rowHeight, gap = 0, min = 3, max = 10 }: FitOptions): number {
  const fit = Math.floor((height + gap) / (rowHeight + gap))
  return Math.max(min, Math.min(max, fit))
}

export interface Ranked {
  total: number
}

/**
 * The rows to show in `slots` rows. When every row fits they are all shown;
 * otherwise the first `slots - 1` (the input is ranked, largest first) and the
 * sum of the rest, for the "Other" row.
 */
export function foldIntoSlots<T extends Ranked>(rows: T[], slots: number): { shown: T[]; rest: number } {
  if (rows.length <= slots) return { shown: rows, rest: 0 }
  const shown = rows.slice(0, Math.max(slots - 1, 0))
  const rest = rows.slice(shown.length).reduce((sum, row) => sum + row.total, 0)
  return { shown, rest }
}
