import { createContext } from 'react'
import { screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import RulesPage from '@/pages/rules'
import { renderWithProviders, t } from '@/test/utils'
import type { Payee, Rule } from '@/types'

const api = vi.hoisted(() => ({
  rules: {
    list: vi.fn(),
    packs: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    applyAll: vi.fn(),
    exportFile: vi.fn(),
    importFile: vi.fn(),
    installPack: vi.fn(),
    packRemoval: vi.fn(),
    removePack: vi.fn(),
  },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn(), listIncludingHidden: vi.fn() },
  accounts: { list: vi.fn() },
  payees: { list: vi.fn() },
  reconciliation: { suggestions: vi.fn(), rules: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
  WorkspaceContext: createContext<{ canWrite: boolean } | undefined>({ canWrite: true }),
  useHasModule: () => () => true,
}))

const makePayee = (id: string, name: string): Payee => ({
  id,
  user_id: 'user-1',
  name,
  type: null,
  source: 'manual',
  is_favorite: false,
  notes: null,
  email: null,
  phone: null,
  address: null,
  website: null,
  tax_ids: [],
  created_at: '2026-01-01T00:00:00Z',
  transaction_count: 0,
})

const payees: Payee[] = [
  makePayee('p-assigned', 'Netflix'),
  makePayee('p-free', 'Bakery'),
]

const existingRule: Rule = {
  id: 'rule-1',
  user_id: 'user-1',
  name: 'Streaming',
  conditions_op: 'and',
  conditions: [{ field: 'payee_id', op: 'equals', value: 'p-assigned' }],
  actions: [{ op: 'set_category', value: '' }],
  priority: 0,
  is_active: true,
}

beforeEach(() => {
  vi.clearAllMocks()
  api.rules.list.mockResolvedValue([existingRule])
  api.rules.packs.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue(payees)
  api.reconciliation.suggestions.mockResolvedValue([])
  api.reconciliation.rules.mockResolvedValue([])
})

describe('RulesPage turns a rule on and off with a switch', () => {
  it('shows an active rule as a switch that is on, named for what it does', async () => {
    renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    const toggle = screen.getByRole('switch', { name: t('rules.turnOff') })

    expect(toggle).toHaveAttribute('aria-checked', 'true')
    expect(toggle).not.toHaveAttribute('title')
  })

  it('turns the rule off without opening the editor or touching past transactions', async () => {
    api.rules.update.mockResolvedValue({ ...existingRule, is_active: false })
    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    await user.click(screen.getByRole('switch', { name: t('rules.turnOff') }))

    await waitFor(() =>
      expect(api.rules.update).toHaveBeenCalledWith('rule-1', { is_active: false, apply_to_existing: false }),
    )
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('names the switch in a styled hint', async () => {
    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    await user.hover(screen.getByRole('switch', { name: t('rules.turnOff') }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('rules.activeHint'))
  })

  it('shows an inactive rule as a switch that is off, offering to turn it on', async () => {
    api.rules.list.mockResolvedValue([{ ...existingRule, is_active: false }])
    renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    const toggle = screen.getByRole('switch', { name: t('rules.turnOn') })
    expect(toggle).toHaveAttribute('aria-checked', 'false')
  })

  it('says an inactive rule is off, and how to turn it on, in its hint', async () => {
    api.rules.list.mockResolvedValue([{ ...existingRule, is_active: false }])
    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    await user.hover(screen.getByRole('switch', { name: t('rules.turnOn') }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('rules.inactiveHint'))
  })

  it('puts the switch back when the save fails', async () => {
    let fail: (e: unknown) => void = () => {}
    api.rules.update.mockImplementation(() => new Promise((_resolve, reject) => { fail = reject }))
    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    await user.click(screen.getByRole('switch', { name: t('rules.turnOff') }))
    expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
    expect(api.rules.update).toHaveBeenCalledWith('rule-1', { is_active: false, apply_to_existing: false })

    fail(new Error('boom'))
    await waitFor(() => expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'true'))
  })

  it('shows the new state at once and ignores a second click while it saves', async () => {
    api.rules.update.mockReturnValue(new Promise(() => {}))
    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    await user.click(screen.getByRole('switch', { name: t('rules.turnOff') }))
    const toggle = screen.getByRole('switch', { name: t('rules.turnOn') })
    expect(toggle).toHaveAttribute('aria-checked', 'false')
    await user.click(toggle)

    expect(api.rules.update).toHaveBeenCalledTimes(1)
  })

  it('keeps the saved state when the list fails to reload', async () => {
    api.rules.update.mockResolvedValue({ ...existingRule, is_active: false, applied_count: 0 })
    const { user, queryClient } = renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')
    api.rules.list.mockRejectedValue(new Error('offline'))

    await user.click(screen.getByRole('switch', { name: t('rules.turnOff') }))

    await waitFor(() => expect(api.rules.list).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(queryClient.isMutating()).toBe(0))
    expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
  })

  it('keeps the other rules usable while one saves', async () => {
    const other: Rule = { ...existingRule, id: 'rule-2', name: 'Groceries', priority: 1 }
    api.rules.list.mockResolvedValue([existingRule, other])
    api.rules.update.mockImplementation((id: string) =>
      id === 'rule-1' ? new Promise(() => {}) : Promise.resolve({ ...other, is_active: false, applied_count: 0 }),
    )
    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Groceries')
    const [first, second] = screen.getAllByRole('switch')

    await user.click(first)
    await user.click(second)

    await waitFor(() =>
      expect(api.rules.update).toHaveBeenCalledWith('rule-2', { is_active: false, apply_to_existing: false }),
    )
    expect(api.rules.update).toHaveBeenCalledTimes(2)
  })
})
