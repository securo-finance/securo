import { describe, expect, it } from 'vitest'

import type { Payee, Rule, RuleAction } from '../types'

import {
  assignedConditionPayeeIds,
  availableConditionPayees,
  isInvalidDescriptionAction,
  parseRulePriority,
  previewableActions,
} from './rule-form-utils'

describe('isInvalidDescriptionAction', () => {
  it('validates each description action independently', () => {
    expect(isInvalidDescriptionAction({ op: 'set_description', value: '' })).toBe(true)
    expect(isInvalidDescriptionAction({ op: 'set_description', value: '   ' })).toBe(true)
    expect(isInvalidDescriptionAction({ op: 'set_description', value: 'iFood' })).toBe(false)
    expect(isInvalidDescriptionAction({ op: 'set_description', value: 'x'.repeat(501) })).toBe(true)
    expect(isInvalidDescriptionAction({ op: 'append_notes', value: '' })).toBe(false)
  })
})

describe('previewableActions', () => {
  it('drops the half-filled rows a draft carries while it is being written', () => {
    expect(previewableActions([
      { op: 'set_category', value: '' },
      { op: 'set_payee', value: '   ' },
      { op: 'set_description', value: 'x'.repeat(501) },
    ])).toEqual([])
  })

  it('keeps completed actions, and the ones that take no value', () => {
    const actions: RuleAction[] = [
      { op: 'set_category', value: 'cat-1' },
      { op: 'ignore', value: '' },
      { op: 'hide_from_dashboard', value: '' },
      { op: 'set_category', value: '' },
    ]
    expect(previewableActions(actions)).toEqual([actions[0], actions[1], actions[2]])
  })
})

describe('parseRulePriority', () => {
  it('uses zero for a temporarily blank priority', () => {
    expect(parseRulePriority('')).toBe(0)
    expect(parseRulePriority('   ')).toBe(0)
  })

  it('returns finite numeric priority values', () => {
    expect(parseRulePriority('0')).toBe(0)
    expect(parseRulePriority('1')).toBe(1)
    expect(parseRulePriority('-2')).toBe(-2)
    expect(parseRulePriority('not-a-number')).toBe(0)
  })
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

const makeRule = (overrides: Partial<Rule> & Pick<Rule, 'id'>): Rule => ({
  user_id: 'user-1',
  name: `Rule ${overrides.id}`,
  conditions_op: 'and',
  conditions: [],
  actions: [{ op: 'set_category', value: 'cat-1' }],
  priority: 0,
  is_active: true,
  ...overrides,
})

describe('assignedConditionPayeeIds', () => {
  it('collects payee_id values from top-level and grouped conditions across other rules', () => {
    const existing = [
      makeRule({
        id: 'r-1',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-1' }],
      }),
      makeRule({
        id: 'r-2',
        conditions: [
          {
            op: 'or',
            conditions: [
              { field: 'payee_id', op: 'equals', value: 'p-2' },
              { field: 'description', op: 'contains', value: 'foo' },
            ],
          },
        ],
      }),
      makeRule({
        id: 'r-blank',
        conditions: [{ field: 'payee_id', op: 'equals', value: '   ' }],
      }),
    ]

    expect(assignedConditionPayeeIds(existing, null)).toEqual(new Set(['p-1', 'p-2']))
  })

  it('ignores set_payee actions and only counts payee_id conditions', () => {
    const existing = [
      makeRule({
        id: 'r-action-only',
        conditions: [{ field: 'description', op: 'contains', value: 'uber' }],
        actions: [{ op: 'set_payee', value: 'p-action' }],
      }),
      makeRule({
        id: 'r-condition',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-cond' }],
        actions: [{ op: 'set_payee', value: 'p-action-2' }],
      }),
    ]

    expect(assignedConditionPayeeIds(existing, null)).toEqual(new Set(['p-cond']))
  })

  it('excludes the rule being edited and preserves its own condition payees even if shared', () => {
    const editing = makeRule({
      id: 'r-edit',
      conditions: [
        { field: 'payee_id', op: 'equals', value: 'p-own' },
        { field: 'payee_id', op: 'equals', value: 'p-shared' },
      ],
    })
    const other = makeRule({
      id: 'r-other',
      conditions: [
        { field: 'payee_id', op: 'equals', value: 'p-other' },
        { field: 'payee_id', op: 'equals', value: 'p-shared' },
      ],
    })

    expect(assignedConditionPayeeIds([editing, other], editing)).toEqual(new Set(['p-other']))
  })

  it('does not count a not_equals payee condition as assigned', () => {
    const existing = [
      makeRule({
        id: 'r-not',
        conditions: [
          { field: 'payee_id', op: 'not_equals', value: 'p-excluded' },
          { field: 'description', op: 'contains', value: 'qa' },
        ],
      }),
      makeRule({
        id: 'r-grouped-not',
        conditions: [
          { op: 'or', conditions: [{ field: 'payee_id', op: 'not_equals', value: 'p-grouped' }] },
        ],
      }),
      makeRule({
        id: 'r-is',
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-assigned' }],
      }),
    ]

    expect(assignedConditionPayeeIds(existing, null)).toEqual(new Set(['p-assigned']))
  })

  it('keeps counting an inactive rule payee as assigned', () => {
    const existing = [
      makeRule({
        id: 'r-off',
        is_active: false,
        conditions: [{ field: 'payee_id', op: 'equals', value: 'p-off' }],
      }),
    ]

    expect(assignedConditionPayeeIds(existing, null)).toEqual(new Set(['p-off']))
  })
})

describe('availableConditionPayees', () => {
  const payees = [
    makePayee('p-1', 'Acme'),
    makePayee('p-2', 'Beta'),
    makePayee('p-3', 'Gamma'),
  ]

  it('omits assigned payees while keeping unassigned ones in order', () => {
    expect(availableConditionPayees(payees, new Set(['p-1', 'p-3']), '')).toEqual([payees[1]])
  })

  it('always keeps the row current value selectable even if assigned elsewhere', () => {
    expect(availableConditionPayees(payees, new Set(['p-1', 'p-3']), 'p-1')).toEqual([
      payees[0],
      payees[1],
    ])
  })

  it('returns an empty list when every payee is already assigned and nothing is selected', () => {
    expect(availableConditionPayees(payees, new Set(['p-1', 'p-2', 'p-3']), '')).toEqual([])
  })
})
