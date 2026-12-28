import { createContext } from 'react'
import { screen, within } from '@testing-library/react'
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

describe('RulesPage passes workspace rules to RuleDialog for payee filtering (#1761)', () => {
  it('excludes already-assigned payees when creating a new rule from the Rules page', async () => {
    const { user } = renderWithProviders(<RulesPage />)

    await screen.findByText('Streaming')
    await user.click(screen.getByRole('button', { name: t('rules.add') }))

    const dialog = await screen.findByRole('dialog')
    const [fieldSelect] = within(dialog).getAllByRole('combobox') as HTMLSelectElement[]
    await user.selectOptions(fieldSelect, 'payee_id')

    const payeeSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectPayee'),
    ) as HTMLSelectElement
    const labels = Array.from(payeeSelect.options).map((o) => o.textContent)

    expect(labels).toEqual([t('rules.selectPayee'), 'Bakery'])
  })

  it('keeps the edited rule own payee visible when opening it from the Rules page', async () => {
    const { user } = renderWithProviders(<RulesPage />)

    await user.click(await screen.findByText('Streaming'))

    const dialog = await screen.findByRole('dialog')
    const payeeSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectPayee'),
    ) as HTMLSelectElement
    const labels = Array.from(payeeSelect.options).map((o) => o.textContent)

    expect(payeeSelect.value).toBe('p-assigned')
    expect(labels).toEqual([t('rules.selectPayee'), 'Netflix', 'Bakery'])
  })
})
