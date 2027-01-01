import { describe, expect, it } from 'vitest'

import {
  pocketAllocationsAreValid,
  pocketAvailable,
  readPocketAllocationInput,
  roundToCents,
  sumPocketAmounts,
  withdrawalCap,
} from './pocket-allocation-utils'

describe('pocket amounts in whole cents', () => {
  it('sends an available balance the API accepts', () => {
    // 100.1 - 0.2 is 99.89999999999999 in floats; the API takes two decimals.
    expect(pocketAvailable(100.1, 0.2)).toBe(99.9)
    expect(pocketAvailable(1000.1, 333.2)).toBe(666.9)
  })

  it('shows a fully reserved account as zero, never below it', () => {
    const reserved = sumPocketAmounts([0.1, 0.2])
    expect(reserved).toBe(0.3)
    const available = pocketAvailable(0.3, reserved)
    expect(available).toBe(0)
    expect(Object.is(available, -0)).toBe(false)
  })

  it('rounds a typed amount to cents', () => {
    expect(roundToCents(12.345)).toBe(12.35)
    expect(roundToCents(0)).toBe(0)
  })
})

describe('withdrawalCap', () => {
  it('adds back what the withdrawal already takes from the pocket', () => {
    expect(withdrawalCap(0, -100, 100)).toBe(100)
    expect(withdrawalCap(40, -60, 100)).toBe(100)
  })

  it('never exceeds the transaction amount', () => {
    expect(withdrawalCap(500, -60, 100)).toBe(100)
  })

  it('does not count a saved deposit as money the withdrawal can take', () => {
    expect(withdrawalCap(40, 50, 100)).toBe(0)
    expect(withdrawalCap(40, 0, 100)).toBe(40)
  })
})

describe('pocketAllocationsAreValid in whole cents', () => {
  it('accepts exact cent sums that would drift in IEEE-754 floats', () => {
    expect(
      pocketAllocationsAreValid(
        [
          { goal_id: 'a', amount: 0.1 },
          { goal_id: 'b', amount: 0.2 },
        ],
        0.3,
      ),
    ).toBe(true)
  })

  it('rejects allocations exceeding the transaction by a single cent', () => {
    expect(
      pocketAllocationsAreValid(
        [
          { goal_id: 'a', amount: 0.1 },
          { goal_id: 'b', amount: 0.21 },
        ],
        0.3,
      ),
    ).toBe(false)
  })
})

describe('readPocketAllocationInput', () => {
  it('rejects sub-cent precision even when JS Number rounding would hide it', () => {
    expect(readPocketAllocationInput('9999999999999.991', 'en-US')).toEqual({
      kind: 'invalid_precision',
    })
    expect(readPocketAllocationInput('9.999.999.999.999,991', 'de-DE')).toEqual({
      kind: 'invalid_precision',
    })
    expect(readPocketAllocationInput('9999999999999.99', 'en-US')).toEqual({
      kind: 'valid',
      amount: 9999999999999.99,
    })
  })

  it('ignores trailing zeros beyond two decimals while rejecting ambiguous guessed input', () => {
    expect(readPocketAllocationInput('10.500', 'en-US')).toEqual({
      kind: 'valid',
      amount: 10.5,
    })
    expect(readPocketAllocationInput('0.000', 'en-US')).toEqual({ kind: 'empty' })
    expect(readPocketAllocationInput('1.000', 'en-US', true)).toEqual({
      kind: 'invalid_number',
    })
  })
})
