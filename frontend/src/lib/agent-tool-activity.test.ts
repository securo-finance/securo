import { describe, expect, it } from 'vitest'
import { toolActivity } from './agent-tool-activity'

describe('toolActivity', () => {
  it.each([
    ['securo__list_accounts', 'accounts'],
    ['list_accounts', 'accounts'],
    ['securo__get_account_summary', 'accounts'],
    ['securo__list_transactions', 'transactions'],
    ['securo__list_asset_transactions', 'assets'],
    ['securo__list_recurring_transactions', 'recurring'],
    ['securo__get_recurring_subscriptions', 'recurring'],
    ['securo__list_transfer_candidates', 'transfers'],
    ['securo__get_budget_vs_actual', 'budgets'],
    ['securo__list_group_settlements', 'groups'],
    ['securo__get_cash_flow', 'reports'],
    ['securo__get_net_worth', 'reports'],
    ['securo__aggregate', 'reports'],
    ['securo__search_all', 'search'],
    ['securo__search_knowledge_base', 'knowledge'],
    ['securo__propose_create_rule', 'proposal'],
    ['securo__preview_rule', 'rules'],
  ])('%s reads as %s', (name, activity) => {
    expect(toolActivity(name)).toBe(activity)
  })

  it('never reads meaning into another server\'s tools', () => {
    expect(toolActivity('github__list_accounts')).toBe('other')
  })

  it('falls back to the generic activity for an unknown tool', () => {
    expect(toolActivity('securo__something_new')).toBe('other')
  })
})
