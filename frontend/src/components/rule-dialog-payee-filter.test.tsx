import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { RuleDialog, type RuleDialogInitialData } from '@/components/rule-dialog'
import { rules as rulesApi } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Payee, Rule } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    rules: { ...actual.rules, list: vi.fn(), providerCategories: vi.fn() },
  }
})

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
  makePayee('p-netflix', 'Netflix'),
  makePayee('p-spotify', 'Spotify'),
  makePayee('p-uber', 'Uber'),
  makePayee('p-apple', 'Apple'),
]

const makeRule = (overrides: Partial<Rule> & Pick<Rule, 'id'>): Rule => ({
  user_id: 'user-1',
  name: `Rule ${overrides.id}`,
  conditions_op: 'and',
  conditions: [],
  actions: [{ op: 'set_category', value: '' }],
  priority: 0,
  is_active: true,
  ...overrides,
})

function optionLabels(select: HTMLSelectElement): string[] {
  return Array.from(select.options).map((o) => o.textContent ?? '')
}

function getPayeeSelects(dialog: HTMLElement): HTMLSelectElement[] {
  return Array.from(dialog.querySelectorAll('select')).filter(
    (s) => s.options[0]?.textContent === t('rules.selectPayee'),
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(rulesApi.list).mockResolvedValue([])
  vi.mocked(rulesApi.providerCategories).mockResolvedValue([])
})

describe('RuleDialog payee condition filtering (#1761)', () => {
  function renderDialog({
    rule = null,
    existingRules,
    payeeList = payees,
    initialData,
  }: {
    rule?: Rule | null
    existingRules?: Rule[]
    payeeList?: Payee[]
    initialData?: RuleDialogInitialData
  }) {
    return renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={rule}
        existingRules={existingRules}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={payeeList}
        onSave={vi.fn()}
        loading={false}
        initialData={initialData}
      />,
    )
  }

  it('hides payees used in other rules payee_id conditions (including nested groups) while keeping set_payee-only payees available', async () => {
    const existingRules: Rule[] = [
      makeRule({
        id: 'rule-netflix',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-netflix' }],
      }),
      makeRule({
        id: 'rule-grouped-spotify',
        conditions: [
          {
            op: 'or',
            conditions: [
              { field: 'payee_id', op: 'equals', value: 'p-spotify' },
              { field: 'description', op: 'contains', value: 'spotify' },
            ],
          },
        ],
      }),
      makeRule({
        id: 'rule-set-payee-only',
        conditions: [{ field: 'description', op: 'contains', value: 'uber' }],
        actions: [{ op: 'set_payee', value: 'p-uber' }],
      }),
    ]

    renderDialog({
      existingRules,
      initialData: {
        conditions: [{ field: 'payee_id', op: 'equals', value: '' }],
        actions: [{ op: 'set_payee', value: '' }],
      },
    })

    const dialog = await screen.findByRole('dialog')
    const [conditionSelect, actionSelect] = getPayeeSelects(dialog)

    // Condition dropdown omits Netflix and Spotify, keeps Uber (only in set_payee) and Apple.
    expect(optionLabels(conditionSelect)).toEqual([t('rules.selectPayee'), 'Uber', 'Apple'])
    // set_payee action dropdown remains completely unfiltered.
    expect(optionLabels(actionSelect)).toEqual([
      t('rules.selectPayee'),
      'Netflix',
      'Spotify',
      'Uber',
      'Apple',
    ])
    expect(within(dialog).getByText(t('rules.assignedPayeesHiddenHint'))).toBeInTheDocument()
  })

  it('keeps the edited rule own assigned payee visible while hiding payees from other rules', async () => {
    const editingRule = makeRule({
      id: 'rule-netflix',
      conditions: [{ field: 'payee_id', op: 'equals', value: 'p-netflix' }],
      actions: [{ op: 'set_category', value: '' }],
    })
    const otherRule = makeRule({
      id: 'rule-spotify',
      conditions: [{ field: 'payee_id', op: 'equals', value: 'p-spotify' }],
    })

    const { user } = renderDialog({
      rule: editingRule,
      existingRules: [editingRule, otherRule],
    })

    const dialog = await screen.findByRole('dialog')
    const [conditionSelect] = getPayeeSelects(dialog)

    expect(conditionSelect.value).toBe('p-netflix')
    expect(optionLabels(conditionSelect)).toEqual([
      t('rules.selectPayee'),
      'Netflix',
      'Uber',
      'Apple',
    ])

    // Switching temporarily to another payee still allows switching back to Netflix.
    await user.selectOptions(conditionSelect, 'p-apple')
    expect(optionLabels(conditionSelect)).toContain('Netflix')
    await user.selectOptions(conditionSelect, 'p-netflix')
    expect(conditionSelect.value).toBe('p-netflix')
  })

  it('handles all payees already assigned cleanly and lets the user toggle Show all / Hide assigned', async () => {
    const existingRules: Rule[] = payees.map((p, idx) =>
      makeRule({
        id: `rule-${idx}`,
        conditions: [{ field: 'payee_id', op: 'equals', value: p.id }],
      }),
    )

    const { user } = renderDialog({
      existingRules,
      initialData: {
        conditions: [{ field: 'payee_id', op: 'equals', value: '' }],
        actions: [{ op: 'set_category', value: '' }],
      },
    })

    const dialog = await screen.findByRole('dialog')
    const [conditionSelect] = getPayeeSelects(dialog)

    expect(optionLabels(conditionSelect)).toEqual([t('rules.selectPayee')])
    expect(within(dialog).getByText(t('rules.allPayeesAssignedHint'))).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: t('rules.showAllPayees') }))

    expect(optionLabels(conditionSelect)).toEqual([
      t('rules.selectPayee'),
      'Netflix',
      'Spotify',
      'Uber',
      'Apple',
    ])
    expect(within(dialog).getByText(t('rules.showingAllPayeesHint'))).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: t('rules.hideAssignedPayees') }))

    expect(optionLabels(conditionSelect)).toEqual([t('rules.selectPayee')])
    expect(within(dialog).getByText(t('rules.allPayeesAssignedHint'))).toBeInTheDocument()
  })

  it('keeps a prefilled initialData payee visible and selected even if assigned to another rule', async () => {
    const existingRules: Rule[] = [
      makeRule({
        id: 'rule-netflix',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-netflix' }],
      }),
      makeRule({
        id: 'rule-spotify',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-spotify' }],
      }),
    ]

    renderDialog({
      existingRules,
      initialData: {
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-netflix' }],
        actions: [{ op: 'set_category', value: '' }],
      },
    })

    const dialog = await screen.findByRole('dialog')
    const [conditionSelect] = getPayeeSelects(dialog)

    expect(conditionSelect.value).toBe('p-netflix')
    expect(optionLabels(conditionSelect)).toEqual([
      t('rules.selectPayee'),
      'Netflix',
      'Uber',
      'Apple',
    ])
  })

  it('filters payee_id conditions inside nested groups and immediately includes a newly created payee', async () => {
    const existingRules: Rule[] = [
      makeRule({
        id: 'rule-netflix',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-netflix' }],
      }),
    ]

    const { rerender } = renderDialog({
      existingRules,
      initialData: {
        conditions: [
          {
            op: 'or',
            conditions: [
              { field: 'payee_id', op: 'equals', value: '' },
              { field: 'description', op: 'contains', value: 'test' },
            ],
          },
        ],
        actions: [{ op: 'set_category', value: '' }],
      },
    })

    const dialog = await screen.findByRole('dialog')
    const [groupSelect] = getPayeeSelects(dialog)
    expect(optionLabels(groupSelect)).toEqual([t('rules.selectPayee'), 'Spotify', 'Uber', 'Apple'])

    const newPayee = makePayee('p-new', 'New Vendor')
    rerender(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        existingRules={existingRules}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={[...payees, newPayee]}
        onSave={vi.fn()}
        loading={false}
        initialData={{
          conditions: [
            {
              op: 'or',
              conditions: [
                { field: 'payee_id', op: 'equals', value: '' },
                { field: 'description', op: 'contains', value: 'test' },
              ],
            },
          ],
          actions: [{ op: 'set_category', value: '' }],
        }}
      />,
    )

    expect(optionLabels(groupSelect)).toContain('New Vendor')
    expect(optionLabels(groupSelect)).not.toContain('Netflix')
  })

  it('loads workspace rules lazily when existingRules is omitted (e.g. Transactions / Dashboard hosts)', async () => {
    vi.mocked(rulesApi.list).mockResolvedValue([
      makeRule({
        id: 'rule-netflix',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-netflix' }],
      }),
    ])

    renderDialog({
      existingRules: undefined,
      initialData: {
        conditions: [{ field: 'payee_id', op: 'equals', value: '' }],
        actions: [{ op: 'set_category', value: '' }],
      },
    })

    const dialog = await screen.findByRole('dialog')
    await waitFor(() => {
      const [conditionSelect] = getPayeeSelects(dialog)
      expect(optionLabels(conditionSelect)).toEqual([
        t('rules.selectPayee'),
        'Spotify',
        'Uber',
        'Apple',
      ])
    })
    expect(rulesApi.list).toHaveBeenCalledTimes(1)
  })
})
