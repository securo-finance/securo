/**
 * A link that names one transaction (`?open=<id>`, from a plugin's
 * notification, ADR 0098) opens it in its dialog, even when the list in view
 * doesn't hold its row.
 */
import { useSyncExternalStore } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useNavigate } from 'react-router-dom'
import { act, screen, waitFor, within } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders } from '@/test/utils'
import type { Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), get: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn(), bulkFlag: vi.fn(), markRead: vi.fn() },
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
  fiscal: { taxIdKinds: vi.fn(), jurisdictions: vi.fn(), productFields: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  transactions: api.transactions,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  accounts: api.accounts,
  recurring: api.recurring,
  payees: api.payees,
  admin: api.admin,
  groups: api.groups,
  rules: api.rules,
  fiscal: api.fiscal,
  reconciliation: api.reconciliation,
  currencies: api.currencies,
  settings: api.settings,
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }))
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
// The active workspace, which a test can switch while the page is open.
const workspace = vi.hoisted(() => {
  const listeners = new Set<() => void>()
  return {
    id: 'ws-1',
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    switchTo(id: string) {
      this.id = id
      listeners.forEach((listener) => listener())
    },
  }
})
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return {
    ...actual,
    useWorkspace: () => ({
      current: { id: useSyncExternalStore(workspace.subscribe, () => workspace.id) },
      canWrite: true,
      hasModule: () => true,
    }),
  }
})
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/collection-filter-context')>(),
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

function row(id: string, description: string, isFlagged: boolean): Transaction {
  return {
    id, user_id: 'user-1', account_id: 'acc-1', description,
    category_id: null, category: null,
    external_id: null, original_description: null, amount: 42, currency: 'BRL',
    date: '2026-10-08', type: 'debit', source: 'manual', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null,
    transfer_pair_id: null, transfer_counterpart: null,
    amount_primary: null, fx_rate_used: null, fx_fallback: false,
    installment_number: null, total_installments: null, installment_total_amount: null,
    installment_purchase_date: null, installment_series_id: null,
    bill_id: null, effective_bill_date: null, reporting_date_override: null,
    splits: [], is_ignored: false, exclude_from_pnl: false, is_flagged: isFlagged,
  } as Transaction
}

beforeEach(() => {
  vi.clearAllMocks()
  workspace.id = 'ws-1'
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  // This month's list: the linked transaction is from months ago.
  api.transactions.list.mockResolvedValue({ items: [row('tx-plain', 'Bakery', false)], total: 1, page: 1, limit: 50 })
  api.transactions.get.mockResolvedValue({ ...row('tx-linked', 'Transfer to Bruno', false), date: '2026-03-02' })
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

/** What the bell does: navigate to the notification's link. */
function FollowLink({ id }: { id: string }) {
  const navigate = useNavigate()
  return (
    <button type="button" onClick={() => navigate(`/transactions?open=${id}`)}>
      Follow {id}
    </button>
  )
}

function open(first = 'tx-linked', next = 'tx-linked') {
  return renderWithProviders(
    <>
      <FollowLink id={next} />
      <TransactionsPage />
    </>,
    { route: `/transactions?open=${first}`, path: '/transactions' },
  )
}

describe('a link to one transaction', () => {
  it('opens it in its dialog, though its row is not in the list', async () => {
    open()

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByDisplayValue('Transfer to Bruno')).toBeInTheDocument()
    expect(api.transactions.get).toHaveBeenCalledWith('tx-linked')
    expect(screen.queryByText('Transfer to Bruno', { selector: 'td *' })).not.toBeInTheDocument()
  })

  it('opens it again when the link is followed again, and on nothing else', async () => {
    const { user, queryClient } = open()
    await screen.findByRole('dialog')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    // The page reads its data again, as after a save: closed stays closed.
    await queryClient.invalidateQueries()
    expect(await screen.findByText('Bakery')).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(api.transactions.get).toHaveBeenCalledTimes(1)

    // The same notification clicked again: the same link, a new navigation.
    await user.click(screen.getByRole('button', { name: 'Follow tx-linked' }))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    expect(api.transactions.get).toHaveBeenCalledTimes(2)
  })

  it('never lets a slow answer replace the dialog a later link opened', async () => {
    let answerSlow: (tx: Transaction) => void = () => {}
    api.transactions.get.mockImplementation((id: string) =>
      id === 'tx-slow'
        ? new Promise<Transaction>((resolve) => { answerSlow = resolve })
        : Promise.resolve(row('tx-fast', 'Gym membership', false)),
    )
    const { user } = open('tx-slow', 'tx-fast')
    await waitFor(() => expect(api.transactions.get).toHaveBeenCalledWith('tx-slow'))

    await user.click(screen.getByRole('button', { name: 'Follow tx-fast' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByDisplayValue('Gym membership')).toBeInTheDocument()

    await act(async () => answerSlow(row('tx-slow', 'Old payment', false)))
    expect(within(screen.getByRole('dialog')).getByDisplayValue('Gym membership')).toBeInTheDocument()
    expect(screen.queryByDisplayValue('Old payment')).not.toBeInTheDocument()
  })

  it('keeps quiet about an earlier link that failed after a later one', async () => {
    let failSlow: (error: Error) => void = () => {}
    api.transactions.get.mockImplementation((id: string) =>
      id === 'tx-slow'
        ? new Promise<Transaction>((_resolve, reject) => { failSlow = reject })
        : Promise.resolve(row('tx-fast', 'Gym membership', false)),
    )
    const { user } = open('tx-slow', 'tx-fast')
    await waitFor(() => expect(api.transactions.get).toHaveBeenCalledWith('tx-slow'))
    await user.click(screen.getByRole('button', { name: 'Follow tx-fast' }))
    await screen.findByRole('dialog')

    await act(async () => failSlow(new Error('Not found')))
    expect(toast.error).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('never replaces a dialog opened from the list while the link was loading', async () => {
    let answerLinked: (tx: Transaction) => void = () => {}
    api.transactions.get.mockImplementation(
      () => new Promise<Transaction>((resolve) => { answerLinked = resolve }),
    )
    const { user } = open()
    await waitFor(() => expect(api.transactions.get).toHaveBeenCalledWith('tx-linked'))

    await user.click(await screen.findByText('Bakery'))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByDisplayValue('Bakery')).toBeInTheDocument()

    await act(async () => answerLinked(row('tx-linked', 'Transfer to Bruno', false)))
    expect(within(screen.getByRole('dialog')).getByDisplayValue('Bakery')).toBeInTheDocument()
    expect(screen.queryByDisplayValue('Transfer to Bruno')).not.toBeInTheDocument()
  })

  // Closing the dialog again leaves the page as it was when the link was
  // followed, but the person has moved on all the same.
  it.each(['answers', 'fails'])('stays dropped when it %s after another dialog was opened and closed', async (outcome) => {
    let settle: () => void = () => {}
    api.transactions.get.mockImplementation(
      () => new Promise<Transaction>((resolve, reject) => {
        settle = () => outcome === 'answers'
          ? resolve(row('tx-linked', 'Transfer to Bruno', false))
          : reject(new Error('Not found'))
      }),
    )
    const { user } = open()
    await waitFor(() => expect(api.transactions.get).toHaveBeenCalledWith('tx-linked'))

    await user.click(await screen.findByText('Bakery'))
    await screen.findByRole('dialog')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await act(async () => settle())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it.each(['answers', 'fails'])('stays dropped when it %s after a workspace switch', async (outcome) => {
    let settle: () => void = () => {}
    api.transactions.get.mockImplementation(
      () => new Promise<Transaction>((resolve, reject) => {
        settle = () => outcome === 'answers'
          ? resolve(row('tx-linked', 'Transfer to Bruno', false))
          : reject(new Error('Not found'))
      }),
    )
    open()
    await waitFor(() => expect(api.transactions.get).toHaveBeenCalledWith('tx-linked'))

    act(() => workspace.switchTo('ws-2'))
    await act(async () => settle())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(toast.error).not.toHaveBeenCalled()
    // The link belonged to the other workspace: it is not asked for again.
    expect(api.transactions.get).toHaveBeenCalledTimes(1)
  })

  it('says so when the transaction is gone', async () => {
    api.transactions.get.mockRejectedValue(new Error('Not found'))
    open()

    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(await screen.findByText('Bakery')).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('asks for no transaction without one in the link', async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    expect(await screen.findByText('Bakery')).toBeInTheDocument()
    expect(api.transactions.get).not.toHaveBeenCalled()
  })
})
