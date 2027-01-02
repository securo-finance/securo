import { flattenConditions } from './rule-conditions'
import type { Category, CategoryGroup, Rule } from '../types'

export function normalizeRuleMatchValue(value: string | number): string {
  return String(value ?? '')
    .trim()
    .toUpperCase()
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
}

/** The text a rule is searchable by: its name, the values it matches on
 * (resolving category and category-group condition ids to their displayed
 * names), and the categories it assigns — so typing "uber" or "housing" finds
 * the rule whose condition matches on it, not just one named after it.
 * Normalized the same way as {@link normalizeRuleMatchValue}, so the query
 * can be compared against it case- and accent-insensitively. */
export function ruleSearchText(
  rule: Rule,
  categories: Category[],
  categoryGroups: CategoryGroup[] = [],
): string {
  const categoryNames = rule.actions
    .filter(a => a.op === 'set_category')
    .map(a => categories.find(c => c.id === a.value)?.name ?? '')
  const conditionValues = flattenConditions(rule.conditions).map(c => {
    if (c.field === 'category_id') {
      return categories.find(cat => cat.id === c.value)?.name ?? String(c.value ?? '')
    }
    if (c.field === 'category_group_id') {
      return categoryGroups.find(g => g.id === c.value)?.name ?? String(c.value ?? '')
    }
    return String(c.value ?? '')
  })
  return [
    rule.name,
    ...conditionValues,
    ...categoryNames,
  ].map(normalizeRuleMatchValue).join(' ')
}
