// "Not a subscription" is kept in this browser, per workspace: a hint about
// what to show, not data, so it needs no table and no migration.
export const storageKey = (workspaceId: string | null | undefined) =>
  `securo.cardRecurring.hidden.${workspaceId ?? 'none'}`

export function readHidden(key: string): Set<string> {
  try {
    return new Set(JSON.parse(localStorage.getItem(key) ?? '[]') as string[])
  } catch {
    return new Set()
  }
}
