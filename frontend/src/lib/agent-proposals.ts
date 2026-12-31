import type { PayeeTaxId } from '@/types'

/** Every proposal kind the chat has a card for. A kind a backend tool returns
 *  and this list lacks shows no card, so `test_proposal_kinds_frontend.py`
 *  compares the two. */
export const PROPOSAL_KINDS = [
  'categorize',
  'create_category',
  'create_budget',
  'create_manual_account',
  'create_payee_rule',
  'create_rule',
  'update_rule',
  'delete_rule',
  'create_transaction',
  'create_recurring_transaction',
  'update_recurring_transaction',
  'cancel_recurring_transaction',
  'create_goal',
  'link_transfer',
  'unlink_transfer',
  'update_goal',
  'update_budget',
  'update_manual_account',
  'delete_budget',
  'update_transaction',
  'update_transaction_notes',
  'create_payee',
  'update_payee',
  'merge_payees',
  'create_category_group',
  'create_asset',
  'update_asset',
  'archive_assets',
  'asset_purchase_backfill',
  'create_routine',
  'update_routine',
  'delete_routine',
  'run_routine',
] as const

export type ProposalKind = (typeof PROPOSAL_KINDS)[number]

/** One leg of a transfer pair, as the transfer tools preview it. */
export interface TransferLeg {
  id: string
  description?: string | null
  date?: string | null
  amount?: number | null
  currency?: string | null
  type?: string | null
  account_name?: string | null
}

export interface ProposalData {
  kind?: ProposalKind
  proposed?: Record<string, unknown>
  target?: Record<string, unknown>
  changes?: Record<string, unknown>
  change_labels?: Record<string, { before?: string | null; after?: string | null }>
  affected?: {
    id: string
    description?: string
    name?: string
    type?: string
    amount?: number
    current_value?: number | null
    currency?: string
    is_archived?: boolean
  }[]
  affected_count?: number
  asset_ids?: string[]
  missing_ids?: string[]
  is_archived?: boolean
  regenerate_growth?: boolean
  /** Asset create: result against the purchase price, in the asset's currency. */
  implied_gain_loss?: { amount: number; currency: string; basis: string }
  /** Asset backfill: the person allowed writing to a provider-synced holding. */
  force?: boolean
  /** Asset backfill from lots: sent as is, so the server decides again on Apply. */
  lot_backfill?: {
    lots: { date: string; amount: number }[]
    overwrite_purchase_fields: boolean
    replace_valuations: boolean
  }
  skipped_values?: { date: string; amount: number; existing: number }[]
  removed_values?: { date: string; amount: number; source: string }[]
  result?: { purchase_price: number | null; current_value: number | null }
  /** Asset update: what the valued day holds now. */
  replaced_values?: number[]
  value_entries?: { date: string; amount: number }[]
  values?: { date: string; amount: number }[]
  target_category?: { id: string; name: string }
  name_collision?: { id: string; name: string }
  mode?: 'deactivate' | 'delete'
  apply_endpoint?: string
  transaction_ids?: string[]
  transfer_pair_id?: string
  legs?: TransferLeg[]
  /** The display currency of the row's owner: `target` and `derived` are converted
   * to it. What `changes` sends is in the editor's, and the save converts it. */
  primary_currency?: string | null
  /** The conversion the save will store; "auto" when only the save can tell. */
  derived?: {
    amount_primary?: number | 'auto' | null
    fx_rate_used?: number | 'auto' | null
    estimated?: boolean
    note?: string
  }
  /** The fields of a transfer edit that also change its other side. */
  transfer_pair?: { id: string; cascades: string[] }
  sources?: { id: string; name: string }[]
  transactions_to_reassign?: number
  documents_deleted?: PayeeTaxId[]
  error?: string
}

/** Heuristic: a tool result is a proposal if its data has a known kind. */
export function isProposalData(data: unknown): data is ProposalData {
  if (!data || typeof data !== 'object') return false
  const k = (data as { kind?: unknown }).kind
  // Edits saved in a chat before the preview followed the save could show
  // something else than Apply stores, so they stay a plain tool call.
  if (k === 'update_transaction' && !('primary_currency' in data)) return false
  return (PROPOSAL_KINDS as readonly unknown[]).includes(k)
}

/** Treat the data as a proposal even when only `error` is present, since
 * a proposal that failed validation should still render a small error card
 * instead of a generic tool-debug chip. */
export function isProposalToolName(name: string): boolean {
  return name.includes('propose_')
}
