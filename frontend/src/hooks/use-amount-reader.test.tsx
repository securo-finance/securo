import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderHook } from '@testing-library/react'

const format = vi.hoisted(() => ({ locale: 'en-US', settled: false, failed: false }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => format.locale,
  useDisplayLocaleSettled: () => format.settled,
  useDisplayLocaleFailed: () => format.failed,
}))

import { useAmountNotation } from '@/hooks/use-amount-reader'

beforeEach(() => {
  format.locale = 'en-US'
  format.settled = false
  format.failed = false
})

describe('useAmountNotation', () => {
  it('keeps the notation the form opened with when the setting lands later', () => {
    const { result, rerender } = renderHook(() => useAmountNotation())
    expect(result.current.locale).toBe('en-US')
    expect(result.current.guessed).toBe(true)

    // The workspace writes dot_comma, but what was seeded is still en-US
    // text: "0.125" stays a quantity of 0.125, not 125.
    format.locale = 'pt-BR'
    format.settled = true
    rerender()
    expect(result.current.locale).toBe('en-US')
    expect(result.current.read('0.1250')).toBe(0.125)
    // Still a guess, so the reading that differs by 1000 is refused.
    expect(result.current.read('1.234')).toBeNull()
  })

  it("doesn't re-read typed text when another tab changes the format", () => {
    format.locale = 'pt-BR'
    format.settled = true
    const { result, rerender } = renderHook(() => useAmountNotation())
    expect(result.current.read('1.234')).toBe(1234)

    format.locale = 'en-US'
    rerender()
    expect(result.current.read('1.234')).toBe(1234)
    expect(result.current.read('12,50')).toBe(12.5)
  })
})
