import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { TransactionReimbursementsSection } from '@/components/transaction-reimbursements-section'
import { transactions } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { ReimbursementAllocation, ReimbursementLinkedTransaction, Transaction, TransactionReimbursements } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

vi.mock('@/lib/api', () => ({
  transactions: {
    reimbursements: vi.fn(),
    replaceReimbursements: vi.fn(),
    reimbursementCandidates: vi.fn(),
  },
}))

const anchor = {
  id: 'dinner', account_id: 'acc', description: 'Dinner', date: '2026-10-10', amount: 100,
  currency: 'EUR', type: 'debit', reimbursement_role: 'anchor', reimbursement_net: 34,
} as unknown as Transaction

const counterpart = {
  ...anchor, id: 'alice', type: 'credit', amount: 50, reimbursement_role: 'counterpart',
  reimbursement_net: null, reimbursement_unallocated: 20,
} as unknown as Transaction

const accounts = [{ id: 'acc', name: 'Wallet' }]

describe('TransactionReimbursementsSection privacy', () => {
  // The row's own fields stand while its links load.
  beforeEach(() => vi.mocked(transactions.reimbursements).mockReturnValue(new Promise(() => {})))
  afterEach(() => vi.resetAllMocks())

  it('shows the net and what is left of a row', () => {
    const { unmount } = renderWithProviders(<TransactionReimbursementsSection transaction={anchor} accounts={[]} />)
    expect(screen.getByText(t('reimbursements.sectionNet', { amount: '−€34.00' }))).toBeInTheDocument()
    unmount()

    renderWithProviders(<TransactionReimbursementsSection transaction={counterpart} accounts={[]} />)
    expect(screen.getByText(t('reimbursements.sectionLeft', { amount: '€20.00' }))).toBeInTheDocument()
  })

  it('hides both amounts while the form hides its own', () => {
    const { unmount } = renderWithProviders(
      <TransactionReimbursementsSection transaction={anchor} accounts={[]} hideAmounts />,
    )
    expect(screen.queryByText(/34/)).not.toBeInTheDocument()
    expect(screen.getByText(t('reimbursements.sectionNet', { amount: '•••••' }))).toBeInTheDocument()
    unmount()

    renderWithProviders(<TransactionReimbursementsSection transaction={counterpart} accounts={[]} hideAmounts />)
    expect(screen.queryByText(/20/)).not.toBeInTheDocument()
  })
})

// The form keeps the row it opened with: the section has to follow the links
// saved from its own picker without the form being reopened.
describe('TransactionReimbursementsSection after a save', () => {
  afterEach(() => vi.resetAllMocks())

  const unlinkedDinner = { ...anchor, reimbursement_role: null, reimbursement_net: null } as unknown as Transaction
  const unlinkedPayment = {
    ...counterpart, reimbursement_role: null, reimbursement_unallocated: null,
  } as unknown as Transaction

  function row(id: string, description: string, amount: number, type: 'debit' | 'credit'): ReimbursementLinkedTransaction {
    return { id, account_id: 'acc', description, date: '2026-10-11', amount, currency: 'EUR', type, unallocated: amount }
  }

  function allocation(anchorId: string, counterpartId: string, amount: number, other: ReimbursementLinkedTransaction): ReimbursementAllocation {
    return {
      id: `${anchorId}-${counterpartId}`, anchor_id: anchorId, counterpart_id: counterpartId, amount,
      created_at: '2026-10-11T00:00:00Z', transaction: other,
    }
  }

  function links(id: string, overrides: Partial<TransactionReimbursements> = {}): TransactionReimbursements {
    return {
      transaction_id: id, counterparts: [], anchors: [], unallocated: 100, over_allocated: false, net_amount: null,
      ...overrides,
    }
  }

  const alice = row('alice', 'Alice pays back', 33, 'credit')
  const dinnerRow = row('dinner', 'Dinner', 100, 'debit')
  const dinnerLinked = links('dinner', { counterparts: [allocation('dinner', 'alice', 33, alice)], net_amount: 67 })

  it('shows the net right after linking a payback to the row', async () => {
    let saved = links('dinner')
    vi.mocked(transactions.reimbursements).mockImplementation(async () => saved)
    vi.mocked(transactions.reimbursementCandidates).mockResolvedValue([alice])
    vi.mocked(transactions.replaceReimbursements).mockImplementation(async () => {
      saved = dinnerLinked
      return saved
    })
    const { user } = renderWithProviders(
      <TransactionReimbursementsSection transaction={unlinkedDinner} accounts={accounts} />,
    )
    expect(await screen.findByText(t('reimbursements.sectionEmpty'))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('reimbursements.addReimbursements') }))
    await user.click(await screen.findByRole('button', { name: /Alice pays back/ }))
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(await screen.findByText(t('reimbursements.sectionNet', { amount: '−€67.00' }))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('reimbursements.manage') })).toBeInTheDocument()
  })

  it('goes back to empty right after unlinking the last payback', async () => {
    let saved = dinnerLinked
    vi.mocked(transactions.reimbursements).mockImplementation(async () => saved)
    vi.mocked(transactions.reimbursementCandidates).mockResolvedValue([])
    vi.mocked(transactions.replaceReimbursements).mockImplementation(async () => {
      saved = links('dinner')
      return saved
    })
    const { user } = renderWithProviders(
      <TransactionReimbursementsSection transaction={{ ...anchor, reimbursement_net: 67 } as Transaction} accounts={accounts} />,
    )

    await user.click(screen.getByRole('button', { name: t('reimbursements.manage') }))
    await user.click(await screen.findByRole('button', { name: t('reimbursements.remove', { description: 'Alice pays back' }) }))
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(await screen.findByText(t('reimbursements.sectionEmpty'))).toBeInTheDocument()
  })

  it('follows a link and an unlink made from the payment side', async () => {
    let saved: Record<string, TransactionReimbursements> = {
      alice: links('alice', { unallocated: 50 }),
      dinner: links('dinner'),
    }
    vi.mocked(transactions.reimbursements).mockImplementation(async (id: string) => saved[id])
    vi.mocked(transactions.reimbursementCandidates).mockResolvedValue([dinnerRow])
    vi.mocked(transactions.replaceReimbursements).mockImplementation(async (_id, allocations) => {
      saved = allocations.length
        ? {
            alice: links('alice', { anchors: [allocation('dinner', 'alice', 30, dinnerRow)], unallocated: 20 }),
            dinner: links('dinner', { counterparts: [allocation('dinner', 'alice', 30, row('alice', 'Alice', 50, 'credit'))] }),
          }
        : { alice: links('alice', { unallocated: 50 }), dinner: links('dinner') }
      return saved.dinner
    })
    const { user } = renderWithProviders(
      <TransactionReimbursementsSection transaction={unlinkedPayment} accounts={accounts} />,
    )
    expect(await screen.findByText(t('reimbursements.sectionEmpty'))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('reimbursements.linkAsReimbursement') }))
    await user.click(await screen.findByRole('button', { name: /Dinner/ }))
    const input = screen.getByLabelText(t('reimbursements.amountFor', { description: 'Dinner' }))
    await user.clear(input)
    await user.type(input, '30')
    await user.click(screen.getByRole('button', { name: t('reimbursements.link') }))

    expect(await screen.findByText(t('reimbursements.sectionLeft', { amount: '€20.00' }))).toBeInTheDocument()

    await user.click(await screen.findByRole('button', { name: t('reimbursements.remove', { description: 'Dinner' }) }))

    await waitFor(() => expect(screen.getByText(t('reimbursements.sectionEmpty'))).toBeInTheDocument())
  })
})

describe('TransactionReimbursementsSection on a transfer', () => {
  afterEach(() => vi.resetAllMocks())

  it('says why linking is unavailable instead of offering it', () => {
    const transfer = { ...anchor, reimbursement_role: null, transfer_pair_id: 'pair' } as unknown as Transaction
    renderWithProviders(<TransactionReimbursementsSection transaction={transfer} accounts={[]} />)

    expect(screen.getByText(t('reimbursements.disabledTransfer'))).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    expect(transactions.reimbursements).not.toHaveBeenCalled()
  })

  it('says that existing links do not count', () => {
    const paired = { ...counterpart, transfer_pair_id: 'pair' } as unknown as Transaction
    renderWithProviders(<TransactionReimbursementsSection transaction={paired} accounts={[]} />)

    expect(screen.getByText(t('reimbursements.disabledTransferLinked'))).toBeInTheDocument()
  })
})
