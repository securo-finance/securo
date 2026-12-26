type CategoryReference = {
  id: string
  name: string
}

type RuleReference = {
  actions: Array<{ op: string; value: unknown }>
}

export function findCategoryReference<T extends CategoryReference>(
  categories: readonly T[],
  categoryId: string,
): T | undefined {
  return categories.find((category) => category.id === categoryId)
}

export function getRuleCategoryId(rule: RuleReference): string | null {
  const value = rule.actions.find((action) => action.op === 'set_category' && action.value)?.value
  return typeof value === 'string' ? value : null
}

export function getRuleCategoryName<T extends CategoryReference>(
  rule: RuleReference,
  categories: readonly T[],
): string | null {
  const categoryId = getRuleCategoryId(rule)
  if (!categoryId) return null
  return findCategoryReference(categories, categoryId)?.name ?? null
}
