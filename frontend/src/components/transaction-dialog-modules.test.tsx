/**
 * The transaction form reads payees, rules and groups, each a module of its
 * own. On a managed instance a module can be off, and its routes then answer
 * 404: the form must neither ask for that data nor offer a control that
 * would call it (the payee picker came up empty and "create payee" failed).
 */
import { screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { currencies, fiscal, goals, groups, payees, rules } from '@/lib/api'
import type { ModuleId } from '@/lib/modules'
import { renderWithProviders, t } from '@/test/utils'
import type { Transaction } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

afterEach(() => vi.restoreAllMocks())

const TX = {
  id: 'tx-1', user_id: 'user-1', account_id: 'acc-1', description: 'Bakery',
  category_id: null, category: null, external_id: null, original_description: null,
  amount: 42, currency: 'USD', date: '2026-11-20', type: 'debit', source: 'manual',
  status: 'posted', payee: null, payee_id: null, payee_name: null, notes: null,
  transfer_pair_id: null, transfer_counterpart: null, amount_primary: null,
  fx_rate_used: null, fx_fallback: false, installment_number: null,
  total_installments: null, installment_total_amount: null,
  installment_purchase_date: null, installment_series_id: null, bill_id: null,
  effective_bill_date: null, reporting_date_override: null, splits: [],
  is_ignored: false, exclude_from_pnl: false, is_flagged: false, is_paid: true,
} as unknown as Transaction

function renderWith(off: ModuleId[], transaction: Transaction | null = null) {
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  const listPayees = vi.spyOn(payees, 'list').mockResolvedValue([])
  const listGroups = vi.spyOn(groups, 'list').mockResolvedValue([])
  const listRules = vi.spyOn(rules, 'list').mockResolvedValue([])
  const listGoals = vi.spyOn(goals, 'list').mockResolvedValue([])
  vi.spyOn(fiscal, 'taxIdKinds').mockResolvedValue({ jurisdiction: null, kinds: [], jurisdictions: [] })
  const workspace = { canWrite: true, hasModule: (id: ModuleId) => !off.includes(id) }
  renderWithProviders(
    <WorkspaceContext.Provider
      value={workspace as unknown as React.ContextType<typeof WorkspaceContext>}
    >
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={transaction}
        categories={[]}
        categoryGroups={[]}
        accounts={[{ id: 'acc-1', name: 'Checking', type: 'checking', currency: 'USD' }]}
        onSave={vi.fn()}
        onCreateRule={vi.fn()}
        onMakeRecurring={vi.fn()}
        loading={false}
        error={null}
      />
    </WorkspaceContext.Provider>,
  )
  return { listPayees, listGroups, listRules, listGoals }
}

describe('TransactionDialog with modules off', () => {
  it('offers the payee picker and the group split when their modules are on', async () => {
    const { listPayees, listGroups } = renderWith([])

    expect(await screen.findByText(t('payees.payee'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('payees.add') })).toBeInTheDocument()
    await waitFor(() => expect(listPayees).toHaveBeenCalled())
    await waitFor(() => expect(listGroups).toHaveBeenCalled())
  })

  it('neither reads nor offers payees or groups when those modules are off', async () => {
    const { listPayees, listGroups } = renderWith(['payees', 'split_groups'])

    // The form is up: its account picker is drawn.
    expect(await screen.findByLabelText(t('transactions.account'))).toBeInTheDocument()
    expect(screen.queryByText(t('payees.payee'))).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('payees.add') })).not.toBeInTheDocument()
    expect(listPayees).not.toHaveBeenCalled()
    expect(listGroups).not.toHaveBeenCalled()
  })

  it('offers the rule actions only when the rules module is on', async () => {
    const on = renderWith([], TX)
    expect(await screen.findByRole('button', { name: t('transactions.createRule') })).toBeInTheDocument()
    await waitFor(() => expect(on.listRules).toHaveBeenCalled())
  })

  it('hides the rule actions and skips the rules list when rules are off', async () => {
    const off = renderWith(['rules'], TX)
    expect(await screen.findByText(t('payees.payee'))).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('transactions.createRule') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('transactions.ruleActions') })).not.toBeInTheDocument()
    expect(off.listRules).not.toHaveBeenCalled()
  })

  // Saving a recurring entry goes through the recurring routes, which answer
  // 404 with the module off: the transaction was saved and the form stayed open.
  it('offers make recurring on a new transaction when the recurring module is on', async () => {
    renderWith([])
    expect(await screen.findByLabelText(t('transactions.makeRecurring'))).toBeInTheDocument()
  })

  it.each([
    ['on', [], 1],
    ['off', ['recurring'], 0],
  ] as const)('follows the recurring module (%s) on an existing transaction', async (_, off, count) => {
    renderWith([...off], TX)
    expect(await screen.findByText(t('payees.payee'))).toBeInTheDocument()
    expect(screen.queryAllByRole('button', { name: t('transactions.makeRecurring') })).toHaveLength(count)
  })

  it('leaves make recurring out when the recurring module is off', async () => {
    renderWith(['recurring'])
    expect(await screen.findByLabelText(t('transactions.makeInstallment'))).toBeInTheDocument()
    expect(screen.queryByLabelText(t('transactions.makeRecurring'))).not.toBeInTheDocument()
  })

  it('skips fetching goals and hides the pocket allocator when the goals module is off', async () => {
    const { listGoals } = renderWith(['goals'], TX)
    expect(await screen.findByLabelText(t('transactions.description'))).toBeInTheDocument()
    expect(listGoals).not.toHaveBeenCalled()
    expect(screen.queryByText(t('goals.transactionAllocation'))).not.toBeInTheDocument()
  })
})
