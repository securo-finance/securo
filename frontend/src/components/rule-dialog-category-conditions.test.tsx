import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { RuleDialog } from '@/components/rule-dialog'
import { rules as rulesApi } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Category, CategoryGroup, Payee, Rule } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    rules: { ...actual.rules, providerCategories: vi.fn() },
  }
})

const rentCategory: Category = {
  id: 'cat-rent',
  user_id: 'user-1',
  group_id: 'group-housing',
  name: 'Rent',
  icon: 'home',
  color: '#336699',
  is_system: false,
  is_hidden: false,
  treat_as_transfer: false,
  is_ignored: false,
}

const hiddenLegacyCategory: Category = {
  ...rentCategory,
  id: 'cat-hidden',
  name: 'Legacy Housing',
  is_system: true,
  is_hidden: true,
}

const groceriesCategory: Category = {
  ...rentCategory,
  id: 'cat-groceries',
  group_id: 'group-food',
  name: 'Groceries',
}

const housingGroup: CategoryGroup = {
  id: 'group-housing',
  user_id: 'user-1',
  name: 'Housing',
  icon: 'home',
  color: '#336699',
  position: 0,
  is_system: false,
  is_hidden: false,
  categories: [rentCategory],
}

const foodGroup: CategoryGroup = {
  id: 'group-food',
  user_id: 'user-1',
  name: 'Food',
  icon: 'utensils',
  color: '#339966',
  position: 1,
  is_system: false,
  is_hidden: false,
  categories: [groceriesCategory],
}

const hiddenLegacyGroup: CategoryGroup = {
  id: 'group-hidden',
  user_id: 'user-1',
  name: 'Legacy Group',
  icon: 'archive',
  color: '#667788',
  position: 2,
  is_system: true,
  is_hidden: true,
  categories: [],
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(rulesApi.providerCategories).mockResolvedValue([])
})

describe('RuleDialog category and category_group conditions (#926)', () => {
  it('supports selecting category_id condition with equals/not_equals and submits it', async () => {
    const onSave = vi.fn<(data: Partial<Rule>) => void>()
    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        categories={[rentCategory, groceriesCategory]}
        categoryGroups={[housingGroup, foodGroup]}
        accounts={[]}
        payees={[]}
        onSave={onSave}
        loading={false}
        initialData={{
          name: 'Tag rent',
          conditions: [{ field: 'description', op: 'contains', value: '' }],
          actions: [{ op: 'append_notes', value: '#fixed' }],
        }}
      />,
    )

    const dialog = await screen.findByRole('dialog')
    const selects = Array.from(dialog.querySelectorAll('select'))
    const fieldSelect = selects[0]
    const opSelect = selects[1]

    await user.selectOptions(fieldSelect, 'category_id')

    expect(Array.from(opSelect.options).map((o) => o.value)).toEqual(['equals', 'not_equals'])

    await user.click(within(dialog).getByRole('button', { name: t('rules.selectCategory') }))
    await user.click(await screen.findByText('Rent'))

    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(onSave.mock.calls[0][0]).toMatchObject({
      name: 'Tag rent',
      conditions: [{ field: 'category_id', op: 'equals', value: 'cat-rent' }],
    })
  })

  it('supports selecting category_group_id condition with not_equals and submits it', async () => {
    const onSave = vi.fn<(data: Partial<Rule>) => void>()
    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        categories={[rentCategory, groceriesCategory]}
        categoryGroups={[housingGroup, foodGroup]}
        currentCategoryGroups={[housingGroup, foodGroup, hiddenLegacyGroup]}
        accounts={[]}
        payees={[]}
        onSave={onSave}
        loading={false}
        initialData={{
          name: 'Non-housing tag',
          conditions: [{ field: 'description', op: 'contains', value: '' }],
          actions: [{ op: 'append_notes', value: '#variable' }],
        }}
      />,
    )

    const dialog = await screen.findByRole('dialog')
    const fieldSelect = dialog.querySelectorAll('select')[0]
    await user.selectOptions(fieldSelect, 'category_group_id')

    const updatedSelects = Array.from(dialog.querySelectorAll('select'))
    const opSelect = updatedSelects[1]
    const groupSelect = updatedSelects[2]

    expect(Array.from(opSelect.options).map((o) => o.value)).toEqual(['equals', 'not_equals'])
    expect(Array.from(groupSelect.options).map((o) => o.textContent)).toEqual([
      t('rules.selectCategoryGroup'),
      'Housing',
      'Food',
    ])

    await user.selectOptions(opSelect, 'not_equals')
    await user.selectOptions(groupSelect, 'group-housing')

    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(onSave.mock.calls[0][0]).toMatchObject({
      name: 'Non-housing tag',
      conditions: [{ field: 'category_group_id', op: 'not_equals', value: 'group-housing' }],
    })
  })

  it('displays hidden category names via currentCategories and supports nested groups', async () => {
    const existingRule: Rule = {
      id: 'rule-1',
      user_id: 'user-1',
      name: 'Nested category rule',
      conditions_op: 'and',
      conditions: [
        { field: 'category_id', op: 'equals', value: 'cat-hidden' },
        {
          op: 'or',
          conditions: [
            { field: 'category_group_id', op: 'equals', value: 'group-food' },
            { field: 'description', op: 'contains', value: 'market' },
          ],
        },
      ],
      actions: [{ op: 'append_notes', value: '#check' }],
      priority: 0,
      is_active: true,
    }

    renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={existingRule}
        categories={[rentCategory, groceriesCategory]}
        categoryGroups={[housingGroup, foodGroup]}
        currentCategories={[rentCategory, groceriesCategory, hiddenLegacyCategory]}
        accounts={[]}
        payees={[]}
        onSave={vi.fn()}
        loading={false}
      />,
    )

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('button', { name: /Legacy Housing/ })).toBeInTheDocument()
    const groupSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectCategoryGroup'),
    ) as HTMLSelectElement
    expect(groupSelect.value).toBe('group-food')
  })

  it('displays and preserves a hidden category group via currentCategoryGroups when editing', async () => {
    const onSave = vi.fn<(data: Partial<Rule>) => void>()
    const existingRule: Rule = {
      id: 'rule-hidden-group',
      user_id: 'user-1',
      name: 'Legacy group rule',
      conditions_op: 'and',
      conditions: [
        { field: 'category_group_id', op: 'equals', value: 'group-hidden' },
      ],
      actions: [{ op: 'append_notes', value: '#legacy' }],
      priority: 0,
      is_active: true,
    }

    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={existingRule}
        categories={[rentCategory, groceriesCategory]}
        categoryGroups={[housingGroup, foodGroup]}
        currentCategories={[rentCategory, groceriesCategory, hiddenLegacyCategory]}
        currentCategoryGroups={[housingGroup, foodGroup, hiddenLegacyGroup]}
        accounts={[]}
        payees={[]}
        onSave={onSave}
        loading={false}
      />,
    )

    const dialog = await screen.findByRole('dialog')
    const groupSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectCategoryGroup'),
    ) as HTMLSelectElement

    expect(groupSelect.value).toBe('group-hidden')
    expect(Array.from(groupSelect.options).map((o) => o.textContent)).toEqual([
      t('rules.selectCategoryGroup'),
      'Legacy Group',
      'Housing',
      'Food',
    ])

    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(onSave.mock.calls[0][0]).toMatchObject({
      name: 'Legacy group rule',
      conditions: [{ field: 'category_group_id', op: 'equals', value: 'group-hidden' }],
    })
  })

  it('keeps assigned payees filtered out (#2062) alongside category and category group conditions', async () => {
    const makePayee = (id: string, name: string, transaction_count: number): Payee => ({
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
      transaction_count,
    })
    const payees: Payee[] = [
      makePayee('payee-used', 'Netflix', 2),
      makePayee('payee-free', 'Spotify', 1),
    ]
    const otherRule: Rule = {
      id: 'rule-other',
      user_id: 'user-1',
      name: 'Existing Netflix rule',
      conditions_op: 'and',
      conditions: [{ field: 'payee_id', op: 'equals', value: 'payee-used' }],
      actions: [{ op: 'set_category', value: 'cat-rent' }],
      priority: 0,
      is_active: true,
    }

    renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        existingRules={[otherRule]}
        categories={[rentCategory, groceriesCategory]}
        categoryGroups={[housingGroup, foodGroup]}
        accounts={[]}
        payees={payees}
        initialData={{
          name: 'Combined rule',
          conditions: [
            { field: 'category_group_id', op: 'equals', value: 'group-food' },
            { field: 'payee_id', op: 'equals', value: '' },
          ],
          actions: [{ op: 'append_notes', value: '#combined' }],
        }}
        onSave={vi.fn()}
        loading={false}
      />,
    )

    const dialog = await screen.findByRole('dialog')
    const payeeSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectPayee'),
    ) as HTMLSelectElement
    const groupSelect = Array.from(dialog.querySelectorAll('select')).find(
      (s) => s.options[0]?.textContent === t('rules.selectCategoryGroup'),
    ) as HTMLSelectElement

    expect(groupSelect.value).toBe('group-food')
    expect(Array.from(payeeSelect.options).map((o) => o.textContent)).toEqual([
      t('rules.selectPayee'),
      'Spotify',
    ])
    expect(within(dialog).getByText(t('rules.assignedPayeesHiddenHint'))).toBeInTheDocument()
  })
})
