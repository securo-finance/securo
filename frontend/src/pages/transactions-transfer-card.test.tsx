/**
 * A linked transfer on a phone is one card (#2688): the list asks the server to
 * collapse the pair, counts transactions, and acts on both legs.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders, t } from '@/test/utils'
import type { Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: {
    list: vi.fn(), bulkDelete: vi.fn(), bulkFlag: vi.fn(), bulkAddTags: vi.fn(), bulkRemoveTags: vi.fn(),
    bulkAddToGroup: vi.fn(), bulkCategorize: vi.fn(), markRead: vi.fn(), attachments: { list: async () => [] },
  },
}))
vi.mock('@/lib/api', () => {
  const empty = { list: async () => [] }
  return {
    timezones: { list: async () => ({ timezones: ['UTC'], default: 'UTC' }) },
    transactions: api.transactions,
    categories: {
      list: async () => [{ id: 'c-1', name: 'Food', icon: 'tag', color: '#000000' }],
      listIncludingHidden: async () => [],
    },
    categoryGroups: empty,
    accounts: empty,
    recurring: empty,
    payees: empty,
    admin: { accountingMode: async () => false },
    groups: {
      list: async () => [{ id: 'g-1', name: 'Trip', is_owner: true, is_archived: false }],
      get: async () => ({ id: 'g-1', name: 'Trip', members: [{ id: 'm-1', name: 'Ana', is_self: true }] }),
    },
    rules: empty,
    fiscal: { taxIdKinds: async () => [] },
    reconciliation: { suggestions: async () => [] },
    currencies: empty,
    settings: { attachments: async () => false },
  }
})
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }))
vi.mock('sonner', () => ({ toast }))
const viewport = vi.hoisted(() => ({ mobile: true }))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => viewport.mobile }))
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
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/workspace-context')>(),
  useWorkspace: () => ({ canWrite: true, hasModule: () => true, current: { id: 'ws-1' } }),
}))
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/collection-filter-context')>(),
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

function row(overrides: Partial<Transaction>): Transaction {
  return {
    id: 'tx', user_id: 'user-1', account_id: 'acc-1', category_id: null, category: null,
    external_id: null, original_description: null, description: 'PURCHASE', amount: 25,
    currency: 'USD', date: '2026-10-08', type: 'debit', source: 'sync', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null, transfer_pair_id: null,
    amount_primary: null, fx_rate_used: null, fx_fallback: false, installment_number: null,
    total_installments: null, installment_total_amount: null, installment_purchase_date: null,
    installment_series_id: null, bill_id: null, effective_bill_date: null,
    reporting_date_override: null, splits: [], is_ignored: false,
    ...overrides,
  } as Transaction
}

const pair = row({
  id: 'out', description: 'SENT', transfer_pair_id: 'pair',
  transfer_leg: row({ id: 'in', description: 'RECEIVED', type: 'credit', transfer_pair_id: 'pair' }),
})
// The other side is filtered out, so this one comes alone, as a common row.
const loneSide = row({ id: 'other', transfer_pair_id: 'another-pair' })

const card = () => screen.findByRole('group', { name: t('transactions.transferTitle') })

function answer(items: Transaction[], totals: { total?: number; transaction_total?: number } = {}) {
  api.transactions.list.mockResolvedValue({
    items, total: items.length, transaction_total: items.length, page: 1, limit: 50, ...totals,
    summary: { income: 0, expense: 25, net: -25, excluded: 50, currency: 'USD' },
  })
}

type User = ReturnType<typeof renderPage>['user']

async function openActions(user: User) {
  await user.click(screen.getByRole('button', { name: t('rules.actions') }))
}

async function deleteSelection(user: User, cards: number) {
  await openActions(user)
  await user.click(screen.getByRole('menuitem', { name: t('transactions.bulkDelete') }))
  const dialog = await screen.findByRole('dialog', { name: t('transactions.bulkDeleteTitle', { count: cards }) })
  await user.click(within(dialog).getByRole('button', { name: t('common.delete') }))
}

async function flagSelection(user: User) {
  await openActions(user)
  await user.click(screen.getByRole('menuitem', { name: t('transactions.flagAction') }))
}

async function tagSelection(user: User, button: string) {
  await openActions(user)
  const menu = within(screen.getByRole('menu'))
  await user.type(menu.getByPlaceholderText(t('transactions.addTagsPlaceholder')), '#trip')
  await user.click(menu.getByRole('button', { name: button }))
}

async function categorizeSelection(user: User) {
  // The first is the phone's; the computer's bar is only hidden by CSS.
  await user.click(screen.getAllByRole('button', { name: t('transactions.selectCategory') })[0])
  await user.click(await screen.findByText('Food'))
}

async function addSelectionToGroup(user: User) {
  await openActions(user)
  await user.click(screen.getByRole('menuitem', { name: t('transactions.addToGroup') }))
  const dialog = await screen.findByRole('dialog')
  await within(dialog).findByText('Ana')
  await user.click(within(dialog).getByRole('button', { name: t('transactions.addToGroup') }))
}

function renderPage(route = '/transactions') {
  return renderWithProviders(<TransactionsPage />, { route, path: '/transactions' })
}

beforeEach(() => {
  vi.clearAllMocks()
  viewport.mobile = true
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  answer([pair, loneSide], { transaction_total: 3 })
  api.transactions.bulkDelete.mockResolvedValue({ deleted: 2 })
})

describe('transfer card on the transactions page', () => {
  it.each([[true, true], [false, undefined]])(
    'asks for collapsed transfers only on a phone (phone: %s)',
    async (mobile, collapse) => {
      viewport.mobile = mobile
      renderPage()

      await screen.findByText('PURCHASE')

      expect(api.transactions.list.mock.calls.at(-1)![0].collapse_transfers).toBe(collapse)
    },
  )

  it('draws the pair as one card, a lone row as the common one, and counts transactions', async () => {
    renderPage()

    const pairCard = await card()

    expect(pairCard).toHaveTextContent('RECEIVED')
    expect(pairCard).not.toHaveTextContent('PURCHASE')
    expect(screen.getAllByRole('group', { name: t('transactions.transferTitle') })).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: new RegExp(t('transactions.summaryNet')) }))
    expect(screen.getAllByText(t('transactions.summaryCount', { count: 3 })).length).toBeGreaterThan(0)
  })

  it('deletes both legs of a selected pair and counts it once', async () => {
    const { user } = renderPage()

    await user.click(await screen.findByRole('button', { name: 'Select SENT' }))
    await user.click(screen.getByRole('button', { name: t('rules.actions') }))
    // A linked pair is never offered to be linked again.
    expect(screen.getByRole('menuitem', { name: t('transactions.linkAsTransfer') })).toHaveAttribute('data-disabled')
    await user.click(screen.getByRole('menuitem', { name: t('transactions.bulkDelete') }))
    const dialog = await screen.findByRole('dialog', { name: t('transactions.bulkDeleteTitle', { count: 1 }) })
    await user.click(within(dialog).getByRole('button', { name: t('common.delete') }))

    await waitFor(() => expect(api.transactions.bulkDelete).toHaveBeenCalledWith(['out', 'in']))
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(t('transactions.bulkDeleteSuccess', { count: 1 })),
    )
  })

  it('highlights the pair card for a link that names the incoming leg', async () => {
    renderPage('/transactions?highlight=in')

    const pairCard = await card()

    expect(pairCard).toHaveClass('securo-highlight-flash')
  })

  it('pages by rows, not by transactions', async () => {
    answer([pair, loneSide], { total: 21, transaction_total: 41 })
    renderPage()

    await card()

    expect(screen.getByText('1 / 2')).toBeInTheDocument()
  })

  it('takes both legs of a pair inside a range selection', async () => {
    answer([row({ id: 'first', description: 'FIRST' }), pair, row({ id: 'last', description: 'LAST' })])
    const { user } = renderPage()

    await user.click(await screen.findByRole('button', { name: 'Select FIRST' }))
    fireEvent.click(screen.getByRole('button', { name: 'Select LAST' }), { shiftKey: true })
    await deleteSelection(user, 3)

    await waitFor(() => expect(api.transactions.bulkDelete).toHaveBeenCalled())
    expect([...api.transactions.bulkDelete.mock.calls[0][0]].sort()).toEqual(['first', 'in', 'last', 'out'])
  })

  it('drops half a pair selected on the computer when the phone layout takes over', async () => {
    viewport.mobile = false
    const legs = [{ ...pair, transfer_leg: undefined }, pair.transfer_leg!]
    api.transactions.list.mockImplementation(async ({ collapse_transfers }) => ({
      items: collapse_transfers ? [pair] : legs,
      total: collapse_transfers ? 1 : 2, transaction_total: 2, page: 1, limit: 50,
      summary: { income: 0, expense: 0, net: 0, excluded: 50, currency: 'USD' },
    }))
    const { user, rerender } = renderPage()
    await user.click(within((await screen.findByText('SENT')).closest('tr')!).getByRole('checkbox'))
    expect(screen.getByRole('button', { name: t('rules.actions') })).toBeInTheDocument()

    viewport.mobile = true
    rerender(<TransactionsPage />)
    await card()

    await waitFor(() =>
      expect(screen.queryByRole('button', { name: t('rules.actions') })).not.toBeInTheDocument(),
    )
  })

  // The bar counts the pair as one, so no toast may say more than the cards
  // selected, whatever the server counted in transactions. A card is changed
  // when at least one of its sides is.
  const tagged = (side: Transaction) => ({ ...side, notes: 'lunch #trip' })
  const bothTagged = { ...tagged(pair), transfer_leg: tagged(pair.transfer_leg!) }
  const purchase = row({ id: 'shop' })
  const addTags = (u: User) => tagSelection(u, t('transactions.bulkAddTags'))
  const removeTags = (u: User) => tagSelection(u, t('transactions.bulkRemoveTags'))
  it.each([
    ['delete, both legs gone', 'bulkDelete', { deleted: 2 }, (u: User) => deleteSelection(u, 1), 'transactions.bulkDeleteSuccess', { count: 1 }],
    ['delete, one leg left to go', 'bulkDelete', { deleted: 1 }, (u: User) => deleteSelection(u, 1), 'transactions.bulkDeleteSuccess', { count: 1 }],
    ['delete, already gone', 'bulkDelete', { deleted: 0 }, (u: User) => deleteSelection(u, 1), 'transactions.bulkDeleteSuccess', { count: 0 }],
    ['flag', 'bulkFlag', { updated: 2 }, flagSelection, 'transactions.bulkFlagSuccess', { count: 1 }],
    ['add tags', 'bulkAddTags', { updated: 2 }, (u: User) => tagSelection(u, t('transactions.bulkAddTags')), 'transactions.bulkSuccess', { count: 1 }],
    ['remove tags', 'bulkRemoveTags', { updated: 2 }, (u: User) => tagSelection(u, t('transactions.bulkRemoveTags')), 'transactions.bulkSuccess', { count: 1 }],
    ['add to group', 'bulkAddToGroup', { updated: 0, skipped: 2 }, addSelectionToGroup, 'transactions.bulkAddToGroupPartial', { added: 0, skipped: 1 }],
    ['add to group, unlinked meanwhile', 'bulkAddToGroup', { updated: 2, skipped: 0 }, addSelectionToGroup, 'transactions.bulkAddToGroupSuccess', { count: 1 }],
    ['add tags the purchase already has', 'bulkAddTags', { updated: 2 }, addTags, 'transactions.bulkSuccess', { count: 1 }, [pair, tagged(purchase)]],
    ['add tags one side already has', 'bulkAddTags', { updated: 2 }, addTags, 'transactions.bulkSuccess', { count: 2 }, [{ ...tagged(pair) }, purchase]],
    ['remove tags only the transfer has', 'bulkRemoveTags', { updated: 2 }, removeTags, 'transactions.bulkSuccess', { count: 1 }, [bothTagged, purchase]],
    ['categorize beside a split purchase', 'bulkCategorize', { updated: 2, skipped_split: 1 }, categorizeSelection, 'transactions.bulkSuccess', { count: 1 }, [pair, purchase], 1],
  ] as const)('counts cards in the toast: %s', async (_name, method, response, act, key, values, items: readonly Transaction[] = [pair], skipped?: number) => {
    answer([...items])
    api.transactions[method].mockResolvedValue(response)
    const { user } = renderPage()

    await user.click(await screen.findByRole('button', { name: 'Select SENT' }))
    if (items.length > 1) await user.click(screen.getByRole('button', { name: 'Select PURCHASE' }))
    await act(user)

    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    expect(toast.success.mock.calls[0][0]).toBe(t(key, values))
    if (skipped) {
      expect(toast.success.mock.calls[0][1]).toEqual({ description: t('categoryLines.bulkSkipped', { count: skipped }) })
    }
  })
})
