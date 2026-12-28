import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, Transaction, TransactionApplyScope } from '@/types'
import type * as WorkspaceContextModule from '@/contexts/workspace-context'

const api = vi.hoisted(() => ({
  transactions: {
    list: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    create: vi.fn(),
    transferPair: vi.fn(),
    toggleIgnore: vi.fn(),
    unlinkRecurring: vi.fn(),
    attachments: {
      list: vi.fn(),
      upload: vi.fn(),
      delete: vi.fn(),
      rename: vi.fn(),
      downloadUrl: vi.fn(),
    },
  },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn(), create: vi.fn() },
  categoryGroups: { list: vi.fn(), listIncludingHidden: vi.fn() },
  accounts: {
    get: vi.fn(),
    list: vi.fn(),
    bills: vi.fn(),
    summary: vi.fn(),
    update: vi.fn(),
    runningBalance: vi.fn(),
  },
  recurring: { list: vi.fn() },
  payees: { list: vi.fn(), create: vi.fn() },
  admin: { accountingMode: vi.fn() },
  groups: { get: vi.fn(), list: vi.fn() },
  rules: { create: vi.fn(), list: vi.fn(), update: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
  assets: { list: vi.fn() },
  mortgagePayments: { get: vi.fn(), replace: vi.fn(), remove: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
  useDisplayLocaleFailed: () => false,
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof WorkspaceContextModule>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: () => true }) }
})
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/collection-filter-context')>()),
  useCollectionFilter: () => ({
    collections: [],
    activeCollectionId: null,
    activeCollection: null,
    setActiveCollectionId: () => {},
    activeAccountIds: null,
    activeWalletIds: null,
  }),
}))

const cardAccount = {
  id: 'account-cc',
  user_id: 'user-1',
  connection_id: 'conn-1',
  external_id: 'ext-acct-1',
  name: 'Nubank Card',
  display_name: null,
  masked_number: '1234',
  institution_name: 'Nubank',
  institution_logo_url: null,
  type: 'credit_card',
  currency: 'BRL',
  balance: -600,
  initial_balance: 0,
  initial_balance_date: null,
  is_archived: false,
  is_active: true,
} as unknown as Account

function makeTx(overrides: Partial<Transaction> = {}): Transaction {
  return {
    id: 'tx-synced-inst',
    user_id: 'user-1',
    account_id: cardAccount.id,
    category_id: null,
    category: null,
    external_id: 'pluggy-tx-2',
    description: 'Notebook 2/6',
    original_description: 'Notebook 2/6',
    amount: 100,
    currency: 'BRL',
    date: '2026-10-20',
    type: 'debit',
    source: 'sync',
    status: 'posted',
    payee: null,
    payee_id: null,
    payee_name: null,
    notes: null,
    transfer_pair_id: null,
    transfer_counterpart: null,
    amount_primary: 100,
    fx_rate_used: 1,
    fx_fallback: false,
    installment_number: 2,
    total_installments: 6,
    installment_total_amount: 600,
    installment_purchase_date: '2026-09-20',
    installment_series_id: 'series-1',
    bill_id: null,
    effective_bill_date: null,
    reporting_date_override: null,
    splits: [],
    is_ignored: false,
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  api.transactions.delete.mockResolvedValue(undefined)
  api.transactions.attachments.list.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([cardAccount])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue({ mode: 'cash' })
  api.groups.list.mockResolvedValue([])
  api.rules.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([{ code: 'BRL', symbol: 'R$', name: 'Brazilian Real', flag: '🇧🇷' }])
  api.settings.attachments.mockResolvedValue({
    allowed_extensions: [],
    max_file_size_mb: 10,
    max_attachments_per_transaction: 10,
  })
})

function mockListItems(items: Transaction[]) {
  api.transactions.list.mockResolvedValue({
    items,
    total: items.length,
    page: 1,
    limit: 50,
  })
}

describe('TransactionsPage installment delete scope (#633)', () => {
  it.each([
    ['this installment', 'transactions.installmentScopeThis', 'this'],
    ['this and future installments', 'transactions.installmentScopeFuture', 'future'],
    ['all installments', 'transactions.installmentScopeAll', 'all'],
  ] as const)(
    'opens the scope dialog for a synced installment row carrying installment_series_id and deletes %s',
    async (_label, buttonKey, expectedScope: TransactionApplyScope) => {
      const tx = makeTx()
      mockListItems([tx])

      const { user } = renderWithProviders(<TransactionsPage />, {
        route: '/transactions',
        path: '/transactions',
      })

      await user.click(await screen.findByText(tx.description))
      await user.click(await screen.findByRole('button', { name: t('common.delete') }))

      const scopeHeading = await screen.findByRole('heading', {
        name: t('transactions.installmentScopeTitle'),
      })
      const scopeDialog = scopeHeading.closest('[role="dialog"]') as HTMLElement
      expect(within(scopeDialog).getByText(t('transactions.installmentScopeDeleteDesc'))).toBeInTheDocument()
      expect(api.transactions.delete).not.toHaveBeenCalled()

      await user.click(within(scopeDialog).getByRole('button', { name: t(buttonKey) }))

      await waitFor(() => {
        expect(api.transactions.delete).toHaveBeenCalledExactlyOnceWith(tx.id, expectedScope)
      })
    },
  )

  it('does not offer scope delete for partially present unlinked synced purchases without installment_series_id', async () => {
    const purchaseAParcel1 = makeTx({
      id: 'tx-unlinked-a1',
      description: 'AMAZON BR 1/3',
      original_description: 'AMAZON BR 1/3',
      installment_number: 1,
      total_installments: 3,
      installment_total_amount: 300,
      installment_purchase_date: '2026-09-20',
      installment_series_id: null,
    })
    const purchaseBParcel2 = makeTx({
      id: 'tx-unlinked-b2',
      description: 'AMAZON BR 2/3',
      original_description: 'AMAZON BR 2/3',
      installment_number: 2,
      total_installments: 3,
      installment_total_amount: 300,
      installment_purchase_date: '2026-09-20',
      installment_series_id: null,
    })
    mockListItems([purchaseAParcel1, purchaseBParcel2])

    const { user } = renderWithProviders(<TransactionsPage />, {
      route: '/transactions',
      path: '/transactions',
    })

    await user.click(await screen.findByText(purchaseAParcel1.description))
    await user.click(await screen.findByRole('button', { name: t('common.delete') }))

    await waitFor(() => {
      expect(api.transactions.delete).toHaveBeenCalledExactlyOnceWith(purchaseAParcel1.id, 'this')
    })
    expect(
      screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
    ).not.toBeInTheDocument()
  })

  it.each([
    [
      'a single-installment (1/1) synced row',
      makeTx({
        id: 'tx-single-inst',
        description: 'Single Parcel 1/1',
        installment_number: 1,
        total_installments: 1,
      }),
    ],
    [
      'an unlinked synced installment row without installment_series_id',
      makeTx({
        id: 'tx-no-series-id',
        description: 'Unlinked Installment 2/6',
        installment_series_id: null,
      }),
    ],
    [
      'a non-installment synced row',
      makeTx({
        id: 'tx-plain',
        description: 'Coffee Shop',
        installment_series_id: null,
        installment_number: null,
        total_installments: null,
        installment_total_amount: null,
        installment_purchase_date: null,
      }),
    ],
  ])('deletes %s directly without prompting for scope', async (_label, tx) => {
    mockListItems([tx])

    const { user } = renderWithProviders(<TransactionsPage />, {
      route: '/transactions',
      path: '/transactions',
    })

    await user.click(await screen.findByText(tx.description))
    await user.click(await screen.findByRole('button', { name: t('common.delete') }))

    await waitFor(() => {
      expect(api.transactions.delete).toHaveBeenCalledExactlyOnceWith(tx.id, 'this')
    })
    expect(
      screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
    ).not.toBeInTheDocument()
  })
})
