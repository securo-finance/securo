import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import GoalsPage from '@/pages/goals'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  goals: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() },
  accounts: { list: vi.fn() },
  assets: { list: vi.fn() },
  assetGroups: { list: vi.fn() },
  currencies: { list: vi.fn() },
}))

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
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '••••' }),
}))

const SUPPORTED = [
  { code: 'USD', name: 'US Dollar', flag: '' },
  { code: 'BRL', name: 'Brazilian Real', flag: '' },
]

function goal(currency: string) {
  return {
    id: 'goal-1',
    name: 'Trip',
    target_amount: 1000,
    current_amount: 100,
    currency,
    target_date: null,
    tracking_type: 'manual',
    account_id: null,
    asset_id: null,
    asset_group_id: null,
    status: 'active',
    icon: null,
    color: null,
    position: 0,
    percentage: 10,
    monthly_contribution: null,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  api.accounts.list.mockResolvedValue([])
  api.assets.list.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue(SUPPORTED)
  api.goals.update.mockResolvedValue({})
})

afterEach(() => vi.restoreAllMocks())

async function openEdit(currency: string) {
  api.goals.list.mockResolvedValue([goal(currency)])
  const view = renderWithProviders(<GoalsPage />)
  await screen.findByText('Trip')
  await view.user.click(screen.getByTitle(t('common.edit')))
  await screen.findByRole('option', { name: /US Dollar/ })
  return view
}

describe('editing a goal stored with a currency outside the list', () => {
  it.each(['XYZ', 'brl'])('shows %s as the selected currency', async (currency) => {
    await openEdit(currency)

    expect(screen.getByLabelText(t('goals.currency'))).toHaveValue(currency)
  })

  it.each(['XYZ', 'brl'])('saves a new name without sending %s back', async (currency) => {
    const { user } = await openEdit(currency)

    const name = screen.getByLabelText(t('goals.name'))
    await user.clear(name)
    await user.type(name, 'Holiday')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.update).toHaveBeenCalled())
    const [, payload] = api.goals.update.mock.calls[0]
    expect(payload.name).toBe('Holiday')
    expect(payload).not.toHaveProperty('currency')
  })

  it('sends a supported currency the person picks instead', async () => {
    const { user } = await openEdit('XYZ')

    await user.selectOptions(screen.getByLabelText(t('goals.currency')), 'BRL')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.update).toHaveBeenCalled())
    expect(api.goals.update.mock.calls[0][1].currency).toBe('BRL')
  })

  it('still sends the currency of a goal with a supported one', async () => {
    const { user } = await openEdit('USD')

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.update).toHaveBeenCalled())
    expect(api.goals.update.mock.calls[0][1].currency).toBe('USD')
  })
})
