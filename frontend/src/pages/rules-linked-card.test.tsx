import { createContext } from 'react'
import { screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import RulesPage from '@/pages/rules'
import { renderWithProviders } from '@/test/utils'
import type { Rule } from '@/types'

const api = vi.hoisted(() => ({
  rules: { list: vi.fn(), packs: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn(), listIncludingHidden: vi.fn() },
  accounts: { list: vi.fn(), linkedCards: vi.fn() },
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

const cardRule: Rule = {
  id: 'rule-card',
  user_id: 'user-1',
  name: 'Supplementary card',
  conditions_op: 'and',
  conditions: [{ field: 'linked_card_id', op: 'equals', value: 'card-1' }],
  actions: [{ op: 'append_notes', value: '#ana' }],
  priority: 0,
  is_active: true,
}

beforeEach(() => {
  vi.clearAllMocks()
  for (const group of Object.values(api)) {
    for (const call of Object.values(group)) call.mockResolvedValue([])
  }
  api.rules.list.mockResolvedValue([cardRule])
  api.accounts.linkedCards.mockResolvedValue([
    { id: 'card-1', account_id: 'acc-1', masked_number: '1881', label: 'Ana' },
  ])
})

describe('RulesPage linked card summary (#2696)', () => {
  it('names the card instead of showing its id', async () => {
    renderWithProviders(<RulesPage />)

    expect(
      await screen.findByText('Linked card is "Ana · Ending 1881"'),
    ).toBeInTheDocument()
  })

  it('does not ask for the cards when no rule reads them', async () => {
    api.rules.list.mockResolvedValue([
      { ...cardRule, conditions: [{ field: 'description', op: 'contains', value: 'UBER' }] },
    ])
    renderWithProviders(<RulesPage />)

    await screen.findByText('Supplementary card')
    expect(api.accounts.linkedCards).not.toHaveBeenCalled()
  })
})
