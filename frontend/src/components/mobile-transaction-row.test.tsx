import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { WorkspaceContext } from '@/contexts/workspace-context'
import type { ModuleId } from '@/lib/modules'
import { MobileTransactionRow } from './mobile-transaction-row'
import { useState, type ComponentProps } from 'react'
import type { Account, Category, Transaction } from '@/types'

// Partial: the split badge reads the display locale, whose module sets up
// i18next with `initReactI18next` from this package.
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  // The holdings a credit pays out for are named in their hint, a reimbursed
  // purchase names its original amount, and a payback names its groups.
  useTranslation: () => ({
    t: (key: string, values?: { assets?: string; amount?: string; date?: string; number?: number; total?: number; group?: string; groups?: string; count?: number }) => {
      if (values?.number != null) return `${key}: ${values.number}/${values.total}`
      // Only these counts are shown back; other counted texts stay their key.
      if (key === 'splitGroups.settlementGroupCount' || key === 'goals.selectedPockets') return `${key}: ${values?.count}`
      const value = values?.assets ?? values?.amount ?? values?.date ?? (values?.groups || values?.group)
      return value ? `${key}: ${value}` : key
    },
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

function renderRow(
  tx: Transaction,
  account: Partial<Account> = {},
  groupNameById = new Map<string, string>(),
) {
  return render(
    <MobileTransactionRow
      tx={tx}
      account={{ ...makeAccount(), ...account }}
      groupNameById={groupNameById}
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
    expect(screen.getByLabelText('transactions.flaggedBadge')).toBeInTheDocument()
  })

  it.each([
    ['overdue', '2000-01-01', 'transactions.flagOverdue · transactions.flagDueOn: Jan 01, 2000 · Call the bank'],
    ['flagged', '2999-01-01', 'transactions.flaggedBadge · transactions.flagDueOn: Jan 01, 2999 · Call the bank'],
  ])('names the %s reminder with its date and note', (_state, due, label) => {
    renderRow(makeTx({ is_flagged: true, flag_due_date: due, flag_note: 'Call the bank' }))
    expect(screen.getByRole('img', { name: label })).toBeInTheDocument()
  })

  it('shows no flag on an unflagged row', () => {
    renderRow(makeTx({ is_flagged: false }))
    expect(screen.queryByLabelText('transactions.flaggedBadge')).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow description line (#433)', () => {
  it('keeps the tags out of the description, so they cannot squeeze it', () => {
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
    expect(badges).toContainElement(screen.getByText('transactions.unpaid'))
    expect(description.contains(badges)).toBe(false)
  })

  // jsdom lays nothing out, so the class is the only sign of the limit.
  it('limits a long description to three lines and keeps it whole for a screen reader', () => {
    const description = `Pix|${'Example Store '.repeat(12)}end`
    renderRow(makeTx({ description }))
    expect(screen.getByRole('button', { name: description })).toHaveClass('line-clamp-3')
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
  const names = new Map([['g-1', 'Flat'], ['g-2', 'Trip']])

  it.each([
    ['one group', ['g-1'], 'Flat', 'splitGroups.settlementFromGroup: Flat'],
    ['one group settled twice', ['g-1', 'g-1'], 'Flat', 'splitGroups.settlementFromGroup: Flat'],
    ['two groups', ['g-1', 'g-2'], 'splitGroups.settlementGroupCount: 2', 'splitGroups.settlementFromGroups: Flat and Trip'],
    ['a group with no name (#424)', ['g-9'], 'splitGroups.settlementBadge', 'splitGroups.shareSettlement'],
    ['one of two groups with no name', ['g-1', 'g-9'], 'splitGroups.settlementBadge', 'splitGroups.shareSettlement'],
  ])('says who paid back: %s', (_, groupIds, text, label) => {
    const settled_by = groupIds.map((group_id, i) => ({ id: `s-${i}`, group_id, from_member_id: 'm-1', amount: 10 }))
    renderRow(makeTx({ type: 'credit', amount: 30, settled_by }), {}, names)
    expect(screen.getByLabelText(label)).toHaveTextContent(text)
  })

  it('shows no payback badge on a credit that settles nothing', () => {
    renderRow(makeTx({ type: 'credit', amount: 30, settled_by: [] }))
    expect(screen.queryByText('splitGroups.settlementBadge')).not.toBeInTheDocument()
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

const pocket = (name: string) => ({
  id: `alloc-${name}`,
  goal_id: `goal-${name}`,
  goal_name: name,
  transaction_id: 'tx-1',
  amount: 25,
  source: 'transaction' as const,
  created_at: '',
  updated_at: '',
})

const tagTexts = () =>
  Array.from(screen.getByTestId('transaction-badges').children, (tag) => tag.textContent)

describe('MobileTransactionRow tags', () => {
  const everything: Partial<Transaction> = {
    is_flagged: true,
    flag_due_date: '2000-01-01',
    is_paid: false,
    status: 'pending',
    recurring_transaction_id: 'r-1',
    installment_number: 3,
    total_installments: 10,
    has_category_lines: true,
    category_lines: [
      { id: 'l-1', category_id: 'c-1', amount: 20, position: 0 },
      { id: 'l-2', category_id: 'c-2', amount: 22, position: 1 },
    ] as Transaction['category_lines'],
    goal_allocations: [pocket('Monitor')],
    group_id: 'g-1',
    settled_by: [{ id: 's-1', group_id: 'g-1', from_member_id: 'm-1', amount: 30 }],
    is_ignored: true,
    reimbursement_role: 'counterpart',
    reimbursement_unallocated: 0,
  }

  it('lists what asks for action, then what it is, then what changes the amount', () => {
    renderRow(makeTx(everything))
    expect(tagTexts()).toEqual([
      'transactions.flagReminder',
      'transactions.unpaid',
      'transactions.pending',
      'transactions.recurringBadge',
      '3/10',
      'categoryLines.badge',
      'Monitor',
      'splitGroups.ownerRowBadge',
      'splitGroups.settlementBadge',
      'transactions.ignored',
      'reimbursements.badge',
    ])
    expect(screen.getByLabelText('transactions.installmentLabel: 3/10')).toBeInTheDocument()
  })

  it('tags a projected row, and leaves out that it is recurring', () => {
    renderRow(makeTx({ virtual: true, recurring_transaction_id: 'r-1' }))
    expect(tagTexts()).toEqual(['transactions.projected'])
  })
})

describe('MobileTransactionRow pocket tag', () => {
  it('shows the name of the only pocket', () => {
    renderRow(makeTx({ goal_allocations: [pocket('Monitor')] }))
    expect(tagTexts()).toEqual(['Monitor'])
    expect(screen.getByLabelText('goals.selectedPockets: 1: Monitor')).toBeInTheDocument()
  })

  it('counts several pockets and names them all in its label', () => {
    renderRow(makeTx({ goal_allocations: [pocket('Monitor'), pocket('Holiday')] }))
    expect(tagTexts()).toEqual(['goals.selectedPockets: 2'])
    expect(screen.getByLabelText('goals.selectedPockets: 2: Monitor, Holiday')).toBeInTheDocument()
  })

  it('comes before the group and the payback tags', () => {
    renderRow(
      makeTx({
        group_id: 'g1',
        goal_allocations: [pocket('Monitor')],
        settled_by: [{ id: 's-1', group_id: 'g2', from_member_id: 'm-1', amount: 30 }],
      }),
      {},
      new Map([['g1', 'Trip'], ['g2', 'House']]),
    )
    expect(tagTexts()).toEqual(['Monitor', 'splitGroups.ownerRowBadge: Trip', 'House'])
  })

  it('shows no tag, nor an empty tag column, when the goals module is disabled', () => {
    const workspace = { canWrite: true, hasModule: (id: ModuleId) => id !== 'goals' }
    render(
      <WorkspaceContext.Provider
        value={workspace as unknown as ComponentProps<typeof WorkspaceContext.Provider>['value']}
      >
        <MobileTransactionRow
          tx={makeTx({ goal_allocations: [pocket('Monitor')] })}
          account={makeAccount()}
          groupNameById={new Map()}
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
    expect(screen.queryByText('Monitor')).not.toBeInTheDocument()
    expect(screen.queryByTestId('transaction-badges')).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow reimbursed purchase', () => {
  it.each([
    [72, 'reimbursements.partial', '\u2212$72.00'],
    [0, 'reimbursements.reimbursed', '$0.00'],
  ])('with %s left, leads with it over the original amount', (net, tag, shown) => {
    renderRow(makeTx({ amount: -150, reimbursement_role: 'anchor', reimbursement_net: net }))
    expect(screen.getByText(tag)).toBeInTheDocument()
    expect(screen.getByText(shown)).toBeInTheDocument()
    expect(screen.getByText('reimbursements.rowOf: $150.00')).toBeInTheDocument()
  })

  it('turns the sign around when more came back than was paid', () => {
    renderRow(makeTx({ amount: -100, reimbursement_role: 'anchor', reimbursement_net: -50 }))
    expect(screen.getByText('+$50.00')).toBeInTheDocument()
    expect(screen.getByText('reimbursements.reimbursed')).toBeInTheDocument()
  })

  it('shows an ignored purchase in full, without the net or its tag', () => {
    renderRow(makeTx({ amount: -150, is_ignored: true, reimbursement_role: 'anchor', reimbursement_net: 72 }))
    expect(screen.getByText('\u2212$150.00')).toBeInTheDocument()
    expect(screen.queryByText('reimbursements.partial')).not.toBeInTheDocument()
    expect(screen.queryByText('$72.00', { exact: false })).not.toBeInTheDocument()
  })

  it('keeps how much of a partly used reimbursement is not linked', () => {
    renderRow(makeTx({ type: 'credit', amount: 78, reimbursement_role: 'counterpart', reimbursement_unallocated: 8 }))
    expect(screen.getByText('reimbursements.badge')).toBeInTheDocument()
    expect(screen.getByText('reimbursements.rowLeft: $8.00')).toBeInTheDocument()
  })
})

describe('MobileTransactionRow amount', () => {
  const foreign = { amount: -100, currency: 'EUR', amount_primary: -110 }

  it.each<[string, Partial<Transaction>, string[]]>([
    ['a converted purchase', foreign, ['\u2212$110.00', '€100.00']],
    ['one with no conversion', { ...foreign, amount_primary: null }, ['\u2212€100.00']],
    ['a fallback stamp', { ...foreign, fx_fallback: true }, ['\u2212€100.00', '$110.00']],
    ['a shared share', { ...foreign, is_shared: true, viewer_share: -40 }, ['\u2212€40.00']],
    [
      'a reimbursed purchase',
      { ...foreign, reimbursement_role: 'anchor', reimbursement_net: 72 },
      ['\u2212€72.00', 'reimbursements.rowOf: €100.00'],
    ],
    ['an ignored purchase', { amount: -49.5, is_ignored: true }, ['\u2212$49.50']],
  ])('shows %s as its figures from top to bottom', (_case, overrides, figures) => {
    renderRow(makeTx(overrides))
    expect(screen.getAllByText(/[€$]\d/).map((element) => element.textContent)).toEqual(figures)
  })

  it.each([
    ['EUR', ['\u2212€100.00', '$110.00']],
    ['USD', ['\u2212$110.00', '€100.00']],
  ])("leads with the account's currency on the page of an account in %s", (currency, figures) => {
    render(
      <MobileTransactionRow
        tx={makeTx(foreign)}
        account={{ ...makeAccount(), currency }}
        groupNameById={new Map()}
        selected={false}
        selectable={false}
        canWrite={true}
        highlighted={false}
        locale="en"
        userCurrency="USD"
        onSelect={() => {}}
        onClick={() => {}}
        showPayee
      />,
    )
    expect(screen.getAllByText(/[€$]\d/).map((element) => element.textContent)).toEqual(figures)
  })
})

describe('MobileTransactionRow account line', () => {
  it.each([
    ['credit_card', 'name', 'Blue Bank Cartão de Crédito', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'display_name', 'Blue Bank Cartão de Crédito', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'display_name', 'Cartão de Crédito da Ana', '1234', 'Cartão de Crédito da Ana', '••1234'],
    ['credit_card', 'display_name', 'Cartão da casa', '1234', 'Cartão da casa', '••1234'],
    ['credit_card', 'name', 'Cartão de Crédito', '1234', 'Cartão de Crédito', '••1234'],
    ['credit_card', 'name', 'Cartão de Crédito Gold', '1234', 'Cartão de Crédito Gold', '••1234'],
    ['credit_card', 'name', 'Blue Bank - CARTAO DE CREDITO', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'display_name', 'Blue Bank Cartão de Cŕedito', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'display_name', 'Ana 1234', '1234', 'Ana', '••1234'],
    ['credit_card', 'name', 'Blue Bank •••• 1234', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'name', 'Blue Bank (final 1234)', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'name', 'Blue Bank ****-1234', '1234', 'Blue Bank', '••1234'],
    ['credit_card', 'name', 'Blue Bank Cartão de Crédito', null, 'Blue Bank Cartão de Crédito', null],
    ['checking', 'name', 'Blue Bank Cartão de Crédito', '1234', 'Blue Bank Cartão de Crédito', null],
  ])('shows a %s account whose %s is %s, digits %s', (type, field, value, digits, shownName, shownDigits) => {
    renderRow(makeTx(), { type, [field]: value, masked_number: digits })
    // The name may have lost the words for the type, so the icon says it.
    const typeName = type === 'checking' ? 'accounts.typeChecking' : 'accounts.typeCreditCard'
    expect(screen.getByRole('img', { name: typeName })).toBeInTheDocument()
    expect(screen.getByText(shownName)).toBeInTheDocument()
    if (shownDigits) expect(screen.getByText(shownDigits)).toBeInTheDocument()
    else expect(screen.queryByText(/••/)).not.toBeInTheDocument()
  })

  it.each([
    ['credit_card', 'Blue Bank 1234', '1234', '5678', 'Blue Bank', '••5678'],
    ['credit_card', 'Blue Bank Cartão de Crédito', null, '5678', 'Blue Bank', '••5678'],
    ['checking', 'Blue Bank', '1234', '5678', 'Blue Bank', '••5678'],
  ] as const)('shows the card the purchase was made with: %s account %s ending %s, card %s', (type, name, ending, card, shownName, shownDigits) => {
    renderRow(makeTx({ card_masked_number: card }), { type, name, masked_number: ending })
    expect(screen.getByText(shownName)).toBeInTheDocument()
    expect(screen.getByText(shownDigits)).toBeInTheDocument()
  })

  // The account that receives the money goes below, after the transfer icon.
  it.each([
    ['debit', 'Checking A', 'Savings B'],
    ['credit', 'Savings B', 'Checking A'],
  ] as const)('orders the two accounts of a %s transfer from %s to %s', (type, from, to) => {
    renderRow(makeTx({
      type,
      transfer_pair_id: 'pair-1',
      transfer_counterpart: { account_id: 'acc-2', account_name: 'Savings B' },
    }))
    const shown = [screen.getByText(from), screen.getByLabelText('transactions.transfer'), screen.getByText(to)]
    shown.slice(1).forEach((element, i) => {
      expect(shown[i].compareDocumentPosition(element)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
    })
  })
})

describe('MobileTransactionRow shared row', () => {
  it("shows the person's share rather than the whole amount", () => {
    renderRow(makeTx({ is_shared: true, group_id: 'g-1', amount: -90, viewer_share: -30 }))
    expect(screen.getByText('\u2212$30.00')).toBeInTheDocument()
    expect(screen.queryByText('$90.00', { exact: false })).not.toBeInTheDocument()
  })
})

describe('MobileTransactionRow installment suffix', () => {
  it.each([
    ['Store 2/5', 2, 'Store'],
    ['Store - 2/5', 2, 'Store'],
    ['Store 3/5', 2, 'Store 3/5'],
    ['Store 12/5', 2, 'Store 12/5'],
    ['Store 2/5', null, 'Store 2/5'],
  ])('shows %s on installment %s as %s', (description, number, shown) => {
    renderRow(makeTx({ description, installment_number: number, total_installments: number && 5 }))
    expect(screen.getByText(shown)).toBeInTheDocument()
  })
})

describe('MobileTransactionRow privacy mode', () => {
  afterEach(() => localStorage.removeItem('privacyMode'))

  it('hides the original amount, the converted one and the notes too', () => {
    localStorage.setItem('privacyMode', 'true')
    const { container } = render(
      <>
        {[
          makeTx({ amount: -150, currency: 'EUR', amount_primary: -160, reimbursement_role: 'anchor', reimbursement_net: 72 }),
          makeTx({ id: 'tx-3', amount: -150, currency: 'EUR', amount_primary: -160 }),
          makeTx({ id: 'tx-2', type: 'credit', amount: 78, reimbursement_role: 'counterpart', reimbursement_unallocated: 8 }),
        ].map((tx) => (
          <MobileTransactionRow
            key={tx.id}
            tx={tx}
            account={makeAccount()}
            groupNameById={new Map()}
            selected={false}
            selectable={false}
            canWrite={true}
            highlighted={false}
            locale="en"
            userCurrency="USD"
            onSelect={() => {}}
            onClick={() => {}}
          />
        ))}
      </>,
    )
    expect(container).not.toHaveTextContent(/150|160|72|78|\$8/)
  })
})

describe('MobileTransactionRow selection', () => {
  afterEach(() => vi.useRealTimers())

  /** A card whose selection is held as the list holds it. */
  function SelectableRow(props: Partial<ComponentProps<typeof MobileTransactionRow>>) {
    const [selected, setSelected] = useState(false)
    return (
      <MobileTransactionRow
        tx={makeTx()}
        account={makeAccount()}
        groupNameById={new Map()}
        selectable={true}
        canWrite={true}
        highlighted={false}
        locale="en"
        userCurrency="USD"
        onClick={() => {}}
        {...props}
        selected={selected}
        onSelect={(id, shiftKey) => {
          setSelected((value) => !value)
          props.onSelect?.(id, shiftKey)
        }}
      />
    )
  }

  function renderSelectable(props: Partial<ComponentProps<typeof MobileTransactionRow>> = {}) {
    const onSelect = vi.fn()
    const onClick = vi.fn()
    render(<SelectableRow onSelect={onSelect} onClick={onClick} {...props} />)
    return { onSelect, onClick }
  }

  const name = () => screen.getByText('STORE PURCHASE')
  const icon = () => screen.getByRole('button', { name: /transactions.selectTransaction/ })
  const at = { pointerType: 'touch', isPrimary: true, clientX: 100, clientY: 100 }

  it('selects from the icon without opening, and says whether it is selected', () => {
    const { onSelect, onClick } = renderSelectable()
    expect(icon()).toHaveAttribute('aria-pressed', 'false')
    fireEvent.click(icon())
    expect(onSelect).toHaveBeenCalledExactlyOnceWith('tx-1', false)
    expect(onClick).not.toHaveBeenCalled()
    expect(icon()).toHaveAttribute('aria-pressed', 'true')
  })

  it('opens on a tap with nothing selected', () => {
    const { onSelect, onClick } = renderSelectable()
    fireEvent.click(name())
    expect(onClick).toHaveBeenCalledOnce()
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('toggles from anywhere on the card during a selection, the name included', () => {
    const { onSelect, onClick } = renderSelectable({ selecting: true })
    fireEvent.click(screen.getByText('Checking A'))
    expect(screen.getByRole('button', { name: 'STORE PURCHASE' })).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(name())
    expect(onSelect).toHaveBeenCalledTimes(2)
    expect(onClick).not.toHaveBeenCalled()
  })

  it.each([
    ['on the icon', false, () => icon()],
    ['on the card during a selection', true, () => screen.getByText('Checking A')],
  ])('passes on a Shift+click %s, which selects a range', (_, selecting, target) => {
    const { onSelect } = renderSelectable({ selecting })
    fireEvent.click(target(), { shiftKey: true })
    expect(onSelect).toHaveBeenCalledExactlyOnceWith('tx-1', true)
  })

  it('selects once on a held finger, and the click that ends it does nothing', () => {
    vi.useFakeTimers()
    const { onSelect, onClick } = renderSelectable()
    fireEvent.pointerDown(name(), at)
    act(() => vi.advanceTimersByTime(2000))
    fireEvent.pointerUp(name(), at)
    fireEvent.click(name(), { detail: 1 })
    expect(onSelect).toHaveBeenCalledOnce()
    expect(onClick).not.toHaveBeenCalled()
  })

  it('keeps the system menu off the finger that is still holding, not off the mouse', () => {
    vi.useFakeTimers()
    renderSelectable()
    fireEvent.pointerDown(name(), at)
    act(() => vi.advanceTimersByTime(2000))
    // fireEvent answers false when the default, the menu, was prevented.
    expect(fireEvent.contextMenu(name())).toBe(false)
    fireEvent.pointerUp(name(), at)
    fireEvent.click(name(), { detail: 1 })
    fireEvent.pointerDown(name(), { ...at, pointerType: 'mouse' })
    expect(fireEvent.contextMenu(name())).toBe(true)
  })

  it.each([
    ['moves', () => fireEvent.pointerMove(name(), { ...at, clientY: 130 })],
    ['is taken over by scrolling', () => fireEvent.pointerCancel(name(), at)],
    ['lifts early', () => fireEvent.pointerUp(name(), at)],
  ])('does not select when the finger %s', (_, interrupt) => {
    vi.useFakeTimers()
    const { onSelect } = renderSelectable()
    fireEvent.pointerDown(name(), at)
    interrupt()
    act(() => vi.advanceTimersByTime(2000))
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('neither opens nor selects a row that cannot be selected during a selection', () => {
    vi.useFakeTimers()
    const { onSelect, onClick } = renderSelectable({ selecting: true, selectable: false })
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    fireEvent.pointerDown(name(), at)
    act(() => vi.advanceTimersByTime(2000))
    fireEvent.click(name())
    expect(onSelect).not.toHaveBeenCalled()
    expect(onClick).not.toHaveBeenCalled()
  })
})
