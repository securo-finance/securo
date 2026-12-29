import { screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog, type TransactionSavePayload } from '@/components/transaction-dialog'
import { currencies, groups, payees, settings, transactions } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Transaction, TransactionApplyScope } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: false, MASK: '••••' }),
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))

vi.mock('@/components/transaction-attachments', () => ({
  TransactionAttachments: () => null,
}))

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  currencies: { list: vi.fn() },
  groups: { list: vi.fn() },
  payees: { list: vi.fn() },
  settings: { attachments: vi.fn() },
  transactions: {
    attachments: { list: vi.fn() },
    transferPair: vi.fn(),
  },
}))

const account = {
  id: 'acct-cc',
  name: 'Credit Card',
  type: 'credit_card',
  currency: 'BRL',
}

function makeTx(overrides: Partial<Transaction> = {}): Transaction {
  return {
    id: 'tx-1',
    user_id: 'user-1',
    account_id: account.id,
    category_id: null,
    category: null,
    external_id: 'ext-1',
    description: 'Loja Exemplo 2/6',
    original_description: 'Loja Exemplo 2/6',
    amount: 100,
    currency: 'BRL',
    date: '2026-02-15',
    type: 'debit',
    source: 'sync',
    status: 'posted',
    payee: null,
    payee_id: null,
    payee_name: null,
    notes: null,
    transfer_pair_id: null,
    amount_primary: 100,
    fx_rate_used: 1,
    fx_fallback: false,
    installment_number: 2,
    total_installments: 6,
    installment_total_amount: 600,
    installment_purchase_date: '2026-01-15',
    installment_series_id: 'series-1',
    bill_id: null,
    effective_bill_date: null,
    reporting_date_override: null,
    splits: [],
    is_ignored: false,
    ...overrides,
  }
}

describe('TransactionDialog installment delete scope (#633)', () => {
  beforeEach(() => {
    vi.mocked(currencies.list).mockResolvedValue([])
    vi.mocked(groups.list).mockResolvedValue([])
    vi.mocked(payees.list).mockResolvedValue([])
    vi.mocked(settings.attachments).mockResolvedValue({
      allowed_extensions: ['pdf'],
      max_file_size_mb: 10,
      max_attachments_per_transaction: 10,
    })
    vi.mocked(transactions.attachments.list).mockResolvedValue([])
  })

  afterEach(() => {
    vi.clearAllMocks()
  })

  function renderDialog(transaction: Transaction) {
    const onSave = vi.fn<(data: TransactionSavePayload) => void>()
    const onDelete = vi.fn<(applyTo: TransactionApplyScope) => void>()
    const view = renderWithProviders(
      <TransactionDialog
        open
        onClose={vi.fn()}
        transaction={transaction}
        categories={[]}
        categoryGroups={[]}
        accounts={[account]}
        onSave={onSave}
        onDelete={onDelete}
        loading={false}
        error={null}
        isSynced={transaction.source === 'sync'}
      />,
    )
    return { ...view, onSave, onDelete }
  }

  it.each([
    ['this installment', 'transactions.installmentScopeThis', 'this'],
    ['this and future installments', 'transactions.installmentScopeFuture', 'future'],
    ['all installments', 'transactions.installmentScopeAll', 'all'],
  ] as const)(
    'prompts for delete scope on a synced installment row carrying installment_series_id and passes %s',
    async (_label, buttonKey, expectedScope: TransactionApplyScope) => {
      const { user, onDelete } = renderDialog(makeTx())

      await user.click(await screen.findByRole('button', { name: t('common.delete') }))

      const scopeHeading = await screen.findByRole('heading', {
        name: t('transactions.installmentScopeTitle'),
      })
      const scopeDialog = scopeHeading.closest('[role="dialog"]') as HTMLElement
      expect(within(scopeDialog).getByText(t('transactions.installmentScopeDeleteDesc'))).toBeInTheDocument()
      expect(onDelete).not.toHaveBeenCalled()

      await user.click(within(scopeDialog).getByRole('button', { name: t(buttonKey) }))

      expect(onDelete).toHaveBeenCalledExactlyOnceWith(expectedScope)
      await waitFor(() => {
        expect(
          screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
        ).not.toBeInTheDocument()
      })
    },
  )

  it('closes the delete-scope dialog on Escape without calling onDelete', async () => {
    const { user, onDelete } = renderDialog(makeTx())

    await user.click(await screen.findByRole('button', { name: t('common.delete') }))
    await screen.findByRole('heading', { name: t('transactions.installmentScopeTitle') })

    await user.keyboard('{Escape}')

    await waitFor(() => {
      expect(
        screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
      ).not.toBeInTheDocument()
    })
    expect(onDelete).not.toHaveBeenCalled()
  })

  it('skips both edit-scope and delete-scope prompts for an unlinked synced installment lacking installment_series_id', async () => {
    const unlinkedSyncedTx = makeTx({ installment_series_id: null })
    const { user, onSave, onDelete } = renderDialog(unlinkedSyncedTx)

    const notesInput = await screen.findByPlaceholderText(t('transactions.notesPlaceholder'))
    await user.type(notesInput, 'Gift')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(
      screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
    ).not.toBeInTheDocument()
    expect(onSave.mock.calls[0][0]).not.toHaveProperty('apply_to')

    await user.click(screen.getByRole('button', { name: t('common.delete') }))
    expect(onDelete).toHaveBeenCalledExactlyOnceWith('this')
    expect(
      screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
    ).not.toBeInTheDocument()
  })

  it('opens both edit-scope and delete-scope prompts for manual installment series rows', async () => {
    const manualSeriesTx = makeTx({
      source: 'manual',
      external_id: null,
      installment_series_id: 'series-1',
    })
    const { user, onSave, onDelete } = renderDialog(manualSeriesTx)

    const notesInput = await screen.findByPlaceholderText(t('transactions.notesPlaceholder'))
    await user.type(notesInput, 'Updated note')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    const editHeading = await screen.findByRole('heading', {
      name: t('transactions.installmentScopeTitle'),
    })
    const editDialog = editHeading.closest('[role="dialog"]') as HTMLElement
    expect(within(editDialog).getByText(t('transactions.installmentScopeEditDesc'))).toBeInTheDocument()
    await user.click(within(editDialog).getByRole('button', { name: t('transactions.installmentScopeFuture') }))
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(onSave.mock.calls[0][0]).toMatchObject({ apply_to: 'future' })

    await user.click(screen.getByRole('button', { name: t('common.delete') }))
    const deleteHeading = await screen.findByRole('heading', {
      name: t('transactions.installmentScopeTitle'),
    })
    const deleteDialog = deleteHeading.closest('[role="dialog"]') as HTMLElement
    expect(within(deleteDialog).getByText(t('transactions.installmentScopeDeleteDesc'))).toBeInTheDocument()
    await user.click(within(deleteDialog).getByRole('button', { name: t('transactions.installmentScopeAll') }))
    expect(onDelete).toHaveBeenCalledExactlyOnceWith('all')
  })

  it.each([
    [
      'an unlinked synced installment row without installment_series_id',
      makeTx({ installment_series_id: null }),
    ],
    [
      'a single-installment (1/1) row',
      makeTx({ installment_number: 1, total_installments: 1 }),
    ],
    [
      'a non-installment synced row',
      makeTx({
        installment_series_id: null,
        installment_number: null,
        total_installments: null,
        installment_total_amount: null,
        installment_purchase_date: null,
      }),
    ],
  ])('deletes %s directly without opening the scope dialog', async (_label, tx) => {
    const { user, onDelete } = renderDialog(tx)

    await user.click(await screen.findByRole('button', { name: t('common.delete') }))

    expect(onDelete).toHaveBeenCalledExactlyOnceWith('this')
    expect(
      screen.queryByRole('heading', { name: t('transactions.installmentScopeTitle') }),
    ).not.toBeInTheDocument()
  })
})
