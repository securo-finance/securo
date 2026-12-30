/**
 * Adding a transaction from the Transactions page (#460, #1114). The account is
 * never guessed, so a row cannot land on the wrong account unnoticed. When the
 * list is filtered to one open account, though, that account is the one meant,
 * and the form starts on it.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn(), bulkFlag: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: {
    get: vi.fn(), list: vi.fn(), bills: vi.fn(), summary: vi.fn(),
    update: vi.fn(), runningBalance: vi.fn(), linkedCards: vi.fn(),
  },
  recurring: { list: vi.fn() },
  payees: { list: vi.fn() },
  admin: { accountingMode: vi.fn() },
  groups: { get: vi.fn(), list: vi.fn() },
  rules: { create: vi.fn() },
  fiscal: { taxIdKinds: vi.fn(), jurisdictions: vi.fn(), productFields: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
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
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: () => true }) }
})
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/collection-filter-context')>(),
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

const ACCOUNTS = [
  { id: 'acc-main', name: 'Main Checking', type: 'checking', currency: 'BRL', is_closed: false },
  { id: 'acc-card', name: 'Travel Card', type: 'credit_card', currency: 'USD', is_closed: false },
  { id: 'acc-old', name: 'Old Savings', type: 'savings', currency: 'BRL', is_closed: true },
] as unknown as Account[]

beforeEach(() => {
  vi.clearAllMocks()
  api.transactions.list.mockResolvedValue({ items: [], total: 0, page: 1, limit: 50 })
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue(ACCOUNTS)
  api.accounts.linkedCards.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue(false)
  api.groups.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fiscal.taxIdKinds.mockResolvedValue([])
  api.fiscal.jurisdictions.mockResolvedValue([])
  api.fiscal.productFields.mockResolvedValue([])
  api.settings.attachments.mockResolvedValue(false)
})

async function openNewTransaction(route: string) {
  renderWithProviders(<TransactionsPage />, { route, path: '/transactions' })
  fireEvent.click(await screen.findByRole('button', { name: new RegExp(t('transactions.addManual')) }))
  const dialog = await screen.findByRole('dialog')
  const select = await screen.findByRole('combobox', { name: t('transactions.account') })
  return { dialog, select }
}

describe('new transaction account from the Transactions page', () => {
  it('starts on the account the list is filtered to', async () => {
    const { select } = await openNewTransaction('/transactions?account_id=acc-card')
    expect(select).toHaveTextContent('Travel Card')
  })

  it('leaves the account to choose when the list shows every account', async () => {
    const { select } = await openNewTransaction('/transactions')
    expect(select).toHaveTextContent(t('transactions.createCounterpartSelectAccount'))
  })

  it('leaves the account to choose when the list is filtered to several accounts', async () => {
    const { select } = await openNewTransaction('/transactions?account_id=acc-main,acc-card')
    expect(select).toHaveTextContent(t('transactions.createCounterpartSelectAccount'))
  })

  it.each(['acc-old', 'acc-gone'])('does not start on a closed or unknown account (%s)', async (id) => {
    const { select } = await openNewTransaction(`/transactions?account_id=${id}`)
    expect(select).toHaveTextContent(t('transactions.createCounterpartSelectAccount'))
  })
})
