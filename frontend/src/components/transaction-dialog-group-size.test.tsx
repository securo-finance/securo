import { screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { TransactionDialog } from '@/components/transaction-dialog'
import { currencies, payees, settings } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'

// Dot grouping, comma decimal: where "1.2345" used to be saved as 12345.
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'pt-BR',
  useDisplayLocale: () => 'pt-BR',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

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
  vi.mocked(currencies.list).mockResolvedValue([])
  vi.mocked(payees.list).mockResolvedValue([])
  vi.mocked(settings.attachments).mockResolvedValue({
    allowed_extensions: ['pdf'],
    max_file_size_mb: 10,
    max_attachments_per_transaction: 10,
  })
})

async function renderNewTransaction() {
  const onSave = vi.fn()
  const { user } = renderWithProviders(
    <TransactionDialog
      open
      onClose={vi.fn()}
      transaction={null}
      categories={[]}
      categoryGroups={[]}
      accounts={[{ id: 'acct-1', name: 'Conta', currency: 'BRL' }]}
      defaultAccountId="acct-1"
      onSave={onSave}
      loading={false}
      error={null}
    />,
  )
  const dialog = await screen.findByRole('dialog')
  const description = dialog.querySelector('input[required]:not([inputmode])') as HTMLInputElement
  const amount = dialog.querySelector('input[inputmode="decimal"]') as HTMLInputElement
  return { user, dialog, description, amount, onSave }
}

describe('TransactionDialog with a misplaced thousands mark', () => {
  it('marks the amount invalid and does not save it as another number', async () => {
    const { user, dialog, description, amount, onSave } = await renderNewTransaction()

    await user.type(description, 'Mercado')
    await user.type(amount, '1.2345')

    expect(within(dialog).getByRole('alert')).toHaveTextContent(
      t('common.invalidAmount', { example: '1234,56' }),
    )
    expect(amount).toHaveAttribute('aria-invalid', 'true')

    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))
    expect(onSave).not.toHaveBeenCalled()
  })

  it('saves a well placed group', async () => {
    const { user, dialog, description, amount, onSave } = await renderNewTransaction()

    await user.type(description, 'Mercado')
    await user.type(amount, '12.345,67')
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledTimes(1)
    expect(onSave.mock.calls[0][0].amount).toBe(12345.67)
  })
})
