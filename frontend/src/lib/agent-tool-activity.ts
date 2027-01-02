/**
 * What the chat's status line says while a tool runs. Tool names are wire
 * names (`securo__list_accounts`), so they map to a few translated
 * activities instead of being shown as they are. Tools from other MCP
 * servers, whose names say nothing we can trust, get the generic one.
 */
export type ToolActivity =
  | 'accounts'
  | 'transactions'
  | 'budgets'
  | 'categories'
  | 'goals'
  | 'payees'
  | 'rules'
  | 'recurring'
  | 'assets'
  | 'groups'
  | 'reports'
  | 'transfers'
  | 'search'
  | 'knowledge'
  | 'proposal'
  | 'other'

const SECURO_SERVER = 'securo'

// Checked in order: the first word found in the tool's name wins, so the
// more specific ones come first (`list_asset_transactions` is about assets).
const BY_WORD: [string, ToolActivity][] = [
  ['knowledge', 'knowledge'],
  ['search', 'search'],
  ['transfer', 'transfers'],
  ['recurring', 'recurring'],
  ['subscription', 'recurring'],
  ['asset', 'assets'],
  ['budget', 'budgets'],
  ['goal', 'goals'],
  ['payee', 'payees'],
  ['rule', 'rules'],
  ['categor', 'categories'],
  ['group', 'groups'],
  ['account', 'accounts'],
  ['transaction', 'transactions'],
  ['aggregate', 'reports'],
  ['cash_flow', 'reports'],
  ['cashflow', 'reports'],
  ['income', 'reports'],
  ['net_worth', 'reports'],
  ['dashboard', 'reports'],
]

export function toolActivity(wireName: string): ToolActivity {
  const sep = wireName.indexOf('__')
  if (sep !== -1 && wireName.slice(0, sep) !== SECURO_SERVER) return 'other'
  const name = sep === -1 ? wireName : wireName.slice(sep + 2)
  // A proposal only previews a change, whatever it is about.
  if (name.startsWith('propose_')) return 'proposal'
  return BY_WORD.find(([word]) => name.includes(word))?.[1] ?? 'other'
}
