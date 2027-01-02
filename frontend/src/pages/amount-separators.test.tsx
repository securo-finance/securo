import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import { currencies, payees, settings } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'
import { AccountDialog } from './accounts'

// RON shows "1.234,56": dot grouping, comma decimals (issue #2517).
const shown = vi.hoisted(() => ({ locale: 'ro-RO' }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'ro-RO',
  useDisplayLocale: () => shown.locale,
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: false, MASK: '••••' }),
}))
vi.mock('@/contexts/auth-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/auth-context')>()),
  useAuth: () => ({ user: null }),
}))
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  currencies: { list: vi.fn() },
  payees: { list: vi.fn() },
  settings: { attachments: vi.fn() },
}))

beforeEach(() => {
  shown.locale = 'ro-RO'
  vi.mocked(currencies.list).mockResolvedValue([])
  vi.mocked(payees.list).mockResolvedValue([])
  vi.mocked(settings.attachments).mockResolvedValue({
    allowed_extensions: ['pdf'],
    max_file_size_mb: 10,
    max_attachments_per_transaction: 10,
  })
})

async function savedTransactionAmount(typed: string) {
  const onSave = vi.fn()
  const { user, unmount } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={null}
      categories={[]}
      categoryGroups={[]}
      accounts={[{ id: 'acct-1', name: 'Cash', currency: 'RON' }]}
      defaultAccountId="acct-1"
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )
  const dialog = await screen.findByRole('dialog')
  await user.type(dialog.querySelector('input[required]:not([inputmode])') as HTMLInputElement, 'Coffee')
  await user.type(dialog.querySelector('input[inputmode="decimal"]') as HTMLInputElement, typed)
  await user.click(within(dialog).getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenCalledTimes(1)
  unmount()
  return onSave.mock.calls[0][0].amount
}

function savedOpeningBalance(typed: string) {
  const onSave = vi.fn()
  const { unmount } = renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />,
  )
  fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: 'Cash' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balance')), { target: { value: typed } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenCalledTimes(1)
  unmount()
  return onSave.mock.calls[0][0].balance
}

describe('the same typed amount means the same amount in both dialogs (#2517)', () => {
  it.each([
    ['10.25', 10.25],
    ['5,25', 5.25],
    ['1.234,56', 1234.56],
    ['1.500', 1500],
  ])('reads %s as %s', async (typed, expected) => {
    expect(savedOpeningBalance(typed)).toBe(expected)
    expect(await savedTransactionAmount(typed)).toBe(expected)
  })
})

describe('the account dialog amount fields', () => {
  it('explains an amount it cannot read and does not save', () => {
    const onSave = vi.fn()
    renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)
    const balance = screen.getByLabelText(t('accounts.balance'))

    fireEvent.change(balance, { target: { value: '12abc' } })
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    expect(balance).toHaveAttribute('aria-invalid', 'true')
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave).not.toHaveBeenCalled()

    fireEvent.change(balance, { target: { value: '12,50' } })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('shows a saved balance and credit limit with the locale separators and sends them back unchanged', () => {
    const card = {
      id: 'card-1', connection_id: null, name: 'Card', display_name: null, type: 'credit_card',
      balance: '1250.50' as unknown as number, currency: 'RON', balance_date: '2026-08-01',
      credit_limit: '5000.75' as unknown as number, statement_close_day: 5, payment_due_day: 15,
    } as Account
    const onSave = vi.fn()
    renderWithProviders(<AccountDialog open onClose={vi.fn()} account={card} onSave={onSave} loading={false} />)

    expect(screen.getByLabelText(t('accounts.balanceCreditCard'))).toHaveValue('1250,5')
    expect(screen.getByLabelText(t('accounts.creditLimit'))).toHaveValue('5000,75')
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave.mock.calls[0][0]).toMatchObject({ balance: 1250.5, credit_limit: 5000.75 })
    expect(onSave.mock.calls[0][0]).not.toHaveProperty('balance_date')
  })

  it('refuses more than two decimals, as the number field step did', () => {
    const onSave = vi.fn()
    renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)
    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: 'Cash' } })
    fireEvent.change(screen.getByLabelText(t('accounts.balance')), { target: { value: '0,001' } })
    expect(screen.getByRole('alert')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave).not.toHaveBeenCalled()
  })

  it('lets a checking balance go below zero', () => {
    renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={vi.fn()} loading={false} />)
    // A checking account may be overdrawn.
    fireEvent.change(screen.getByLabelText(t('accounts.balance')), { target: { value: '-5' } })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('refuses a negative card balance', () => {
    const card = {
      id: 'card-1', connection_id: null, name: 'Card', display_name: null, type: 'credit_card',
      balance: 0, currency: 'RON', balance_date: '2026-08-01',
      credit_limit: null, statement_close_day: null, payment_due_day: null,
    } as Account
    const onSave = vi.fn()
    renderWithProviders(<AccountDialog open onClose={vi.fn()} account={card} onSave={onSave} loading={false} />)
    fireEvent.change(screen.getByLabelText(t('accounts.balanceCreditCard')), { target: { value: '-5' } })
    expect(screen.getByRole('alert')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave).not.toHaveBeenCalled()
  })

  it('rewrites untouched saved amounts when the number format lands after the dialog opened', () => {
    const card = {
      id: 'card-1', connection_id: null, name: 'Card', display_name: null, type: 'credit_card',
      balance: '5.25' as unknown as number, currency: 'RON', balance_date: '2026-08-01',
      credit_limit: '5000.75' as unknown as number, statement_close_day: 5, payment_due_day: 15,
    } as Account
    // The fallback locale first, before the workspace setting is read.
    shown.locale = 'en-US'
    const onSave = vi.fn()
    const ui = () => <AccountDialog open onClose={vi.fn()} account={card} onSave={onSave} loading={false} />
    const { rerender } = renderWithProviders(ui())
    expect(screen.getByLabelText(t('accounts.creditLimit'))).toHaveValue('5000.75')
    // The user edits the limit while the setting is still loading; that text is theirs.
    fireEvent.change(screen.getByLabelText(t('accounts.creditLimit')), { target: { value: '6000' } })

    shown.locale = 'fr-FR'
    rerender(ui())

    expect(screen.getByLabelText(t('accounts.balanceCreditCard'))).toHaveValue('5,25')
    expect(screen.getByLabelText(t('accounts.creditLimit'))).toHaveValue('6000')
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave.mock.calls[0][0]).toMatchObject({ balance: 5.25, credit_limit: 6000 })
    expect(onSave.mock.calls[0][0]).not.toHaveProperty('balance_date')
  })
})
