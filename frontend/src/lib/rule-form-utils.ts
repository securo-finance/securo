import { flattenConditions } from './rule-conditions'
import type { AssetLinkAction, GroupShareAction, Payee, Rule, RuleAction, RuleConditionNode } from '../types'

// Only `equals` ties a payee to a rule. `not_equals X` matches everyone but X,
// so it claims nobody and must not hide X from other rules (#1761).
function conditionPayeeIds(nodes: RuleConditionNode[] | undefined): Set<string> {
  const ids = new Set<string>()
  for (const cond of flattenConditions(nodes ?? [])) {
    if (cond.field !== 'payee_id' || cond.op !== 'equals') continue
    const id = String(cond.value ?? '').trim()
    if (id) ids.add(id)
  }
  return ids
}

/**
 * Payee IDs already referenced in a `payee_id … equals` condition by any other
 * rule in the workspace. Actions (`set_payee`) and `not_equals` conditions are
 * not counted. Inactive rules still count: the rule keeps targeting that payee
 * and would overlap the new one as soon as it is switched back on, and "Show
 * all" lists the payee anyway. Payees referenced by the rule currently being
 * edited are kept out of the excluded set so they remain selectable while
 * editing that rule.
 */
export function assignedConditionPayeeIds(
  existingRules: Pick<Rule, 'id' | 'conditions'>[],
  editingRule: Pick<Rule, 'id' | 'conditions'> | null | undefined,
): Set<string> {
  const assigned = new Set<string>()
  for (const rule of existingRules) {
    if (editingRule && rule.id === editingRule.id) continue
    for (const id of conditionPayeeIds(rule.conditions)) {
      assigned.add(id)
    }
  }
  if (editingRule) {
    for (const id of conditionPayeeIds(editingRule.conditions)) {
      assigned.delete(id)
    }
  }
  return assigned
}

/**
 * Filter payees for a `payee_id` condition dropdown, omitting payees already
 * assigned to another rule while keeping the row's currently selected value.
 */
export function availableConditionPayees(
  payees: Payee[],
  assignedIds: ReadonlySet<string>,
  currentValue: string,
): Payee[] {
  const selected = currentValue.trim()
  return payees.filter((p) => !assignedIds.has(p.id) || p.id === selected)
}

export function isInvalidDescriptionAction(action: RuleAction): boolean {
  if (action.op !== 'set_description') return false
  const value = String(action.value ?? '').trim()
  return value === '' || value.length > 500
}

export function groupShareValue(action: RuleAction): GroupShareAction | null {
  return action.op === 'add_to_group' && typeof action.value === 'object' && 'group_id' in action.value
    ? action.value
    : null
}

export function assetLinkValue(action: RuleAction): AssetLinkAction | null {
  return action.op === 'link_to_asset' && typeof action.value === 'object' && 'income_type' in action.value
    ? action.value
    : null
}

export const NEW_ASSET_LINK: AssetLinkAction = { asset_id: '', income_type: 'dividend', cash_basis: 'net' }

/** A link with no holding chosen yet, or a rate the field could not read. */
export function isInvalidAssetLink(value: AssetLinkAction | null): boolean {
  return !value?.asset_id || Number.isNaN(Number(value.withholding_rate ?? 0))
}

/** A `link_to_asset` action with no holding chosen yet, or a rate the field
 * could not read. */
export function isInvalidAssetLinkAction(action: RuleAction): boolean {
  return action.op === 'link_to_asset' && isInvalidAssetLink(assetLinkValue(action))
}

/** An `add_to_group` action with no group yet, or percentages that miss 100. */
export function isInvalidGroupShareAction(action: RuleAction): boolean {
  if (action.op !== 'add_to_group') return false
  const value = groupShareValue(action)
  if (!value || !value.group_id) return true
  if (value.share_type !== 'percent') return false
  const sum = value.member_splits.reduce((total, s) => total + Number(s.share_pct ?? 0), 0)
  return Math.abs(sum - 100) >= 0.005
}

/** The actions a draft is complete enough to preview.
 *
 * The editor holds an action row from the moment it is added, so a draft in
 * progress routinely carries `set_category` with nothing picked yet. That is a
 * rule still being written, not a broken one — the engine already treats it as
 * a no-op — and the preview should keep answering the question about the
 * conditions instead of failing the backend's action validation. Actions the
 * form itself flags are dropped for the same reason: the inline error already
 * says what is wrong. `ignore` and `hide_from_dashboard` carry no value at all.
 */
export function previewableActions(actions: RuleAction[]): RuleAction[] {
  return actions.filter((action) => {
    if (action.op === 'ignore' || action.op === 'hide_from_dashboard') return true
    if (
      isInvalidDescriptionAction(action) ||
      isInvalidGroupShareAction(action) ||
      isInvalidAssetLinkAction(action)
    ) return false
    return String(action.value ?? '').trim() !== ''
  })
}

export function parseRulePriority(value: string): number {
  if (value.trim() === '') return 0
  const priority = Number(value)
  return Number.isFinite(priority) ? priority : 0
}
