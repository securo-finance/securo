import { act, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createTestQueryClient, i18n, renderWithProviders, t } from '@/test/utils'
import { isProposalData } from '@/lib/agent-proposals'
import { formatCurrency } from '@/lib/format'
import { toast } from 'sonner'

const {
  createAccount,
  createAsset,
  updateAsset,
  archiveAssetsBatch,
  backfillAsset,
  getAssetValues,
  setAssetDayValue,
  linkTransfer,
  unlinkTransfer,
  updateAccount,
  updateGoal,
  updateBudget,
  deleteBudget,
  updateTransaction,
  createTransaction,
  createGroup,
  createCategory,
  createBudget,
  createPayee,
  updatePayee,
  mergePayees,
  displayLocaleRef,
} =
  vi.hoisted(() => ({
    createBudget: vi.fn(),
    createPayee: vi.fn(),
    updatePayee: vi.fn(),
    mergePayees: vi.fn(),
    createAccount: vi.fn(),
    createAsset: vi.fn(),
    updateAsset: vi.fn(),
    archiveAssetsBatch: vi.fn(),
    backfillAsset: vi.fn(),
    getAssetValues: vi.fn(),
    setAssetDayValue: vi.fn(),
    linkTransfer: vi.fn(),
    unlinkTransfer: vi.fn(),
    updateAccount: vi.fn(),
    updateGoal: vi.fn(),
    updateBudget: vi.fn(),
    deleteBudget: vi.fn(),
    updateTransaction: vi.fn(),
    createTransaction: vi.fn(),
    createCategory: vi.fn(),
    createGroup: vi.fn(),
    displayLocaleRef: { current: 'en-US' },
  }))
vi.mock('@/lib/api', () => ({
  accounts: { create: createAccount, update: updateAccount },
  assets: {
    create: createAsset,
    update: updateAsset,
    archiveBatch: archiveAssetsBatch,
    backfill: backfillAsset,
    values: getAssetValues,
    setDayValue: setAssetDayValue,
  },
  budgets: { create: createBudget, update: updateBudget, delete: deleteBudget },
  categories: { create: createCategory },
  categoryGroups: { create: createGroup },
  goals: { update: updateGoal },
  payees: { create: createPayee, update: updatePayee, merge: mergePayees },
  recurring: {},
  rules: {},
  transactions: { linkTransfer, unlinkTransfer, update: updateTransaction, create: createTransaction },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-GB',
  useDisplayLocale: () => displayLocaleRef.current,
}))

import { ProposalCard } from './proposal-card'

afterEach(async () => {
  displayLocaleRef.current = 'en-US'
  await i18n.changeLanguage('en')
})

const debitLeg = {
  id: 'tx-debit',
  description: 'Move to savings',
  date: '2026-10-01',
  amount: 250,
  currency: 'USD',
  type: 'debit',
  account_name: 'Checking',
}
const creditLeg = {
  id: 'tx-credit',
  description: 'From checking',
  date: '2026-10-02',
  amount: 250,
  currency: 'USD',
  type: 'credit',
  account_name: 'Savings',
}

describe('ProposalCard transfer kinds', () => {
  beforeEach(() => {
    localStorage.clear()
    linkTransfer.mockReset()
    unlinkTransfer.mockReset()
  })

  it('treats the transfer tool previews as proposals', () => {
    expect(isProposalData({ kind: 'link_transfer' })).toBe(true)
    expect(isProposalData({ kind: 'unlink_transfer' })).toBe(true)
  })

  it('shows both legs of a link preview and links them on Apply', async () => {
    linkTransfer.mockResolvedValue({ transfer_pair_id: 'pair-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-link"
        data={{
          kind: 'link_transfer',
          // Credit listed first: the card still reads from the debit side.
          transaction_ids: ['tx-credit', 'tx-debit'],
          legs: [creditLeg, debitLeg],
        }}
      />,
    )

    expect(screen.getByText('Link as transfer')).toBeInTheDocument()
    const summary = screen.getByText(/Checking .*→ Savings/)
    // Leg dates go through the shared date formatter in the viewer's date
    // locale, not as the raw ISO string from the tool payload.
    expect(summary.textContent).toContain('(01 Oct 2026)')
    expect(summary.textContent).not.toContain('2026-10-01')

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(linkTransfer).toHaveBeenCalledWith(['tx-credit', 'tx-debit']))
  })

  it('unlinks the pair by its id on Apply', async () => {
    unlinkTransfer.mockResolvedValue(undefined)
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-unlink"
        data={{
          kind: 'unlink_transfer',
          transfer_pair_id: 'pair-9',
          legs: [debitLeg, creditLeg],
        }}
      />,
    )

    expect(screen.getByText('Unlink transfer')).toBeInTheDocument()
    expect(screen.getByText(/go back to regular transactions/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(unlinkTransfer).toHaveBeenCalledWith('pair-9'))
  })
})

describe('ProposalCard goal and budget kinds', () => {
  beforeEach(() => {
    localStorage.clear()
    updateGoal.mockReset()
    updateBudget.mockReset()
    deleteBudget.mockReset()
  })

  it('treats the goal and budget previews as proposals', () => {
    expect(isProposalData({ kind: 'update_goal' })).toBe(true)
    expect(isProposalData({ kind: 'update_budget' })).toBe(true)
    expect(isProposalData({ kind: 'delete_budget' })).toBe(true)
  })

  it('shows each goal change before and after, and sends only the changes on Apply', async () => {
    updateGoal.mockResolvedValue({ id: 'goal-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-goal"
        data={{
          kind: 'update_goal',
          target: { id: 'goal-1', name: 'Trip', current_amount: 2000, status: 'active', target_date: null },
          changes: { current_amount: 3500, status: 'paused', target_date: '2027-12-31' },
        }}
      />,
    )

    expect(screen.getByText('Update goal')).toBeInTheDocument()
    expect(
      screen.getByText('Trip → current_amount: 2000 → 3500, status: active → paused, target_date: ∅ → 2027-12-31'),
    ).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(updateGoal).toHaveBeenCalledWith('goal-1', {
        current_amount: 3500,
        status: 'paused',
        target_date: '2027-12-31',
      }),
    )
  })

  it('sends only the new amount when a budget is updated', async () => {
    updateBudget.mockResolvedValue({ id: 'budget-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-budget"
        data={{
          kind: 'update_budget',
          target: { id: 'budget-1', category_name: 'Groceries', month: '2026-10-01', amount: 800, currency: 'USD' },
          changes: { amount: 1200 },
        }}
      />,
    )

    expect(screen.getByText('Update budget')).toBeInTheDocument()
    expect(screen.getByText(/^Groceries \(2026-10-01\): .*800.* → .*1,200/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(updateBudget).toHaveBeenCalledWith('budget-1', { amount: 1200 }))
  })

  it('deletes the budget on Apply and says when it covers every month', async () => {
    deleteBudget.mockResolvedValue(undefined)
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-delete-budget"
        data={{
          kind: 'delete_budget',
          target: { id: 'budget-2', category_name: 'Streaming', month: '2026-01-01', amount: 60, currency: 'USD', is_recurring: true },
        }}
      />,
    )

    expect(screen.getByText('Delete budget')).toBeInTheDocument()
    expect(screen.getByText(/^Streaming: .*60.* every month from 2026-01-01$/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(deleteBudget).toHaveBeenCalledWith('budget-2'))
  })
})

describe('ProposalCard manual account kinds', () => {
  beforeEach(() => {
    localStorage.clear()
    createAccount.mockReset()
    updateAccount.mockReset()
  })

  it('treats manual account previews as proposals', () => {
    expect(isProposalData({ kind: 'create_manual_account' })).toBe(true)
    expect(isProposalData({ kind: 'update_manual_account' })).toBe(true)
  })

  it('creates a manual account on Apply', async () => {
    createAccount.mockResolvedValue({ id: 'account-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-create-account"
        data={{
          kind: 'create_manual_account',
          proposed: {
            name: 'CommBank',
            type: 'checking',
            currency: 'AUD',
            current_balance: 4493.28,
            opening_balance: 4493.28,
            opening_balance_date: '2026-11-10',
          },
        }}
      />,
    )

    expect(screen.getByText('Add Account')).toBeInTheDocument()
    const createSummary = screen.getByText(/CommBank · Checking · Current balance:/)
    expect(createSummary).toBeInTheDocument()
    expect(createSummary.textContent).not.toContain('—')

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(createAccount).toHaveBeenCalledWith({
        name: 'CommBank',
        type: 'checking',
        currency: 'AUD',
        balance: 4493.28,
        balance_date: '2026-11-10',
      }),
    )
  })

  it('updates only the proposed account fields on Apply', async () => {
    updateAccount.mockResolvedValue({ id: 'account-2' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-update-account"
        data={{
          kind: 'update_manual_account',
          target: {
            id: 'account-2',
            name: 'Ubank',
            type: 'savings',
            currency: 'AUD',
            current_balance: 3272.25,
            opening_balance: 3272.25,
            opening_balance_date: '2026-11-03',
          },
          changes: { opening_balance: 3400 },
        }}
      />,
    )

    expect(screen.getByText('Edit Account')).toBeInTheDocument()
    const updateSummary = screen.getByText(/Ubank\. Current balance: .*3,272\.25\. Opening balance:/)
    expect(updateSummary).toBeInTheDocument()
    expect(updateSummary.textContent).not.toContain('—')
    expect(updateSummary.textContent).not.toContain('opening_balance')
    expect(updateSummary.textContent).toContain('3,400.00')

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(updateAccount).toHaveBeenCalledWith('account-2', { balance: 3400 }),
    )
  })

  it('localizes and formats the proposed account changes', async () => {
    renderWithProviders(
      <ProposalCard
        toolCallId="call-update-account-localized"
        data={{
          kind: 'update_manual_account',
          target: {
            id: 'account-4',
            name: 'Ubank',
            type: 'savings',
            currency: 'AUD',
            current_balance: 3272.25,
            opening_balance: 3272.25,
            opening_balance_date: '2026-11-03',
          },
          changes: { opening_balance: 3400 },
        }}
      />,
    )

    const summary = screen.getByText(/Ubank\. Current balance:/)
    expect(summary.textContent).toContain('Opening balance:')
    expect(summary.textContent).toContain('3,272.25')
    expect(summary.textContent).toContain('3,400.00')
    expect(summary.textContent).not.toContain('opening_balance')

    await act(async () => {
      await i18n.changeLanguage('pt-BR')
    })
    expect(screen.getByText(/Ubank\. Saldo atual:/).textContent).toContain('Saldo inicial:')
  })

  it('keeps an opening-less legacy account balance when applying a date', async () => {
    updateAccount.mockResolvedValue({ id: 'account-3' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-update-legacy-account"
        data={{
          kind: 'update_manual_account',
          target: {
            id: 'account-3',
            name: 'Legacy',
            type: 'checking',
            currency: 'AUD',
            current_balance: 4493.28,
            opening_balance: 4493.28,
            opening_balance_date: null,
          },
          changes: {
            opening_balance: 4493.28,
            opening_balance_date: '2026-11-10',
          },
        }}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(updateAccount).toHaveBeenCalledWith('account-3', {
        balance: 4493.28,
        balance_date: '2026-11-10',
      }),
    )
  })
})

describe('ProposalCard notes and category group kinds', () => {
  beforeEach(() => {
    localStorage.clear()
    updateTransaction.mockReset()
    createGroup.mockReset()
  })

  it('treats the notes and category group previews as proposals', () => {
    expect(isProposalData({ kind: 'update_transaction_notes' })).toBe(true)
    expect(isProposalData({ kind: 'create_category_group' })).toBe(true)
  })

  it('shows the notes before and after, and sends only the notes on Apply', async () => {
    updateTransaction.mockResolvedValue({ id: 'tx-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-notes"
        data={{
          kind: 'update_transaction_notes',
          target: { id: 'tx-1', description: 'Lunch', amount: 30, notes: 'with Ana' },
          changes: { notes: 'with Ana #trip' },
        }}
      />,
    )

    expect(screen.getByText('Edit transaction notes')).toBeInTheDocument()
    expect(screen.getByText('Lunch: with Ana → with Ana #trip')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(updateTransaction).toHaveBeenCalledWith('tx-1', { notes: 'with Ana #trip' }),
    )
  })

  it('clears the notes when the proposal leaves none', async () => {
    updateTransaction.mockResolvedValue({ id: 'tx-2' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-clear-notes"
        data={{
          kind: 'update_transaction_notes',
          target: { id: 'tx-2', description: 'Taxi', notes: '#work' },
          changes: { notes: null },
        }}
      />,
    )

    expect(screen.getByText('Taxi: #work → ∅')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(updateTransaction).toHaveBeenCalledWith('tx-2', { notes: null }))
  })

  it('creates the category group on Apply, and refreshes both group list keys', async () => {
    createGroup.mockResolvedValue({ id: 'group-1' })
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-group"
        data={{
          kind: 'create_category_group',
          proposed: { name: 'Pets', icon: 'paw-print', color: '#10B981' },
        }}
      />,
      { queryClient },
    )

    expect(screen.getByText('Create category group')).toBeInTheDocument()
    expect(screen.getByText('“Pets”')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(createGroup).toHaveBeenCalledWith({ name: 'Pets', icon: 'paw-print', color: '#10B981' }),
    )
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['categoryGroups'] }))
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['category-groups'] })
  })

  it('creates a category proposed as income as one', async () => {
    createCategory.mockResolvedValue({ id: 'cat-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-income-category"
        data={{ kind: 'create_category', proposed: { name: 'Consulting', is_income: true } }}
      />,
    )

    expect(screen.getByText(/“Consulting” · Income/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(createCategory).toHaveBeenCalledWith(
        expect.objectContaining({ name: 'Consulting', is_income: true }),
      ),
    )
  })

  it('refuses to create a group whose name the preview found taken', async () => {
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-group-taken"
        data={{
          kind: 'create_category_group',
          proposed: { name: 'Casa' },
          name_collision: { id: 'group-1', name: 'Casa' },
        }}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Failed to apply'))
    expect(createGroup).not.toHaveBeenCalled()
  })

  it('creates a budget proposed for every month as one for every month', async () => {
    createBudget.mockResolvedValue({ id: 'b-1' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-budget-recurring"
        data={{
          kind: 'create_budget',
          proposed: { category_id: 'cat-food', category_name: 'Food', month: '2026-12-01', amount: 576, currency: 'BRL', is_recurring: true },
        }}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() =>
      expect(createBudget).toHaveBeenCalledWith({ category_id: 'cat-food', amount: 576, month: '2026-12-01', is_recurring: true }),
    )
  })

  it('hides the raw payload where the chat is for people only', () => {
    renderWithProviders(
      <ProposalCard
        toolCallId="call-raw"
        data={{ kind: 'create_goal', proposed: { name: 'Trip', target_amount: 5000, currency: 'BRL' } }}
        showRaw={false}
      />,
    )

    expect(screen.getByRole('button', { name: /Apply/ })).toBeInTheDocument()
    expect(screen.queryByText(t('agents.proposal.showRaw'))).not.toBeInTheDocument()
  })
})

describe('ProposalCard manual asset proposals (#1260)', () => {
  beforeEach(() => {
    localStorage.clear()
    createAsset.mockReset()
    updateAsset.mockReset()
    archiveAssetsBatch.mockReset()
    backfillAsset.mockReset()
    getAssetValues.mockReset()
    getAssetValues.mockResolvedValue([])
    setAssetDayValue.mockReset()
  })

  it('shows and applies a dated current value by replacing that day', async () => {
    setAssetDayValue.mockResolvedValueOnce({})
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-asset-value"
        data={{
          kind: 'update_asset',
          target: { id: 'asset-v', name: 'Watch', currency: 'USD', current_value: 100 },
          changes: { value_entry: { amount: 25, date: '2026-01-05' } },
          replaced_values: [10],
        }}
      />,
    )

    expect(screen.getByText(/Watch/).textContent).toMatch(/\$10\.00\s*→\s*\$25\.00/)
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(setAssetDayValue).toHaveBeenCalledWith(
        'asset-v',
        { amount: 25, date: '2026-01-05' },
      ),
    )
    expect(updateAsset).not.toHaveBeenCalled()
  })

  it('shows the implied gain or loss of a new asset', () => {
    renderWithProviders(
      <ProposalCard
        toolCallId="call-asset-gain"
        data={{
          kind: 'create_asset',
          proposed: { name: 'Car', type: 'vehicle', currency: 'USD', sell_price: 130 },
          implied_gain_loss: { amount: 30, currency: 'USD', basis: 'sell_price' },
        }}
      />,
    )

    expect(screen.getByText(/Car/).textContent).toMatch(/Gain\/Loss: \$30\.00/)
  })

  it('sends force when applying a backfill on a synced asset', async () => {
    backfillAsset.mockResolvedValueOnce({})
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-asset-force"
        data={{
          kind: 'asset_purchase_backfill',
          target: { id: 'asset-s', name: 'Fund', currency: 'USD' },
          changes: { purchase_price: 5 },
          force: true,
        }}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(backfillAsset).toHaveBeenCalledWith('asset-s', {
        force: true,
        purchase_price: 5,
        values: [],
      }),
    )
  })

  it('shows what a lot backfill results in and applies it as lots', async () => {
    backfillAsset.mockResolvedValueOnce({})
    const lotBackfill = {
      lots: [{ date: '2026-01-05', amount: 1000 }],
      overwrite_purchase_fields: false,
      replace_valuations: false,
    }
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-asset-lots"
        data={{
          kind: 'asset_purchase_backfill',
          target: { id: 'asset-l', name: 'Fund', currency: 'USD' },
          changes: { purchase_price: 1000, purchase_date: '2026-01-05' },
          values: [],
          lot_backfill: lotBackfill,
          skipped_values: [{ date: '2026-01-05', amount: 1000, existing: 1500 }],
          result: { purchase_price: 1000, current_value: 1500 },
        }}
      />,
    )

    const summary = screen.getByText(/Fund/).textContent
    expect(summary).toMatch(/valuation kept on/)
    expect(summary).toMatch(/Current Value: \$1,500\.00/)
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(backfillAsset).toHaveBeenCalledWith('asset-l', lotBackfill))
  })

  it('recognizes all 4 asset proposal kinds', () => {
    expect(isProposalData({ kind: 'create_asset' })).toBe(true)
    expect(isProposalData({ kind: 'update_asset' })).toBe(true)
    expect(isProposalData({ kind: 'archive_assets' })).toBe(true)
    expect(isProposalData({ kind: 'asset_purchase_backfill' })).toBe(true)
  })

  it('creates an asset with pending/retry/applied transitions and invalidates queries after resolution', async () => {
    let resolveSecond!: (value: { id: string }) => void
    createAsset
      .mockRejectedValueOnce(new Error('temporary create failure'))
      .mockImplementationOnce(
        () =>
          new Promise<{ id: string }>((resolve) => {
            resolveSecond = resolve
          }),
      )
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-create-asset"
        data={{
          kind: 'create_asset',
          proposed: {
            name: 'Beach Flat',
            type: 'real_estate',
            currency: 'BRL',
            current_value: 300000,
            group_name: 'Properties',
            group_id: 'grp-1',
          },
        }}
      />,
      { queryClient },
    )

    expect(screen.getByText('Add asset')).toBeInTheDocument()
    expect(screen.getByText(/Beach Flat/)).toBeInTheDocument()

    // First attempt rejects -> Apply stays retryable and not marked applied
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getByRole('button', { name: /Apply/ })).toBeEnabled()
    expect(invalidate).not.toHaveBeenCalled()

    // Retry -> disabled while pending, Applied only after deferred promise resolves
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(createAsset).toHaveBeenLastCalledWith({
        name: 'Beach Flat',
        type: 'real_estate',
        currency: 'BRL',
        current_value: 300000,
        group_id: 'grp-1',
      }),
    )
    expect(screen.getByRole('button', { name: /Apply/ })).toBeDisabled()
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(invalidate).not.toHaveBeenCalled()

    await act(async () => {
      resolveSecond({ id: 'asset-1' })
    })
    await waitFor(() => expect(screen.getAllByText('applied').length).toBeGreaterThan(0))
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['assets'] }))
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['asset-groups'] })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['dashboard'] })
  })

  it('updates an asset with regenerateGrowth option and tracks pending/retry/applied state', async () => {
    let resolveSecond!: (value: { id: string }) => void
    updateAsset
      .mockRejectedValueOnce(new Error('temporary update failure'))
      .mockImplementationOnce(
        () =>
          new Promise<{ id: string }>((resolve) => {
            resolveSecond = resolve
          }),
      )
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-update-asset"
        data={{
          kind: 'update_asset',
          target: { id: 'asset-2', name: 'CDB 2027', currency: 'BRL' },
          changes: { name: 'CDB 2028', growth_rate: 1.1 },
          regenerate_growth: true,
        }}
      />,
    )

    expect(screen.getByText('Update asset')).toBeInTheDocument()

    // First attempt rejects -> Apply remains enabled for retry
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getByRole('button', { name: /Apply/ })).toBeEnabled()

    // Retry -> stays disabled and unapplied while pending
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(updateAsset).toHaveBeenLastCalledWith(
        'asset-2',
        { name: 'CDB 2028', growth_rate: 1.1 },
        { regenerateGrowth: true },
      ),
    )
    expect(screen.getByRole('button', { name: /Apply/ })).toBeDisabled()
    expect(screen.queryAllByText('applied')).toHaveLength(0)

    await act(async () => {
      resolveSecond({ id: 'asset-2' })
    })
    await waitFor(() => expect(screen.getAllByText('applied').length).toBeGreaterThan(0))
  })

  it('formats old amount in target currency and proposed amount in new currency', () => {
    renderWithProviders(
      <ProposalCard
        toolCallId="call-update-asset-currency"
        data={{
          kind: 'update_asset',
          target: { id: 'asset-fx', name: 'Watch', currency: 'USD', purchase_price: 100 },
          changes: { currency: 'EUR', purchase_price: 120 },
        }}
      />,
    )

    const summary = screen.getByText(/Watch/)
    expect(summary.textContent).toMatch(/\$100\.00\s*→\s*€120\.00/)
  })

  it('localizes asset update field labels while preserving backend change_labels and unknown-key fallback', async () => {
    renderWithProviders(
      <ProposalCard
        toolCallId="call-update-asset-labels"
        data={{
          kind: 'update_asset',
          target: {
            id: 'asset-lbl',
            name: 'Watch',
            currency: 'USD',
            purchase_price: 100,
            group_id: 'g-old',
          },
          changes: {
            purchase_price: 150,
            group_id: 'g-new',
            custom_extra: 'v2',
          },
          change_labels: {
            group_id: { before: 'Vault', after: 'Safe' },
          },
        }}
      />,
    )

    const summary = screen.getByText(/Watch/)
    expect(summary.textContent).toContain('Purchase Price:')
    expect(summary.textContent).not.toContain('purchase_price:')
    expect(summary.textContent).toContain('Wallet: Vault → Safe')
    expect(summary.textContent).toContain('custom_extra: ∅ → v2')

    await act(async () => {
      await i18n.changeLanguage('pt-BR')
    })
    const ptSummary = screen.getByText(/Watch/)
    expect(ptSummary.textContent).toContain(`${i18n.t('assets.purchasePrice')}:`)
    expect(ptSummary.textContent).not.toContain('purchase_price:')
    expect(ptSummary.textContent).toContain(`${i18n.t('assets.wallet')}: Vault → Safe`)

    await act(async () => {
      await i18n.changeLanguage('en')
    })
  })

  it('archives multiple assets atomically via assets.archiveBatch and tracks pending/retry/applied state', async () => {
    let resolveSecond!: (value: { updated_count: number }) => void
    archiveAssetsBatch
      .mockRejectedValueOnce(new Error('temporary failure'))
      .mockImplementationOnce(
        () =>
          new Promise<{ updated_count: number }>((resolve) => {
            resolveSecond = resolve
          }),
      )

    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-archive-assets"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          affected_count: 2,
          affected: [
            { id: 'a1', name: 'Car' },
            { id: 'a2', name: 'Watch' },
          ],
        }}
      />,
    )

    expect(screen.getByText('Archive assets')).toBeInTheDocument()
    expect(screen.getByText(/Archive 2 asset\(s\): Car, Watch/)).toBeInTheDocument()

    // First attempt rejects -> Apply stays available (not marked applied)
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getByRole('button', { name: /Apply/ })).toBeEnabled()

    // Retry -> stays pending (disabled, not applied) until promise resolves
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(archiveAssetsBatch).toHaveBeenLastCalledWith(['a1', 'a2'], true),
    )
    expect(screen.getByRole('button', { name: /Apply/ })).toBeDisabled()
    expect(screen.queryAllByText('applied')).toHaveLength(0)

    await act(async () => {
      resolveSecond({ updated_count: 2 })
    })
    await waitFor(() => expect(screen.getAllByText('applied').length).toBeGreaterThan(0))
    expect(updateAsset).not.toHaveBeenCalled()
  })

  it('posts all matched asset_ids on archive_assets Apply while keeping affected for the summary', async () => {
    archiveAssetsBatch.mockResolvedValueOnce({ updated_count: 2, missing_ids: [] })

    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-archive-all-matched"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          asset_ids: ['a1', 'a2'],
          affected_count: 1,
          affected: [{ id: 'a2', name: 'Watch' }],
        }}
      />,
    )

    expect(screen.getByText(/Archive 1 asset\(s\): Watch/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(archiveAssetsBatch).toHaveBeenCalledWith(['a1', 'a2'], true),
    )
    await waitFor(() => expect(screen.getAllByText('applied').length).toBeGreaterThan(0))
  })

  it('marks archive_assets proposal stale when targets are missing, but accepts 0-change no-op when all exist', async () => {
    archiveAssetsBatch.mockResolvedValueOnce({ updated_count: 0, missing_ids: ['a1'] })

    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-archive-stale"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          asset_ids: ['a1'],
          affected_count: 1,
          affected: [{ id: 'a1', name: 'Deleted Car' }],
        }}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getAllByText('stale').length).toBeGreaterThan(0)
    expect(screen.getByText(/1 target asset\(s\) no longer exist/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Apply/ })).not.toBeInTheDocument()

    // Zero-change no-op when every target still exists succeeds and marks Applied
    archiveAssetsBatch.mockResolvedValueOnce({ updated_count: 0, missing_ids: [] })
    const second = renderWithProviders(
      <ProposalCard
        toolCallId="call-archive-noop"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          asset_ids: ['a2'],
          affected_count: 1,
          affected: [{ id: 'a2', name: 'Already Archived' }],
        }}
      />,
    )
    await second.user.click(second.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(second.getAllByText('applied').length).toBeGreaterThan(0))
  })

  it('includes preview-time missing_ids in the stale archive result even when API returns none', async () => {
    archiveAssetsBatch.mockResolvedValueOnce({ updated_count: 1, missing_ids: [] })
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')

    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-archive-preview-missing"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          asset_ids: ['a1'],
          missing_ids: ['b-missing'],
          affected_count: 1,
          affected: [{ id: 'a1', name: 'Car' }],
        }}
      />,
      { queryClient },
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    const expectedMsg =
      '1 asset(s) updated, but 1 target asset(s) no longer exist; ask for a new proposal'
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(expectedMsg))
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getAllByText('stale').length).toBeGreaterThan(0)
    expect(screen.getByText(expectedMsg)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Apply/ })).not.toBeInTheDocument()
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['assets'] })
  })

  it('applies asset_purchase_backfill atomically via assets.backfill and tracks pending/retry/applied state', async () => {
    let resolveSecond!: (value: { asset: { id: string }; values_created: number }) => void
    backfillAsset
      .mockRejectedValueOnce(new Error('validation failed'))
      .mockImplementationOnce(
        () =>
          new Promise<{ asset: { id: string }; values_created: number }>((resolve) => {
            resolveSecond = resolve
          }),
      )

    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-backfill-retry"
        data={{
          kind: 'asset_purchase_backfill',
          target: { id: 'asset-3', name: 'Gold Bar', currency: 'USD' },
          changes: { purchase_date: '2025-01-10', purchase_price: 2000 },
          values: [
            { date: '2025-01-10', amount: 100.000001 },
            { date: '2025-06-10', amount: 100.000002 },
          ],
        }}
      />,
    )

    expect(screen.getByText('Backfill asset purchase history')).toBeInTheDocument()

    // First attempt rejects -> error surfaced, Apply remains retryable
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getByRole('button', { name: /Apply/ })).toBeEnabled()

    // Retry -> pending until resolved, then applied
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() =>
      expect(backfillAsset).toHaveBeenLastCalledWith('asset-3', {
        purchase_date: '2025-01-10',
        purchase_price: 2000,
        values: [
          { date: '2025-01-10', amount: 100.000001 },
          { date: '2025-06-10', amount: 100.000002 },
        ],
      }),
    )
    expect(screen.getByRole('button', { name: /Apply/ })).toBeDisabled()
    expect(screen.queryAllByText('applied')).toHaveLength(0)

    await act(async () => {
      resolveSecond({ asset: { id: 'asset-3' }, values_created: 2 })
    })
    await waitFor(() => expect(screen.getAllByText('applied').length).toBeGreaterThan(0))
    expect(updateAsset).not.toHaveBeenCalled()
    expect(setAssetDayValue).not.toHaveBeenCalled()
  })

  it('keeps stale status and reports updated count when partial archive targets are missing', async () => {
    archiveAssetsBatch.mockResolvedValueOnce({ updated_count: 2, missing_ids: ['a3'] })
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')

    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-archive-partial-stale"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          asset_ids: ['a1', 'a2', 'a3'],
          affected_count: 3,
          affected: [
            { id: 'a1', name: 'Car' },
            { id: 'a2', name: 'Watch' },
            { id: 'a3', name: 'Deleted Ring' },
          ],
        }}
      />,
      { queryClient },
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    const expectedMsg =
      '2 asset(s) updated, but 1 target asset(s) no longer exist; ask for a new proposal'
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(expectedMsg))
    expect(screen.queryAllByText('applied')).toHaveLength(0)
    expect(screen.getAllByText('stale').length).toBeGreaterThan(0)
    expect(screen.getByText(expectedMsg)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Apply/ })).not.toBeInTheDocument()
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['assets'] })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['dashboard'] })
  })

  it('formats create_asset and asset_purchase_backfill amounts using useDisplayLocale()', () => {
    displayLocaleRef.current = 'de-DE'

    const { unmount } = renderWithProviders(
      <ProposalCard
        toolCallId="call-create-asset-locale"
        data={{
          kind: 'create_asset',
          proposed: {
            name: 'Berlin Apartment',
            type: 'real_estate',
            currency: 'EUR',
            current_value: 300000,
          },
        }}
      />,
    )

    expect(screen.getByText(/Berlin Apartment/).textContent).toContain(
      formatCurrency(300000, 'EUR', 'de-DE'),
    )
    unmount()

    renderWithProviders(
      <ProposalCard
        toolCallId="call-backfill-locale"
        data={{
          kind: 'asset_purchase_backfill',
          target: { id: 'asset-4', name: 'Gold Bar', currency: 'EUR' },
          changes: { purchase_date: '2025-01-10', purchase_price: 2000.5 },
          values: [{ date: '2025-01-10', amount: 2000.5 }],
        }}
      />,
    )

    expect(screen.getByText(/Gold Bar/).textContent).toContain(
      formatCurrency(2000.5, 'EUR', 'de-DE'),
    )
  })
})

describe('ProposalCard transaction and payee edits', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.mocked(toast.error).mockReset()
    updateTransaction.mockReset().mockResolvedValue({})
    createPayee.mockReset().mockResolvedValue({ id: 'payee-new' })
    updatePayee.mockReset().mockResolvedValue({})
    mergePayees.mockReset().mockResolvedValue({ merged: 2, transactions_reassigned: 3 })
  })

  /** "Label: value" of every line of the card's change list. */
  const lines = () => screen.getAllByRole('listitem').map((item) => item.textContent)
  const applyButton = () => screen.queryByRole('button', { name: t('agents.proposal.apply') })

  const hotel = {
    id: 'tx-1',
    description: 'Hotel',
    amount: 100,
    currency: 'USD',
    amount_primary: 500,
    fx_rate_used: 5,
    date: '2026-10-01',
    type: 'debit',
    status: 'posted',
    account_name: 'Checking',
    category_name: null,
    is_ignored: false,
  }

  it('shows a transaction edit before and after, by name, and saves the changes', async () => {
    const changes = {
      description: 'Beach hotel',
      date: '2026-10-03',
      type: 'credit',
      status: 'pending',
      category_id: 'cat-1',
      is_ignored: true,
      notes: 'Refund',
    }
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-tx"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes,
          change_labels: { category_id: { before: null, after: 'Travel' } },
          primary_currency: 'BRL',
        }}
      />,
    )

    expect(screen.getByText('Edit transaction')).toBeInTheDocument()
    expect(lines()).toEqual([
      'Description: Hotel → Beach hotel',
      'Date: 01 Oct 2026 → 03 Oct 2026',
      'Type: Expense → Income',
      'Status: Posted → Pending',
      'Category: ∅ → Travel',
      'Ignored: No → Yes',
      'Notes: ∅ → Refund',
    ])

    await user.click(applyButton()!)
    await waitFor(() => expect(updateTransaction).toHaveBeenCalledWith('tx-1', changes))
    expect(await screen.findAllByText(t('agents.proposal.applied'))).not.toHaveLength(0)
  })

  it('shows the converted amount a new rate gives, and sends only the rate', async () => {
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-fx"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes: { fx_rate_used: 5.4 },
          primary_currency: 'BRL',
          derived: { amount_primary: 540 },
        }}
      />,
    )

    expect(lines()).toEqual([
      'Exchange rate: 5 → 5.4',
      `Amount in BRL: ${formatCurrency(500, 'BRL', 'en-US')} → ${formatCurrency(540, 'BRL', 'en-US')}`,
    ])
    await user.click(applyButton()!)
    await waitFor(() => expect(updateTransaction).toHaveBeenCalledWith('tx-1', { fx_rate_used: 5.4 }))
  })

  it("shows another member's edit in the owner's currency, and sends it as typed", async () => {
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-shared"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes: { amount_primary: 108 },
          primary_currency: 'BRL',
          derived: { amount_primary: 600, fx_rate_used: 6 },
        }}
      />,
    )
    expect(lines()).toEqual([
      `Amount in BRL: ${formatCurrency(500, 'BRL', 'en-US')} → ${formatCurrency(600, 'BRL', 'en-US')}`,
      'Exchange rate: 5 → 6',
    ])
    await user.click(applyButton()!)
    await waitFor(() => expect(updateTransaction).toHaveBeenCalledWith('tx-1', { amount_primary: 108 }))
  })

  it('shows a conversion too large to store as an error, without Apply', () => {
    renderWithProviders(
      <ProposalCard
        toolCallId="call-limit"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes: { amount: 2000000000000 },
          primary_currency: 'BRL',
          derived: {
            amount_primary: null,
            fx_rate_used: null,
            note: 'amount_primary must be at most 9999999999999.99',
          },
        }}
      />,
    )
    expect(screen.getByText(t('transactions.amountErrors.convertedTooLarge'))).toBeInTheDocument()
    expect(applyButton()).not.toBeInTheDocument()
  })

  it('says when the conversion is an estimate, or only known on save', () => {
    const { unmount } = renderWithProviders(
      <ProposalCard
        toolCallId="call-estimate"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes: { amount: 70 },
          primary_currency: 'BRL',
          derived: { amount_primary: 350, fx_rate_used: 5, estimated: true },
        }}
      />,
    )
    expect(screen.getByText(t('agents.proposal.estimatedConversion'))).toBeInTheDocument()
    unmount()

    renderWithProviders(
      <ProposalCard
        toolCallId="call-auto"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes: { amount_primary: null, fx_rate_used: null },
          primary_currency: 'BRL',
          derived: { amount_primary: 'auto', fx_rate_used: 'auto' },
        }}
      />,
    )
    expect(lines()).toEqual([
      `Amount in BRL: ${formatCurrency(500, 'BRL', 'en-US')} → auto`,
      'Exchange rate: 5 → auto',
    ])
    expect(screen.queryByText(t('agents.proposal.estimatedConversion'))).not.toBeInTheDocument()
  })

  it('says which fields also change on the other side of a transfer', async () => {
    const changes = { category_id: 'cat-1', notes: 'Rent', apply_to_transfer_pair: true }
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-pair"
        data={{
          kind: 'update_transaction',
          target: hotel,
          changes,
          change_labels: { category_id: { before: null, after: 'Home' } },
          transfer_pair: { id: 'pair-1', cascades: ['category_id', 'notes'] },
        }}
      />,
    )

    expect(lines()).toEqual(['Category: ∅ → Home', 'Notes: ∅ → Rent'])
    expect(
      screen.getByText(t('agents.proposal.otherTransferSide', { fields: 'Category, Notes' })),
    ).toBeInTheDocument()
    await user.click(applyButton()!)
    await waitFor(() => expect(updateTransaction).toHaveBeenCalledWith('tx-1', changes))
  })

  it('creates a payee with its documents, and refreshes the payee lists', async () => {
    const proposed = {
      name: 'Moon Books',
      type: 'company',
      email: 'hello@example.com',
      tax_ids: [{ kind: 'cnpj', value: '11222333000181' }],
    }
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    const { user } = renderWithProviders(
      <ProposalCard toolCallId="call-payee" data={{ kind: 'create_payee', proposed }} />,
      { queryClient },
    )

    expect(screen.getByText(t('payees.add'))).toBeInTheDocument()
    expect(screen.getByText('Moon Books')).toBeInTheDocument()
    expect(lines()).toEqual([
      'Type: Company',
      'Email: hello@example.com',
      'Tax IDs: CNPJ 11222333000181',
    ])
    await user.click(applyButton()!)
    await waitFor(() => expect(createPayee).toHaveBeenCalledWith(proposed))
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['payees'] }))
  })

  it('shows a payee edit before and after, documents included', async () => {
    const changes = { name: 'Sun Bakery', type: 'company', is_favorite: true, tax_ids: [] }
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-payee-edit"
        data={{
          kind: 'update_payee',
          target: {
            id: 'payee-1',
            name: 'Bakery',
            type: null,
            is_favorite: false,
            tax_ids: [{ kind: 'cpf', value: '11144477735' }],
          },
          changes,
        }}
      />,
    )

    expect(lines()).toEqual([
      'Name: Bakery → Sun Bakery',
      'Type: ∅ → Company',
      'Favorite: No → Yes',
      'Tax IDs: CPF 11144477735 → ∅',
    ])
    await user.click(applyButton()!)
    await waitFor(() => expect(updatePayee).toHaveBeenCalledWith('payee-1', changes))
  })

  const merge = {
    kind: 'merge_payees' as const,
    target: { id: 'payee-1', name: 'Blue Market' },
    sources: [
      { id: 'payee-2', name: 'BLUE MARKET LTD' },
      { id: 'payee-3', name: 'Blue Mkt' },
    ],
    transactions_to_reassign: 3,
    documents_deleted: [{ kind: 'cnpj', value: '11444777000161' }],
  }

  it('offers no card for a transaction edit saved before previews named their currency', () => {
    const saved = { kind: 'update_transaction', target: hotel, changes: { amount: 1 } }
    expect(isProposalData(saved)).toBe(false)
    expect(isProposalData({ ...saved, primary_currency: 'BRL' })).toBe(true)
    expect(isProposalData({ ...saved, primary_currency: null })).toBe(true)
  })

  it('shows what a merge moves and deletes, and merges on Apply', async () => {
    const { user } = renderWithProviders(<ProposalCard toolCallId="call-merge" data={merge} />)

    expect(screen.getByText('BLUE MARKET LTD, Blue Mkt → Blue Market')).toBeInTheDocument()
    expect(lines()).toEqual([
      'Transactions reassigned: 3',
      'Documents deleted: CNPJ 11444777000161',
    ])
    await user.click(applyButton()!)
    await waitFor(() => expect(mergePayees).toHaveBeenCalledWith('payee-1', ['payee-2', 'payee-3']))
  })

  it('explains a merge the save refuses, and keeps Apply', async () => {
    mergePayees.mockRejectedValue({
      response: { data: { detail: { code: 'payee_has_schedules', count: 1, message: 'English' } } },
    })
    const { user } = renderWithProviders(<ProposalCard toolCallId="call-merge-no" data={merge} />)
    await user.click(applyButton()!)
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('payees.hasSchedules')))
    expect(applyButton()).toBeEnabled()
  })

  it.each([
    [{ kind: 'create_payee', proposed: { name: 'X' }, error: 'duplicate_payee_name' }, 'A person with this name already exists.'],
    [{ kind: 'update_payee', error: 'invalid_tax_id:cnpj:check_digit' }, 'CNPJ: Check this document: it does not look valid.'],
    [{ ...merge, error: 'payee_has_schedules:2' }, 'This payee has recurring invoices. End them before merging.'],
    [{ kind: 'update_transaction', target: hotel, changes: { amount: 1 }, primary_currency: 'BRL', error: 'Something else' }, 'Something else'],
  ] as const)('shows a refused preview in words and without Apply', (data, message) => {
    expect(isProposalData(data)).toBe(true)
    renderWithProviders(<ProposalCard toolCallId="call-refused" data={data as never} />)
    expect(screen.getByText(message)).toBeInTheDocument()
    expect(applyButton()).not.toBeInTheDocument()
  })
})

describe('ProposalCard refreshes the screens a proposal changes', () => {
  beforeEach(() => {
    localStorage.clear()
    updateTransaction.mockReset()
    archiveAssetsBatch.mockReset()
    vi.mocked(toast.success).mockClear()
  })

  // What a holding feeds: its lists and charts, the Performance and Income
  // tabs, the payout chips on credits, and the money views.
  const holdingKeys = [
    ['assets'],
    ['asset-groups'],
    ['asset-values'],
    ['asset-trend'],
    ['asset-transactions'],
    ['portfolio-trend'],
    ['asset-performance'],
    ['asset-incomes'],
    ['asset-income-links'],
    ['price-history', 'gaps'],
    ['transactions'],
    ['dashboard'],
    ['reports'],
    ['goals'],
  ]

  it('refreshes every screen an applied proposal can change', async () => {
    updateTransaction.mockResolvedValue({ id: 'tx-1' })
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-refresh-credit"
        data={{
          kind: 'update_transaction',
          target: { id: 'tx-1', description: 'Dividend', currency: 'USD' },
          changes: { amount: 20 },
        }}
      />,
      { queryClient },
    )

    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    for (const queryKey of [
      ...holdingKeys,
      ['accounts'],
      ['budgets'],
      ['drill-down'],
      ['card-recurring'],
      ['categories'],
      ['categoryGroups'],
      ['category-groups'],
      ['payees'],
      ['recurring'],
      ['rules'],
      ['rule-packs'],
      ['groups'],
      ['transfer-candidates'],
      ['reimbursements'],
      ['reimbursement-candidates'],
      ['reconciliation-suggestions'],
      ['reconciliation-history'],
      ['category-suggestions'],
      ['agent-routines'],
    ]) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey })
    }
  })

  const archive = (missing: string[], updated: number) => {
    archiveAssetsBatch.mockResolvedValueOnce({ updated_count: updated, missing_ids: missing })
    const queryClient = createTestQueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-refresh-archive"
        data={{
          kind: 'archive_assets',
          is_archived: true,
          asset_ids: ['a1', 'a2'],
          affected_count: 2,
          affected: [
            { id: 'a1', name: 'Fund' },
            { id: 'a2', name: 'Deleted fund' },
          ],
        }}
      />,
      { queryClient },
    )
    return { user, invalidate }
  }

  it('refreshes what reads the holdings when only some could be archived', async () => {
    const { user, invalidate } = archive(['a2'], 1)
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(screen.getAllByText('stale').length).toBeGreaterThan(0))
    for (const queryKey of holdingKeys) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey })
    }
  })

  it('refreshes nothing when no holding was archived', async () => {
    const { user, invalidate } = archive(['a1', 'a2'], 0)
    await user.click(screen.getByRole('button', { name: /Apply/ }))
    await waitFor(() => expect(screen.getAllByText('stale').length).toBeGreaterThan(0))
    expect(invalidate).not.toHaveBeenCalled()
  })
})

describe('ProposalCard new transaction paid mark', () => {
  it.each([true, false])('shows and applies is_paid %s', async (isPaid) => {
    createTransaction.mockReset().mockResolvedValue({ id: 'tx-new' })
    const { user } = renderWithProviders(
      <ProposalCard
        toolCallId="call-paid"
        data={{
          kind: 'create_transaction',
          proposed: {
            description: 'Lunch',
            amount: 50,
            currency: 'BRL',
            type: 'debit',
            date: '2026-10-01',
            account_name: 'Checking',
            is_paid: isPaid,
          },
        }}
      />,
    )

    expect(screen.queryByText(new RegExp(`— ${t('transactions.paid')}`)) !== null).toBe(isPaid)
    await user.click(screen.getByRole('button', { name: /Apply/ }))

    await waitFor(() => expect(createTransaction).toHaveBeenCalled())
    expect(createTransaction.mock.calls[0][0].is_paid).toBe(isPaid ? true : undefined)
  })
})
