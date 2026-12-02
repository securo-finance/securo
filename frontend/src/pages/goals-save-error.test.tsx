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

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('sonner', () => ({ toast }))
vi.mock('@/lib/api', () => ({
  goals: api.goals,
  accounts: api.accounts,
  assets: api.assets,
  assetGroups: api.assetGroups,
  currencies: api.currencies,
}))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDateLocale: () => 'en-US' }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }) }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }) }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '••••' }),
}))

const MESSAGE = 'The goal could not be saved. Try again.'

beforeEach(() => {
  vi.clearAllMocks()
  api.goals.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.assets.list.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
})

afterEach(() => vi.restoreAllMocks())

describe('goal save errors', () => {
  it("shows the API's message when a goal cannot be saved", async () => {
    api.goals.create.mockRejectedValue({ response: { status: 400, data: { detail: MESSAGE } } })
    const { user } = renderWithProviders(<GoalsPage />)

    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.name')), 'Trip')
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '100')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.create).toHaveBeenCalled())
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(MESSAGE))
  })

  it('falls back to the generic error when the API sends no message', async () => {
    api.goals.create.mockRejectedValue(new Error('Network Error'))
    const { user } = renderWithProviders(<GoalsPage />)

    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.name')), 'Trip')
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '100')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('common.error')))
  })
})
