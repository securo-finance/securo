import type { Goal, GoalSummary } from '@/types'

type GoalLike = Pick<
  Goal | GoalSummary,
  'target_amount' | 'current_amount' | 'initial_amount' | 'remaining_amount' | 'is_debt_payoff'
>

/**
 * Whether a goal pays down a negative starting balance toward a target <= 0.
 * Prefers the backend flag when present and falls back to initial/target signs.
 */
export function isDebtPayoffGoal(goal: GoalLike): boolean {
  if (typeof goal.is_debt_payoff === 'boolean') return goal.is_debt_payoff
  const initial = Number(goal.initial_amount ?? 0)
  const target = Number(goal.target_amount)
  return initial < target && target <= 0
}

/**
 * Remaining amount needed to reach the goal target, floored at 0.
 * For a debt payoff goal from -10,000 to 0 currently at -4,000, returns 4,000.
 */
export function goalRemainingAmount(goal: GoalLike): number {
  if (goal.remaining_amount !== undefined && goal.remaining_amount !== null) {
    return Math.max(0, Number(goal.remaining_amount))
  }
  return Math.max(0, Number(goal.target_amount) - Number(goal.current_amount))
}

/**
 * Whether a debt payoff goal's debt is actually cleared (balance >= 0),
 * rather than merely having reached a negative partial-payoff milestone.
 */
export function isDebtCleared(goal: GoalLike): boolean {
  const current = Number(goal.current_amount)
  if (Number.isFinite(current) && current >= 0) return true
  const target = Number(goal.target_amount)
  return Number.isFinite(target) && target >= 0 && goalRemainingAmount(goal) <= 0
}

/**
 * Amount paid down so far vs total payoff span for a debt payoff goal.
 * Returns null when no valid negative-to-target baseline exists.
 */
export function debtPayoffProgressAmounts(
  goal: GoalLike,
): { paid: number; total: number } | null {
  if (!isDebtPayoffGoal(goal)) return null
  const initial = Number(goal.initial_amount ?? 0)
  const target = Number(goal.target_amount)
  const current = Number(goal.current_amount)
  const total = target - initial
  if (!(total > 0)) return null
  const paid = Math.min(total, Math.max(0, current - initial))
  return { paid, total }
}
