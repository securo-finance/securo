import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import { TransactionDrillDown } from '@/components/transaction-drill-down'
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { admin, dashboard, transactions } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'me', preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/lib/api', () => ({
  transactions: { list: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  admin: { accountingMode: vi.fn() },
}))

const filter = { title: 'Uncategorized', uncategorized: true }

function renderPanel({ dialogOpen }: { dialogOpen: boolean }) {
  const onClose = vi.fn()
  const result = renderWithProviders(
    <>
      <TransactionDrillDown filter={filter} onClose={onClose} />
      <Dialog open={dialogOpen}>
        <DialogContent>
          <DialogTitle>Edit transaction</DialogTitle>
          <button type="button">Category</button>
        </DialogContent>
      </Dialog>
    </>,
  )
  return { ...result, onClose }
}

// The outside-click listener is attached after a short delay so the click
// that opened the panel does not close it.
async function waitForOutsideClickListener() {
  await new Promise(resolve => setTimeout(resolve, 150))
}

describe('TransactionDrillDown', () => {
  beforeEach(() => {
    vi.mocked(transactions.list).mockResolvedValue({ items: [], total: 0 } as never)
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([])
    vi.mocked(admin.accountingMode).mockResolvedValue({ mode: 'cash' } as never)
  })

  afterEach(() => {
    vi.resetAllMocks()
  })

  it('preserves the expense share of recurring category splits in the Overview panel', async () => {
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([{
      recurring_id: 'split-bill', account_id: 'account-1', description: 'Split recurring bill',
      amount: 100, amount_primary: 200, currency: 'EUR', type: 'debit', date: '2026-11-10',
      category_id: null, has_category_lines: true, category_lines: [
        { category_id: 'food', category_name: 'Food', category_icon: null, category_color: null, amount: 80, treat_as_transfer: false },
        { category_id: 'investment', category_name: 'Investment', category_icon: null, category_color: null, amount: 20, treat_as_transfer: true },
      ],
    }] as never)
    renderWithProviders(<TransactionDrillDown filter={{ title: 'Expenses', type: 'debit', from: '2026-11-01', to: '2026-11-30' }} onClose={vi.fn()} />)
    expect(await screen.findByText('Split recurring bill')).toBeInTheDocument()
    expect(screen.getByText('-€80.00')).toBeInTheDocument()
    expect(screen.getAllByText('$160.00').length).toBeGreaterThan(0)
    expect(screen.queryByText('$200.00')).not.toBeInTheDocument()
    expect(screen.getByText(/part of €100.00/)).toBeInTheDocument()
  })

  describe('quick categorize', () => {
    const groceries = { id: 'cat-groceries', name: 'Groceries', icon: null, color: '#10b981', group_id: null }
    const row = (overrides: Record<string, unknown>) => ({
      id: 'tx', description: 'Corner shop', date: '2026-09-05', type: 'debit', amount: 12,
      amount_primary: 12, currency: 'USD', status: 'posted', category: null, category_id: null,
      attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me', ...overrides,
    })

    function renderQuick(items: Record<string, unknown>[], withQuick = true) {
      vi.mocked(transactions.list).mockResolvedValue({ items, total: items.length } as never)
      const onCategorize = vi.fn().mockResolvedValue(undefined)
      const onTransactionClick = vi.fn()
      const onClose = vi.fn()
      const utils = renderWithProviders(
        <TransactionDrillDown
          filter={filter}
          onClose={onClose}
          onTransactionClick={onTransactionClick}
          quickCategorize={withQuick
            ? { categories: [groceries] as never, groups: [], onCategorize }
            : undefined}
        />,
      )
      return { ...utils, onCategorize, onTransactionClick, onClose }
    }

    it('categorizes a row in place without opening its dialog', async () => {
      const { user, onCategorize, onTransactionClick } = renderQuick([row({ id: 'shop' })])

      await user.click(await screen.findByRole('button', { name: t('dashboard.drillDownQuickCategorize') }))
      await user.click(await screen.findByText('Groceries'))

      await waitFor(() => expect(onCategorize).toHaveBeenCalledWith(
        expect.objectContaining({ id: 'shop' }), 'cat-groceries',
      ))
      expect(onTransactionClick).not.toHaveBeenCalled()
    })

    it('offers the picker only on own, unsplit, uncategorized rows', async () => {
      renderQuick([
        row({ id: 'plain', description: 'Plain row' }),
        row({ id: 'shared', description: 'Shared row', is_shared: true }),
        row({ id: 'done', description: 'Done row', category_id: 'cat-groceries', category: groceries }),
      ])

      expect(await screen.findByText('Shared row')).toBeInTheDocument()
      expect(screen.getAllByRole('button', { name: t('dashboard.drillDownQuickCategorize') })).toHaveLength(1)
    })

    it('opens a row from its button and hands over the rows to step through', async () => {
      const { user, onTransactionClick } = renderQuick([
        row({ id: 'first', description: 'First row', date: '2026-09-01' }),
        row({ id: 'second', description: 'Second row', date: '2026-09-02' }),
      ])

      const open = await screen.findAllByRole('button', { name: t('dashboard.drillDownOpenTransaction') })
      await user.click(open[0])

      expect(onTransactionClick).toHaveBeenCalledOnce()
      const [tx, queue] = onTransactionClick.mock.calls[0]
      expect(tx.id).toBe('first')
      expect(queue.map((q: { id: string }) => q.id)).toEqual(['first', 'second'])
    })

    it('does not open a row while its category is being saved', async () => {
      const { user, onCategorize, onTransactionClick } = renderQuick([row({ id: 'shop' })])
      onCategorize.mockReturnValue(new Promise(() => {}))

      await user.click(await screen.findByRole('button', { name: t('dashboard.drillDownQuickCategorize') }))
      await user.click(await screen.findByText('Groceries'))
      await waitFor(() => expect(onCategorize).toHaveBeenCalledOnce())

      fireEvent.click(screen.getByRole('button', { name: t('dashboard.drillDownOpenTransaction') }))
      fireEvent.click(screen.getByText('Corner shop'))

      expect(onTransactionClick).not.toHaveBeenCalled()
    })

    it('still closes the panel on Escape from a closed picker', async () => {
      const { onClose } = renderQuick([row({ id: 'shop' })])

      const trigger = await screen.findByRole('button', { name: t('dashboard.drillDownQuickCategorize') })
      trigger.focus()
      fireEvent.keyDown(trigger, { key: 'Escape' })

      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1))
    })

    it('shows no picker unless the host opts in', async () => {
      renderQuick([row({ id: 'plain' })], false)

      expect(await screen.findByText('Corner shop')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: t('dashboard.drillDownQuickCategorize') })).not.toBeInTheDocument()
    })
  })

  describe('account name', () => {
    const accounts = [
      { id: 'acc-business', name: 'Business checking', display_name: null, masked_number: null },
      { id: 'acc-private', name: 'Checking', display_name: 'Private', masked_number: '1234' },
    ]
    const row = (overrides: Record<string, unknown>) => ({
      id: 'tx', description: 'Online order', date: '2026-09-05', type: 'debit', amount: 12,
      amount_primary: 12, currency: 'USD', status: 'posted', category: null, category_id: null,
      attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me', ...overrides,
    })
    const rows = [
      row({ id: 'business', description: 'Business order', account_id: 'acc-business' }),
      row({ id: 'private', description: 'Private order', account_id: 'acc-private' }),
      row({ id: 'elsewhere', description: 'Shared order', account_id: 'acc-other-workspace' }),
    ]

    it('names the account of each row when the panel spans accounts', async () => {
      vi.mocked(transactions.list).mockResolvedValue({ items: rows, total: rows.length } as never)
      renderWithProviders(
        <TransactionDrillDown filter={filter} onClose={vi.fn()} accounts={accounts as never} />,
      )

      const business = (await screen.findByText('Business order')).closest('div.flex-1') as HTMLElement
      expect(within(business).getByText(/· Business checking$/)).toBeInTheDocument()
      const personal = screen.getByText('Private order').closest('div.flex-1') as HTMLElement
      expect(within(personal).getByText(/· Private$/)).toBeInTheDocument()
      // An account the list does not have (another workspace's) adds nothing.
      const shared = screen.getByText('Shared order').closest('div.flex-1') as HTMLElement
      expect(within(shared).queryByText(/·/)).not.toBeInTheDocument()
    })

    it('leaves the name out when the panel lists a single account', async () => {
      vi.mocked(transactions.list).mockResolvedValue({ items: rows.slice(0, 1), total: 1 } as never)
      renderWithProviders(
        <TransactionDrillDown
          filter={{ ...filter, account_id: 'acc-business' }}
          onClose={vi.fn()}
          accounts={accounts as never}
        />,
      )

      expect(await screen.findByText('Business order')).toBeInTheDocument()
      expect(screen.queryByText(/Business checking/)).not.toBeInTheDocument()
    })
  })

  it('closes on a click outside the panel', async () => {
    const { onClose } = renderPanel({ dialogOpen: false })
    await waitForOutsideClickListener()

    fireEvent.mouseDown(document.body)

    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('stays open while the user clicks inside a dialog opened from it', async () => {
    const { onClose } = renderPanel({ dialogOpen: true })
    await waitForOutsideClickListener()

    fireEvent.mouseDown(await screen.findByRole('button', { name: 'Category' }))

    expect(onClose).not.toHaveBeenCalled()
  })

  it('leaves Escape to the open dialog', async () => {
    const { onClose } = renderPanel({ dialogOpen: true })
    await screen.findByRole('dialog')

    fireEvent.keyDown(document, { key: 'Escape' })

    expect(onClose).not.toHaveBeenCalled()
  })

  it('closes on Escape when no dialog is open', async () => {
    const { onClose } = renderPanel({ dialogOpen: false })

    fireEvent.keyDown(document, { key: 'Escape' })

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1))
  })

  it('lists only the counted part of a split row in the Expenses panel', async () => {
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        {
          id: 'split', description: 'Split transfer', date: '2026-10-05', type: 'debit', amount: 90,
          amount_primary: 90, currency: 'USD', status: 'posted', category: null, category_id: null,
          has_category_lines: true, matched_amount: 30, matched_amount_primary: 30,
          category_lines: [
            { category_id: 'transfers', amount: 60, category: { id: 'transfers', name: 'Transfers', icon: null, color: null, treat_as_transfer: true } },
            { category_id: 'groceries', amount: 30, category: { id: 'groceries', name: 'Groceries', icon: null, color: null } },
          ],
          attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me',
        },
        {
          id: 'plain', description: 'Coffee', date: '2026-10-06', type: 'debit', amount: 5,
          amount_primary: 5, currency: 'USD', status: 'posted', category: null,
          attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me',
        },
      ],
      total: 2,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Expenses', type: 'debit', from: '2026-10-01', to: '2026-10-31', ownShare: true }}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByText('Split transfer')).toBeInTheDocument()
    expect(screen.getByText('-$30.00')).toBeInTheDocument()
    // The counted part sits in one category, so the row names it.
    expect(screen.getByText(/Groceries · part of \$90\.00/)).toBeInTheDocument()
    expect(screen.queryByText(/Transfers/)).not.toBeInTheDocument()
    expect(screen.getAllByText('$35.00').length).toBeGreaterThan(0)
    expect(screen.queryByText('-$90.00')).not.toBeInTheDocument()
  })

  it('names no category when the counted part of a split row spans several', async () => {
    const category = (id: string, name: string, extra: Record<string, unknown> = {}) =>
      ({ id, name, icon: null, color: null, ...extra })
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        {
          id: 'split', description: 'Split transfer', date: '2026-10-05', type: 'debit', amount: 90,
          amount_primary: 90, currency: 'USD', status: 'posted', category: null, category_id: null,
          has_category_lines: true, matched_amount: 50, matched_amount_primary: 50,
          category_lines: [
            { category_id: 'transfers', amount: 40, category: category('transfers', 'Transfers', { treat_as_transfer: true }) },
            { category_id: 'groceries', amount: 30, category: category('groceries', 'Groceries') },
            { category_id: 'pharmacy', amount: 20, category: category('pharmacy', 'Pharmacy') },
          ],
          attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me',
        },
      ],
      total: 1,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Expenses', type: 'debit', from: '2026-10-01', to: '2026-10-31', ownShare: true }}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByText('Split transfer')).toBeInTheDocument()
    expect(screen.getByText(/part of \$90\.00/)).toBeInTheDocument()
    expect(screen.queryByText(/Groceries|Pharmacy|Transfers/)).not.toBeInTheDocument()
  })

  it('names the category the statement filter matched in a split row', async () => {
    const category = (id: string, name: string, extra: Record<string, unknown> = {}) =>
      ({ id, name, icon: null, color: null, ...extra })
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        {
          id: 'split', description: 'Split transfer', date: '2026-10-05', type: 'debit', amount: 90,
          amount_primary: 90, currency: 'USD', status: 'posted', category: null, category_id: null,
          has_category_lines: true, matched_amount: 60, matched_amount_primary: 60,
          category_lines: [
            { category_id: 'transfers', amount: 60, category: category('transfers', 'Transfers', { treat_as_transfer: true }) },
            { category_id: 'groceries', amount: 30, category: category('groceries', 'Groceries') },
          ],
          attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me',
        },
      ],
      total: 1,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Transfers · October', category_ids: ['transfers'], from: '2026-10-01', to: '2026-10-31' }}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByText('Split transfer')).toBeInTheDocument()
    expect(screen.getByText(/Transfers · part of \$90\.00/)).toBeInTheDocument()
    expect(screen.queryByText(/Groceries/)).not.toBeInTheDocument()
  })

  it('totals only the user share of a split expense and asks for posted rows', async () => {
    const tx = (overrides: Record<string, unknown>) => ({
      id: 'tx', description: 'Dinner', date: '2026-09-05', type: 'debit', amount: 100,
      amount_primary: 100, currency: 'USD', status: 'posted', category: null,
      attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me', ...overrides,
    })
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        // Owner of a 50/50 split keeps their half.
        tx({ id: 'owned', splits: [{ share_amount: 50 }, { share_amount: 50 }], viewer_share: 50 }),
        // A member sees only their own share of someone else's expense.
        tx({ id: 'shared', amount: 80, amount_primary: 80, is_shared: true, viewer_share: 20 }),
        tx({ id: 'refund', type: 'credit', amount: 10, amount_primary: 10 }),
        // Another member's split the user is not part of counts in full.
        tx({ id: 'other', amount: 30, amount_primary: 30, user_id: 'other', splits: [{ share_amount: 15 }] }),
      ],
      total: 4,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Food', from: '2026-09-01', to: '2026-09-12', realizedOnly: true, ownShare: true, netTotal: true }}
        onClose={vi.fn()}
      />,
    )

    expect((await screen.findAllByText('-$90.00')).length).toBeGreaterThan(0)
    expect(transactions.list).toHaveBeenCalledWith(expect.objectContaining({ status: 'posted', to: '2026-09-12' }))
  })

  it('takes a refund off the Expenses panel and keeps the money-back projection there', async () => {
    const tx = (overrides: Record<string, unknown>) => ({
      id: 'tx', description: 'Groceries', date: '2026-09-05', type: 'debit', amount: 100,
      amount_primary: 100, currency: 'USD', status: 'posted', category: null,
      attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me', ...overrides,
    })
    vi.mocked(transactions.list).mockResolvedValue({
      items: [tx({ id: 'buy' }), tx({ id: 'refund', description: 'Refund', type: 'credit', amount: 30, amount_primary: 30 })],
      total: 2,
    } as never)
    const projected = (description: string, type: string, pnl_direction: string) => ({
      recurring_id: description, account_id: 'account-1', description, amount: 5, amount_primary: 5,
      currency: 'USD', type, date: '2026-09-20', category_id: 'cat', category_treat_as_transfer: false,
      pnl_direction,
    })
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([
      projected('Cashback', 'credit', 'expense'),
      projected('Salary', 'credit', 'income'),
    ] as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Expenses', type: 'expense', from: '2026-09-01', to: '2026-09-30', ownShare: true, ownShareCredits: true }}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByText('Cashback')).toBeInTheDocument()
    expect(screen.queryByText('Salary')).not.toBeInTheDocument()
    // 100 spent, 30 back and 5 more expected back.
    expect(screen.getAllByText('$65.00').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Projected').at(-1)!.nextElementSibling).toHaveTextContent('-$5.00')
    expect(transactions.list).toHaveBeenCalledWith(expect.objectContaining({ type: 'expense' }))
  })

  it.each([
    // More came back than went out: the card reads "+$30.00", so the footer does too.
    [[{ id: 'buy', amount: 20 }, { id: 'back', type: 'credit', amount: 50 }], '+$30.00'],
    [[{ id: 'buy', amount: 50 }, { id: 'back', type: 'credit', amount: 20 }], '\u2212$30.00'],
  ] as const)('writes the expenses card total with the card own signs (%#)', async (rows, total) => {
    vi.mocked(transactions.list).mockResolvedValue({
      items: rows.map((row) => ({
        description: row.id, date: '2026-09-05', type: 'debit', amount_primary: row.amount,
        currency: 'USD', status: 'posted', category: null, attachment_count: 0, splits: [],
        viewer_share: null, is_shared: false, user_id: 'me', ...row,
      })),
      total: rows.length,
    } as never)
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([] as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Expenses', type: 'expense', from: '2026-09-01', to: '2026-09-30', outflowTotal: true }}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByText('buy')).toBeInTheDocument()
    const footer = screen.getByText(/2 transactions/)
    expect(footer).toHaveTextContent(total)
    expect(footer.nextElementSibling).toHaveTextContent(total)
    expect(document.body.textContent).not.toContain('-$30.00')
  })

  it.each([
    ['income', '$25.00'],
    ['expense', '-$15.00'],
  ] as const)('lists the %s part of a split projection', async (type, total) => {
    vi.mocked(transactions.list).mockResolvedValue({ items: [], total: 0 } as never)
    const part = (category_id: string, amount: number, pnl_direction: string) => ({
      category_id, category_name: category_id, category_icon: null, category_color: null,
      amount, treat_as_transfer: false, pnl_direction,
    })
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([{
      recurring_id: 'mixed', account_id: 'account-1', description: 'Mixed deposit', amount: 40,
      amount_primary: 40, currency: 'USD', type: 'credit', date: '2026-09-20', category_id: null,
      category_treat_as_transfer: false, pnl_direction: 'income', has_category_lines: true,
      category_lines: [part('salary', 25, 'income'), part('groceries', 15, 'expense')],
    }] as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Card', type, from: '2026-09-01', to: '2026-09-30', ownShare: true, ownShareCredits: true }}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByText('Mixed deposit')).toBeInTheDocument()
    expect(screen.getAllByText(total).length).toBeGreaterThan(0)
  })

  it('takes off what reimbursements and settlements paid back, when the list counts the user own part', async () => {
    const tx = (overrides: Record<string, unknown>) => ({
      id: 'tx', description: 'Groceries', date: '2026-09-05', type: 'debit', amount: 100,
      amount_primary: 100, currency: 'USD', status: 'posted', category: null,
      attachment_count: 0, splits: [], viewer_share: null, is_shared: false, user_id: 'me', ...overrides,
    })
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        tx({ id: 'buy', reimbursed_part: 15, reimbursed_part_primary: 15 }),
        // Pays back an expense of another month in full: nothing of it is left here.
        tx({ id: 'refund', description: 'Old refund', type: 'credit', amount: 30, amount_primary: 30, reimbursed_part: 30, reimbursed_part_primary: 30 }),
        tx({ id: 'friend', description: 'Friend', type: 'credit', amount: 30, amount_primary: 30, settled_by: [{ id: 's', group_id: 'g', from_member_id: 'm', amount: 20 }] }),
      ],
      total: 3,
    } as never)
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([] as never)
    const filter = { title: 'Expenses', type: 'expense' as const, from: '2026-09-01', to: '2026-09-30' }

    const { unmount } = renderWithProviders(
      <TransactionDrillDown filter={{ ...filter, ownShare: true, ownShareCredits: true }} onClose={vi.fn()} />,
    )
    expect(await screen.findByText('Groceries')).toBeInTheDocument()
    expect(screen.queryByText('Old refund')).not.toBeInTheDocument()
    expect(screen.getAllByText('$75.00').length).toBeGreaterThan(0)
    unmount()

    // Budgets: the same total, with the paid back row still listed.
    const budgets = renderWithProviders(
      <TransactionDrillDown useViewerShare filter={{ ...filter, ownShareCredits: true }} onClose={vi.fn()} />,
    )
    expect(await screen.findByText('Old refund')).toBeInTheDocument()
    expect(screen.getAllByText('$75.00').length).toBeGreaterThan(0)
    budgets.unmount()

    // Picked accounts count full amounts.
    renderWithProviders(<TransactionDrillDown filter={filter} onClose={vi.fn()} />)
    expect((await screen.findAllByText('$40.00')).length).toBeGreaterThan(0)
  })

  it('lists the excess of an expense paid back more than in full as income, and converted cents on their own', async () => {
    const tx = (overrides: Record<string, unknown>) => ({
      id: 'tx', date: '2026-09-05', type: 'debit', amount: 100, amount_primary: 100, currency: 'USD',
      status: 'posted', category: null, attachment_count: 0, splits: [], viewer_share: null,
      is_shared: false, user_id: 'me', ...overrides,
    })
    vi.mocked(dashboard.projectedTransactions).mockResolvedValue([] as never)
    const list = (type: 'income' | 'expense') => renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Card', type, from: '2026-09-01', to: '2026-09-30', ownShare: true, ownShareCredits: true }}
        onClose={vi.fn()}
      />,
    )

    vi.mocked(transactions.list).mockResolvedValue({
      items: [tx({ description: 'Gift', matched_amount: 50, matched_amount_primary: 50, reimbursement_excess: true })],
      total: 1,
    } as never)
    const { unmount } = list('income')
    expect(await screen.findByText('+$50.00')).toBeInTheDocument()
    expect(screen.getByText(/part of \$100\.00/)).toBeInTheDocument()
    unmount()

    // 0.004 of the row's currency rounds to nothing there, and is 0.40 here.
    vi.mocked(transactions.list).mockResolvedValue({
      items: [tx({ description: 'Cents', currency: 'BTC', amount: 0.01, amount_primary: 1, reimbursed_part: 0, reimbursed_part_primary: 0.4 })],
      total: 1,
    } as never)
    list('expense')
    expect((await screen.findAllByText('$0.60')).length).toBeGreaterThan(0)
  })

  it('counts the owner share of a split credit only when asked, and shows the full amount', async () => {
    vi.mocked(transactions.list).mockResolvedValue({
      items: [{
        id: 'owned', description: 'Group refund', date: '2026-11-05', type: 'credit', amount: 100,
        amount_primary: 100, currency: 'USD', status: 'posted', category: null, attachment_count: 0,
        splits: [{ share_amount: 50 }, { share_amount: 50 }], viewer_share: 50, is_shared: false, user_id: 'me',
      }],
      total: 1,
    } as never)
    const base = { title: 'Income', type: 'credit' as const, from: '2026-11-01', to: '2026-11-30', ownShare: true }

    const { unmount } = renderWithProviders(<TransactionDrillDown filter={base} onClose={vi.fn()} />)
    // The statement counts credits in full.
    expect((await screen.findAllByText('$100.00')).length).toBeGreaterThan(0)
    expect(screen.queryByText(/part of/)).not.toBeInTheDocument()
    unmount()

    renderWithProviders(<TransactionDrillDown filter={{ ...base, ownShareCredits: true }} onClose={vi.fn()} />)
    expect(await screen.findByText('+$50.00')).toBeInTheDocument()
    expect(screen.getByText(/part of \$100\.00/)).toBeInTheDocument()
  })

  it('leaves the settled part of a credit out of income, keeping the rest', async () => {
    vi.mocked(transactions.list).mockResolvedValue({
      items: [{
        id: 'bizum', description: 'Transfer from a friend', date: '2026-11-05', type: 'credit', amount: 40,
        amount_primary: 40, currency: 'USD', status: 'posted', category: null, attachment_count: 0,
        splits: [], is_shared: false, user_id: 'me',
        settled_by: [{ id: 's1', group_id: 'g1', from_member_id: 'm1', amount: 30 }],
      }],
      total: 1,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Income', type: 'credit', from: '2026-11-01', to: '2026-11-30', ownShare: true, ownShareCredits: true }}
        onClose={vi.fn()}
      />,
    )
    expect(await screen.findByText('+$10.00')).toBeInTheDocument()
    expect(screen.getByText(/part of \$40\.00/)).toBeInTheDocument()
  })

  it('leaves out the rows the user has no part of', async () => {
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        {
          id: 'paid-back', description: 'Paid back in full', date: '2026-11-05', type: 'credit', amount: 30,
          amount_primary: 30, currency: 'USD', status: 'posted', category: null, attachment_count: 0,
          splits: [], is_shared: false, user_id: 'me',
          settled_by: [{ id: 's1', group_id: 'g1', from_member_id: 'm1', amount: 30 }],
        },
        {
          id: 'salary', description: 'Salary', date: '2026-11-03', type: 'credit', amount: 100,
          amount_primary: 100, currency: 'USD', status: 'posted', category: null, attachment_count: 0,
          splits: [], is_shared: false, user_id: 'me',
        },
      ],
      total: 2,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Income', type: 'credit', from: '2026-11-01', to: '2026-11-30', ownShare: true, ownShareCredits: true }}
        onClose={vi.fn()}
      />,
    )
    expect(await screen.findByText('Salary')).toBeInTheDocument()
    expect(screen.queryByText('Paid back in full')).not.toBeInTheDocument()
  })

  it('keeps listing a row with no share of the user in a Budgets drill-down', async () => {
    vi.mocked(transactions.list).mockResolvedValue({
      items: [{
        id: 'theirs', description: 'Split entirely to others', date: '2026-11-05', type: 'debit', amount: 50,
        amount_primary: 50, currency: 'USD', status: 'posted', category: null, attachment_count: 0,
        splits: [], is_shared: true, viewer_share: 0, user_id: 'friend',
      }],
      total: 1,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Groceries', type: 'debit', from: '2026-11-01', to: '2026-11-30' }}
        useViewerShare
        onClose={vi.fn()}
      />,
    )
    expect(await screen.findByText('Split entirely to others')).toBeInTheDocument()
  })

  it('sorts by reporting date and renders ReportingDateBadge for shifted CC rows', async () => {
    const tx = (overrides: Record<string, unknown>) => ({
      id: 'tx', description: 'Dinner', date: '2026-04-05', reporting_date_override: null,
      type: 'debit', amount: 100, amount_primary: 100, currency: 'USD', status: 'posted',
      category: null, attachment_count: 0, splits: [], viewer_share: null, is_shared: false,
      user_id: 'me', ...overrides,
    })
    vi.mocked(admin.accountingMode).mockResolvedValue({ mode: 'accrual' } as never)
    vi.mocked(transactions.list).mockResolvedValue({
      items: [
        tx({ id: 'tx-card', description: 'March CC purchase', date: '2026-03-30', reporting_date: '2026-04-10' }),
        tx({ id: 'tx-rent', description: 'April rent', date: '2026-04-05', reporting_date: '2026-04-05' }),
      ],
      total: 2,
    } as never)

    renderWithProviders(
      <TransactionDrillDown
        filter={{ title: 'Expenses', type: 'debit', from: '2026-04-01', to: '2026-04-30' }}
        onClose={vi.fn()}
      />,
    )

    const ccLabel = await screen.findByText('March CC purchase')
    const rentLabel = screen.getByText('April rent')
    expect(rentLabel.compareDocumentPosition(ccLabel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.getByText('4/10/2026')).toBeInTheDocument()
    expect(screen.getByText('Reporting date: 4/10/2026')).toBeInTheDocument()
    expect(screen.getByText(/Bank date: 3\/30\/2026/)).toBeInTheDocument()
    expect(screen.getAllByText(/Bank date:/).length).toBe(1)
  })
})
