/**
 * Privacy mode hides how far each goal has come.
 *
 * The goal amounts were masked, but the progress text next to the bar ("40%")
 * stayed visible. #2358 masked percentages elsewhere; the goals page follows.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import GoalsPage from '@/pages/goals'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  goals: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() },
  accounts: { list: vi.fn() },
  assets: { list: vi.fn() },
  assetGroups: { list: vi.fn() },
  currencies: { list: vi.fn() },
}))

const privacy = vi.hoisted(() => ({ on: false }))

vi.mock('@/lib/api', () => ({
  goals: api.goals,
  accounts: api.accounts,
  assets: api.assets,
  assetGroups: api.assetGroups,
  currencies: api.currencies,
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDisplayLocaleSettled: () => true, useDateLocale: () => 'en-US' }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }) }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }) }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({
    mask: (value: string) => (privacy.on ? '•••••' : value),
    privacyMode: privacy.on,
    MASK: '•••••',
  }),
}))

const GOAL = {
  id: 'goal-1',
  name: 'Trip',
  target_amount: 1000,
  current_amount: 400,
  currency: 'USD',
  target_date: null,
  tracking_type: 'manual',
  account_id: null,
  asset_id: null,
  asset_group_id: null,
  status: 'active',
  icon: null,
  color: null,
  position: 0,
  percentage: 40,
  monthly_contribution: null,
}

beforeEach(() => {
  vi.clearAllMocks()
  privacy.on = false
  api.goals.list.mockResolvedValue([GOAL])
  api.accounts.list.mockResolvedValue([])
  api.assets.list.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([{ code: 'USD', name: 'US Dollar', flag: '' }])
})

afterEach(() => {
  privacy.on = false
})

describe('goals page in privacy mode', () => {
  it('shows the progress percentage when privacy mode is off', async () => {
    renderWithProviders(<GoalsPage />)

    await screen.findByText('Trip')
    expect(screen.getByText('40%')).toBeInTheDocument()
  })

  it('masks the progress percentage when privacy mode is on', async () => {
    privacy.on = true
    renderWithProviders(<GoalsPage />)

    await screen.findByText('Trip')
    expect(screen.queryByText('40%')).not.toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(/\d%/)
  })
})
