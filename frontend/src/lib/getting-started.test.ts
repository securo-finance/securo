import { describe, expect, it } from 'vitest'

import { gettingStartedSteps } from './getting-started'
import type { GettingStartedProgress } from '@/types'

const NONE: GettingStartedProgress = {
  accounts: false,
  transactions: false,
  bank_connection: false,
  budget: false,
  goal: false,
  shared: false,
}
const all = () => true

describe('gettingStartedSteps', () => {
  it('lists every step for an owner with every module and a bank provider', () => {
    const steps = gettingStartedSteps({ progress: NONE, hasModule: all, canManage: true, bankProviders: true })
    expect(steps.map((s) => s.key)).toEqual(['accounts', 'transactions', 'bank', 'budget', 'goal', 'share'])
    expect(steps.filter((s) => s.optional).map((s) => s.key)).toEqual(['bank', 'share'])
  })

  it('drops the steps of a module that is off, and bank sync with no provider', () => {
    const steps = gettingStartedSteps({
      progress: NONE,
      hasModule: (id) => id !== 'budgets' && id !== 'import',
      canManage: false,
      bankProviders: false,
    })
    expect(steps.map((s) => s.key)).toEqual(['accounts', 'transactions', 'goal'])
    // Without the import module, transactions are added by hand.
    expect(steps.find((s) => s.key === 'transactions')?.to).toBe('/transactions')
  })

  it('marks each step from the progress', () => {
    const steps = gettingStartedSteps({
      progress: { ...NONE, transactions: true, goal: true },
      hasModule: all,
      canManage: true,
      bankProviders: false,
    })
    expect(steps.filter((s) => s.done).map((s) => s.key)).toEqual(['transactions', 'goal'])
  })

  it('brings forward what the person asked for, after the data steps', () => {
    const keys = (intents: string[]) =>
      gettingStartedSteps({ progress: NONE, hasModule: all, canManage: true, bankProviders: true, intents }).map((s) => s.key)
    expect(keys(['household'])).toEqual(['accounts', 'transactions', 'share', 'bank', 'budget', 'goal'])
    expect(keys(['dream', 'debt'])).toEqual(['accounts', 'transactions', 'budget', 'goal', 'bank', 'share'])
    expect(keys([])).toEqual(['accounts', 'transactions', 'bank', 'budget', 'goal', 'share'])
  })

  it('brings the invite forward for a couple', () => {
    const keys = gettingStartedSteps({ progress: NONE, hasModule: all, canManage: true, bankProviders: false, intents: ['reserve'], audience: 'couple' }).map((s) => s.key)
    expect(keys).toEqual(['accounts', 'transactions', 'goal', 'share', 'budget'])
  })
})
