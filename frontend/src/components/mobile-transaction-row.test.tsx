import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { WorkspaceContext } from '@/contexts/workspace-context'
import type { ModuleId } from '@/lib/modules'
import { MobileTransactionRow } from './mobile-transaction-row'
import type { Account, Category, Transaction } from '@/types'

// Partial: the split badge reads the display locale, whose module sets up
// i18next with `initReactI18next` from this package.
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  // The holdings a credit pays out for are named in their hint.
  useTranslation: () => ({
    t: (key: string, values?: { assets?: string }) => (values?.assets ? `${key}: ${values.assets}` : key),
    i18n: { language: 'en' },
  }),
}))

function makeCategory(overrides: Partial<Category> = {}): Category {
  return {
    id: 'cat-1',
    user_id: 'u-1',
    group_id: null,
    name: 'Transfers',
    icon: 'arrow-left-right',
    color: '#3b82f6',
    is_system: true,
    is_hidden: false,
    treat_as_transfer: false,
    is_ignored: false,
    ...overrides,
  }
}

function makeTx(overrides: Partial<Transaction> = {}): Transaction {
  return {
    id: 'tx-1',
    user_id: 'u-1',
    account_id: 'acc-1',
    category_id: null,
    category: null,
    external_id: null,
    description: 'STORE PURCHASE',
    original_description: null,
    amount: -42,
    currency: 'USD',
    date: '2026-10-20',
    type: 'debit',
    source: 'manual',
    status: 'posted',
    payee: 'Store A',
    payee_id: null,
    payee_name: null,
    notes: null,
    transfer_pair_id: null,
    amount_primary: null,
    fx_rate_used: null,
    fx_fallback: false,
    installment_number: null,
    total_installments: null,
    installment_total_amount: null,
    installment_purchase_date: null,
    installment_series_id: null,
    bill_id: null,
    effective_bill_date: null,
    splits: [],
    is_ignored: false,
    ...overrides,
    reporting_date_override: overrides.reporting_date_override ?? null,
  }
}

function makeAccount(): Account {
  return {
    id: 'acc-1',
    user_id: 'u-1',
    connection_id: null,
    external_id: null,
    name: 'Checking A',
    display_name: null,
    masked_number: null,
    institution_name: null,
    institution_logo_url: null,
    type: 'checking',
    balance: 100,
    current_balance: 100,
    previous_balance: null,
    balance_primary: 100,
    currency: 'USD',
    credit_limit: null,
    available_credit: null,
    statement_close_day: null,
    payment_due_day: null,
    next_close_date: null,
    next_due_date: null,
    minimum_payment: null,
    card_brand: null,
    card_level: null,
    shared_balance_group: null,
    is_closed: false,
    closed_at: null,
  }
}

function renderRow(tx: Transaction) {
  return render(
    <MobileTransactionRow
      tx={tx}
      account={makeAccount()}
      groupName={undefined}
      selected={false}
      selectable={false}
      canWrite={true}
      highlighted={false}
      locale="en"
      userCurrency="USD"
      onSelect={() => {}}
      onClick={() => {}}
    />,
  )
}

describe('MobileTransactionRow transfer indicator', () => {
  it('shows the transfer icon for a treat_as_transfer category without a pair (#993)', () => {
    const category = makeCategory({ treat_as_transfer: true })
    renderRow(makeTx({ category_id: category.id, category }))
    expect(screen.getByLabelText('transactions.transfer')).toBeInTheDocument()
  })

  it('shows the transfer icon for a linked transfer pair', () => {
    renderRow(makeTx({ transfer_pair_id: 'pair-1' }))
    expect(screen.getByLabelText('transactions.transfer')).toBeInTheDocument()
  })

  it('hides the transfer icon for a normal row', () => {
    const category = makeCategory({ treat_as_transfer: false })
    renderRow(makeTx({ category_id: category.id, category }))
    expect(screen.queryByLabelText('transactions.transfer')).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow flag marker (#56)', () => {
  it('marks a flagged row with a labelled flag', () => {
    renderRow(makeTx({ is_flagged: true }))
    expect(screen.getByLabelText('transactions.flagged')).toBeInTheDocument()
  })

  it('shows no flag on an unflagged row', () => {
    renderRow(makeTx({ is_flagged: false }))
    expect(screen.queryByLabelText('transactions.flagged')).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow description line (#433)', () => {
  it('keeps the badges on their own line, under the description', () => {
    renderRow(
      makeTx({
        description: 'Geladeira Brastemp',
        installment_number: 5,
        total_installments: 10,
        is_paid: false,
      }),
    )

    const description = screen.getByText('Geladeira Brastemp')
    const badges = screen.getByTestId('transaction-badges')

    expect(badges).toContainElement(screen.getByText('5/10'))
    expect(badges).toContainElement(screen.getByLabelText('transactions.unpaid'))
    // The description keeps the whole line, so a narrow phone column cannot
    // squeeze it into a few characters and break words in the middle.
    expect(description.nextElementSibling).toBe(badges)
    expect(description.contains(badges)).toBe(false)
  })

  it('renders no badge line when the row has no badges', () => {
    renderRow(makeTx({ description: 'Supermercado Pão de Açúcar' }))
    expect(screen.getByText('Supermercado Pão de Açúcar')).toBeInTheDocument()
    expect(screen.queryByTestId('transaction-badges')).not.toBeInTheDocument()
  })

  it('shows the badge line for a row whose only badge is a full reimbursement', () => {
    renderRow(
      makeTx({
        description: 'Transfer from Ana',
        reimbursement_role: 'counterpart',
        reimbursement_unallocated: 0,
      }),
    )
    expect(screen.getByTestId('transaction-badges')).toContainElement(
      screen.getByText('reimbursements.badge'),
    )
  })
})

describe('MobileTransactionRow payback badge', () => {
  it('marks a credit that pays back a group debt (#424)', () => {
    renderRow(makeTx({
      type: 'credit',
      amount: 30,
      settled_by: [{ id: 's-1', group_id: 'g-1', from_member_id: 'm-1', amount: 30 }],
    }))
    expect(screen.getByText('splitGroups.shareSettlement')).toBeInTheDocument()
  })

  it('shows no payback badge on a credit that settles nothing', () => {
    renderRow(makeTx({ type: 'credit', amount: 30, settled_by: [] }))
    expect(screen.queryByText('splitGroups.shareSettlement')).not.toBeInTheDocument()
    expect(screen.queryByTestId('transaction-badges')).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow reporting date indicator', () => {
  it('shows reporting and original bank dates for moved rows', () => {
    renderRow(makeTx({ reporting_date_override: '2026-09-30' }))
    expect(screen.getByText(/^transactions.reportingDate:/)).toHaveTextContent('9/30/2026')
    expect(screen.getByText(/^· transactions.bankDate:/)).toHaveTextContent('10/20/2026')
  })

  it('does not mark an unchanged date as moved', () => {
    renderRow(makeTx({ reporting_date_override: '2026-10-20' }))
    expect(screen.queryByText(/^transactions.reportingDate:/)).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow holding payout icon', () => {
  const link = {
    asset_id: 'a-1', asset_name: 'Acme', ticker: 'ACME3', income_type: 'dividend' as const, asset_type: 'stock', isin: null,
  }

  it('names the holding a credit pays out for', () => {
    renderRow(makeTx({ asset_links: [link] }))
    expect(screen.getByLabelText('assetIncome.chipHint: ACME3')).toBeInTheDocument()
  })

  it('names a fund by its name, as the holdings list does', () => {
    const fund = { ...link, asset_name: 'Global Equity Fund', ticker: '0P0001XF40.F', asset_type: 'fund', isin: 'LU0000000001' }
    renderRow(makeTx({ asset_links: [fund] }))
    expect(screen.getByLabelText('assetIncome.chipHint: Global Equity Fund')).toBeInTheDocument()
  })

  it('stays hidden when the API sends no holdings (the assets module off)', () => {
    renderRow(makeTx({ asset_links: undefined }))
    expect(screen.queryByLabelText(/assetIncome.chipHint/)).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow pocket badge', () => {
  const allocations = [
    {
      id: 'alloc-1',
      goal_id: 'g-1',
      goal_name: 'Monitor',
      transaction_id: 'tx-1',
      amount: 50,
      source: 'transaction' as const,
      created_at: '',
      updated_at: '',
    },
    {
      id: 'alloc-2',
      goal_id: 'g-2',
      goal_name: 'Holiday',
      transaction_id: 'tx-1',
      amount: 25,
      source: 'transaction' as const,
      created_at: '',
      updated_at: '',
    },
  ]

  it('shows the pocket count and tooltip when the goals module is enabled', () => {
    renderRow(makeTx({ goal_allocations: allocations }))
    const badge = screen.getByTitle('Monitor, Holiday')
    expect(badge).toHaveTextContent('2')
    expect(screen.getByTestId('transaction-badges')).toContainElement(badge)
  })

  it('hides pocket badges and omits an empty badge row when the goals module is disabled', () => {
    const workspace = { canWrite: true, hasModule: (id: ModuleId) => id !== 'goals' }
    render(
      <WorkspaceContext.Provider
        value={workspace as unknown as React.ContextType<typeof WorkspaceContext>}
      >
        <MobileTransactionRow
          tx={makeTx({ goal_allocations: allocations })}
          account={makeAccount()}
          groupName={undefined}
          selected={false}
          selectable={false}
          canWrite={true}
          highlighted={false}
          locale="en"
          userCurrency="USD"
          onSelect={() => {}}
          onClick={() => {}}
        />
      </WorkspaceContext.Provider>,
    )

    expect(screen.queryByTitle('Monitor, Holiday')).not.toBeInTheDocument()
    expect(screen.queryByTestId('transaction-badges')).not.toBeInTheDocument()
  })
})
