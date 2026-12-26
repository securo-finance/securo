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
  listTransactions: vi.fn(),
  accounts: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  groups: {
    get: api.get,
    balances: api.balances,
    transactions: api.transactions,
    settlements: { list: api.settlements, create: api.createSettlement, delete: vi.fn() },
    members: { create: vi.fn(), update: vi.fn(), delete: vi.fn() },
  },
  accounts: { list: api.accounts },
  transactions: { list: api.listTransactions },
}))

const auth = vi.hoisted(() => ({ userId: 'user-bob' }))

const display = vi.hoisted(() => ({ locale: 'pt-BR', settled: true }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDisplayLocaleFailed: () => false,
  useDateLocale: () => 'en-US',
}))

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

describe('GroupDetailPage settle-up amount', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    display.locale = 'pt-BR'
    display.settled = true
    auth.userId = 'user-alice'
    api.get.mockResolvedValue(group('alice'))
    api.balances.mockResolvedValue({
      group_id: 'g1', self_member_id: 'm-alice', default_currency: 'USD', lines: [line('m-bob', 1234.5)],
    })
    api.settlements.mockResolvedValue([])
    api.transactions.mockResolvedValue([])
    api.listTransactions.mockResolvedValue({ items: [], total: 0 })
    api.accounts.mockResolvedValue([])
    api.createSettlement.mockResolvedValue({})
  })

  async function openSettle() {
    const rendered = renderPage()
    await screen.findByText(t('splitGroups.owesYou', { name: 'Bob' }))
    await rendered.user.click(balanceRows().getByRole('button', { name: t('splitGroups.settleUp') }))
    const dialog = await screen.findByRole('dialog')
    return { ...rendered, dialog, field: within(dialog).getByRole('textbox', { name: t('splitGroups.amount') }) }
  }

  it.each([
    ['pt-BR', '1234,50', '1.000,25'],
    ['en-US', '1234.50', '1,000.25'],
    ['fr-FR', '1234,50', '1\u202f000,25'],
  ])('seeds and reads the amount in %s', async (locale, seeded, typed) => {
    display.locale = locale
    const { user, dialog, field } = await openSettle()

    expect(field).toHaveValue(seeded)
    await user.clear(field)
    await user.type(field, typed)
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.createSettlement).toHaveBeenCalled())
    expect(api.createSettlement).toHaveBeenCalledWith('g1', expect.objectContaining({ amount: 1000.25 }))
  })

  it('refuses an amount the format cannot read and says how to write it', async () => {
    const { user, dialog, field } = await openSettle()

    await user.clear(field)
    await user.type(field, '12,3,4')

    expect(field).toHaveAttribute('aria-invalid', 'true')
    expect(within(dialog).getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    expect(within(dialog).getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('refuses "1.234" while the number format is still a guess', async () => {
    display.settled = false
    const { user, dialog, field } = await openSettle()

    await user.clear(field)
    await user.type(field, '1.234')

    expect(field).toHaveAttribute('aria-invalid', 'true')
    expect(within(dialog).getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('refuses an amount with a third decimal', async () => {
    const { user, dialog, field } = await openSettle()

    await user.clear(field)
    await user.type(field, '12,345')

    expect(field).toHaveAttribute('aria-invalid', 'true')
    expect(within(dialog).getByRole('button', { name: t('common.save') })).toBeDisabled()
  })
})
