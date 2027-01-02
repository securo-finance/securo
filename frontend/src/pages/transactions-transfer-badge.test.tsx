/**
 * The transfer badge in the transactions list names the linked account
 * (#810).
 *
 * The list marked every transfer row with a bare "Transfer" badge, so a
 * page full of transfers said nothing about what each row is connected
 * to. The list API now fills `transfer_counterpart` on each transfer
 * row, and the badge adds the other leg's account, as a link to it.
 * Rows whose counterpart the server could not resolve keep the plain badge.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { MobileTransactionRow } from '@/components/mobile-transaction-row'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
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

vi.mock('@/lib/api', () => ({
  timezones: { list: async () => ({ timezones: ['UTC'], default: 'UTC' }) },
  transactions: api.transactions,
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
const viewport = vi.hoisted(() => ({ mobile: false }))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => viewport.mobile }))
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
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: () => true }) }
})
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/collection-filter-context')>()
  return {
    ...actual,
    useCollectionFilter: () => ({
      collections: [], activeCollectionId: null, activeCollection: null,
      setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
    }),
  }
})

const TOOLTIP = 'Transfers are excluded from report and dashboard totals'

function tx(over: Partial<Transaction> & { id: string; description: string }): Transaction {
  return {
    user_id: 'user-1', account_id: 'acc-1', category_id: null, category: null,
    external_id: null, original_description: null, amount: 1, currency: 'BRL',
    date: '2026-10-08', type: 'debit', source: 'manual', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null,
    transfer_pair_id: null, transfer_counterpart: null, amount_primary: null,
    fx_rate_used: null, fx_fallback: false, installment_number: null,
    total_installments: null, installment_total_amount: null,
    installment_purchase_date: null, installment_series_id: null, bill_id: null,
    effective_bill_date: null, splits: [], is_ignored: false,
    ...over,
    reporting_date_override: over.reporting_date_override ?? null,
  }
}

const pair = 'pair-1'
const rows: Transaction[] = [
  tx({
    id: 'tx-out', description: 'Transfer out', transfer_pair_id: pair,
    transfer_counterpart: { account_id: 'acc-2', account_name: 'Savings' },
  }),
  tx({
    id: 'tx-in', description: 'Transfer in', type: 'credit',
    transfer_pair_id: pair,
    transfer_counterpart: { account_id: 'acc-1', account_name: 'Checking' },
  }),
  // The server could not resolve this leg's counterpart: old badge stays.
  tx({ id: 'tx-plain', description: 'Transfer plain', transfer_pair_id: 'pair-2' }),
  tx({ id: 'tx-groceries', description: 'GROCERIES' }),
]

async function renderPage() {
  return renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })
}

beforeEach(() => {
  vi.clearAllMocks()
  viewport.mobile = false
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  api.transactions.list.mockResolvedValue({ items: rows, total: rows.length, page: 1, limit: 50 })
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

describe('transfer rows in the transactions list', () => {
  it('names the account each row is linked to', async () => {
    await renderPage()

    const outLink = await screen.findByRole('link', { name: 'Savings' })
    expect(outLink).toHaveAttribute('href', '/accounts/acc-2')
    const inLink = await screen.findByRole('link', { name: 'Checking' })
    expect(inLink).toHaveAttribute('href', '/accounts/acc-1')
    // The name sits inside the existing "Transfer" badge, which keeps its
    // label and its explanation tooltip.
    const outBadge = outLink.parentElement!
    expect(outBadge).toHaveTextContent('Transfer')
    expect(outBadge.querySelector(`[title="${TOOLTIP}"]`)).not.toBeNull()

    // A row whose counterpart the server could not resolve keeps the plain
    // badge: the "Transfer" word, no name, no link to follow.
    const plainRow = (await screen.findByText('Transfer plain')).closest('div[class*="flex"]')!
    expect(plainRow).toHaveTextContent('Transfer')
    expect(plainRow.querySelector('a[href^="/accounts/"]')).toBeNull()
  })

  it('opens the linked account from the badge', async () => {
    const { user } = await renderPage()

    await user.click(await screen.findByRole('link', { name: 'Savings' }))

    // The click navigates to /accounts/acc-2; this test mounts the page
    // only under /transactions, so the list unmounts with the route.
    await waitFor(() => expect(screen.queryByText('Transfer out')).not.toBeInTheDocument())
  })

  it('names the linked account next to the account on the mobile row', () => {
    const checking = { id: 'acc-1', name: 'Checking', display_name: null, type: 'checking' } as unknown as Account
    renderWithProviders(
      <MobileTransactionRow
        tx={rows[0]}
        account={checking}
        groupNameById={new Map()}
        selected={false}
        selectable={false}
        canWrite={true}
        highlighted={false}
        locale="en-US"
        userCurrency="BRL"
        onSelect={() => {}}
        onClick={() => {}}
      />,
    )

    // rows[0] is linked to 'Savings': the name is visible text on the row,
    // so it works on touch, not only as a hover tooltip.
    expect(screen.getByText('Checking')).toBeInTheDocument()
    expect(screen.getByText('Savings')).toBeInTheDocument()
  })

  it('makes a transaction recurring from the one open on a phone', async () => {
    viewport.mobile = true
    const { user } = await renderPage()

    // The phone list has no context menu: the open transaction is the way in.
    const row = (await screen.findByText('GROCERIES')).closest('button')!
    // A plain click event: the pointer sequence over the whole editor is slow
    // enough to run past the test limit on a busy machine.
    fireEvent.click(row)
    fireEvent.click(
      await screen.findByRole('button', { name: t('transactions.makeRecurring') }),
    )

    expect(await screen.findByText(t('recurring.makeFromTransaction'))).toBeInTheDocument()
    expect(screen.getByDisplayValue('GROCERIES')).toBeInTheDocument()
    // The editor gave way to the form, and closing it lands back on the row.
    await user.keyboard('{Escape}')
    await waitFor(() => expect(row).toHaveFocus())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  }, 10000)

  it('asks before making recurring discards what was typed on a phone', async () => {
    viewport.mobile = true
    await renderPage()

    const row = (await screen.findByText('GROCERIES')).closest('button')!
    fireEvent.click(row)
    const description = await screen.findByDisplayValue('GROCERIES')
    fireEvent.change(description, { target: { value: 'GROCERIES and more' } })
    const recurring = screen.getByRole('button', { name: t('transactions.makeRecurring') })
    fireEvent.click(recurring)

    const confirm = await screen.findByRole('dialog', { name: t('transactions.discardChanges') })
    expect(screen.queryByText(t('recurring.makeFromTransaction'))).not.toBeInTheDocument()
    fireEvent.click(within(confirm).getByRole('button', { name: t('common.cancel') }))
    await waitFor(() => expect(confirm).not.toBeInTheDocument())
    expect(description).toHaveValue('GROCERIES and more')
    expect(screen.queryByText(t('recurring.makeFromTransaction'))).not.toBeInTheDocument()

    fireEvent.click(recurring)
    fireEvent.click(await screen.findByRole('button', { name: t('transactions.discardChanges') }))
    expect(await screen.findByText(t('recurring.makeFromTransaction'))).toBeInTheDocument()
    expect(screen.getByDisplayValue('GROCERIES')).toBeInTheDocument()
  }, 15000)

  it('does not take a split that only loaded for a change', async () => {
    viewport.mobile = true
    const split = tx({
      id: 'tx-split', description: 'DINNER', amount: 10,
      splits: [
        { id: 's-2', group_member_id: 'm-2', share_type: 'equal', share_amount: 5, share_pct: null },
        { id: 's-1', group_member_id: 'm-1', share_type: 'equal', share_amount: 5, share_pct: null },
      ] as Transaction['splits'],
    })
    api.transactions.list.mockResolvedValue({ items: [split], total: 1, page: 1, limit: 50 })
    const group = {
      id: 'g-1', name: 'Home', default_currency: 'BRL',
      members: [{ id: 'm-1', name: 'Ana', is_self: true }, { id: 'm-2', name: 'Bia', is_self: false }],
    }
    api.groups.list.mockResolvedValue([group])
    api.groups.get.mockResolvedValue(group)
    await renderPage()

    fireEvent.click((await screen.findByText('DINNER')).closest('button')!)
    // Save opens up once the section has rebuilt the split from the group.
    await screen.findByText('Bia')
    await waitFor(() => expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: t('transactions.makeRecurring') }))

    expect(await screen.findByText(t('recurring.makeFromTransaction'))).toBeInTheDocument()
  }, 15000)

  it('toggles cards by their text during a selection on a phone, shared rows aside', async () => {
    viewport.mobile = true
    const items = [
      tx({ id: 'tx-one', description: 'ONE' }),
      tx({ id: 'tx-two', description: 'TWO' }),
      tx({ id: 'tx-shared', description: 'SHARED', is_shared: true, group_id: 'g-1' }),
    ]
    api.transactions.list.mockResolvedValue({ items, total: items.length, page: 1, limit: 50 })
    await renderPage()
    const select = (description: string) =>
      screen.queryByRole('button', { name: t('transactions.selectTransaction', { description }) })

    await screen.findByText('ONE')
    fireEvent.click(select('ONE')!)
    fireEvent.click(screen.getByText('TWO'))

    expect(select('TWO')).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(select('SHARED')).not.toBeInTheDocument()
  })

  it.each([
    ['a linked transfer on a phone', true, { transfer_pair_id: pair }],
    ['an already recurring row on a phone', true, { recurring_transaction_id: 'rec-1' }],
    ['a plain row on desktop, where the context menu has it', false, {}],
  ])('offers no make recurring in the open transaction: %s', async (_, mobile, over) => {
    viewport.mobile = mobile
    api.transactions.list.mockResolvedValue({
      items: [tx({ id: 'tx-open', description: 'GROCERIES', ...over })],
      total: 1, page: 1, limit: 50,
    })
    const { user } = await renderPage()

    await user.click(await screen.findByText('GROCERIES'))

    expect(await screen.findByRole('button', { name: t('common.delete') })).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: t('transactions.makeRecurring') }),
    ).not.toBeInTheDocument()
  })
})
