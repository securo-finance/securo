import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import GroupDetailPage from '@/pages/group-detail'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('sonner', () => ({ toast }))

const api = vi.hoisted(() => ({
  get: vi.fn(),
  balances: vi.fn(),
  settlements: vi.fn(),
  transactions: vi.fn(),
  listTransactions: vi.fn(),
  link: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  groups: {
    get: api.get,
    balances: api.balances,
    transactions: api.transactions,
    settlements: {
      list: api.settlements,
      create: vi.fn(),
      delete: vi.fn(),
      linkReceiverTransaction: api.link,
    },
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

const member = (id: string, name: string, linked_user_id: string, is_self: boolean) => ({
  id, group_id: 'g1', name, linked_user_id, email: null, is_self, created_at: '2026-10-01T00:00:00Z',
})

function group(viewer: 'alice' | 'bob') {
  return {
    id: 'g1', user_id: 'user-alice', name: 'Trip', kind: 'social', default_currency: 'USD',
    icon: 'users', color: '#123456', is_archived: false, is_owner: viewer === 'alice',
    notes: null, created_at: '2026-10-01T00:00:00Z',
    members: [
      member('m-alice', 'Alice', 'user-alice', viewer === 'alice'),
      member('m-bob', 'Bob', 'user-bob', viewer === 'bob'),
    ],
  }
}

// Alice recorded paying Bob 50; the settlement points at the credit it wrote.
const settlement = {
  id: 's1', group_id: 'g1', from_member_id: 'm-alice', to_member_id: 'm-bob',
  amount: 50, currency: 'USD', date: '2026-12-10', transaction_id: 'tx-alice',
  receiver_transaction_id: 'tx-written', notes: null, created_at: '2026-12-10T00:00:00Z',
}

const credit = (id: string, description: string, amount: number, extra: object = {}) => ({
  id, description, amount, currency: 'USD', date: '2026-12-10', type: 'credit',
  source: 'sync', settled_by: [], ...extra,
})

function renderPage(queryClient = createTestQueryClient()) {
  return renderWithProviders(<GroupDetailPage />, { route: '/groups/g1', path: '/groups/:id', queryClient })
}

describe('GroupDetailPage receiver link', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-bob', default_currency: 'USD', lines: [],
    })
    api.transactions.mockResolvedValue([])
    api.settlements.mockResolvedValue([settlement])
    api.listTransactions.mockResolvedValue({
      items: [
        credit('tx-bank', 'PIX from Alice', 50),
        credit('tx-written', 'Settlement · Trip · Alice', 50, { source: 'settlement' }),
        credit('tx-small', 'Small refund', 20),
        credit('tx-eur', 'EUR transfer', 50, { currency: 'EUR' }),
        credit('tx-used', 'Already paid back', 50, {
          settled_by: [{ id: 's0', group_id: 'g1', from_member_id: 'm-alice', amount: 10 }],
        }),
      ],
      total: 5,
    })
    api.link.mockResolvedValue({ ...settlement, receiver_transaction_id: 'tx-bank' })
  })

  it('lets the member being paid link the credit that really arrived', async () => {
    auth.userId = 'user-bob'
    api.get.mockResolvedValue(group('bob'))
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    const { user } = renderPage(queryClient)

    await user.click(await screen.findByRole('button', { name: t('splitGroups.linkReceived') }))
    const dialog = await screen.findByRole('dialog')

    // Only a bank credit in the settlement's currency with room for all of it.
    const bank = await within(dialog).findByRole('button', { name: /PIX from Alice/ })
    expect(within(dialog).queryByText(/Settlement · Trip/)).not.toBeInTheDocument()
    expect(within(dialog).queryByText(/Small refund/)).not.toBeInTheDocument()
    expect(within(dialog).queryByText(/EUR transfer/)).not.toBeInTheDocument()
    expect(within(dialog).queryByText(/Already paid back/)).not.toBeInTheDocument()

    const link = within(dialog).getByRole('button', { name: t('splitGroups.linkTransaction') })
    expect(link).toBeDisabled()
    await user.click(bank)
    await user.click(link)

    await waitFor(() => expect(api.link).toHaveBeenCalledWith('g1', 's1', 'tx-bank'))
    expect(toast.success).toHaveBeenCalledWith(t('splitGroups.receiverLinked'))
    // The linked credit is taken now, and the written one may be gone: the
    // dialog's cached searches and the money views (dashboard too) refresh.
    const keys = invalidate.mock.calls.map(([filters]) => filters?.queryKey)
    expect(keys).toContainEqual(['settle-receiver-link-options'])
    expect(keys).toContainEqual(['dashboard'])
  })

  it('does not offer the payer a way to link the receiving side', async () => {
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    renderPage()

    await screen.findByText(t('splitGroups.settlements'))
    await screen.findAllByText('Bob')
    expect(screen.queryByRole('button', { name: t('splitGroups.linkReceived') })).not.toBeInTheDocument()
  })
})
