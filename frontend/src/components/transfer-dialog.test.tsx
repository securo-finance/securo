import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { goals as goalsApi } from '@/lib/api'
import type { ModuleId } from '@/lib/modules'
import { TransferDialog } from './transfer-dialog'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'
import type { Account, Goal } from '@/types'

const display = vi.hoisted(() => ({ locale: 'en-US', settled: true, privacyMode: false }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDisplayLocaleFailed: () => false,
  useDateLocale: () => display.locale,
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({
    privacyMode: display.privacyMode,
    togglePrivacyMode: vi.fn(),
    mask: (value: string) => (display.privacyMode ? '•••••' : value),
    MASK: '•••••',
  }),
}))

vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))

const accounts = [
  { id: 'a', name: 'Source', type: 'checking', currency: 'BRL' },
  { id: 'b', name: 'Same currency', type: 'checking', currency: 'BRL' },
  { id: 'c', name: 'Other currency', type: 'checking', currency: 'USD' },
] as Account[]

function renderDialog() {
  const onSave = vi.fn()
  const view = renderWithProviders(
    <TransferDialog open accounts={accounts} onClose={vi.fn()} onSave={onSave} loading={false} defaultFromAccountId="a" />,
  )
  return { ...view, onSave }
}

function fillTransfer(to: string, amount: string) {
  fireEvent.change(screen.getByLabelText(t('transactions.transferToAccount')), { target: { value: to } })
  fireEvent.change(screen.getByLabelText(/^Amount\s*\(BRL\)$/), { target: { value: amount } })
  fireEvent.change(screen.getByLabelText(t('transactions.transferDescription')), { target: { value: 'Savings' } })
}

const amountField = () => screen.getByLabelText(/^Amount\s*\(BRL\)$/)
const destinationField = () => screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))
const saveButton = () => screen.getByRole('button', { name: t('common.save') })

describe('transfer dialog amounts', () => {
  beforeEach(() => {
    display.locale = 'pt-BR'
    display.settled = true
    display.privacyMode = false
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('keeps the amounts and Save closed until the number format settles', () => {
    display.settled = false
    display.locale = 'en-US'
    const { onSave, rerender } = renderDialog()
    fireEvent.change(screen.getByLabelText(t('transactions.transferToAccount')), { target: { value: 'c' } })

    expect(amountField()).toBeDisabled()
    expect(destinationField()).toBeDisabled()
    expect(saveButton()).toBeDisabled()
    fireEvent.submit(saveButton().closest('form')!)
    expect(onSave).not.toHaveBeenCalled()

    display.settled = true
    display.locale = 'de-DE'
    rerender(
      <TransferDialog open accounts={accounts} onClose={vi.fn()} onSave={onSave} loading={false} defaultFromAccountId="a" />,
    )
    fireEvent.change(amountField(), { target: { value: '1.000' } })
    fireEvent.change(screen.getByLabelText(t('transactions.transferDescription')), { target: { value: 'Savings' } })
    fireEvent.click(saveButton())

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ amount: 1000 }))
  })

  it.each([
    ['10,25', 10.25],
    ['1.234,50', 1234.5],
  ])('reads the amount %s in the display format', (typed, expected) => {
    const { onSave } = renderDialog()
    fillTransfer('b', typed)

    fireEvent.click(saveButton())

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ amount: expected, destination_amount: undefined }))
  })

  it('reads the converted amount in the display format', () => {
    const { onSave } = renderDialog()
    fillTransfer('c', '1.000,00')
    fireEvent.change(destinationField(), { target: { value: '182,35' } })

    fireEvent.click(saveButton())

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ amount: 1000, destination_amount: 182.35 }))
  })

  it('shows the amount placeholder in the display format', () => {
    renderDialog()
    expect(amountField()).toHaveAttribute('placeholder', '0,00')
  })

  it.each(['12abc', '10,255'])('refuses an unreadable amount %s with a message', (typed) => {
    const { onSave } = renderDialog()
    fillTransfer('b', typed)

    expect(amountField()).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    expect(saveButton()).toBeDisabled()
    fireEvent.submit(saveButton().closest('form')!)
    expect(onSave).not.toHaveBeenCalled()
  })

  it.each(['0', '-5'])('refuses an amount of %s that is not above zero', (typed) => {
    const { onSave } = renderDialog()
    fillTransfer('b', typed)

    expect(screen.getByRole('alert')).toHaveTextContent(t('transactions.amountErrors.notPositive'))
    expect(saveButton()).toBeDisabled()
    expect(onSave).not.toHaveBeenCalled()
  })

  it('refuses an unreadable converted amount instead of dropping it', () => {
    const { onSave } = renderDialog()
    fillTransfer('c', '100')
    fireEvent.change(destinationField(), { target: { value: '18x' } })

    expect(destinationField()).toHaveAttribute('aria-invalid', 'true')
    expect(saveButton()).toBeDisabled()
    fireEvent.submit(saveButton().closest('form')!)
    expect(onSave).not.toHaveBeenCalled()
  })

  it('does not fetch goals or render PocketAllocator when the goals module is disabled', () => {
    const listGoals = vi.spyOn(goalsApi, 'list').mockResolvedValue([])
    const workspace = { canWrite: true, hasModule: (id: ModuleId) => id !== 'goals' }

    renderWithProviders(
      <WorkspaceContext.Provider
        value={workspace as unknown as React.ContextType<typeof WorkspaceContext>}
      >
        <TransferDialog
          open
          accounts={accounts}
          onClose={vi.fn()}
          onSave={vi.fn()}
          loading={false}
          defaultFromAccountId="a"
        />
      </WorkspaceContext.Provider>,
    )

    expect(listGoals).not.toHaveBeenCalled()
    expect(screen.queryByText(t('goals.transactionAllocation'))).not.toBeInTheDocument()
  })

  it('keeps new-transfer pocket allocations visible and editable in privacy mode', async () => {
    display.privacyMode = true
    display.locale = 'en-US'
    const queryClient = createTestQueryClient()
    const sourcePocket = {
      id: 'pocket-from', user_id: 'user', name: 'Source Pocket', target_amount: 500,
      current_amount: 100, currency: 'BRL', target_amount_primary: null,
      current_amount_primary: null, target_date: null, tracking_type: 'pocket',
      account_id: 'a', asset_id: null, asset_group_id: null, status: 'active',
      icon: null, color: null, position: 0, metadata_json: null, created_at: '',
      updated_at: '', percentage: 20, monthly_contribution: null, on_track: null,
      account_name: 'Source', asset_name: null, asset_group_name: null,
    } satisfies Goal
    queryClient.setQueryData(['goals', 'pocket-allocator'], [sourcePocket])
    const onSave = vi.fn()
    const { user } = renderWithProviders(
      <TransferDialog
        open
        accounts={accounts}
        onClose={vi.fn()}
        onSave={onSave}
        loading={false}
        defaultFromAccountId="a"
      />,
      { queryClient },
    )

    fillTransfer('b', '80')
    expect(screen.getByText(/Allocated:/)).not.toHaveTextContent('•••••')
    await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
    const input = screen.getByLabelText('Allocation for Source Pocket')
    expect(input).not.toHaveAttribute('readonly')
    fireEvent.change(input, { target: { value: '50' } })
    await user.click(screen.getByRole('button', { name: 'Apply' }))

    // Reopening the unsaved transfer draft keeps the typed allocation visible and editable.
    expect(screen.getByText(/Allocated:/)).not.toHaveTextContent('•••••')
    await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
    const editInput = screen.getByLabelText('Allocation for Source Pocket')
    expect(editInput).toHaveValue('50')
    expect(editInput).not.toHaveAttribute('readonly')
  })
})
