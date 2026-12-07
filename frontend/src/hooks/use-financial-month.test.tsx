import { renderHook } from '@testing-library/react'
import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { WorkspaceContext } from '@/contexts/workspace-context'
import { useFinancialMonth } from '@/hooks/use-financial-month'

const ws = vi.hoisted(() => ({ current: {} as Record<string, unknown> }))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/lib/date-utils', () => ({ todayInTimezone: () => '2026-09-25' }))

const wrapper = ({ children }: { children: ReactNode }) => (
  <WorkspaceContext.Provider value={{ current: ws.current } as unknown as React.ContextType<typeof WorkspaceContext>}>
    {children}
  </WorkspaceContext.Provider>
)

describe('useFinancialMonth', () => {
  beforeEach(() => {
    ws.current = {}
  })

  it('is the calendar month when the workspace has no rule', () => {
    const { result } = renderHook(() => useFinancialMonth(), { wrapper })
    expect(result.current.isDefault).toBe(true)
    expect(result.current.currentKey).toBe('2026-09')
    expect(result.current.range('2026-09')).toEqual({ from: '2026-09-01', to: '2026-09-30' })
    expect(result.current.label('2026-09', 'en-US')).toBe('September 2026')
  })

  it('moves the current month, ranges and labels with a day-21 rule', () => {
    ws.current = { financial_month_mode: 'fixed_day', financial_month_day: 21, financial_month_shift_to_banking_day: false }
    const { result } = renderHook(() => useFinancialMonth(), { wrapper })
    expect(result.current.currentKey).toBe('2026-10')
    expect(result.current.range('2026-10')).toEqual({ from: '2026-09-21', to: '2026-10-20' })
    expect(result.current.label('2026-10', 'en-US')).toBe('Sep 21 – Oct 20')
  })
})


it('is the calendar month with no workspace provider at all', () => {
  const { result } = renderHook(() => useFinancialMonth())
  expect(result.current.currentKey).toBe('2026-09')
})
