import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import GroupDetailPage from '@/pages/group-detail'
import { renderWithProviders, t } from '@/test/utils'

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('sonner', () => ({ toast }))

const api = vi.hoisted(() => ({
  get: vi.fn(),
  balances: vi.fn(),
  settlements: vi.fn(),
  transactions: vi.fn(),
  createSettlement: vi.fn(),
  deleteSettlement: vi.fn(),
  listTransactions: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  groups: {
    get: api.get,
    balances: api.balances,
    transactions: api.transactions,
    settlements: { list: api.settlements, create: api.createSettlement, delete: api.deleteSettlement },
    members: { create: vi.fn(), update: vi.fn(), delete: vi.fn() },
  },
  accounts: { list: vi.fn().mockResolvedValue([]) },
  transactions: { list: api.listTransactions },
}))

const auth = vi.hoisted(() => ({ userId: 'user-bob' }))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: auth.userId, preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))

const member = (id: string, name: string, linked_user_id: string | null, is_self: boolean) => ({
  id, group_id: 'g1', name, linked_user_id, email: null, is_self, created_at: '2026-10-01T00:00:00Z',
})

// The server sets is_self per request: it marks the viewer's own member.
function group(viewer: 'alice' | 'bob') {
  return {
    id: 'g1', user_id: 'user-alice', name: 'Trip', kind: 'social', default_currency: 'USD',
    icon: 'users', color: '#123456', is_archived: false, is_owner: viewer === 'alice',
    notes: null, created_at: '2026-10-01T00:00:00Z',
    members: [
      member('m-alice', 'Alice', 'user-alice', viewer === 'alice'),
      member('m-bob', 'Bob', 'user-bob', viewer === 'bob'),
      member('m-carol', 'Carol', null, false),
    ],
  }
}

// The owner (Alice) never added herself, so the group has no member for her.
function groupWithoutOwnerMember(viewer: 'alice' | 'dave') {
  return {
    ...group('alice'),
    is_owner: viewer === 'alice',
    members: [member('m-bob', 'Bob', 'user-bob', false), member('m-carol', 'Carol', null, false)],
  }
}

const line = (member_id: string, amount: number) => ({
  member_id, currency: 'USD', amount, amount_in_default_currency: amount,
})

function renderPage() {
  return renderWithProviders(<GroupDetailPage />, { route: '/groups/g1', path: '/groups/:id' })
}

function balanceRows() {
  const heading = screen.getByText(t('splitGroups.balances'))
  const card = heading.closest('section, div.rounded-xl, [class*="card"]') ?? document.body
  return within(card as HTMLElement)
}

function kpi(label: string) {
  return screen.getByText(label).parentElement!.parentElement!
}

describe('GroupDetailPage balances', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.settlements.mockResolvedValue([])
    api.transactions.mockResolvedValue([])
    api.listTransactions.mockResolvedValue({ items: [], total: 0 })
  })

  it('shows a linked member what they owe the owner, not the other way round', async () => {
    auth.userId = 'user-bob'
    api.get.mockResolvedValue(group('bob'))
    // Alice paid 100 split 70/30: Bob owes Alice 30.
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-bob', default_currency: 'USD', lines: [line('m-alice', -30)],
    })
    const { user } = renderPage()

    await screen.findByText(t('splitGroups.youOwe', { name: 'Alice' }))
    expect(screen.queryByText(t('splitGroups.owesYou', { name: 'Alice' }))).not.toBeInTheDocument()
    expect(kpi(t('splitGroups.kpiYouOwe'))).toHaveTextContent('$30.00')
    expect(kpi(t('splitGroups.kpiOwedToYouAsMember'))).toHaveTextContent('$0.00')
    // Bob is "(you)" and Alice is marked as the owner.
    expect(screen.getByText('Bob').parentElement).toHaveTextContent(t('splitGroups.you'))
    expect(screen.getByText('Alice').parentElement).toHaveTextContent(t('splitGroups.ownerBadge'))

    // Paying records a settlement from Bob to Alice.
    await user.click(balanceRows().getByRole('button', { name: t('splitGroups.payNow') }))
    const dialog = await screen.findByRole('dialog')
    const [from, to] = within(dialog).getAllByRole('combobox')
    expect(from).toHaveValue('m-bob')
    expect(to).toHaveValue('m-alice')
  })

  it('shows a linked member who owes them, without a pay button they cannot use', async () => {
    auth.userId = 'user-bob'
    api.get.mockResolvedValue(group('bob'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-bob', default_currency: 'USD', lines: [line('m-alice', 20)],
    })
    renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Alice' }))
    expect(kpi(t('splitGroups.kpiOwedToYouAsMember'))).toHaveTextContent('$20.00')
    expect(kpi(t('splitGroups.kpiYouOwe'))).toHaveTextContent('$0.00')
    expect(screen.queryByRole('button', { name: t('splitGroups.payNow') })).not.toBeInTheDocument()
  })

  it('keeps the owner view: each line is that member against the owner', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD',
      lines: [line('m-bob', 30), line('m-carol', -10)],
    })
    const { user } = renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    expect(screen.getByText(t('splitGroups.youOwe', { name: 'Carol' }))).toBeInTheDocument()
    expect(kpi(t('splitGroups.kpiOwedToYou'))).toHaveTextContent('$30.00')
    expect(kpi(t('splitGroups.kpiYouOwe'))).toHaveTextContent('$10.00')
    expect(screen.getByText('Alice').parentElement).toHaveTextContent(t('splitGroups.you'))

    const settle = balanceRows().getAllByRole('button', { name: t('splitGroups.settleUp') })
    expect(settle).toHaveLength(2)
    await user.click(settle[1])
    const dialog = await screen.findByRole('dialog')
    const [from, to] = within(dialog).getAllByRole('combobox')
    expect(from).toHaveValue('m-alice')
    expect(to).toHaveValue('m-carol')
  })

  it('lets the owner link the credit that already arrived when they are paid', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD', lines: [line('m-bob', 30)],
    })
    api.listTransactions.mockResolvedValue({
      items: [{ id: 'tx-in', date: '2026-10-21', description: 'Transfer from Bob', amount: 30, currency: 'USD', type: 'credit' }],
      total: 1,
    })
    const { user } = renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    await user.click(balanceRows().getByRole('button', { name: t('splitGroups.settleUp') }))
    const dialog = await screen.findByRole('dialog')
    const [from, to, action] = within(dialog).getAllByRole('combobox')
    expect(from).toHaveValue('m-bob')
    expect(to).toHaveValue('m-alice')
    // The receiver can link what arrived, not create a new transaction.
    expect(within(action).queryByRole('option', { name: t('splitGroups.txActionCreate') })).not.toBeInTheDocument()
    await user.selectOptions(action, 'existing')
    await user.click(await within(dialog).findByRole('button', { name: /Transfer from Bob/ }))
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(api.listTransactions).toHaveBeenCalledWith(expect.objectContaining({ type: 'credit' }))
    expect(api.createSettlement).toHaveBeenCalledWith('g1', expect.objectContaining({
      from_member_id: 'm-bob', to_member_id: 'm-alice', receiver_transaction_id: 'tx-in',
    }))
    expect(api.createSettlement.mock.calls[0][1]).not.toHaveProperty('transaction_id')
  })

  it('leaves out a credit the group already paid back in full', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD', lines: [line('m-bob', 30)],
    })
    api.listTransactions.mockResolvedValue({
      items: [{
        id: 'tx-done', date: '2026-10-21', description: 'Transfer from Bob', amount: 30,
        currency: 'USD', type: 'credit',
        // A payback of the whole credit: nothing left to link.
        settled_by: [{ id: 's1', group_id: 'g1', from_member_id: 'm-bob', amount: 30 }],
      }],
      total: 1,
    })
    const { user } = renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    await user.click(balanceRows().getByRole('button', { name: t('splitGroups.settleUp') }))
    const dialog = await screen.findByRole('dialog')
    const [, , action] = within(dialog).getAllByRole('combobox')
    await user.selectOptions(action, 'existing')

    await within(dialog).findByText(t('splitGroups.noTransactions'))
    expect(within(dialog).queryByRole('button', { name: /Transfer from Bob/ })).not.toBeInTheDocument()
  })

  it('offers only the part of a credit the group has not paid back yet', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD', lines: [line('m-bob', 30)],
    })
    api.listTransactions.mockResolvedValue({
      items: [{
        id: 'tx-part', date: '2026-10-21', description: 'Transfer from Bob', amount: 100,
        currency: 'USD', type: 'credit',
        settled_by: [{ id: 's1', group_id: 'g1', from_member_id: 'm-bob', amount: 60 }],
      }],
      total: 1,
    })
    const { user } = renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    await user.click(balanceRows().getByRole('button', { name: t('splitGroups.settleUp') }))
    const dialog = await screen.findByRole('dialog')
    const [, , action] = within(dialog).getAllByRole('combobox')
    await user.selectOptions(action, 'existing')

    const row = await within(dialog).findByRole('button', { name: /Transfer from Bob/ })
    // What is still free next to the transaction's own amount.
    expect(row).toHaveTextContent('40 / 100')
    await user.click(row)

    expect(within(dialog).getByRole('spinbutton')).toHaveValue(40)
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(api.createSettlement).toHaveBeenCalledWith('g1', expect.objectContaining({
      amount: 40, receiver_transaction_id: 'tx-part',
    }))
  })

  it('shows a refused link in the dialog language, not the API English', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD', lines: [line('m-bob', 30)],
    })
    api.listTransactions.mockResolvedValue({
      items: [{
        id: 'tx-in', date: '2026-10-21', description: 'Transfer from Bob', amount: 30,
        currency: 'USD', type: 'credit',
      }],
      total: 1,
    })
    api.createSettlement.mockRejectedValue({
      response: { data: { detail: 'Settlements linked to this transaction would exceed its amount' } },
    })
    const { user } = renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    await user.click(balanceRows().getByRole('button', { name: t('splitGroups.settleUp') }))
    const dialog = await screen.findByRole('dialog')
    const [, , action] = within(dialog).getAllByRole('combobox')
    await user.selectOptions(action, 'existing')
    await user.click(await within(dialog).findByRole('button', { name: /Transfer from Bob/ }))
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith(t('splitGroups.errorExceedsAmount'))
    })
  })

  describe('deleting a settlement the API refuses', () => {
    const settlement = {
      id: 's1', group_id: 'g1', from_member_id: 'm-bob', to_member_id: 'm-alice',
      amount: 30, currency: 'USD', date: '2026-10-21', transaction_id: null, notes: null,
      created_at: '2026-10-21T00:00:00Z',
    }

    beforeEach(() => {
      auth.userId = 'user-alice'
      api.get.mockResolvedValue(group('alice'))
      api.balances.mockResolvedValue({
        group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD', lines: [],
      })
      api.settlements.mockResolvedValue([settlement])
    })

    it('tells the owner why, in their language', async () => {
      // The payer's workspace was suspended after the settlement was recorded.
      api.deleteSettlement.mockRejectedValue({
        response: {
          status: 403,
          data: { detail: 'This workspace is suspended, so it can be read and exported but not changed' },
        },
      })
      const { user } = renderPage()

      await screen.findByText('$30.00')
      await user.click(screen.getByRole('button', { name: t('common.delete') }))

      await waitFor(() => {
        expect(toast.error).toHaveBeenCalledWith(t('workspaceStatus.error'))
      })
      expect(api.deleteSettlement).toHaveBeenCalledWith('g1', 's1')
    })

    it('drops a settlement that is already gone and says so', async () => {
      // Someone else deleted it after this page loaded.
      let gone = false
      api.settlements.mockImplementation(async () => (gone ? [] : [settlement]))
      api.deleteSettlement.mockImplementation(async () => {
        gone = true
        throw { response: { status: 404, data: { detail: 'Settlement not found' } } }
      })
      const { user } = renderPage()

      await screen.findByText('$30.00')
      const balanceReads = api.balances.mock.calls.length
      await user.click(screen.getByRole('button', { name: t('common.delete') }))

      await waitFor(() => {
        expect(toast.error).toHaveBeenCalledWith(t('splitGroups.errorSettlementGone'))
      })
      await waitFor(() => {
        expect(screen.queryByText('$30.00')).not.toBeInTheDocument()
      })
      expect(api.balances.mock.calls.length).toBeGreaterThan(balanceReads)
    })

    it('says only the person who recorded it can delete it', async () => {
      api.deleteSettlement.mockRejectedValue({
        response: { status: 403, data: { detail: 'You can only delete settlements you created' } },
      })
      const { user } = renderPage()

      await screen.findByText('$30.00')
      await user.click(screen.getByRole('button', { name: t('common.delete') }))

      await waitFor(() => {
        expect(toast.error).toHaveBeenCalledWith(t('splitGroups.errorDeleteOnlyCreator'))
      })
    })

    it('shows a generic error when the request fails without an answer', async () => {
      api.deleteSettlement.mockRejectedValue(new Error('Network Error'))
      const { user } = renderPage()

      await screen.findByText('$30.00')
      await user.click(screen.getByRole('button', { name: t('common.delete') }))

      await waitFor(() => {
        expect(toast.error).toHaveBeenCalledWith(t('common.error'))
      })
    })
  })

  it('shows a workspace member outside the group the owner\'s balances in the third person', async () => {
    auth.userId = 'user-dave'
    api.get.mockResolvedValue(groupWithoutOwnerMember('dave'))
    // No member of their own: the lines come back from the owner's side.
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: null, default_currency: 'USD',
      lines: [line('m-bob', 30), line('m-carol', -10)],
    })
    renderPage()

    await screen.findByText(t('splitGroups.owesGroupOwner', { name: 'Bob' }))
    expect(screen.getByText(t('splitGroups.groupOwnerOwes', { name: 'Carol' }))).toBeInTheDocument()
    expect(screen.queryByText(t('splitGroups.owesYou', { name: 'Bob' }))).not.toBeInTheDocument()
    expect(screen.queryByText(t('splitGroups.youOwe', { name: 'Carol' }))).not.toBeInTheDocument()
    expect(kpi(t('splitGroups.kpiOwedToYouAsMember'))).toHaveTextContent('$0.00')
    expect(kpi(t('splitGroups.kpiYouOwe'))).toHaveTextContent('$0.00')
    expect(screen.queryByRole('button', { name: t('splitGroups.payNow') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('splitGroups.settleUp') })).not.toBeInTheDocument()
  })

  it('keeps first person for an owner who is not a member of their own group', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(groupWithoutOwnerMember('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: null, default_currency: 'USD',
      lines: [line('m-bob', 30), line('m-carol', -10)],
    })
    renderPage()

    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    expect(screen.getByText(t('splitGroups.youOwe', { name: 'Carol' }))).toBeInTheDocument()
    expect(screen.queryByText(t('splitGroups.owesGroupOwner', { name: 'Bob' }))).not.toBeInTheDocument()
    expect(kpi(t('splitGroups.kpiOwedToYou'))).toHaveTextContent('$30.00')
    expect(kpi(t('splitGroups.kpiYouOwe'))).toHaveTextContent('$10.00')
  })
})
