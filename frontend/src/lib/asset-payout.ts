import type { Transaction } from '@/types'

/** Rows that are bookkeeping, not money received: an opening balance, a
 *  group settlement, a mortgage principal entry. Mirrors
 *  backend/app/services/bookkeeping_sources.py. */
const BOOKKEEPING_SOURCES = new Set(['opening_balance', 'settlement', 'mortgage_principal'])

type PayoutCandidate = Pick<
  Transaction,
  'type' | 'amount' | 'transfer_pair_id' | 'is_shared' | 'is_ignored' | 'source' | 'reimbursement_role'
>

/**
 * Whether a credit can be linked to a holding as its payout, by the rules the
 * server applies (asset_income_service.link_block_reason): a credit that is
 * not a transfer leg, not shared from another workspace, not ignored, not a
 * bookkeeping row and not part of a reimbursement. A credit in an ignored
 * category is refused by the server only, which knows the category's flag.
 */
export function canLinkAsPayout(tx: PayoutCandidate): boolean {
  return (
    tx.type === 'credit'
    && Number(tx.amount) !== 0
    && !tx.transfer_pair_id
    && !tx.is_shared
    && !tx.is_ignored
    && !BOOKKEEPING_SOURCES.has(tx.source)
    && !tx.reimbursement_role
  )
}

/** Whether linking several credits at once would link this one: it can be
 * linked, and no holding has it yet. */
export function isUnlinkedPayout(tx: PayoutCandidate & Pick<Transaction, 'asset_links'>): boolean {
  return canLinkAsPayout(tx) && !tx.asset_links?.length
}
