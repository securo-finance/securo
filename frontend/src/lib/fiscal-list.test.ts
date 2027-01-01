import { describe, expect, it } from 'vitest'

import { periodRange } from '@/lib/fiscal-list'

describe('periodRange', () => {
  it('covers whole months, across a new year too', () => {
    expect(periodRange('month', null, null, '2026-02')).toEqual({ from: '2026-02-01', to: '2026-02-28' })
    expect(periodRange('lastMonth', null, null, '2026-01')).toEqual({ from: '2025-12-01', to: '2025-12-31' })
    expect(periodRange('year', null, null, '2026-07')).toEqual({ from: '2026-01-01', to: '2026-12-31' })
  })

  it('takes dates only for a custom period, and only when they are dates', () => {
    expect(periodRange('any', '2026-01-01', '2026-01-31')).toEqual({})
    expect(periodRange('custom', '2026-01-01', null)).toEqual({ from: '2026-01-01', to: undefined })
    expect(periodRange('custom', 'yesterday', '2026-01-31')).toEqual({ from: undefined, to: '2026-01-31' })
  })
})
