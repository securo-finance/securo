import { fireEvent, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { BalanceAdjustmentDialog } from '@/components/balance-adjustment-dialog'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'

const adjustBalance = vi.fn()
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
const display = vi.hoisted(() => ({ locale: 'en-US', settled: true }))

vi.mock('@/lib/api', () => ({
  accounts: { adjustBalance: (id: string, body: unknown) => adjustBalance(id, body) },
}))
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
}))

const money = (value: number) => formatCurrency(value, 'BRL', display.locale)

function renderDialog(overrides: Partial<Account> = {}) {
  const onClose = vi.fn()
  const account = {
    id: 'acc', name: 'Cash', type: 'checking', currency: 'BRL', current_balance: 300, ...overrides,
  } as Account
  renderWithProviders(<BalanceAdjustmentDialog open onClose={onClose} account={account} />)
  return onClose
}

const card = { type: 'credit_card', current_balance: -500 } satisfies Partial<Account>

function type(value: string, label = t('accounts.balanceToday')) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

const save = () => screen.getByRole('button', { name: t('common.save') })
const excludeSwitch = () => screen.getByRole('switch', { name: t('transactions.excludeFromReports') })

describe('BalanceAdjustmentDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    display.locale = 'en-US'
    display.settled = true
    adjustBalance.mockResolvedValue({ adjustment: -70, current_balance: 230, transaction_id: 'tx' })
  })

  it('starts empty, with nothing to preview or save', () => {
    renderDialog()

    expect(screen.getByLabelText(t('accounts.balanceToday'))).toHaveValue('')
    expect(screen.getByText(money(300))).toBeInTheDocument()
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
    expect(save()).toBeDisabled()
  })

  it('previews and sends a lower balance, left out of reports by default', async () => {
    const onClose = renderDialog()

    type('230')
    expect(screen.getByRole('status')).toHaveTextContent(`-${money(70)}`)
    expect(excludeSwitch()).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(save())

    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(adjustBalance).toHaveBeenCalledWith('acc', {
      balance: 230,
      description: t('accounts.balanceAdjustmentDescription'),
      exclude_from_pnl: true,
    })
    expect(toast.success).toHaveBeenCalledWith(
      t('accounts.balanceAdjustmentRecorded', { amount: `-${money(70)}` }),
    )
  })

  it('can count the difference in reports', async () => {
    renderDialog()

    type('230')
    fireEvent.click(excludeSwitch())
    fireEvent.click(save())

    await waitFor(() => expect(adjustBalance).toHaveBeenCalled())
    expect(adjustBalance.mock.calls[0][1]).toMatchObject({ exclude_from_pnl: false })
  })

  it('takes the amount owed on a card as a positive number', async () => {
    renderDialog(card)

    expect(screen.getByText(money(500))).toBeInTheDocument()
    type('320', t('accounts.amountOwedToday'))
    expect(screen.getByRole('status')).toHaveTextContent(`+${money(180)}`)
    fireEvent.click(save())

    await waitFor(() => expect(adjustBalance).toHaveBeenCalled())
    expect(adjustBalance.mock.calls[0][1]).toMatchObject({ balance: 320 })
  })

  it('shows nothing owed as zero, not minus zero', () => {
    renderDialog({ type: 'credit_card', current_balance: 0 })

    expect(screen.getByText(money(0))).toBeInTheDocument()
  })

  it('refuses a negative amount on a card', () => {
    renderDialog(card)

    type('-5', t('accounts.amountOwedToday'))

    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(save()).toBeDisabled()
  })

  it('accepts an overdrawn balance outside a card', () => {
    renderDialog()

    type('-20')

    expect(screen.getByRole('status')).toHaveTextContent(`-${money(320)}`)
    expect(save()).toBeEnabled()
  })

  it('refuses text that does not read as an amount', () => {
    renderDialog()

    type('12abc')

    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
    expect(save()).toBeDisabled()
  })

  it.each(['es-ES', 'de-DE'])('reads a decimal comma under %s', async (locale) => {
    display.locale = locale
    renderDialog()

    type('123,45')
    fireEvent.click(save())

    await waitFor(() => expect(adjustBalance).toHaveBeenCalled())
    expect(adjustBalance.mock.calls[0][1]).toMatchObject({ balance: 123.45 })
  })

  it('keeps the amount typed when the number format changes', async () => {
    renderDialog()

    type('1,000')
    display.locale = 'de-DE'
    // Any render picks up the new format.
    fireEvent.click(excludeSwitch())

    expect(screen.getByRole('status')).toHaveTextContent('+700,00')
    fireEvent.click(save())
    await waitFor(() => expect(adjustBalance).toHaveBeenCalled())
    expect(adjustBalance.mock.calls[0][1]).toMatchObject({ balance: 1000 })
  })

  it('refuses text that only reads under a new number format, until it is edited', () => {
    display.locale = 'fr-FR'
    renderDialog()

    type('1 2')
    expect(save()).toBeDisabled()
    display.locale = 'en-US'
    fireEvent.click(excludeSwitch())

    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
    expect(save()).toBeDisabled()

    type('12')
    expect(save()).toBeEnabled()
  })

  it('waits for the number format before taking an amount', () => {
    display.settled = false
    renderDialog()

    expect(screen.getByLabelText(t('accounts.balanceToday'))).toBeDisabled()
  })

  it('says when the balance already matches and leaves the decision to the server', async () => {
    adjustBalance.mockResolvedValue({ adjustment: 0, current_balance: 300, transaction_id: null })
    const onClose = renderDialog()

    type('300')
    expect(screen.getByRole('status')).toHaveTextContent(t('accounts.balanceAdjustmentMatches'))
    fireEvent.click(save())

    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(toast.success).toHaveBeenCalledWith(t('accounts.balanceAdjustmentMatched'))
  })

  it('stays open when the server refuses', async () => {
    adjustBalance.mockRejectedValue(new Error('nope'))
    const onClose = renderDialog()

    type('230')
    fireEvent.click(save())

    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(onClose).not.toHaveBeenCalled()
    expect(screen.getByLabelText(t('accounts.balanceToday'))).toHaveValue('230')
  })

  it('masks balances in privacy mode', () => {
    localStorage.setItem('privacyMode', 'true')
    renderDialog()

    type('230')

    expect(screen.queryByText(money(300))).not.toBeInTheDocument()
    expect(screen.getByRole('status')).not.toHaveTextContent(money(70))
  })
})
