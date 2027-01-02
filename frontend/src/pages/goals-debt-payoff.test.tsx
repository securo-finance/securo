import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { formatCurrency } from '@/lib/format'
import GoalsPage from '@/pages/goals'
import { goal as makeGoal } from '@/test/goal-fixtures'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  goals: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() },
  accounts: { list: vi.fn() },
  assets: { list: vi.fn() },
  assetGroups: { list: vi.fn() },
  currencies: { list: vi.fn() },
}))

const toast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
}))

vi.mock('sonner', () => ({ toast }))
vi.mock('@/lib/api', () => ({
  goals: api.goals,
  accounts: api.accounts,
  assets: api.assets,
  assetGroups: api.assetGroups,
  currencies: api.currencies,
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDisplayLocaleSettled: () => true, useDateLocale: () => 'en-US' }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'EUR' } } }) }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }) }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '••••' }),
}))

const TODAY = '2026-11-29'

beforeEach(() => {
  vi.clearAllMocks()
  api.goals.list.mockResolvedValue([])
  api.goals.create.mockResolvedValue({})
  api.goals.update.mockResolvedValue({})
  api.accounts.list.mockResolvedValue([
    { id: 'acc-loan', name: 'Car Loan', display_name: null, currency: 'EUR', type: 'loan', balance: -10000 },
  ])
  api.assets.list.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([{ code: 'EUR', name: 'Euro', flag: '🇪🇺' }])
})

afterEach(() => vi.restoreAllMocks())

describe('GoalsPage debt payoff goals (#1759)', () => {
  it('displays remaining debt and payoff progress on debt payoff cards while keeping savings cards unchanged', async () => {
    api.goals.list.mockResolvedValue([
      makeGoal(
        {
          id: 'debt-1',
          name: 'Car Loan Payoff',
          currency: 'EUR',
          initial_amount: -10000,
          current_amount: -4000,
          target_amount: 0,
          remaining_amount: 4000,
          is_debt_payoff: true,
          percentage: 60,
        },
        TODAY,
      ),
      makeGoal(
        {
          id: 'debt-paid',
          name: 'Cleared Credit Card',
          currency: 'EUR',
          initial_amount: -2500,
          current_amount: 0,
          target_amount: 0,
          remaining_amount: 0,
          is_debt_payoff: true,
          percentage: 100,
          on_track: 'achieved',
        },
        TODAY,
      ),
      makeGoal(
        {
          id: 'save-1',
          name: 'Emergency Fund',
          currency: 'EUR',
          initial_amount: 0,
          current_amount: 2500,
          target_amount: 10000,
          remaining_amount: 7500,
          is_debt_payoff: false,
          percentage: 25,
        },
        TODAY,
      ),
    ])

    renderWithProviders(<GoalsPage />)

    expect(await screen.findByText('Car Loan Payoff')).toBeInTheDocument()
    expect(screen.getAllByText(t('goals.debtPayoff'))).toHaveLength(2)
    expect(screen.getByText('60%')).toBeInTheDocument()
    expect(screen.getByText(t('goals.remainingDebt', { amount: '€4,000.00' }))).toBeInTheDocument()
    expect(screen.getByText(t('goals.paidOffProgress', { paid: '€6,000.00', total: '€10,000.00' }))).toBeInTheDocument()

    expect(screen.getByText('Cleared Credit Card')).toBeInTheDocument()
    expect(screen.getByText(t('goals.debtPaidOff'))).toBeInTheDocument()

    expect(screen.getByText('Emergency Fund')).toBeInTheDocument()
    expect(screen.getByText('€2,500.00 / €10,000.00')).toBeInTheDocument()
  })

  it('allows creating a debt payoff goal with target_amount=0 and optional starting balance', async () => {
    const { user } = renderWithProviders(<GoalsPage />)

    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    expect(screen.queryByLabelText(t('goals.initialAmount'))).not.toBeInTheDocument()

    await user.type(screen.getByLabelText(t('goals.name')), 'Pay off student loan')
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '0')

    // Entering target 0 reveals the optional Starting Balance field
    const initialInput = await screen.findByLabelText(t('goals.initialAmount'))
    await user.type(initialInput, '-10000')
    const currentInput = screen.getByLabelText(t('goals.currentAmount'))
    await user.clear(currentInput)
    await user.type(currentInput, '-4000')

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(api.goals.create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'Pay off student loan',
          target_amount: 0,
          initial_amount: -10000,
          current_amount: -4000,
          tracking_type: 'manual',
        }),
      ),
    )
  })

  it('omits initial_amount when left blank for an account-tracked debt goal so backend auto-captures it', async () => {
    const { user } = renderWithProviders(<GoalsPage />)

    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.name')), 'Car Loan')
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '0')
    await user.selectOptions(screen.getByLabelText(t('goals.trackingType')), 'account')
    await user.selectOptions(await screen.findByLabelText(t('goals.account')), 'acc-loan')

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.create).toHaveBeenCalledTimes(1))
    const payload = api.goals.create.mock.calls[0][0] as Record<string, unknown>
    expect(payload.target_amount).toBe(0)
    expect(payload.tracking_type).toBe('account')
    expect(payload.account_id).toBe('acc-loan')
    expect(payload).not.toHaveProperty('initial_amount')
  })

  it('shows a translated validation error when the API rejects an invalid zero target', async () => {
    api.goals.create.mockRejectedValue({
      response: {
        status: 400,
        data: {
          detail:
            'Target amount must be greater than zero, or greater than a negative starting balance for debt payoff goals',
        },
      },
    })
    const { user } = renderWithProviders(<GoalsPage />)

    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.name')), 'Bad Goal')
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '0')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('goals.invalidTargetAmount')))
  })

  it('shows target-reached instead of paid-off for a reached negative partial payoff target', async () => {
    api.goals.list.mockResolvedValue([
      makeGoal(
        {
          id: 'debt-partial-reached',
          name: 'Reduce Mortgage to -2000',
          currency: 'EUR',
          initial_amount: -10000,
          current_amount: -2000,
          target_amount: -2000,
          remaining_amount: 0,
          is_debt_payoff: true,
          percentage: 100,
          on_track: 'achieved',
        },
        TODAY,
      ),
      makeGoal(
        {
          id: 'debt-partial-cleared',
          name: 'Mortgage Fully Cleared',
          currency: 'EUR',
          initial_amount: -10000,
          current_amount: 0,
          target_amount: -2000,
          remaining_amount: 0,
          is_debt_payoff: true,
          percentage: 100,
          on_track: 'achieved',
        },
        TODAY,
      ),
    ])

    renderWithProviders(<GoalsPage />)

    expect(await screen.findByText('Reduce Mortgage to -2000')).toBeInTheDocument()
    expect(screen.getByText(t('goals.debtTargetReached'))).toBeInTheDocument()
    expect(screen.getByText('Mortgage Fully Cleared')).toBeInTheDocument()
    expect(screen.getByText(t('goals.debtPaidOff'))).toBeInTheDocument()
  })

  it('preserves starting balance across clearing and re-entering target amount, and omits it for savings targets', async () => {
    const { user } = renderWithProviders(<GoalsPage />)

    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.name')), 'Student Loan')

    const targetInput = screen.getByLabelText(t('goals.targetAmount'))
    await user.type(targetInput, '0')
    const initialInput = await screen.findByLabelText(t('goals.initialAmount'))
    await user.type(initialInput, '-10000')
    const currentInput = screen.getByLabelText(t('goals.currentAmount'))
    await user.clear(currentInput)
    await user.type(currentInput, '-4000')

    // Clearing target removes the conditional starting-balance input
    await user.clear(targetInput)
    expect(screen.queryByLabelText(t('goals.initialAmount'))).not.toBeInTheDocument()

    // Re-entering 0 restores the preserved -10000 baseline
    await user.type(targetInput, '0')
    expect(await screen.findByLabelText(t('goals.initialAmount'))).toHaveValue('-10000')

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(api.goals.create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: 'Student Loan',
          target_amount: 0,
          initial_amount: -10000,
          current_amount: -4000,
        }),
      ),
    )

    // Switching to a positive savings target hides starting balance and does not submit stale initial_amount
    api.goals.create.mockClear()
    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.name')), 'Vacation Fund')
    const newTargetInput = screen.getByLabelText(t('goals.targetAmount'))
    await user.type(newTargetInput, '0')
    await user.type(await screen.findByLabelText(t('goals.initialAmount')), '-10000')
    await user.clear(newTargetInput)
    await user.type(newTargetInput, '5000')
    expect(screen.queryByLabelText(t('goals.initialAmount'))).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() => expect(api.goals.create).toHaveBeenCalledTimes(1))
    const savingsPayload = api.goals.create.mock.calls[0][0] as Record<string, unknown>
    expect(savingsPayload.target_amount).toBe(5000)
    expect(savingsPayload).not.toHaveProperty('initial_amount')
  })

  it('shows create vs edit starting-balance hint and retains existing baseline when cleared on edit', async () => {
    api.goals.list.mockResolvedValue([
      makeGoal(
        {
          id: 'debt-edit-1',
          name: 'Car Loan Payoff',
          currency: 'EUR',
          initial_amount: -10000,
          current_amount: -4000,
          target_amount: 0,
          remaining_amount: 4000,
          is_debt_payoff: true,
          percentage: 60,
          tracking_type: 'manual',
        },
        TODAY,
      ),
    ])

    const { user } = renderWithProviders(<GoalsPage />)

    // Create mode shows the creation hint
    await user.click(await screen.findByRole('button', { name: t('goals.add') }))
    await user.type(screen.getByLabelText(t('goals.targetAmount')), '0')
    expect(await screen.findByText(t('goals.initialAmountHint'))).toBeInTheDocument()
    expect(screen.queryByText(t('goals.initialAmountEditHint'))).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.cancel') }))

    // Edit mode shows the edit hint and keeps the existing initial_amount when cleared
    await user.click(await screen.findByTitle(t('common.edit')))
    const editInitialInput = await screen.findByLabelText(t('goals.initialAmount'))
    expect(editInitialInput).toHaveValue('-10000')
    expect(screen.getByText(t('goals.initialAmountEditHint'))).toBeInTheDocument()
    expect(screen.queryByText(t('goals.initialAmountHint'))).not.toBeInTheDocument()

    await user.clear(editInitialInput)
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.goals.update).toHaveBeenCalledTimes(1))
    const [updatedId, updatePayload] = api.goals.update.mock.calls[0] as [string, Record<string, unknown>]
    expect(updatedId).toBe('debt-edit-1')
    expect(updatePayload).not.toHaveProperty('initial_amount')
  })

  it('uses remaining-to-target instead of remaining-debt for an in-progress negative partial target', async () => {
    api.goals.list.mockResolvedValue([
      makeGoal(
        {
          id: 'debt-partial-active',
          name: 'Mortgage Milestone',
          currency: 'EUR',
          initial_amount: -10000,
          current_amount: -4000,
          target_amount: -2000,
          remaining_amount: 2000,
          is_debt_payoff: true,
          percentage: 75,
        },
        TODAY,
      ),
      makeGoal(
        {
          id: 'debt-zero-active',
          name: 'Car Loan Full Payoff',
          currency: 'EUR',
          initial_amount: -10000,
          current_amount: -4000,
          target_amount: 0,
          remaining_amount: 4000,
          is_debt_payoff: true,
          percentage: 60,
        },
        TODAY,
      ),
    ])

    renderWithProviders(<GoalsPage />)

    expect(await screen.findByText('Mortgage Milestone')).toBeInTheDocument()
    expect(
      screen.getByText(t('goals.remainingToTarget', { amount: formatCurrency(2000, 'EUR', 'en-US') })),
    ).toBeInTheDocument()
    expect(
      screen.queryByText(t('goals.remainingDebt', { amount: formatCurrency(2000, 'EUR', 'en-US') })),
    ).not.toBeInTheDocument()
    expect(
      screen.getByText(t('goals.remainingDebt', { amount: formatCurrency(4000, 'EUR', 'en-US') })),
    ).toBeInTheDocument()
  })
})
