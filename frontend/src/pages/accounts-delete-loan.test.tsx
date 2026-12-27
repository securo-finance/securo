import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import AccountsPage from '@/pages/accounts'
import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'

const api = vi.hoisted(() => ({
  accountsList: vi.fn(),
  deleteAccount: vi.fn(),
}))

const toast = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
  error: vi.fn(),
}))

vi.mock('sonner', () => ({ toast }))

vi.mock('@/lib/api', () => ({
  accounts: {
    list: api.accountsList,
    delete: api.deleteAccount,
  },
  assets: { list: vi.fn().mockResolvedValue([]) },
  connections: {
    list: vi.fn().mockResolvedValue([]),
    getProviders: vi.fn().mockResolvedValue([]),
  },
  currencies: { list: vi.fn().mockResolvedValue([]) },
  quotas: { mine: vi.fn().mockResolvedValue({ enforced: false, info_url: null, counters: [] }) },
  info: { get: vi.fn().mockResolvedValue({ features: { plugins: false } }) },
  plugins: { installed: vi.fn().mockResolvedValue([]), connections: vi.fn().mockResolvedValue([]) },
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'me', preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1', created_by_user_id: 'me' } }),
  useHasModule: () => () => true,
}))

vi.mock('@/hooks/use-timezone', () => ({
  useEffectiveTimezone: () => 'UTC',
}))

vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null }),
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: false, mask: (value: string) => value, MASK: '••••' }),
}))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))

vi.mock('@/components/account-page-actions', () => ({ AccountPageActions: () => null }))
vi.mock('@/components/account-row-actions', () => ({
  AccountRowActions: ({
    accountName,
    onDelete,
  }: {
    accountName: string
    onDelete?: () => void
  }) =>
    onDelete ? (
      <button type="button" onClick={onDelete}>
        Delete {accountName}
      </button>
    ) : null,
}))

function makeLoan(overrides: Partial<Account> = {}): Account {
  return {
    id: 'loan-1',
    user_id: 'user-1',
    connection_id: null,
    external_id: null,
    name: 'Mistaken Mortgage',
    display_name: null,
    masked_number: null,
    institution_name: null,
    institution_logo_url: null,
    type: 'loan',
    balance: 200000,
    current_balance: -180000,
    previous_balance: null,
    balance_primary: -180000,
    currency: 'USD',
    credit_limit: null,
    available_credit: null,
    statement_close_day: null,
    payment_due_day: null,
    is_closed: false,
    generated_past_payments_count: 12,
    can_undo_generated_past_payments: true,
    ...overrides,
  } as unknown as Account
}

describe('AccountsPage deleting a loan with generated past payments', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.deleteAccount.mockResolvedValue(undefined)
  })

  it('offers to undo generated payments (on by default) and sends undoGeneratedPayments=true', async () => {
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [makeLoan({ generated_past_payments_count: 12 })]),
    )
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: 'Delete Mistaken Mortgage' }))

    const undoSwitch = await screen.findByRole('switch', {
      name: t('accounts.deleteUndoGeneratedPayments', { count: 12 }),
    })
    expect(undoSwitch).toBeChecked()
    expect(screen.getByText(t('accounts.deleteUndoGeneratedPaymentsHint'))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.delete') }))

    await waitFor(() =>
      expect(api.deleteAccount).toHaveBeenCalledWith('loan-1', { undoGeneratedPayments: true }),
    )
  })

  it('sends undoGeneratedPayments=false when the user turns the undo switch off', async () => {
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [makeLoan({ generated_past_payments_count: 12 })]),
    )
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: 'Delete Mistaken Mortgage' }))
    const undoSwitch = await screen.findByRole('switch', {
      name: t('accounts.deleteUndoGeneratedPayments', { count: 12 }),
    })
    await user.click(undoSwitch)
    expect(undoSwitch).not.toBeChecked()

    await user.click(screen.getByRole('button', { name: t('common.delete') }))

    await waitFor(() =>
      expect(api.deleteAccount).toHaveBeenCalledWith('loan-1', { undoGeneratedPayments: false }),
    )
  })

  it('hides the undo switch when the loan has no generated past payments', async () => {
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(
        includeClosed
          ? []
          : [makeLoan({ generated_past_payments_count: 0, can_undo_generated_past_payments: false })],
      ),
    )
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: 'Delete Mistaken Mortgage' }))
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
  })

  it('hides the undo switch and sends undoGeneratedPayments=false when non-generated breakdowns block undo', async () => {
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(
        includeClosed
          ? []
          : [makeLoan({ generated_past_payments_count: 1, can_undo_generated_past_payments: false })],
      ),
    )
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: 'Delete Mistaken Mortgage' }))
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.delete') }))
    await waitFor(() =>
      expect(api.deleteAccount).toHaveBeenCalledWith('loan-1', { undoGeneratedPayments: false }),
    )
  })
})

