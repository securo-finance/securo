import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import GoalsPage from '@/pages/goals'
import { renderWithProviders, t } from '@/test/utils'
import type { Goal } from '@/types'

const api = vi.hoisted(() => ({
  locale: 'pt-BR',
  localeSettled: true,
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
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => api.locale,
  useDisplayLocaleSettled: () => api.localeSettled,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }) }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }) }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '••••' }),
}))

const debtGoal: Goal = {
  id: 'goal-1', user_id: 'u', name: 'Card debt', target_amount: 0, current_amount: -2500.5, initial_amount: -10000.25,
  currency: 'BRL', target_amount_primary: null, current_amount_primary: null, target_date: null, tracking_type: 'manual',
  account_id: null, asset_id: null, asset_group_id: null, status: 'active', icon: 'target', color: '#3B82F6',
  percentage: 0, position: 0, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
} as unknown as Goal

beforeEach(() => {
  vi.clearAllMocks()
  api.locale = 'pt-BR'
  api.localeSettled = true
  api.goals.list.mockResolvedValue([])
  api.goals.create.mockResolvedValue({})
  api.goals.update.mockResolvedValue({})
  api.accounts.list.mockResolvedValue([])
  api.assets.list.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([{ code: 'BRL', name: 'Real', flag: '' }])
})

async function openNewGoal() {
  const rendered = renderWithProviders(<GoalsPage />)
  await rendered.user.click(await screen.findByRole('button', { name: t('goals.add') }))
  await rendered.user.type(screen.getByLabelText(t('goals.name')), 'Trip')
  return rendered
}

describe('goal amounts in the display format', () => {
  it('reads "10,25" under pt-BR as 10.25', async () => {
    const { user } = await openNewGoal()
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '10,25')
    await user.clear(screen.getByLabelText(t('goals.currentAmount')))
    await user.type(screen.getByLabelText(t('goals.currentAmount')), '1.234,5')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.create).toHaveBeenCalled())
    expect(api.goals.create.mock.calls[0][0]).toMatchObject({ target_amount: 10.25, current_amount: 1234.5 })
  })

  it('never sends "10.25" under pt-BR as 1025', async () => {
    const { user } = await openNewGoal()
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '10.25')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.create).toHaveBeenCalled())
    expect(api.goals.create.mock.calls[0][0].target_amount).toBe(10.25)
  })

  it.each([
    ['abc', t('common.invalidAmount', { example: '1234,56' })],
    ['10,255', t('common.invalidAmount', { example: '1234,56' })],
    ['10.2500', t('common.invalidAmount', { example: '1234,56' })],
    ['10000000000000', t('transactions.amountErrors.tooLarge')],
  ])('shows why the target "%s" is refused and keeps Save off', async (text, message) => {
    const { user } = await openNewGoal()
    const target = screen.getByLabelText(t('goals.targetAmount'))
    await user.type(target, text)

    expect(target).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(message)
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
    expect(api.goals.create).not.toHaveBeenCalled()
  })

  it('keeps Save off for a bad current amount', async () => {
    const { user } = await openNewGoal()
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '500')
    await user.clear(screen.getByLabelText(t('goals.currentAmount')))
    await user.type(screen.getByLabelText(t('goals.currentAmount')), '1,2,3')

    expect(screen.getByLabelText(t('goals.currentAmount'))).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('shows a stored goal in the display format and sends back what was typed', async () => {
    api.goals.list.mockResolvedValue([debtGoal])
    const { user } = renderWithProviders(<GoalsPage />)
    await user.click(await screen.findByRole('button', { name: t('common.edit') }))

    expect(screen.getByLabelText(t('goals.targetAmount'))).toHaveValue('0')
    const initial = screen.getByLabelText(t('goals.initialAmount'))
    expect(initial).toHaveValue('-10000,25')
    expect(screen.getByLabelText(t('goals.currentAmount'))).toHaveValue('-2500,5')

    await user.clear(initial)
    await user.type(initial, '-12.000,75')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.update).toHaveBeenCalled())
    expect(api.goals.update.mock.calls[0][1]).toMatchObject({ target_amount: 0, initial_amount: -12000.75, current_amount: -2500.5 })
  })

  it('keeps the amounts and Save closed until the number format loads', async () => {
    api.localeSettled = false
    const { user } = await openNewGoal()

    expect(screen.getByLabelText(t('goals.targetAmount'))).toBeDisabled()
    expect(screen.getByLabelText(t('goals.currentAmount'))).toBeDisabled()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    expect(api.goals.create).not.toHaveBeenCalled()
  })
})
