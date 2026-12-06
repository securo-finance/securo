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
  categoryGroups: { list: vi.fn() },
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

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('rules.turnOff'))
  })

  it('shows an inactive rule as a switch that is off, offering to turn it on', async () => {
    api.rules.list.mockResolvedValue([{ ...existingRule, is_active: false }])
    renderWithProviders(<RulesPage />)
    await screen.findByText('Streaming')

    expect(screen.getByRole('switch', { name: t('rules.turnOn') })).toHaveAttribute('aria-checked', 'false')
  })
})
