import { describe, expect, it } from 'vitest'

import { canLinkAsPayout, isUnlinkedPayout } from './asset-payout'

const credit = {
  type: 'credit' as const,
  amount: 55,
  transfer_pair_id: null,
  is_shared: false,
  is_ignored: false,
  source: 'sync',
  reimbursement_role: null,
}

describe('canLinkAsPayout', () => {
  it('takes a plain credit', () => {
    expect(canLinkAsPayout(credit)).toBe(true)
  })

  it.each([
    ['a debit', { type: 'debit' as const }],
    ['a zero amount', { amount: 0 }],
    ['a transfer leg', { transfer_pair_id: 'pair' }],
    ['a row shared from another workspace', { is_shared: true }],
    ['an ignored row', { is_ignored: true }],
    ['an opening balance', { source: 'opening_balance' }],
    ['a settlement', { source: 'settlement' }],
    ['a mortgage principal entry', { source: 'mortgage_principal' }],
    ['a reimbursement', { reimbursement_role: 'counterpart' as const }],
  ])('refuses %s, as the server does', (_name, change) => {
    expect(canLinkAsPayout({ ...credit, ...change })).toBe(false)
  })
})

describe('isUnlinkedPayout', () => {
  it('takes a credit no holding has yet', () => {
    expect(isUnlinkedPayout({ ...credit, asset_links: [] })).toBe(true)
    expect(isUnlinkedPayout({ ...credit, asset_links: [{ asset_id: 'acme' }] as never })).toBe(false)
    expect(isUnlinkedPayout({ ...credit, type: 'debit' })).toBe(false)
  })
})
