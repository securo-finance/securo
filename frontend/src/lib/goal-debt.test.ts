import { describe, expect, it } from 'vitest'
import {
  debtPayoffProgressAmounts,
  goalRemainingAmount,
  isDebtCleared,
  isDebtPayoffGoal,
} from './goal-debt'

describe('goal-debt helpers (#1759)', () => {
  it('computes remaining debt and paid progress for the -10,000 -> -4,000 -> 0 example', () => {
    const goal = {
      initial_amount: -10000,
      current_amount: -4000,
      target_amount: 0,
      remaining_amount: 4000,
      is_debt_payoff: true,
    }
    expect(isDebtPayoffGoal(goal)).toBe(true)
    expect(goalRemainingAmount(goal)).toBe(4000)
    expect(debtPayoffProgressAmounts(goal)).toEqual({ paid: 6000, total: 10000 })
  })

  it('clamps paid amounts when debt grows deeper or is overpaid', () => {
    const deeper = {
      initial_amount: -10000,
      current_amount: -12000,
      target_amount: 0,
      remaining_amount: 12000,
      is_debt_payoff: true,
    }
    expect(goalRemainingAmount(deeper)).toBe(12000)
    expect(debtPayoffProgressAmounts(deeper)).toEqual({ paid: 0, total: 10000 })

    const overpaid = {
      initial_amount: -10000,
      current_amount: 500,
      target_amount: 0,
      remaining_amount: 0,
      is_debt_payoff: true,
    }
    expect(goalRemainingAmount(overpaid)).toBe(0)
    expect(debtPayoffProgressAmounts(overpaid)).toEqual({ paid: 10000, total: 10000 })
  })

  it('supports partial negative payoff targets and falls back cleanly when backend flags are absent', () => {
    const partial = {
      initial_amount: -10000,
      current_amount: -6000,
      target_amount: -2000,
    }
    expect(isDebtPayoffGoal(partial)).toBe(true)
    expect(goalRemainingAmount(partial)).toBe(4000)
    expect(debtPayoffProgressAmounts(partial)).toEqual({ paid: 4000, total: 8000 })
  })

  it('leaves savings goals unaffected', () => {
    const savings = {
      initial_amount: 0,
      current_amount: 2500,
      target_amount: 10000,
      remaining_amount: 7500,
      is_debt_payoff: false,
    }
    expect(isDebtPayoffGoal(savings)).toBe(false)
    expect(goalRemainingAmount(savings)).toBe(7500)
    expect(debtPayoffProgressAmounts(savings)).toBeNull()
  })

  it('distinguishes cleared debt from reached negative partial-payoff targets', () => {
    expect(
      isDebtCleared({
        initial_amount: -10000,
        current_amount: 0,
        target_amount: 0,
        remaining_amount: 0,
        is_debt_payoff: true,
      }),
    ).toBe(true)

    expect(
      isDebtCleared({
        initial_amount: -10000,
        current_amount: 250,
        target_amount: 0,
        remaining_amount: 0,
        is_debt_payoff: true,
      }),
    ).toBe(true)

    expect(
      isDebtCleared({
        initial_amount: -10000,
        current_amount: -2000,
        target_amount: -2000,
        remaining_amount: 0,
        is_debt_payoff: true,
      }),
    ).toBe(false)

    expect(
      isDebtCleared({
        initial_amount: -10000,
        current_amount: -1000,
        target_amount: -2000,
        remaining_amount: 0,
        is_debt_payoff: true,
      }),
    ).toBe(false)

    expect(
      isDebtCleared({
        initial_amount: -10000,
        current_amount: 0,
        target_amount: -2000,
        remaining_amount: 0,
        is_debt_payoff: true,
      }),
    ).toBe(true)
  })
})
