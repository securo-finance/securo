/**
 * Linking several credits to one holding at once (#2457): the selection bar
 * opens it, one row still opens its own dialog, and the message says how many
 * credits were linked and how many skipped.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset, Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn(), bulkFlag: vi.fn() },
  assets: { list: vi.fn(), linkCredits: vi.fn(), incomeLinks: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: {
    get: vi.fn(), list: vi.fn(), bills: vi.fn(), summary: vi.fn(),
    update: vi.fn(), runningBalance: vi.fn(),
  },
  recurring: { list: vi.fn() },
  payees: { list: vi.fn() },
  admin: { accountingMode: vi.fn() },
  groups: { get: vi.fn(), list: vi.fn() },
  rules: { create: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
}))

const modules = vi.hoisted(() => ({ off: [] as string[] }))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))

vi.mock('@/lib/api', () => ({
  transactions: api.transactions,
  assets: api.assets,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  accounts: api.accounts,
  recurring: api.recurring,
  payees: api.payees,
  admin: api.admin,
  groups: api.groups,
  rules: api.rules,
  reconciliation: api.reconciliation,
  currencies: api.currencies,
  settings: api.settings,
}))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: (id: string) => !modules.off.includes(id) }) }
})
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

function row(id: string, description: string, extra: Partial<Transaction> = {}): Transaction {
  return {
    id, user_id: 'user-1', account_id: 'acc-1', description,
    category_id: null, category: null,
    external_id: null, original_description: null, amount: 42, currency: 'BRL',
    date: '2026-10-08', type: 'credit', source: 'manual', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null,
    transfer_pair_id: null, transfer_counterpart: null,
    amount_primary: null, fx_rate_used: null, fx_fallback: false,
    installment_number: null, total_installments: null, installment_total_amount: null,
    installment_purchase_date: null, installment_series_id: null,
    bill_id: null, effective_bill_date: null, reporting_date_override: null,
    splits: [], is_ignored: false, exclude_from_pnl: false, is_flagged: false,
    ...extra,
  } as Transaction
}

const acme = {
  id: 'acme', name: 'Acme', ticker: 'ACME3.SA', currency: 'BRL', type: 'stock', isin: null, is_archived: false,
} as unknown as Asset
const ROWS = [
  row('june', 'Dividend June'),
  row('july', 'Dividend July'),
  row('bakery', 'Bakery', { type: 'debit' }),
  row('linked', 'Dividend May', {
    asset_links: [{
      asset_id: 'acme', asset_name: 'Acme', ticker: 'ACME3.SA', asset_type: 'stock', isin: null, income_type: 'dividend',
    }],
  }),
]

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  modules.off = []
  toast.success.mockClear()
  toast.error.mockClear()
  api.transactions.list.mockResolvedValue({ items: ROWS, total: ROWS.length, page: 1, limit: 50 })
  api.assets.list.mockResolvedValue([acme])
  api.assets.incomeLinks.mockResolvedValue({
    transaction_id: 'june', currency: 'BRL', amount: '42', unallocated: '42', links: [], version: 'v1',
  })
  api.assets.linkCredits.mockResolvedValue({ updated: 2, skipped: 0, no_rate: [] })
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue(false)
  api.groups.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.settings.attachments.mockResolvedValue(false)
})

async function select(...descriptions: string[]) {
  const view = renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })
  for (const description of descriptions) {
    const cell = await screen.findByText(description)
    await view.user.click(cell.closest('tr')!.querySelector('input[type="checkbox"]')!)
  }
  return view
}

const linkButton = () => screen.getByRole('button', { name: t('assetIncome.linkAction') })

async function chooseAcme(user: Awaited<ReturnType<typeof select>>['user']) {
  await user.click(screen.getByRole('combobox', { name: t('assetIncome.holding') }))
  await user.click(await screen.findByRole('option', { name: /ACME3/ }))
}

describe('linking several credits to a holding', () => {
  it('sends the selection with the holding, the type, the basis and the rate', async () => {
    const { user, queryClient } = await select('Dividend June', 'Dividend July')
    const refreshed = vi.spyOn(queryClient, 'invalidateQueries')
    await user.click(linkButton())

    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText(t('assetIncome.bulkTitle', { count: 2 }))).toBeInTheDocument()
    expect(dialog.queryByText(/skipped/i)).not.toBeInTheDocument()
    const submit = dialog.getByRole('button', { name: t('assetIncome.linkAction') })
    expect(submit).toBeDisabled()
    await chooseAcme(user)
    await user.click(dialog.getByRole('combobox', { name: t('assetIncome.type') }))
    await user.click(screen.getByRole('option', { name: t('assetIncome.types.interest_on_equity') }))
    const rate = dialog.getByRole('textbox', { name: `${t('rules.linkTaxRate')} (%)` })
    await user.type(rate, '150')
    expect(submit).toBeDisabled()
    await user.clear(rate)
    await user.type(rate, '15')
    await user.click(dialog.getByRole('switch', { name: t('assetIncome.bulkGrossBasis') }))
    await user.click(submit)

    await waitFor(() => expect(api.assets.linkCredits).toHaveBeenCalledWith(
      ['june', 'july'],
      { asset_id: 'acme', income_type: 'interest_on_equity', cash_basis: 'gross', withholding_rate: 15 },
    ))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('2 credits linked', { description: undefined }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    // The selection is cleared, and every view of the payouts reads again.
    expect(screen.queryByText(t('transactions.selected'))).not.toBeInTheDocument()
    const keys = refreshed.mock.calls.map(([filters]) => filters?.queryKey?.[0])
    expect(keys).toEqual(expect.arrayContaining(['transactions', 'asset-incomes', 'assets', 'asset-performance', 'reports']))
  })

  it('says before and after how many are skipped, and which need an amount', async () => {
    api.assets.linkCredits.mockResolvedValue({ updated: 1, skipped: 3, no_rate: ['july'] })
    const { user } = await select('Dividend June', 'Dividend July', 'Bakery', 'Dividend May')
    await user.click(linkButton())

    expect(await screen.findByText(t('assetIncome.bulkTitle', { count: 2 }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.bulkWillSkip', { skipped: 2 }))).toBeInTheDocument()
    await chooseAcme(user)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: t('assetIncome.linkAction') }))

    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(
      t('assetIncome.bulkLinkedPartial', { linked: 1, skipped: 3 }),
      { description: t('assetIncome.bulkNoRate', { skipped: 1 }) },
    ))
    // Only the one still to link by hand stays selected.
    expect(await screen.findByText('Export Selected (1)')).toBeInTheDocument()
    expect(screen.getByText('Dividend July').closest('tr')!.querySelector('input')).toBeChecked()
  })

  it('stays open, with the selection, when nothing could be linked', async () => {
    api.assets.linkCredits.mockResolvedValue({ updated: 0, skipped: 2, no_rate: ['june', 'july'] })
    const { user } = await select('Dividend June', 'Dividend July')
    await user.click(linkButton())
    await screen.findByRole('dialog')
    await chooseAcme(user)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: t('assetIncome.linkAction') }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(
      t('assetIncome.bulkNoneLinked'), { description: t('assetIncome.bulkNoRate', { skipped: 2 }) },
    ))
    expect(toast.success).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('opens the single-credit dialog for one row', async () => {
    const { user } = await select('Dividend June')
    await user.click(linkButton())

    expect(await screen.findByRole('dialog')).toHaveTextContent('Dividend June')
    expect(api.assets.incomeLinks).toHaveBeenCalledWith('june')
    expect(screen.queryByText(t('assetIncome.bulkNote'))).not.toBeInTheDocument()
  })

  it('is disabled when no selected row can be linked', async () => {
    await select('Bakery', 'Dividend May')
    expect(linkButton()).toBeDisabled()
  })

  it('is not there with the assets module off', async () => {
    modules.off = ['assets']
    await select('Dividend June', 'Dividend July')
    expect(screen.queryByRole('button', { name: t('assetIncome.linkAction') })).not.toBeInTheDocument()
  })

  it('is offered in the actions menu on a phone', async () => {
    const { user } = await select('Dividend June', 'Dividend July')
    await user.click(screen.getByRole('button', { name: t('rules.actions') }))
    await user.click(await screen.findByRole('menuitem', { name: t('assetIncome.linkAction') }))

    expect(await screen.findByText(t('assetIncome.bulkTitle', { count: 2 }))).toBeInTheDocument()
  })
})
