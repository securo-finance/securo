import { useQuery } from '@tanstack/react-query'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import { CollectionFilterContext, type CollectionFilterValue } from '@/contexts/collection-filter-context'
import { accounts, assets, categories, categoryGroups, currencies, groups, mortgagePayments, payees, rules, transactions } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, RecurringTransaction, Rule, Transaction } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

// Stands in for the attachment list: one button opens a preview, as a real file would.
vi.mock('@/components/transaction-attachments', () => ({
  TransactionAttachments: ({ onPreviewChange }: { onPreviewChange: (p: unknown) => void }) => (
    <button
      type="button"
      onClick={() => onPreviewChange({ attachmentId: 'att-1', url: 'blob:receipt', contentType: 'image/png', filename: 'receipt-a.png' })}
    >
      Preview receipt
    </button>
  ),
}))

vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({
    value,
    onChange,
    placeholder,
    disabled,
  }: {
    value: string
    onChange: (value: string) => void
    placeholder?: string
    disabled?: boolean
  }) => (
    <input
      type="date"
      value={value}
      aria-label={placeholder ?? 'date'}
      disabled={disabled}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}))

afterEach(() => vi.restoreAllMocks())

it.each(['America/Los_Angeles', 'Pacific/Kiritimati'])(
  'keeps a recurring calendar date unchanged in %s',
  async (timezone) => {
    const originalTimezone = process.env.TZ
    const recurringMatch: RecurringTransaction = {
      id: 'recurring-rent',
      user_id: 'synthetic-user',
      account_id: null,
      category_id: null,
      description: 'Rent',
      amount: 100,
      currency: 'USD',
      type: 'debit',
      frequency: 'monthly',
      weekend_adjustment: 'none',
      day_of_month: 8,
      business_day: null,
      count_saturdays: false,
      holiday_calendar: null,
      grace_days: 0,
      match_keywords: null,
      payee_id: null,
      follow_last_amount: false,
      amount_tolerance_percent: 0,
      start_date: '2026-01-08',
      end_date: null,
      is_active: true,
      auto_generate: false,
      next_occurrence: '2026-03-08',
      amount_primary: null,
      fx_rate_used: null,
    }
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])

    try {
      process.env.TZ = timezone
      renderWithProviders(
        <TransactionDialog
          open
          onClose={vi.fn()}
          transaction={null}
          categories={[]}
          categoryGroups={[]}
          accounts={[]}
          recurringMatch={recurringMatch}
          onSave={vi.fn()}
          loading={false}
          error={null}
        />,
      )

      expect(await screen.findByText(t('transactions.recurringInfo', {
        frequency: t('recurring.monthly'),
        next: '3/8/2026',
      }))).toBeInTheDocument()
    } finally {
      if (originalTimezone === undefined) delete process.env.TZ
      else process.env.TZ = originalTimezone
    }
  },
)

const accountFixtures = [
  { id: 'acc-z', name: 'Zeta Bank', type: 'checking', currency: 'USD' },
  { id: 'acc-a', name: 'Alpha Card', type: 'checking', currency: 'USD' },
] as Account[]

function renderNewTransaction(defaultAccountId?: string) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={null}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      defaultAccountId={defaultAccountId}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )
  return screen.getByRole('combobox', { name: t('transactions.account') })
}

it('starts a new transaction with no account selected, so one must be chosen', async () => {
  const onSave = vi.fn()
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={null}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )
  const accountSelect = screen.getByRole('combobox', { name: t('transactions.account') })

  expect(accountSelect).toHaveTextContent(t('transactions.createCounterpartSelectAccount'))

  await user.type(screen.getByLabelText(t('transactions.description')), 'Groceries')
  await user.type(screen.getByLabelText(t('transactions.amount')), '12')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).not.toHaveBeenCalled()
})

it('keeps preselecting the account the form was opened from', () => {
  const accountSelect = renderNewTransaction('acc-z')

  expect(accountSelect).toHaveTextContent('Zeta Bank')
  expect(screen.queryByText(t('transactions.createCounterpartSelectAccount'))).not.toBeInTheDocument()
})

it('forgets a save variant the browser blocked, so a later plain Save just saves', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={null}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  // "Save and new" with no account: the browser blocks the submit.
  await user.click(screen.getByRole('button', { name: t('transactions.moreSaveOptions') }))
  await user.click(await screen.findByRole('menuitem', { name: t('transactions.saveAndNew') }))
  expect(onSave).not.toHaveBeenCalled()

  // Complete the form and use the plain Save button.
  const accountSelect = screen.getByRole('combobox', { name: t('transactions.account') })
  const form = accountSelect.closest('form') as HTMLFormElement
  const [description, amount] = Array.from(form.querySelectorAll<HTMLInputElement>('input[required]'))
  await user.type(description, 'Groceries')
  await user.type(amount, '12')
  await user.click(accountSelect)
  await user.click(await screen.findByRole('option', { name: 'Zeta Bank' }))
  await user.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledTimes(1)
  expect(onSave.mock.calls[0][4]).toBe('save')
})

function transferLegFixture(pairId: string | null, over: Partial<Transaction> = {}): Transaction {
  return {
    id: 'tx-1160-leg',
    user_id: 'synthetic-user',
    account_id: 'acc-a',
    category_id: null,
    category: null,
    external_id: null,
    description: 'R1160 transfer repro',
    original_description: null,
    amount: 250,
    currency: 'USD',
    date: '2026-10-15',
    type: 'debit',
    source: 'transfer',
    status: 'posted',
    payee: null,
    payee_id: null,
    payee_name: null,
    notes: null,
    transfer_pair_id: pairId,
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
    ...over,
    reporting_date_override: over.reporting_date_override ?? null,
  }
}

function renderTransferDialog(onUnlinkTransfer: (pairId: string) => void) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(transactions, 'transferPair').mockResolvedValue(
    transferLegFixture('pair-1160', {
      id: 'tx-1160-counterpart',
      type: 'credit',
      account_id: 'acc-z',
    }),
  )
  return renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160')}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onUnlinkTransfer={onUnlinkTransfer}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )
}

it('asks for confirmation before unlinking a transfer pair', async () => {
  const onUnlinkTransfer = vi.fn()
  const { user } = renderTransferDialog(onUnlinkTransfer)

  await user.click(await screen.findByRole('button', { name: t('transactions.unlinkTransfer') }))

  expect(await screen.findByText(t('transactions.unlinkTransferConfirm'))).toBeInTheDocument()
  expect(onUnlinkTransfer).not.toHaveBeenCalled()
})

it('warns in the unlink confirmation that both legs start counting in reports', async () => {
  const { user } = renderTransferDialog(vi.fn())

  await user.click(await screen.findByRole('button', { name: t('transactions.unlinkTransfer') }))
  const confirmText = await screen.findByText(t('transactions.unlinkTransferConfirm'))
  const confirmDialog = confirmText.closest('[role="dialog"]') as HTMLElement

  expect(within(confirmDialog).getByText(t('transactions.unlinkTransferReportWarning'))).toBeInTheDocument()
  // Screen readers announce the warning with the confirmation, not only the first sentence.
  expect(confirmDialog).toHaveAccessibleDescription(
    `${t('transactions.unlinkTransferConfirm')} ${t('transactions.unlinkTransferReportWarning')}`,
  )
})

it('keeps the transfer linked when the unlink confirmation is cancelled', async () => {
  const onUnlinkTransfer = vi.fn()
  const { user } = renderTransferDialog(onUnlinkTransfer)

  await user.click(await screen.findByRole('button', { name: t('transactions.unlinkTransfer') }))
  const confirmText = await screen.findByText(t('transactions.unlinkTransferConfirm'))
  const confirmDialog = confirmText.closest('[role="dialog"]') as HTMLElement
  await user.click(within(confirmDialog).getByRole('button', { name: t('common.cancel') }))

  expect(screen.queryByText(t('transactions.unlinkTransferConfirm'))).not.toBeInTheDocument()
  expect(onUnlinkTransfer).not.toHaveBeenCalled()
})

it('unlinks the pair only after the unlink confirmation is accepted', async () => {
  const onUnlinkTransfer = vi.fn()
  const { user } = renderTransferDialog(onUnlinkTransfer)

  await user.click(await screen.findByRole('button', { name: t('transactions.unlinkTransfer') }))
  const confirmText = await screen.findByText(t('transactions.unlinkTransferConfirm'))
  const confirmDialog = confirmText.closest('[role="dialog"]') as HTMLElement
  await user.click(within(confirmDialog).getByRole('button', { name: t('transactions.unlinkTransfer') }))

  expect(onUnlinkTransfer).toHaveBeenCalledTimes(1)
  expect(onUnlinkTransfer).toHaveBeenCalledWith('pair-1160')
})

it.each([
  ['ignored transaction', { is_ignored: true }],
  ['transfer', { transfer_pair_id: 'pair-1160' }],
  ['ignored category', { category: { id: 'ignored', is_ignored: true } as Transaction['category'] }],
])('hides mortgage allocation controls for an ineligible %s', async (_name, overrides) => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const getAllocations = vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const securedLoan = {
    id: 'loan-1',
    name: 'Mortgage',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: 'property-1',
  } as Account

  renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', {
        source: 'sync',
        transfer_pair_id: null,
        ...overrides,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, securedLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  expect(screen.queryByText(t('transactions.mortgageAllocation'))).not.toBeInTheDocument()
  expect(getAllocations).not.toHaveBeenCalled()
})

it('reads the split against the payment, not against the parts entered so far', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const securedLoan = {
    id: 'loan-1',
    name: 'Mortgage',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: 'property-1',
  } as Account
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, securedLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  await user.type(await screen.findByLabelText(t('transactions.mortgagePrincipal')), '100')

  // 100 of a 250 payment is 40%, with the rest of the payment still
  // unallocated. Against the parts alone it would read as the whole payment.
  expect(
    await screen.findByText(t('transactions.mortgageSplitPercentages', { principal: '40.0', interest: '0.0' })),
  ).toBeInTheDocument()
})

it('does not submit the transaction when Enter is pressed in a mortgage split field', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const onSave = vi.fn()
  const securedLoan = {
    id: 'loan-1',
    name: 'Mortgage',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: 'property-1',
  } as Account
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, securedLoan]}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  const principalInput = await screen.findByLabelText(t('transactions.mortgagePrincipal'))
  await user.type(principalInput, '100')
  await user.keyboard('{Enter}')

  expect(onSave).not.toHaveBeenCalled()
})

it('reopens a transaction split among people with its members still selected', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  const member = (id: string, name: string, is_self = false) => ({ id, name, is_self })
  const other = { id: 'g-other', name: 'Other', members: [member('a1', 'Me', true), member('a2', 'Ana')] }
  const trip = { id: 'g-trip', name: 'Trip', members: [member('b1', 'Me', true), member('b2', 'Bob'), member('b3', 'Carol')] }
  vi.spyOn(groups, 'list').mockResolvedValue([other, trip] as never)
  vi.spyOn(groups, 'get').mockImplementation(async (id: string) => (id === trip.id ? trip : other) as never)
  const split = (id: string, memberId: string) => ({
    id, transaction_id: 'tx-dinner', group_member_id: memberId, share_type: 'equal', share_amount: 10, share_pct: null,
  })
  renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-dinner', amount: 30, transfer_pair_id: null,
        splits: [split('s1', 'b1'), split('s2', 'b2'), split('s3', 'b3')] as never,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  expect(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') })).toBeChecked()
  expect(await screen.findByRole('checkbox', { name: 'Bob' })).toBeChecked()
  expect(screen.getByRole('checkbox', { name: 'Carol' })).toBeChecked()
  expect(screen.getByDisplayValue('Trip')).toBeInTheDocument()
})

it('records an incoming transaction as a payback from the members picked', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  const member = (id: string, name: string, is_self = false) => ({ id, name, is_self })
  const trip = { id: 'g1', name: 'Trip', is_owner: true, members: [member('m-me', 'Me', true), member('m-jara', 'Jara'), member('m-alatz', 'Alatz')] }
  vi.spyOn(groups, 'list').mockResolvedValue([trip] as never)
  vi.spyOn(groups, 'get').mockResolvedValue(trip as never)
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-in', type: 'credit', amount: 66.01, source: 'sync', transfer_pair_id: null,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
      isSynced
    />,
  )

  await user.click(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') }))
  await user.selectOptions(await screen.findByDisplayValue(t('splitGroups.shareEqual')), 'settlement')
  await user.click(await screen.findByRole('checkbox', { name: 'Jara' }))
  await user.click(screen.getByRole('checkbox', { name: 'Alatz' }))
  // You receive the payback, so you are not offered as a payer.
  expect(screen.queryByText('Me')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: t('common.save') }))

  await vi.waitFor(() => expect(onSave).toHaveBeenCalled())
  // The payback goes with the transaction's own save, like splits.
  expect(onSave.mock.calls[0][0].payback).toEqual({
    group_id: 'g1',
    to_member_id: 'm-me',
    payers: [{ member_id: 'm-jara', amount: 33.01 }, { member_id: 'm-alatz', amount: 33 }],
  })
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('splits')
})

it('reopens a payback with its payers, and replaces it only when it changes', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  const trip = { id: 'g1', name: 'Trip', is_owner: true, members: [{ id: 'm-me', name: 'Me', is_self: true }, { id: 'm-jara', name: 'Jara', is_self: false }] }
  vi.spyOn(groups, 'list').mockResolvedValue([trip] as never)
  vi.spyOn(groups, 'get').mockResolvedValue(trip as never)
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-in', type: 'credit', amount: 20, source: 'sync', transfer_pair_id: null,
        settled_by: [{ id: 'set-1', group_id: 'g1', from_member_id: 'm-jara', amount: 20 }],
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  expect(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') })).toBeChecked()
  expect(await screen.findByRole('checkbox', { name: 'Jara' })).toBeChecked()
  expect(screen.getByDisplayValue(t('splitGroups.shareSettlement'))).toBeInTheDocument()
  // Saving it unchanged leaves the settlement as it is.
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('payback')

  // Turning it off removes the settlement; the transaction stays.
  await user.click(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') }))
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalledTimes(2))
  expect(onSave.mock.calls[1][0].payback).toEqual({ payers: [] })
})

function renderPayback(transaction: Partial<Transaction>) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  const member = (id: string, name: string, is_self = false) => ({ id, name, is_self })
  const trip = { id: 'g1', name: 'Trip', is_owner: true, members: [member('m-me', 'Me', true), member('m-jara', 'Jara'), member('m-alatz', 'Alatz')] }
  vi.spyOn(groups, 'list').mockResolvedValue([trip] as never)
  vi.spyOn(groups, 'get').mockResolvedValue(trip as never)
  const onSave = vi.fn()
  const rendered = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-in', type: 'credit', amount: 66.01, source: 'sync', transfer_pair_id: null, ...transaction,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )
  return { ...rendered, onSave }
}

it('records a payback with its own amount for each payer, the rest shared equally', async () => {
  const { user, onSave } = renderPayback({})

  await user.click(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') }))
  await user.selectOptions(await screen.findByDisplayValue(t('splitGroups.shareEqual')), 'settlement')
  await user.click(await screen.findByRole('checkbox', { name: 'Jara' }))
  await user.click(screen.getByRole('checkbox', { name: 'Alatz' }))
  // Jara paid for two; Alatz, left blank, takes what is left of the credit.
  await user.type(screen.getByRole('textbox', { name: 'Jara' }), '40')
  await user.click(screen.getByRole('button', { name: t('common.save') }))

  await vi.waitFor(() => expect(onSave).toHaveBeenCalled())
  expect(onSave.mock.calls[0][0].payback.payers).toEqual([
    { member_id: 'm-jara', amount: 40 },
    { member_id: 'm-alatz', amount: 26.01 },
  ])
})

it('does not save a payback larger than the credit', async () => {
  const { user, onSave } = renderPayback({})

  await user.click(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') }))
  await user.selectOptions(await screen.findByDisplayValue(t('splitGroups.shareEqual')), 'settlement')
  await user.click(await screen.findByRole('checkbox', { name: 'Jara' }))
  await user.type(screen.getByRole('textbox', { name: 'Jara' }), '70')
  await user.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).not.toHaveBeenCalled()
})

it('reopens a payback with the amount each payer paid, and keeps it when saved unchanged', async () => {
  const { user, onSave } = renderPayback({
    amount: 50,
    // Two settlements from the same member count as one payer with their sum.
    settled_by: [
      { id: 'set-1', group_id: 'g1', from_member_id: 'm-jara', amount: 20 },
      { id: 'set-2', group_id: 'g1', from_member_id: 'm-jara', amount: 10 },
      { id: 'set-3', group_id: 'g1', from_member_id: 'm-alatz', amount: 15 },
    ],
  })

  expect(await screen.findByRole('textbox', { name: 'Jara' })).toHaveValue('30.00')
  expect(screen.getByRole('textbox', { name: 'Alatz' })).toHaveValue('15.00')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('payback')

  // A changed amount replaces the payback with the new parts.
  await user.clear(screen.getByRole('textbox', { name: 'Alatz' }))
  await user.type(screen.getByRole('textbox', { name: 'Alatz' }), '20')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalledTimes(2))
  expect(onSave.mock.calls[1][0].payback.payers).toEqual([
    { member_id: 'm-jara', amount: 30 },
    { member_id: 'm-alatz', amount: 20 },
  ])
})

it('reopens equal parts blank, and keeps a cent that went to a later payer', async () => {
  // Equal parts, the leftover cent to the first payer: they reopen blank.
  const equal = renderPayback({
    settled_by: [
      { id: 'set-1', group_id: 'g1', from_member_id: 'm-jara', amount: 33.01 },
      { id: 'set-2', group_id: 'g1', from_member_id: 'm-alatz', amount: 33 },
    ],
  })
  expect(await screen.findByRole('textbox', { name: 'Jara' })).toHaveValue('')
  expect(screen.getByRole('textbox', { name: 'Alatz' })).toHaveValue('')
  equal.unmount()

  // Jara typed 10, Alatz took the rest with the extra cent: both come back as recorded.
  const { user, onSave } = renderPayback({
    amount: 20.01,
    settled_by: [
      { id: 'set-1', group_id: 'g1', from_member_id: 'm-jara', amount: 10 },
      { id: 'set-2', group_id: 'g1', from_member_id: 'm-alatz', amount: 10.01 },
    ],
  })
  expect(await screen.findByRole('textbox', { name: 'Jara' })).toHaveValue('10.00')
  expect(screen.getByRole('textbox', { name: 'Alatz' })).toHaveValue('10.01')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalled())
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('payback')
})

it('leaves the payback of a credit a settlement created alone when it is saved', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-acerto', type: 'credit', amount: 20, source: 'settlement', transfer_pair_id: null,
        settled_by: [{ id: 'set-1', group_id: 'g1', from_member_id: 'm-jara', amount: 20 }],
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  // The split section doesn't show for it, so saving must not read that as a removal.
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalled())
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('payback')
})

function splitFixture(): Transaction {
  const food = { id: 'cat-food', name: 'Food', icon: 'utensils', color: '#f59e0b' }
  const home = { id: 'cat-home', name: 'Home', icon: 'house', color: '#3b82f6' }
  return transferLegFixture('unused', {
    id: 'tx-425',
    description: 'Supermarket',
    amount: 150,
    source: 'manual',
    transfer_pair_id: null,
    has_category_lines: true,
    category_lines: [
      { id: 'l1', category_id: food.id, amount: 40, share_type: 'exact', share_pct: null, position: 0, notes: null, category: food as never },
      { id: 'l2', category_id: home.id, amount: 110, share_type: 'exact', share_pct: null, position: 1, notes: null, category: home as never },
    ],
  })
}

function renderSplitDialog(onSave = vi.fn()) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const rendered = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={splitFixture()}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )
  return { ...rendered, onSave }
}

it('round-trips the parts of a split transaction when it is saved', async () => {
  const { user, onSave } = renderSplitDialog()

  expect(screen.getByText(t('categoryLines.title'))).toBeInTheDocument()
  expect(screen.getByText(t('categoryLines.allAllocated'))).toBeInTheDocument()
  // A split row has no single category to pick, and no split among people.
  expect(screen.queryByText(t('splitGroups.splitTransaction'))).not.toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: t('common.save') }))

  // Unchanged parts are not resent, so a scoped installment edit never
  // copies them over siblings with their own split.
  const payload = onSave.mock.calls[0][0]
  expect(payload.category_id).toBeNull()
  expect(payload).not.toHaveProperty('category_lines')
})

it('sends the parts once they change', async () => {
  const { user, onSave } = renderSplitDialog()
  const [first, second] = screen.getAllByRole('textbox', { name: t('categoryLines.partAmount') })
  await user.clear(first)
  await user.type(first, '50')
  await user.clear(second)
  await user.type(second, '100')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave.mock.calls[0][0].category_lines).toEqual({
    share_type: 'exact',
    lines: [
      { category_id: 'cat-food', amount: 50 },
      { category_id: 'cat-home', amount: 100 },
    ],
  })
})

it('blocks saving while the parts do not add up to the amount', async () => {
  const { user, onSave } = renderSplitDialog()

  const [first] = screen.getAllByRole('textbox', { name: t('categoryLines.partAmount') })
  await user.clear(first)
  await user.type(first, '30')

  expect(screen.getByText(t('categoryLines.remaining', { value: '$10.00' }))).toBeInTheDocument()
  expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()

  await user.click(screen.getByRole('button', { name: t('categoryLines.fillRemaining') }))
  expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled()
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave.mock.calls[0][0].category_lines.lines.map((l: { amount: number }) => l.amount)).toEqual([30, 120])
})

it('undoing a split sends an empty list and keeps the largest part as the category', async () => {
  const { user, onSave } = renderSplitDialog()

  await user.click(screen.getByRole('button', { name: t('categoryLines.undo') }))
  expect(screen.queryByRole('button', { name: t('categoryLines.undo') })).not.toBeInTheDocument()
  // Back to a single category, the split can be started again.
  expect(screen.getByRole('button', { name: t('categoryLines.start') })).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: t('common.save') }))

  const payload = onSave.mock.calls[0][0]
  expect(payload.category_lines).toEqual({ share_type: 'exact', lines: [] })
  expect(payload.category_id).toBe('cat-home')
})

it('does not offer a split across categories on a transfer', () => {
  renderTransferDialog(vi.fn())
  expect(screen.queryByRole('button', { name: t('categoryLines.start') })).not.toBeInTheDocument()
})

it('switching a fully allocated split to percentages keeps it allocated', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const tx = splitFixture()
  const cat = (id: string) => ({ id, name: id, icon: 'tag', color: '#000' })
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={{
        ...tx,
        amount: 0.03,
        category_lines: ['a', 'b', 'c'].map((id, position) => ({
          id, category_id: id, amount: 0.01, share_type: 'exact' as const, share_pct: null,
          position, notes: null, category: cat(id) as never,
        })),
      }}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  await user.click(screen.getByRole('button', { name: t('categoryLines.byPercent') }))
  // 33.33 + 33.33 + 33.34: the hundredth left over goes to the last part.
  expect(screen.getByText(t('categoryLines.allAllocated'))).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave.mock.calls[0][0].category_lines.lines.map((l: { share_pct: number }) => l.share_pct))
    .toEqual([33.33, 33.33, 33.34])
})

it('Enter in a field does not save parts that do not add up', async () => {
  const { user, onSave } = renderSplitDialog()
  const [first] = screen.getAllByRole('textbox', { name: t('categoryLines.partAmount') })
  await user.clear(first)
  await user.type(first, '30{Enter}')
  expect(onSave).not.toHaveBeenCalled()
})
function syncedTransaction(overrides: Partial<Transaction> = {}): Transaction {
  return {
    ...transferLegFixture(null, {
      id: 'tx-synced',
      account_id: 'acc-a',
      external_id: 'provider-1',
      description: 'Synced transaction',
      date: '2026-10-01',
      type: 'credit',
      source: 'sync',
      transfer_pair_id: null,
    }),
    ...overrides,
    reporting_date_override: overrides.reporting_date_override ?? null,
  }
}

function renderSyncedDialog(
  transaction: Transaction,
  { accounts = accountFixtures, collectionFilter = null }: {
    accounts?: Account[]
    collectionFilter?: CollectionFilterValue | null
  } = {},
) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const onSave = vi.fn()
  return {
    onSave,
    ...renderWithProviders(
      <CollectionFilterContext.Provider value={collectionFilter}>
        <TransactionDialog
          open
          onClose={vi.fn()}
          transaction={transaction}
          categories={[]}
          categoryGroups={[]}
          accounts={accounts}
          onSave={onSave}
          loading={false}
          error={null}
          isSynced
        />
      </CollectionFilterContext.Provider>,
    ),
  }
}

describe('TransactionDialog synced origin', () => {
  it('shows all matching collections above the description independently of the active filter', () => {
    const personal = {
      id: 'personal', user_id: 'synthetic-user', name: 'Personal',
      icon: 'folder', color: '#6e4bd1', position: 0,
      account_ids: ['acc-a'], account_count: 1, wallet_ids: [], wallet_count: 0,
    }
    const cash = { ...personal, id: 'cash', name: 'Cash', position: 1 }
    const other = { ...personal, id: 'other', name: 'Other collection', position: 2, account_ids: ['acc-z'] }
    renderSyncedDialog(syncedTransaction(), {
      collectionFilter: {
        collections: [personal, cash, other],
        activeCollectionId: personal.id,
        activeCollection: personal,
        setActiveCollectionId: vi.fn(),
        activeAccountIds: personal.account_ids,
        activeWalletIds: [],
      },
    })

    const description = screen.getByRole('textbox', { name: t('transactions.description') })
    const collectionLabel = screen.getByText(t('collections.title'))
    const collectionList = within(collectionLabel.nextElementSibling as HTMLElement)
    expect(description.compareDocumentPosition(collectionLabel)).toBe(Node.DOCUMENT_POSITION_PRECEDING)
    expect(collectionList.getByText('Personal')).toBeVisible()
    expect(collectionList.getByText('Cash')).toBeVisible()
    expect(screen.queryByText('Other collection')).not.toBeInTheDocument()
  })

  it('shows the account before the description without sending an account change', async () => {
    const getAccount = vi.spyOn(accounts, 'get')
    const { onSave, user } = renderSyncedDialog(
      syncedTransaction(),
      { accounts: [{ ...accountFixtures[1], display_name: 'Household', institution_name: 'Alpha Bank', institution_logo_url: '/alpha-bank.png' }] },
    )

    const description = screen.getByRole('textbox', { name: t('transactions.description') })
    const accountName = screen.getByText('Household')
    expect(accountName).toBeVisible()
    expect(description.compareDocumentPosition(accountName)).toBe(Node.DOCUMENT_POSITION_PRECEDING)
    expect(screen.getByAltText('')).toHaveAttribute('src', '/alpha-bank.png')
    expect(screen.getByText('Alpha Bank')).toBeVisible()
    expect(getAccount).not.toHaveBeenCalled()
    expect(screen.queryByRole('combobox', { name: t('transactions.account') })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledOnce()
    expect(onSave.mock.calls[0][0]).not.toHaveProperty('account_id')
  })

  it('retrieves an account absent from the active list and shows its mask when there is no display name', async () => {
    const getAccount = vi.spyOn(accounts, 'get').mockResolvedValue({
      ...accountFixtures[1],
      masked_number: '5678',
    })

    renderSyncedDialog(syncedTransaction(), { accounts: [accountFixtures[0]] })

    expect(await screen.findByText('Alpha Card •••• 5678')).toBeVisible()
    expect(getAccount).toHaveBeenCalledWith('acc-a')
    expect(screen.queryByText(t('transactions.card'))).not.toBeInTheDocument()
  })

  it('shows a missing-account state if the linked account cannot be retrieved', async () => {
    vi.spyOn(accounts, 'get').mockRejectedValue(new Error('Account not found'))

    renderSyncedDialog(syncedTransaction(), { accounts: [] })

    expect(await screen.findByText(t('accounts.notFound'))).toBeVisible()
  })
})

describe('TransactionDialog reporting date override', () => {
  it('submits reporting attribution without mutating the bank date', async () => {
    const { onSave, user } = renderSyncedDialog(syncedTransaction())

    expect(screen.getByDisplayValue('2026-10-01')).toBeDisabled()
    expect(screen.getByRole('combobox', { name: t('transactions.colStatus') })).toBeDisabled()
    expect(screen.getByRole('combobox', { name: t('transactions.colStatus') })).toHaveTextContent(t('transactions.statusPosted'))
    fireEvent.change(
      screen.getByLabelText(t('transactions.reportingDatePlaceholder')),
      { target: { value: '2026-09-30' } },
    )
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledOnce()
    const payload = onSave.mock.calls[0][0]
    expect(payload).toMatchObject({ reporting_date_override: '2026-09-30' })
    expect(payload).not.toHaveProperty('date')
  })

  it('resets reporting attribution to automatic without changing the bank date', async () => {
    const { onSave, user } = renderSyncedDialog(
      syncedTransaction({ reporting_date_override: '2026-09-30' }),
    )

    await user.click(
      screen.getByRole('button', { name: t('transactions.clearReportingDate') }),
    )
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][0]).toMatchObject({ reporting_date_override: null })
    expect(onSave.mock.calls[0][0]).not.toHaveProperty('date')
  })

  it('hides reporting attribution until the synced account is resolved', () => {
    renderSyncedDialog(syncedTransaction(), { accounts: [] })

    expect(
      screen.queryByLabelText(t('transactions.reportingDatePlaceholder')),
    ).not.toBeInTheDocument()
  })
})

describe('TransactionDialog save and next', () => {
  function renderEdit(hasNext: boolean, loading = false) {
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const onSave = vi.fn()
    const utils = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={syncedTransaction()}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={onSave}
        loading={loading}
        error={null}
        isSynced
        hasNext={hasNext}
      />,
    )
    return { ...utils, onSave }
  }

  it('saves with the saveAndNext action when the host has a next row', async () => {
    const { onSave, user } = renderEdit(true)

    await user.click(screen.getByRole('button', { name: t('transactions.saveAndNext') }))

    expect(onSave).toHaveBeenCalledOnce()
    expect(onSave.mock.calls[0][4]).toBe('saveAndNext')
  })

  it('keeps a plain save next to it', async () => {
    const { onSave, user } = renderEdit(true)

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][4]).toBe('save')
  })

  it('drops the previous transaction preview when the next one loads', async () => {
    const { user, rerender } = renderEdit(true)

    await user.click(screen.getByRole('button', { name: 'Preview receipt' }))
    expect(screen.getAllByText('receipt-a.png').length).toBeGreaterThan(0)

    rerender(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={syncedTransaction({ id: 'tx-next' })}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={vi.fn()}
        loading={false}
        error={null}
        isSynced
        hasNext={false}
      />,
    )

    expect(screen.queryByText('receipt-a.png')).not.toBeInTheDocument()
  })

  it('ignores Enter while the host is still busy', async () => {
    const { onSave, user } = renderEdit(true, true)

    await user.type(screen.getByLabelText(t('transactions.description')), '{Enter}')

    expect(onSave).not.toHaveBeenCalled()
  })

  it('offers no save and next without a next row', () => {
    renderEdit(false)

    expect(screen.queryByRole('button', { name: t('transactions.saveAndNext') })).not.toBeInTheDocument()
  })
})

describe('TransactionDialog scroll region gutter (#458)', () => {
  function renderWithScrollbar(scrollbarPx: number) {
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(600)
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(600 - scrollbarPx)
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={syncedTransaction()}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={vi.fn()}
        loading={false}
        error={null}
        isSynced
      />,
    )
    return screen.getByTestId('transaction-form-scroll')
  }

  it('gives the whole end padding back when the scrollbar overlays the content', () => {
    const region = renderWithScrollbar(0)
    expect(region.style.getPropertyValue('--scrollbar-w')).toBe('0px')
  })

  it('leaves room for a classic scrollbar inside the padding', () => {
    const region = renderWithScrollbar(11)
    expect(region.style.getPropertyValue('--scrollbar-w')).toBe('11px')
  })

  it('insets the fields so a focused control keeps its ring', () => {
    const region = renderWithScrollbar(0)
    expect(region.className).toContain('ps-1')
    expect(region.className).toContain('-ms-1')
  })
})

/** Shows the flag state a mounted list query holds, as a page would. */
function FlagConsumer({ queryKey, read }: { queryKey: string[]; read: () => Promise<Transaction> }) {
  const { data } = useQuery({ queryKey, queryFn: read })
  if (!data) return null
  return <p>{`${queryKey[0]}: ${data.is_flagged ? 'flagged' : 'not flagged'}`}</p>
}

describe('TransactionDialog flag (#56)', () => {
  it('refreshes the mounted transaction lists itself when no onIgnoreChanged is passed', async () => {
    const tx = syncedTransaction({ is_flagged: false })
    let stored = tx
    const read = async () => stored
    vi.spyOn(transactions, 'update').mockImplementation(async (_id, body) => {
      stored = { ...stored, is_flagged: body.is_flagged ?? stored.is_flagged }
      return stored
    })
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const { user } = renderWithProviders(
      <>
        <FlagConsumer queryKey={['transactions', 'list']} read={read} />
        <FlagConsumer queryKey={['drill-down', 'expenses']} read={read} />
        <TransactionDialog
          open
          onClose={vi.fn()}
          transaction={tx}
          categories={[]}
          categoryGroups={[]}
          accounts={accountFixtures}
          onSave={vi.fn()}
          loading={false}
          error={null}
          isSynced
        />
      </>,
    )
    expect(await screen.findByText('transactions: not flagged')).toBeInTheDocument()
    expect(await screen.findByText('drill-down: not flagged')).toBeInTheDocument()

    const button = screen.getByRole('button', { name: t('transactions.flagAction') })
    expect(button).not.toHaveAttribute('aria-pressed')
    await user.click(button)

    expect(transactions.update).toHaveBeenCalledWith(tx.id, { is_flagged: true })
    expect(await screen.findByText('transactions: flagged')).toBeInTheDocument()
    expect(await screen.findByText('drill-down: flagged')).toBeInTheDocument()
    // The label already says what a press does now; aria-pressed on top would
    // read as "Unflag, pressed" (#458).
    expect(
      await screen.findByRole('button', { name: t('transactions.unflagAction') }),
    ).not.toHaveAttribute('aria-pressed')
  })

  it('sets a reminder date and note on the flag, each saved on its own', async () => {
    vi.setSystemTime(new Date('2026-10-20T12:00:00'))
    const tx = syncedTransaction({ is_flagged: true })
    let stored = tx
    vi.spyOn(transactions, 'update').mockImplementation(async (_id, body) => {
      stored = { ...stored, ...body } as Transaction
      return stored
    })
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const { user } = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={tx}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={vi.fn()}
        loading={false}
        error={null}
        isSynced
      />,
    )

    expect(await screen.findByTestId('flag-reminder')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('transactions.flagPreset.nextWeek') }))
    expect(transactions.update).toHaveBeenCalledWith(tx.id, { flag_due_date: '2026-10-27' })

    const note = screen.getByLabelText(t('transactions.flagNote'))
    await user.type(note, 'ask for the refund{Enter}')
    expect(transactions.update).toHaveBeenLastCalledWith(tx.id, { flag_note: 'ask for the refund' })
    vi.useRealTimers()
  })

  it('hides the reminder once the flag is removed', async () => {
    const tx = syncedTransaction({ is_flagged: true, flag_due_date: '2026-10-27', flag_note: 'call the shop' })
    vi.spyOn(transactions, 'update').mockResolvedValue({
      ...tx, is_flagged: false, flag_due_date: null, flag_note: null,
    })
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const { user } = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={tx}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={vi.fn()}
        loading={false}
        error={null}
        isSynced
      />,
    )

    expect(await screen.findByDisplayValue('call the shop')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('transactions.unflagAction') }))

    await waitFor(() => expect(screen.queryByTestId('flag-reminder')).not.toBeInTheDocument())
  })
})

describe('TransactionDialog paid mark (#15)', () => {
  it('marks the row paid from the footer, without saving the form', async () => {
    const tx = syncedTransaction({ is_paid: false })
    let stored = tx
    vi.spyOn(transactions, 'update').mockImplementation(async (_id, body) => {
      stored = { ...stored, is_paid: body.is_paid ?? stored.is_paid }
      return stored
    })
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const onSave = vi.fn()
    const { user } = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={tx}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={onSave}
        loading={false}
        error={null}
        isSynced
      />,
    )

    await user.click(await screen.findByRole('button', { name: t('transactions.markPaid') }))

    expect(transactions.update).toHaveBeenCalledWith(tx.id, { is_paid: true })
    expect(
      await screen.findByRole('button', { name: t('transactions.markUnpaid') }),
    ).toBeInTheDocument()
    // The mark is its own save: the dialog form never goes out with it.
    expect(onSave).not.toHaveBeenCalled()
  })
})

it('shows the bank’s own category when the provider sent one', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture(null, {
        source: 'sync',
        provider_category: 'Groceries',
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={vi.fn()}
      loading={false}
      error={null}
      isSynced
    />,
  )

  expect(
    await screen.findByText(`${t('transactions.providerCategory')}: Groceries`),
  ).toBeInTheDocument()
})

it('names the existing-rule picker after the field and the chosen rule', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const groceriesRule: Rule = {
    id: 'rule-groceries',
    user_id: 'synthetic-user',
    name: 'Groceries rule',
    conditions_op: 'and',
    conditions: [{ field: 'description', op: 'contains', value: 'market' }],
    actions: [{ op: 'set_category', value: 'cat-food' }],
    priority: 0,
    is_active: true,
  }
  vi.spyOn(rules, 'list').mockResolvedValue([groceriesRule])
  vi.spyOn(categories, 'listIncludingHidden').mockResolvedValue([])
  vi.spyOn(categoryGroups, 'listIncludingHidden').mockResolvedValue([])

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture(null, {
        id: 'tx-rule-source',
        description: 'Market run',
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onCreateRule={vi.fn()}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.ruleActions') }))
  await user.click(await screen.findByRole('menuitem', { name: t('transactions.addToExistingRule') }))

  // A <label for> naming a <button> does not name it, so the button carries the
  // label and the selected rule: losing either leaves the field unannounced.
  expect(await screen.findByRole('button', {
    name: `${t('transactions.existingRule')} ${groceriesRule.name}`,
  })).toBeInTheDocument()
})

describe('TransactionDialog conversion of an existing row (#440)', () => {
  // Another member's row comes converted to this viewer's currency; the
  // dialog must not send that figure back unless the user changed it.
  function renderForeignRow() {
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const onSave = vi.fn()
    const rendered = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={transferLegFixture(null, {
          id: 'tx-440',
          description: 'Groceries',
          amount: 300,
          currency: 'BRL',
          source: 'manual',
          amount_primary: 62.4,
          fx_rate_used: 0.208,
        })}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={onSave}
        loading={false}
        error={null}
      />,
    )
    return { ...rendered, onSave }
  }

  it('leaves an untouched conversion out of the save', async () => {
    const { user, onSave } = renderForeignRow()

    await user.type(screen.getByLabelText(t('transactions.description')), ' renamed')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    const payload = onSave.mock.calls[0][0]
    expect(payload).toMatchObject({ description: 'Groceries renamed' })
    expect(payload).not.toHaveProperty('amount_primary')
    expect(payload).not.toHaveProperty('fx_rate_used')
  })

  it('sends a conversion the user typed', async () => {
    const { user, onSave } = renderForeignRow()

    const converted = screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))
    await user.clear(converted)
    await user.type(converted, '66')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][0]).toMatchObject({ amount_primary: 66 })
  })
})

describe('TransactionDialog moving only the date of a conversion (#481)', () => {
  // The conversion fields come filled with the row's own figure, so a save
  // that did not touch them must not send them: the server read them as a
  // typed figure and froze the old day's rate.
  function renderRow(fxTyped = true) {
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const onSave = vi.fn()
    const rendered = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={transferLegFixture(null, {
          id: 'tx-481',
          description: 'Market run',
          amount: 300,
          currency: 'BRL',
          source: 'manual',
          date: '2026-11-20',
          amount_primary: 62.4,
          fx_rate_used: 0.208,
          fx_typed: fxTyped,
        })}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={onSave}
        loading={false}
        error={null}
      />,
    )
    return { ...rendered, onSave }
  }

  it('leaves the conversion out so the new date sets the rate', async () => {
    const { user, onSave } = renderRow()

    fireEvent.change(screen.getByLabelText('date'), { target: { value: '2026-10-15' } })
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    const payload = onSave.mock.calls[0][0]
    expect(payload).toMatchObject({ date: '2026-10-15' })
    expect(payload).not.toHaveProperty('amount_primary')
    expect(payload).not.toHaveProperty('fx_rate_used')
  })

  it('sends a conversion typed together with the new date', async () => {
    const { user, onSave } = renderRow()

    fireEvent.change(screen.getByLabelText('date'), { target: { value: '2026-10-15' } })
    const converted = screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))
    await user.clear(converted)
    await user.type(converted, '66')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][0]).toMatchObject({ date: '2026-10-15', amount_primary: 66 })
  })

  it('sends the conversion it shows when only the amount changes (#482)', async () => {
    const { user, onSave } = renderRow()

    const amount = screen.getByLabelText(t('transactions.amount'))
    await user.clear(amount)
    await user.type(amount, '400')
    const converted = screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))
    expect(converted).toHaveValue('83.2')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][0]).toMatchObject({
      amount: 400,
      amount_primary: 83.2,
      fx_rate_used: 0.208,
    })
  })

  // A conversion that came from a rate is not the owner's figure: it follows
  // the date and the amount, so the server works it out again (#483).
  it('lets a derived conversion follow a new date and amount', async () => {
    const { user, onSave } = renderRow(false)

    fireEvent.change(screen.getByLabelText('date'), { target: { value: '2026-10-15' } })
    const amount = screen.getByLabelText(t('transactions.amount'))
    await user.clear(amount)
    await user.type(amount, '600')
    // The old day's rate says nothing about the new date.
    expect(screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))).toHaveValue('')
    expect(screen.getByLabelText(t('transactions.exchangeRate'))).toHaveValue('')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    const payload = onSave.mock.calls[0][0]
    expect(payload).toMatchObject({ date: '2026-10-15', amount: 600 })
    expect(payload).not.toHaveProperty('amount_primary')
    expect(payload).not.toHaveProperty('fx_rate_used')
  })

  it('keeps a derived conversion derived when only the amount changes', async () => {
    const { user, onSave } = renderRow(false)

    const amount = screen.getByLabelText(t('transactions.amount'))
    await user.clear(amount)
    await user.type(amount, '400')
    // Same day, same rate: the figure shown is the one the server derives.
    expect(screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))).toHaveValue('83.2')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    const payload = onSave.mock.calls[0][0]
    expect(payload).toMatchObject({ amount: 400 })
    expect(payload).not.toHaveProperty('amount_primary')
    expect(payload).not.toHaveProperty('fx_rate_used')
  })

  it('sends a rate typed on a derived row with a new date', async () => {
    const { user, onSave } = renderRow(false)

    fireEvent.change(screen.getByLabelText('date'), { target: { value: '2026-10-15' } })
    await user.type(screen.getByLabelText(t('transactions.exchangeRate')), '0.25')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][0]).toMatchObject({
      date: '2026-10-15',
      amount_primary: 75,
      fx_rate_used: 0.25,
    })
  })
})

describe('TransactionDialog duplicate draft conversion (#481)', () => {
  // A duplicate opens as a new row seeded from the previous payload, so the
  // conversion fields already hold the figures the user chose to copy: the
  // save must carry them instead of letting the server derive them again.
  function renderDuplicate() {
    vi.spyOn(currencies, 'list').mockResolvedValue([])
    vi.spyOn(payees, 'list').mockResolvedValue([])
    vi.spyOn(groups, 'list').mockResolvedValue([])
    const onSave = vi.fn()
    const rendered = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={null}
        duplicateDraft={{
          account_id: 'acc-z',
          description: 'Market run',
          amount: 300,
          currency: 'BRL',
          date: '2026-11-20',
          amount_primary: 62.4,
          fx_rate_used: 0.208,
        }}
        categories={[]}
        categoryGroups={[]}
        accounts={accountFixtures}
        onSave={onSave}
        loading={false}
        error={null}
      />,
    )
    return { ...rendered, onSave }
  }

  it('saves the conversion the duplicate carries', async () => {
    const { user, onSave } = renderDuplicate()

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave.mock.calls[0][0]).toMatchObject({
      amount: 300,
      amount_primary: 62.4,
      fx_rate_used: 0.208,
    })
  })
})

it('renders loan breakdown and localized loan_kind badge for an unsecured student loan and saves allocation', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const listAssets = vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 200,
    interest_total: 50,
    principal_percentage: 80,
    interest_percentage: 20,
  })
  const studentLoan = {
    id: 'loan-student',
    name: 'College Debt',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: null,
    loan_kind: 'student',
  } as Account

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, studentLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))

  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!
  expect(within(breakdownSection).getByText('College Debt')).toBeInTheDocument()
  expect(within(breakdownSection).getByText(t('accounts.loanKinds.student'))).toBeInTheDocument()
  expect(listAssets).not.toHaveBeenCalled()

  await user.type(within(breakdownSection).getByLabelText(t('transactions.mortgagePrincipal')), '200')
  await user.type(within(breakdownSection).getByLabelText(t('transactions.mortgageInterest')), '50')
  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))

  expect(replaceAllocations).toHaveBeenCalledWith('tx-1160-leg', [
    { loan_account_id: 'loan-student', principal_amount: 200, interest_amount: 50 },
  ])
})

it('shows live fees percentage and saves fees_amount when fees are entered in a loan breakdown', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    fees_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
    fees_percentage: 0,
  })
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 175,
    interest_total: 50,
    fees_total: 25,
    principal_percentage: 70,
    interest_percentage: 20,
    fees_percentage: 10,
  })
  const studentLoan = {
    id: 'loan-student',
    name: 'College Debt',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: null,
    loan_kind: 'student',
  } as Account

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, studentLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!

  await user.type(within(breakdownSection).getByLabelText(t('transactions.mortgagePrincipal')), '175')
  await user.type(within(breakdownSection).getByLabelText(t('transactions.mortgageInterest')), '50')

  // Fees is read-only and computed as the additive excess on top of the mortgage installment (250 - 225 = 25)
  const feesInput = within(breakdownSection).getByLabelText(t('transactions.mortgageFees'))
  expect(feesInput).toHaveValue('25.00')
  expect(feesInput).toHaveAttribute('readonly')

  expect(breakdownSection).toHaveTextContent(
    t('transactions.mortgageSplitPercentagesWithFees', {
      principal: '70.0',
      interest: '20.0',
      fees: '10.0',
    }),
  )

  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))
  expect(replaceAllocations).toHaveBeenCalledWith('tx-1160-leg', [
    { loan_account_id: 'loan-student', principal_amount: 175, interest_amount: 50, fees_amount: 25 },
  ])
})

it('pre-populates scheduled principal and interest from loan schedule and computes fees as additive excess', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    fees_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
    fees_percentage: 0,
  })
  vi.spyOn(accounts, 'loanSchedule').mockResolvedValue({
    account_id: 'loan-mortgage',
    currency: 'USD',
    current_debt: 100000,
    configured: true,
    missing: [],
    monthly_payment: 230,
    payments_due: 1,
    remaining_payments: 240,
    next_payment: null,
    scheduled_balance: 99820,
    ahead_by: 0,
    total_interest: 50000,
    total_paid: 0,
    payoff_date: '2046-10-05',
    projected_payoff_date: '2046-10-05',
    paid_off: false,
    installments: [
      {
        number: 1,
        due_date: '2026-10-05',
        payment: 230,
        principal: 180,
        interest: 50,
        balance: 99820,
      },
    ],
  })
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 180,
    interest_total: 50,
    fees_total: 20,
    principal_percentage: 72,
    interest_percentage: 20,
    fees_percentage: 8,
  })
  const mortgageLoan = {
    id: 'loan-mortgage',
    name: 'Home Mortgage',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: null,
    loan_kind: 'mortgage',
  } as Account

  const tx = transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null, date: '2026-10-05' })
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={tx}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, mortgageLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!

  // Matched installment #1 is displayed with the user's date locale
  expect(await within(breakdownSection).findByText(/#1 \(10\/5\/2026\)/)).toBeInTheDocument()

  // Pre-populated with scheduled principal (180.00), interest (50.00), and additive excess fees (20.00)
  expect(within(breakdownSection).getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue('180.00')
  expect(within(breakdownSection).getByLabelText(t('transactions.mortgageInterest'))).toHaveValue('50.00')
  const feesInput = within(breakdownSection).getByLabelText(t('transactions.mortgageFees'))
  expect(feesInput).toHaveValue('20.00')
  expect(feesInput).toHaveAttribute('readonly')

  expect(breakdownSection).toHaveTextContent(
    t('transactions.mortgageSplitPercentagesWithFees', {
      principal: '72.0',
      interest: '20.0',
      fees: '8.0',
    }),
  )

  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))
  expect(replaceAllocations).toHaveBeenCalledWith('tx-1160-leg', [
    { loan_account_id: 'loan-mortgage', principal_amount: 180, interest_amount: 50, fees_amount: 20 },
  ])
})

it('hides loan breakdown and skips mortgagePayments.get when loans use a different currency', () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const getAllocations = vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const eurStudentLoan = {
    id: 'loan-student-eur',
    name: 'Euro Student Loan',
    type: 'loan',
    currency: 'EUR',
    secured_asset_id: null,
    loan_kind: 'student',
  } as Account

  renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, eurStudentLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  expect(screen.queryByRole('button', { name: t('transactions.mortgageAllocation') })).not.toBeInTheDocument()
  expect(getAllocations).not.toHaveBeenCalled()
})

it('shows propertyName for a secured loan and loan_kind badge for an unsecured loan together', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([{ id: 'property-1', name: 'Main House' } as never])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-1160-leg',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const securedLoan = {
    id: 'loan-1',
    name: 'Mortgage',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: 'property-1',
    loan_kind: 'mortgage',
  } as Account
  const personalLoan = {
    id: 'loan-2',
    name: 'Personal Credit',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: null,
    loan_kind: 'personal',
  } as Account

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('pair-1160', { source: 'sync', transfer_pair_id: null })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, securedLoan, personalLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))

  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!
  expect(await within(breakdownSection).findByText(/Main House/)).toBeInTheDocument()
  expect(within(breakdownSection).getByText(t('accounts.loanKinds.personal'))).toBeInTheDocument()
  expect(within(breakdownSection).queryByText(t('accounts.loanKinds.mortgage'))).not.toBeInTheDocument()
})

it('sends Hide from dashboard only when the checkbox changed (#2056)', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const onSave = vi.fn()
  const dialog = (hidden: boolean) => (
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-yield', type: 'credit', amount: 3.34, source: 'sync', transfer_pair_id: null,
        hide_from_dashboard: hidden,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={accountFixtures}
      onSave={onSave}
      loading={false}
      error={null}
      isSynced
    />
  )
  const { user, rerender } = renderWithProviders(dialog(false))
  // A rule saved from the dialog hides the row, and the refetch reaches the
  // open dialog: an untouched checkbox must not send the old value back.
  rerender(dialog(true))
  // The untouched checkbox follows the refreshed row.
  expect(screen.getByRole('checkbox', { name: new RegExp(t('transactions.hideFromDashboard')) })).toBeChecked()
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('hide_from_dashboard')

  await user.click(screen.getByRole('checkbox', { name: new RegExp(t('transactions.hideFromDashboard')) }))
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await vi.waitFor(() => expect(onSave).toHaveBeenCalledTimes(2))
  expect(onSave.mock.calls[1][0].hide_from_dashboard).toBe(false)
})

it('allows editing fees on a generated/manual loan payment and updates the transaction amount on save', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-gen-1',
    payment_amount: 230,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [
      {
        loan_account_id: 'loan-mortgage',
        loan_name: 'Home Mortgage',
        principal_amount: 180,
        interest_amount: 50,
        fees_amount: 0,
        payment_amount: 230,
        principal_percentage: 78.3,
        interest_percentage: 21.7,
        fees_percentage: 0,
        bank_managed: false,
        historical: false,
      },
    ],
    principal_total: 180,
    interest_total: 50,
    fees_total: 0,
    principal_percentage: 78.3,
    interest_percentage: 21.7,
    fees_percentage: 0,
  })
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-gen-1',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [
      {
        loan_account_id: 'loan-mortgage',
        loan_name: 'Home Mortgage',
        principal_amount: 180,
        interest_amount: 50,
        fees_amount: 20,
        payment_amount: 250,
        principal_percentage: 72,
        interest_percentage: 20,
        fees_percentage: 8,
        bank_managed: false,
        historical: false,
      },
    ],
    principal_total: 180,
    interest_total: 50,
    fees_total: 20,
    principal_percentage: 72,
    interest_percentage: 20,
    fees_percentage: 8,
  })
  const mortgageLoan = {
    id: 'loan-mortgage',
    name: 'Home Mortgage',
    type: 'loan',
    currency: 'USD',
    secured_asset_id: null,
    loan_kind: 'mortgage',
  } as Account

  const tx = transferLegFixture('unused', {
    id: 'tx-gen-1',
    amount: 230,
    source: 'loan_generated',
    transfer_pair_id: null,
  })

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={tx}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, mortgageLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  const breakdownSection = (await screen.findByRole('button', { name: new RegExp(t('transactions.mortgageAllocation')) }))
    .closest('section')!

  const feesInput = await within(breakdownSection).findByLabelText(t('transactions.mortgageFees'))
  expect(feesInput).not.toHaveAttribute('readonly')

  await user.type(feesInput, '20')
  expect(within(breakdownSection).getByLabelText(t('transactions.mortgagePrincipal'))).toHaveValue('180.00')
  expect(within(breakdownSection).getByLabelText(t('transactions.mortgageInterest'))).toHaveValue('50.00')
  expect(breakdownSection).toHaveTextContent(
    t('transactions.mortgagePaymentTotalWillUpdate', {
      total: '250.00',
      payment: '230.00',
      currency: 'USD',
    }),
  )
  expect(breakdownSection).toHaveTextContent(
    t('transactions.mortgageSplitPercentagesWithFees', {
      principal: '72.0',
      interest: '20.0',
      fees: '8.0',
    }),
  )

  const saveBreakdownBtn = within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') })
  expect(saveBreakdownBtn).not.toBeDisabled()
  await user.click(saveBreakdownBtn)

  expect(replaceAllocations).toHaveBeenCalledWith(
    'tx-gen-1',
    [{ loan_account_id: 'loan-mortgage', principal_amount: 180, interest_amount: 50, fees_amount: 20 }],
    { updatePaymentAmount: true },
  )
  // The main TransactionDialog Amount input updates immediately to reflect the new total (250).
  await waitFor(() => {
    expect(screen.getByLabelText(new RegExp(t('transactions.amount')))).toHaveValue('250')
  })
})

it('truncates long loan and property names in the mortgage breakdown editor', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  const longLoanName = 'VeryLongLoanDisplayNameWithoutSpaces'.repeat(5)
  const longPropertyName = 'VeryLongPropertyAssetNameWithoutSpaces'.repeat(4)
  vi.spyOn(assets, 'list').mockResolvedValue([
    { id: 'prop-long', name: longPropertyName, type: 'real_estate' } as never,
  ])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-long-loan',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [
      {
        loan_account_id: 'loan-long',
        loan_name: longLoanName,
        principal_amount: 200,
        interest_amount: 50,
        fees_amount: 0,
        payment_amount: 250,
        principal_percentage: 80,
        interest_percentage: 20,
        fees_percentage: 0,
        bank_managed: false,
        historical: false,
      },
    ],
    principal_total: 200,
    interest_total: 50,
    fees_total: 0,
    principal_percentage: 80,
    interest_percentage: 20,
    fees_percentage: 0,
  })
  const longLoan = {
    id: 'loan-long',
    name: 'Bank Loan Name',
    display_name: longLoanName,
    type: 'loan',
    currency: 'USD',
    secured_asset_id: 'prop-long',
  } as Account

  renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-long-loan',
        amount: 250,
        source: 'manual',
        transfer_pair_id: null,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, longLoan]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  const breakdownSection = (
    await screen.findByRole('button', { name: new RegExp(t('transactions.mortgageAllocation')) })
  ).closest('section')!
  const loanHeading = await within(breakdownSection).findByText(longLoanName)
  expect(loanHeading.className).toContain('truncate')
  expect(loanHeading.className).toContain('min-w-0')
  const propertyLabel = await within(breakdownSection).findByText(`· ${longPropertyName}`)
  expect(propertyLabel.className).toContain('truncate')
  expect(propertyLabel.className).toContain('min-w-0')
})

it('shows only the owning loan breakdown on an allocated mortgage payment when multiple loans exist', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-series-a-1',
    payment_amount: 836.44,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [
      {
        loan_account_id: 'loan-a',
        loan_name: 'Mortgage Alpha',
        principal_amount: 169.77,
        interest_amount: 666.67,
        fees_amount: 0,
        payment_amount: 836.44,
        principal_percentage: 20.3,
        interest_percentage: 79.7,
        fees_percentage: 0,
        bank_managed: false,
        historical: false,
      },
    ],
    principal_total: 169.77,
    interest_total: 666.67,
    fees_total: 0,
    principal_percentage: 20.3,
    interest_percentage: 79.7,
    fees_percentage: 0,
  })
  const loanScheduleSpy = vi.spyOn(accounts, 'loanSchedule').mockResolvedValue({
    account_id: 'loan-a',
    currency: 'USD',
    current_debt: 99830.23,
    configured: true,
    missing: [],
    monthly_payment: 836.44,
    payments_due: 1,
    remaining_payments: 239,
    next_payment: null,
    scheduled_balance: 99830.23,
    ahead_by: 0,
    total_interest: 100745.6,
    total_paid: 200745.6,
    payoff_date: '2046-01-10',
    projected_payoff_date: '2046-01-10',
    paid_off: false,
    installments: [
      {
        number: 1,
        due_date: '2026-01-10',
        payment: 836.44,
        interest: 666.67,
        principal: 169.77,
        balance: 99830.23,
      },
    ],
  })
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-series-a-1',
    payment_amount: 856.44,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [
      {
        loan_account_id: 'loan-a',
        loan_name: 'Mortgage Alpha',
        principal_amount: 169.77,
        interest_amount: 666.67,
        fees_amount: 20,
        payment_amount: 856.44,
        principal_percentage: 19.8,
        interest_percentage: 77.8,
        fees_percentage: 2.3,
        bank_managed: false,
        historical: false,
      },
    ],
    principal_total: 169.77,
    interest_total: 666.67,
    fees_total: 20,
    principal_percentage: 19.8,
    interest_percentage: 77.8,
    fees_percentage: 2.3,
  })
  const loanA = {
    id: 'loan-a',
    name: 'Mortgage Alpha',
    type: 'loan',
    currency: 'USD',
    loan_kind: 'mortgage',
  } as Account
  const loanB = {
    id: 'loan-b',
    name: 'Mortgage Beta',
    type: 'loan',
    currency: 'USD',
    loan_kind: 'mortgage',
  } as Account

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-series-a-1',
        amount: 836.44,
        date: '2026-01-10',
        source: 'loan_generated',
        transfer_pair_id: null,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, loanA, loanB]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  const breakdownSection = (
    await screen.findByRole('button', { name: new RegExp(t('transactions.mortgageAllocation')) })
  ).closest('section')!

  expect(await within(breakdownSection).findByText('Mortgage Alpha')).toBeInTheDocument()
  expect(within(breakdownSection).queryByText('Mortgage Beta')).not.toBeInTheDocument()
  // Schedule is only queried for Mortgage Alpha, never for the unrelated Mortgage Beta.
  expect(loanScheduleSpy).toHaveBeenCalledWith('loan-a')
  expect(loanScheduleSpy).not.toHaveBeenCalledWith('loan-b')

  await user.type(within(breakdownSection).getByLabelText(t('transactions.mortgageFees')), '20')
  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))

  expect(replaceAllocations).toHaveBeenCalledWith(
    'tx-series-a-1',
    [{ loan_account_id: 'loan-a', principal_amount: 169.77, interest_amount: 666.67, fees_amount: 20 }],
    { updatePaymentAmount: true },
  )
})

it('omits untouched loans when saving a breakdown on an unallocated transaction with multiple loans', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-manual-multi',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-manual-multi',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [
      {
        loan_account_id: 'loan-a',
        loan_name: 'Mortgage Alpha',
        principal_amount: 200,
        interest_amount: 50,
        fees_amount: 0,
        payment_amount: 250,
        principal_percentage: 80,
        interest_percentage: 20,
        fees_percentage: 0,
        bank_managed: false,
        historical: false,
      },
    ],
    principal_total: 200,
    interest_total: 50,
    fees_total: 0,
    principal_percentage: 80,
    interest_percentage: 20,
    fees_percentage: 0,
  })
  const loanA = {
    id: 'loan-a',
    name: 'Mortgage Alpha',
    type: 'loan',
    currency: 'USD',
    loan_kind: 'mortgage',
  } as Account
  const loanB = {
    id: 'loan-b',
    name: 'Mortgage Beta',
    type: 'loan',
    currency: 'USD',
    loan_kind: 'mortgage',
  } as Account

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-manual-multi',
        amount: 250,
        date: '2026-01-10',
        source: 'manual',
        transfer_pair_id: null,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, loanA, loanB]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!

  const alphaCard = within(breakdownSection).getByText('Mortgage Alpha').closest('div')!.parentElement!
  await user.type(within(alphaCard).getByLabelText(t('transactions.mortgagePrincipal')), '200')
  await user.type(within(alphaCard).getByLabelText(t('transactions.mortgageInterest')), '50')
  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))

  expect(replaceAllocations).toHaveBeenCalledWith(
    'tx-manual-multi',
    [{ loan_account_id: 'loan-a', principal_amount: 200, interest_amount: 50 }],
  )
})

it('does not pre-populate both loans with the full payment amount when two scheduled loans exist', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(assets, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-two-loans',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
  })
  vi.spyOn(accounts, 'loanSchedule').mockImplementation(async (loanId) => ({
    account_id: loanId,
    currency: 'USD',
    current_debt: 10000,
    configured: true,
    missing: [],
    monthly_payment: 250,
    payments_due: 1,
    remaining_payments: 39,
    next_payment: null,
    scheduled_balance: 10000,
    ahead_by: 0,
    total_interest: 1000,
    total_paid: 11000,
    payoff_date: '2029-01-10',
    projected_payoff_date: '2029-01-10',
    paid_off: false,
    installments: [
      {
        number: 1,
        due_date: '2026-01-10',
        payment: 250,
        interest: 50,
        principal: 200,
        balance: 9800,
      },
    ],
  }))
  const replaceAllocations = vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-two-loans',
    payment_amount: 250,
    currency: 'USD',
    payment_account_name: 'Zeta Bank',
    allocations: [],
    principal_total: 200,
    interest_total: 50,
    fees_total: 0,
    principal_percentage: 80,
    interest_percentage: 20,
    fees_percentage: 0,
  })
  const loanA = {
    id: 'loan-a',
    name: 'Mortgage Alpha',
    type: 'loan',
    currency: 'USD',
    loan_kind: 'mortgage',
  } as Account
  const loanB = {
    id: 'loan-b',
    name: 'Mortgage Beta',
    type: 'loan',
    currency: 'USD',
    loan_kind: 'mortgage',
  } as Account

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-two-loans',
        amount: 250,
        date: '2026-01-10',
        source: 'manual',
        transfer_pair_id: null,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={[...accountFixtures, loanA, loanB]}
      onSave={vi.fn()}
      loading={false}
      error={null}
    />,
  )

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!

  // Neither loan starts pre-filled with 250 (which would sum to 500 and double the payment).
  for (const input of within(breakdownSection).getAllByLabelText(t('transactions.mortgagePrincipal'))) {
    expect(input).toHaveValue('')
  }
  expect(breakdownSection).toHaveTextContent(
    t('transactions.mortgagePaymentTotal', { total: '0.00', payment: '250.00', currency: 'USD' }),
  )

  // Splitting 250 across both loans (100+25 on Alpha, 100+25 on Beta) keeps total at 250 (no updatePaymentAmount).
  const alphaCard = within(breakdownSection).getByText('Mortgage Alpha').closest('div')!.parentElement!
  const betaCard = within(breakdownSection).getByText('Mortgage Beta').closest('div')!.parentElement!
  await user.type(within(alphaCard).getByLabelText(t('transactions.mortgagePrincipal')), '100')
  await user.type(within(alphaCard).getByLabelText(t('transactions.mortgageInterest')), '25')
  await user.type(within(betaCard).getByLabelText(t('transactions.mortgagePrincipal')), '100')
  await user.type(within(betaCard).getByLabelText(t('transactions.mortgageInterest')), '25')

  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))
  expect(replaceAllocations).toHaveBeenCalledWith('tx-two-loans', [
    { loan_account_id: 'loan-a', principal_amount: 100, interest_amount: 25 },
    { loan_account_id: 'loan-b', principal_amount: 100, interest_amount: 25 },
  ])
})

it('updates converted amount from typed exchange rate when mortgage breakdown raises payment amount', async () => {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(mortgagePayments, 'get').mockResolvedValue({
    payment_transaction_id: 'tx-eur-mortgage',
    payment_amount: 230,
    currency: 'EUR',
    payment_account_name: 'Euro Bank',
    allocations: [],
    principal_total: 0,
    interest_total: 0,
    fees_total: 0,
    principal_percentage: 0,
    interest_percentage: 0,
    fees_percentage: 0,
  })
  vi.spyOn(accounts, 'loanSchedule').mockResolvedValue({
    account_id: 'loan-eur',
    currency: 'EUR',
    current_debt: 10000,
    configured: true,
    missing: [],
    monthly_payment: 250,
    payments_due: 1,
    remaining_payments: 59,
    next_payment: null,
    scheduled_balance: 10000,
    ahead_by: 0,
    total_interest: 1000,
    total_paid: 11000,
    payoff_date: '2031-01-10',
    projected_payoff_date: '2031-01-10',
    paid_off: false,
    installments: [
      {
        number: 1,
        due_date: '2026-01-10',
        payment: 250,
        interest: 50,
        principal: 200,
        balance: 9800,
      },
    ],
  })
  vi.spyOn(mortgagePayments, 'replace').mockResolvedValue({
    payment_transaction_id: 'tx-eur-mortgage',
    payment_amount: 250,
    currency: 'EUR',
    payment_account_name: 'Euro Bank',
    allocations: [
      {
        id: 'alloc-eur-1',
        loan_account_id: 'loan-eur',
        loan_account_name: 'Euro Mortgage',
        principal_amount: 200,
        interest_amount: 50,
        fees_amount: 0,
        loan_transaction_id: 'loan-tx-1',
      },
    ],
    principal_total: 200,
    interest_total: 50,
    fees_total: 0,
    principal_percentage: 80,
    interest_percentage: 20,
    fees_percentage: 0,
  })

  const euroChecking = {
    id: 'acc-eur',
    name: 'Euro Bank',
    type: 'checking',
    currency: 'EUR',
    balance: 1000,
    current_balance: 1000,
    is_closed: false,
    connection_id: null,
  } as Account
  const euroLoan = {
    id: 'loan-eur',
    name: 'Euro Mortgage',
    type: 'loan',
    currency: 'EUR',
    loan_kind: 'mortgage',
  } as Account
  const onSave = vi.fn()

  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={transferLegFixture('unused', {
        id: 'tx-eur-mortgage',
        account_id: 'acc-eur',
        amount: 230,
        currency: 'EUR',
        amount_primary: 253,
        fx_rate_used: 1.1,
        fx_typed: true,
        date: '2026-01-10',
        source: 'manual',
        transfer_pair_id: null,
      })}
      categories={[]}
      categoryGroups={[]}
      accounts={[euroChecking, euroLoan]}
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )

  expect(screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))).toHaveValue('253')

  await user.click(await screen.findByRole('button', { name: t('transactions.mortgageAllocation') }))
  const breakdownSection = screen
    .getByRole('button', { name: t('transactions.mortgageAllocation') })
    .closest('section')!
  await user.click(within(breakdownSection).getByRole('button', { name: t('transactions.saveMortgageAllocation') }))

  await waitFor(() => {
    expect(screen.getByLabelText(t('transactions.amount'))).toHaveValue('250')
    expect(screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))).toHaveValue('275')
  })

  await user.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenCalledTimes(1)
  expect(onSave.mock.calls[0][0]).toMatchObject({
    amount: 250,
    amount_primary: 275,
    fx_rate_used: 1.1,
  })
})
