import { createContext } from 'react'
import { screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import RulesPage from '@/pages/rules'
import { renderWithProviders, t } from '@/test/utils'
import type { Category, CategoryGroup, Rule } from '@/types'

const api = vi.hoisted(() => ({
  rules: {
    list: vi.fn(),
    packs: vi.fn(),
    providerCategories: vi.fn(),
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

const RENT_CATEGORY_ID = '11111111-1111-4111-8111-111111111111'
const HOUSING_GROUP_ID = '22222222-2222-4222-8222-222222222222'
const HIDDEN_LEGACY_GROUP_ID = '33333333-3333-4333-8333-333333333333'
const OTHER_HIDDEN_GROUP_ID = '44444444-4444-4444-8444-444444444444'

const rentCategory: Category = {
  id: RENT_CATEGORY_ID,
  user_id: 'user-1',
  group_id: HOUSING_GROUP_ID,
  name: 'Rent',
  icon: 'home',
  color: '#336699',
  is_system: false,
  is_hidden: false,
  treat_as_transfer: false,
  is_ignored: false,
}

const housingGroup: CategoryGroup = {
  id: HOUSING_GROUP_ID,
  user_id: 'user-1',
  name: 'Housing',
  icon: 'home',
  color: '#336699',
  position: 0,
  is_system: false,
  is_hidden: false,
  categories: [rentCategory],
}

const hiddenLegacyGroup: CategoryGroup = {
  id: HIDDEN_LEGACY_GROUP_ID,
  user_id: 'user-1',
  name: 'Legacy Transfers',
  icon: 'arrow-left-right',
  color: '#667788',
  position: 1,
  is_system: true,
  is_hidden: true,
  categories: [],
}

const otherHiddenGroup: CategoryGroup = {
  id: OTHER_HIDDEN_GROUP_ID,
  user_id: 'user-1',
  name: 'Unused Hidden Group',
  icon: 'archive',
  color: '#999999',
  position: 2,
  is_system: true,
  is_hidden: true,
  categories: [],
}

const categoryRule: Rule = {
  id: 'rule-cat',
  user_id: 'user-1',
  name: 'Rent tagger',
  conditions_op: 'and',
  conditions: [
    { field: 'category_id', op: 'equals', value: RENT_CATEGORY_ID },
    { field: 'category_group_id', op: 'not_equals', value: HOUSING_GROUP_ID },
  ],
  actions: [{ op: 'append_notes', value: '#check' }],
  priority: 0,
  is_active: true,
}

beforeEach(() => {
  vi.clearAllMocks()
  api.rules.list.mockResolvedValue([categoryRule])
  api.rules.packs.mockResolvedValue([])
  api.rules.providerCategories.mockResolvedValue([])
  api.categories.list.mockResolvedValue([rentCategory])
  api.categories.listIncludingHidden.mockResolvedValue([rentCategory])
  api.categoryGroups.list.mockResolvedValue([housingGroup])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([
    housingGroup,
    hiddenLegacyGroup,
    otherHiddenGroup,
  ])
  api.accounts.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.reconciliation.rules.mockResolvedValue([])
})

describe('RulesPage category and category group condition summaries (#926)', () => {
  it('renders human-readable category and category group names instead of raw UUIDs', async () => {
    renderWithProviders(<RulesPage />)

    await screen.findByText('Rent tagger')
    expect(
      screen.getByText('Category is "Rent" AND Category group is not "Housing"'),
    ).toBeInTheDocument()
  })

  it('resolves hidden system category groups in both the rule summary and edit dialog', async () => {
    const hiddenGroupRule: Rule = {
      id: 'rule-hidden-group',
      user_id: 'user-1',
      name: 'Legacy transfer tagger',
      conditions_op: 'and',
      conditions: [
        { field: 'category_group_id', op: 'equals', value: HIDDEN_LEGACY_GROUP_ID },
      ],
      actions: [{ op: 'append_notes', value: '#legacy' }],
      priority: 1,
      is_active: true,
    }
    api.rules.list.mockResolvedValue([hiddenGroupRule])

    const { user } = renderWithProviders(<RulesPage />)

    await screen.findByText('Legacy transfer tagger')
    expect(
      await screen.findByText('Category group is "Legacy Transfers"'),
    ).toBeInTheDocument()
    expect(screen.queryByText(HIDDEN_LEGACY_GROUP_ID)).not.toBeInTheDocument()

    await user.click(screen.getByText('Legacy transfer tagger'))

    const dialog = await screen.findByRole('dialog')
    const groupSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectCategoryGroup'),
    ) as HTMLSelectElement
    expect(groupSelect.value).toBe(HIDDEN_LEGACY_GROUP_ID)
    expect(Array.from(groupSelect.options).map((o) => o.textContent)).toEqual([
      t('rules.selectCategoryGroup'),
      'Legacy Transfers',
      'Housing',
    ])
    expect(within(dialog).queryByRole('option', { name: 'Unused Hidden Group' })).not.toBeInTheDocument()
  })

  it('finds rules by category and category group condition names when searching', async () => {
    const groupOnlyRule: Rule = {
      id: 'rule-fixed-costs',
      user_id: 'user-1',
      name: 'Fixed costs',
      conditions_op: 'and',
      conditions: [
        { field: 'category_group_id', op: 'equals', value: HOUSING_GROUP_ID },
      ],
      actions: [{ op: 'append_notes', value: '#fixed' }],
      priority: 0,
      is_active: true,
    }
    const categoryOnlyRule: Rule = {
      id: 'rule-monthly',
      user_id: 'user-1',
      name: 'Monthly bill',
      conditions_op: 'and',
      conditions: [
        { field: 'category_id', op: 'equals', value: RENT_CATEGORY_ID },
      ],
      actions: [{ op: 'append_notes', value: '#monthly' }],
      priority: 1,
      is_active: true,
    }
    const unrelatedRule: Rule = {
      id: 'rule-unrelated',
      user_id: 'user-1',
      name: 'Coffee',
      conditions_op: 'and',
      conditions: [
        { field: 'description', op: 'contains', value: 'STARBUCKS' },
      ],
      actions: [{ op: 'append_notes', value: '#coffee' }],
      priority: 2,
      is_active: true,
    }
    api.rules.list.mockResolvedValue([groupOnlyRule, categoryOnlyRule, unrelatedRule])

    const { user } = renderWithProviders(<RulesPage />)
    await screen.findByText('Fixed costs')

    const searchInput = screen.getByPlaceholderText(t('rules.searchPlaceholder'))
    await user.type(searchInput, 'Housing')

    expect(screen.getByText('Fixed costs')).toBeInTheDocument()
    expect(screen.queryByText('Monthly bill')).not.toBeInTheDocument()
    expect(screen.queryByText('Coffee')).not.toBeInTheDocument()

    await user.clear(searchInput)
    await user.type(searchInput, 'Rent')

    expect(screen.getByText('Monthly bill')).toBeInTheDocument()
    expect(screen.queryByText('Fixed costs')).not.toBeInTheDocument()
    expect(screen.queryByText('Coffee')).not.toBeInTheDocument()
  })
})
