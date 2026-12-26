/**
 * The three native selects that filter the rules list.
 *
 * They sit in the toolbar above the list with only their first option as
 * visible text, so a screen reader had three comboboxes with no name at all.
 * The check is on the accessible name, which is what a screen reader
 * announces: `getByRole` with a `name` finds nothing unless the select
 * carries its own label.
 */
import { createContext } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen } from '@testing-library/react'

import RulesPage from '@/pages/rules'
import { renderWithProviders } from '@/test/utils'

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
  categories: {
    list: vi.fn(),
    listIncludingHidden: vi.fn(),
  },
  categoryGroups: {
    list: vi.fn(),
    listIncludingHidden: vi.fn(),
  },
  accounts: {
    list: vi.fn(),
  },
  payees: {
    list: vi.fn(),
  },
  reconciliation: {
    suggestions: vi.fn(),
    rules: vi.fn(),
  },
}))

vi.mock('@/lib/api', () => ({
  rules: api.rules,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  accounts: api.accounts,
  payees: api.payees,
  reconciliation: api.reconciliation,
}))

const modules = vi.hoisted(() => ({ assets: true }))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
  WorkspaceContext: createContext<{ canWrite: boolean } | undefined>({ canWrite: true }),
  useHasModule: () => (id: string) => id !== 'assets' || modules.assets,
}))

beforeEach(() => {
  modules.assets = true
  vi.clearAllMocks()
  api.rules.list.mockResolvedValue([])
  api.rules.packs.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.reconciliation.rules.mockResolvedValue([])
})

describe('the rules list filters', () => {
  it('names the three selects, so a screen reader announces what each one filters', async () => {
    renderWithProviders(<RulesPage />)

    const category = await screen.findByRole('combobox', { name: 'Filter by category' })
    const status = screen.getByRole('combobox', { name: 'Filter by status' })
    const action = screen.getByRole('combobox', { name: 'Filter by action' })

    // The visible first option is still the text people read.
    expect(category).toHaveDisplayValue('All categories')
    expect(status).toHaveDisplayValue('All statuses')
    expect(action).toHaveDisplayValue('All actions')
  })

  it('offers "Link to a holding" only with the assets module', async () => {
    const { unmount } = renderWithProviders(<RulesPage />)
    expect(await screen.findByRole('option', { name: 'Link to a holding' })).toBeInTheDocument()
    unmount()

    modules.assets = false
    renderWithProviders(<RulesPage />)
    expect(await screen.findByRole('option', { name: 'Ignore transaction' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Link to a holding' })).not.toBeInTheDocument()
  })

  it('stops filtering by an action whose option is gone', async () => {
    modules.assets = false
    const rule = (id: string, op: string) => ({
      id, user_id: 'u', name: `Rule ${id}`, conditions_op: 'and', priority: 0, is_active: true,
      conditions: [{ field: 'description', op: 'contains', value: 'X' }], actions: [{ op, value: '' }],
    })
    api.rules.list.mockResolvedValue([rule('links', 'link_to_asset'), rule('ignores', 'ignore')])
    const { user, queryClient } = renderWithProviders(<RulesPage />)
    await screen.findByText('Rule links')
    await user.selectOptions(screen.getByRole('combobox', { name: 'Filter by action' }), 'link_to_asset')
    expect(screen.queryByText('Rule ignores')).not.toBeInTheDocument()

    act(() => queryClient.setQueryData(['rules'], [rule('ignores', 'ignore')]))

    expect(await screen.findByText('Rule ignores')).toBeInTheDocument()
  })

  it('leaves no filter unnamed', async () => {
    renderWithProviders(<RulesPage />)

    await screen.findByRole('combobox', { name: 'Filter by category' })
    const comboboxes = screen.getAllByRole('combobox')

    expect(comboboxes).toHaveLength(3)
    for (const combobox of comboboxes) {
      expect(combobox).toHaveAccessibleName()
    }
  })
})
