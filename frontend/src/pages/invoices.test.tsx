import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'
import { useLocation } from 'react-router-dom'

import InvoicesPage from '@/pages/invoices'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  invoices: {
    settings: vi.fn(),
    summary: vi.fn(),
    facets: vi.fn(),
    list: vi.fn(),
    create: vi.fn(),
  },
  payees: { list: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
  info: { get: vi.fn() },
  fiscalDocuments: { issuers: vi.fn(), choices: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  invoices: api.invoices,
  payees: api.payees,
  fiscal: api.fiscal,
  info: api.info,
  fiscalDocuments: api.fiscalDocuments,
}))

// A small store, so a test can land the number-format setting while the
// dialog is open, as the real query does.
const display = vi.hoisted(() => {
  const listeners = new Set<() => void>()
  const store = {
    locale: 'en-US',
    settled: true,
    failed: false,
    set(patch: { locale?: string; settled?: boolean; failed?: boolean }) {
      Object.assign(store, patch)
      listeners.forEach((listener) => listener())
    },
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
  return store
})

vi.mock('@/hooks/use-display-locale', async () => {
  const { useSyncExternalStore } = await import('react')
  const useLocale = () => useSyncExternalStore(display.subscribe, () => display.locale)
  return {
    useDisplayLocale: useLocale,
    useDateLocale: useLocale,
    useDisplayLocaleSettled: () => useSyncExternalStore(display.subscribe, () => display.settled),
    useDisplayLocaleFailed: () => useSyncExternalStore(display.subscribe, () => display.failed),
  }
})

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))

describe('new invoice dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    display.locale = 'en-US'
    display.settled = true
    display.failed = false
    api.invoices.settings.mockResolvedValue({ default_payment_terms_days: 30, tax_fields: 'hidden' })
    api.invoices.summary.mockResolvedValue({
      outstanding: '0', overdue_amount: '0', overdue_count: 0, received_this_month: '0', buckets: {}, upcoming: [],
    })
    api.invoices.facets.mockResolvedValue({ years: [], counts: {} })
    api.invoices.list.mockResolvedValue([])
    api.invoices.create.mockResolvedValue({ id: 'inv-1', status: 'open' })
    api.payees.list.mockResolvedValue([
      { id: 'payee-acme', name: 'Acme Supplies' },
      { id: 'payee-beta', name: 'Beta Ltd' },
    ])
    api.fiscal.taxIdKinds.mockResolvedValue([])
  })

  async function openWithClient() {
    const rendered = renderWithProviders(<InvoicesPage />, { route: '/invoices' })
    const { user } = rendered
    await user.click(await screen.findByTestId('invoice-new-button'))
    const dialog = await screen.findByRole('dialog')
    const client = within(dialog).getByTestId('invoice-client-select')
    await waitFor(() => expect(api.payees.list).toHaveBeenCalled())
    await user.click(client)
    await user.click(await screen.findByRole('option', { name: 'Acme Supplies' }))
    expect(client).toHaveTextContent('Acme Supplies')
    return { user, dialog, client }
  }

  it('keeps the chosen client while the other fields are filled and sends it', async () => {
    const { user, dialog, client } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-total-input'))
    await user.type(within(dialog).getByTestId('invoice-total-input'), '150')
    await user.click(within(dialog).getByTestId('invoice-due-input'))
    await user.type(within(dialog).getByTestId('invoice-notes-input'), 'March')

    expect(client).toHaveTextContent('Acme Supplies')
    await user.click(within(dialog).getByRole('button', { name: /^create/i }))
    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ payee_id: 'payee-acme', total: '150.00' })
  })
  // jsdom has no layout: this pins the one-column grid that keeps the amount
  // usable on a phone (it was a few pixels wide at 390px beside the currency).
  it('puts the amount and the due date in one column below sm', async () => {
    const { dialog } = await openWithClient()

    const row = within(dialog).getByTestId('invoice-total-input').closest('.grid')
    expect(row).toContainElement(within(dialog).getByTestId('invoice-due-input'))
    expect(row).toHaveClass('grid-cols-1', 'sm:grid-cols-2')
    expect(row).not.toHaveClass('grid-cols-2')
  })

  it.each([
    ['pt-BR', '0,00'],
    ['en-US', '0.00'],
  ])('shows the total placeholder in the %s format', async (locale, placeholder) => {
    display.locale = locale
    const { dialog } = await openWithClient()

    expect(within(dialog).getByTestId('invoice-total-input')).toHaveAttribute('placeholder', placeholder)
  })

  it('sends a total typed with a decimal comma as a plain decimal', async () => {
    display.locale = 'pt-BR'
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '1.234,50')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ payee_id: 'payee-acme', total: '1234.50' })
  })

  it('leaves the total out of a draft saved without one', async () => {
    const { user, dialog } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-save-draft'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    const body = api.invoices.create.mock.calls[0][0]
    expect(body).toMatchObject({ payee_id: 'payee-acme', as_draft: true })
    expect(body).not.toHaveProperty('total')
  })

  it('keeps Create off while the total cannot be read', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '12abc')

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
  })

  it('waits for the number format, then reads the total under the one it opened with', async () => {
    display.settled = false
    const { user } = renderWithProviders(<InvoicesPage />, { route: '/invoices' })
    await user.click(await screen.findByTestId('invoice-new-button'))
    const loading = await screen.findByRole('dialog')
    expect(within(loading).queryByTestId('invoice-total-input')).not.toBeInTheDocument()

    act(() => display.set({ locale: 'de-DE', settled: true }))
    const dialog = await screen.findByRole('dialog')
    await user.type(await within(dialog).findByTestId('invoice-total-input'), '1.234')
    // A later change of the setting must not reread what was already typed.
    act(() => display.set({ locale: 'en-US' }))
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ total: '1234.00' })
  })

  it('keeps Save draft off while the total cannot be read', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '12abc')

    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()
    await user.clear(within(dialog).getByTestId('invoice-total-input'))
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeEnabled()
  })

  it('sends the same cent total it split into installments', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '2.255')
    await user.click(within(dialog).getByRole('switch'))
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    const body = api.invoices.create.mock.calls[0][0]
    const scheduled = body.installments.reduce((sum: number, row: { amount: string }) => sum + Number(row.amount), 0)
    expect(body.total).toBe('2.26')
    expect(scheduled.toFixed(2)).toBe(body.total)
  })

  it('rounds a typed half cent up', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '1.005')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ total: '1.01' })
  })

  it('refuses a total that reads 1000 times apart when the number format failed to load', async () => {
    display.locale = 'de-DE'
    display.failed = true
    const { user, dialog } = await openWithClient()
    const input = within(dialog).getByTestId('invoice-total-input')

    await user.type(input, '1,234')
    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()

    await user.clear(input)
    await user.type(input, '1.234,50')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ total: '1234.50' })
  })

  it('rounds a tiny or large total on its decimal digits', async () => {
    const { user, dialog } = await openWithClient()
    const input = within(dialog).getByTestId('invoice-total-input')

    await user.type(input, '0.0000001')
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeEnabled()
    await user.clear(input)
    await user.type(input, '9999999999999.99')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ total: '9999999999999.99' })
  })

  it('refuses a guessed thousands mark behind a direction mark', async () => {
    display.locale = 'de-DE'
    display.failed = true
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '\u200e1.234')

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()
  })

  it.each(['1, 500', '\u200e1 .234', '1 , 500 '])('refuses a guessed thousands mark with spaces around it (%j)', async (text) => {
    display.locale = 'de-DE'
    display.failed = true
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), text)

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()
  })

  it('follows a number format that recovers before anything is typed', async () => {
    display.locale = 'de-DE'
    display.failed = true
    const { user, dialog } = await openWithClient()

    act(() => display.set({ locale: 'en-US', failed: false }))
    await user.type(within(dialog).getByTestId('invoice-total-input'), '1,500')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ total: '1500.00' })
  })

  it('rounds on the typed digits, not on a rounded copy of them', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '1.0049999')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ total: '1.00' })
  })

  it('treats a number format loading again as a guess', async () => {
    display.locale = 'de-DE'
    const { user, dialog } = await openWithClient()

    act(() => display.set({ settled: false }))
    await user.type(within(dialog).getByTestId('invoice-total-input'), '1,234')

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()
  })

  it('reads a line price typed with a decimal comma and sends it as a plain decimal', async () => {
    display.locale = 'pt-BR'
    const { user, dialog } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-add-line'))
    await user.type(within(dialog).getByTestId('invoice-line-description-0'), 'Consultoria')
    await user.clear(within(dialog).getByTestId('invoice-line-quantity-0'))
    await user.type(within(dialog).getByTestId('invoice-line-quantity-0'), '1,5')
    await user.clear(within(dialog).getByTestId('invoice-line-price-0'))
    await user.type(within(dialog).getByTestId('invoice-line-price-0'), '12,50')

    // 1,5 × 12,50 is 18,75, not zero, and the total field says it the same way.
    expect(within(dialog).getByTestId('invoice-line-amount-0')).toHaveTextContent(/18,75/)
    expect(within(dialog).getByTestId('invoice-total-input')).toHaveValue('18,75')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0].lines).toEqual([
      expect.objectContaining({ description: 'Consultoria', quantity: '1.5', unit_price: '12.50' }),
    ])
  })

  it('reads lines in the format the form has when they are added, not when it first mounted', async () => {
    const { user } = await openWithClient()
    // The dialog closes and stays mounted; the workspace format changes.
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    act(() => display.set({ locale: 'pt-BR' }))
    await user.click(screen.getByTestId('invoice-new-button'))
    const reopened = await screen.findByRole('dialog')

    await user.click(within(reopened).getByTestId('invoice-add-line'))
    await user.type(within(reopened).getByTestId('invoice-line-description-0'), 'Consultoria')
    await user.clear(within(reopened).getByTestId('invoice-line-price-0'))
    await user.type(within(reopened).getByTestId('invoice-line-price-0'), '1.234')
    // Kept from the first line on: another tab changing it back doesn't re-read.
    act(() => display.set({ locale: 'en-US' }))
    await user.click(within(reopened).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0].lines).toEqual([
      expect.objectContaining({ description: 'Consultoria', unit_price: '1234.00' }),
    ])
  })

  it('holds both buttons while a line price cannot be read', async () => {
    const { user, dialog } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-add-line'))
    await user.type(within(dialog).getByTestId('invoice-line-description-0'), 'Design')
    await user.clear(within(dialog).getByTestId('invoice-line-price-0'))
    await user.type(within(dialog).getByTestId('invoice-line-price-0'), '12abc')

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()
    // Said beside the field, not only by greyed buttons.
    expect(within(dialog).getByTestId('invoice-line-price-0')).toHaveAttribute('aria-invalid', 'true')
    expect(within(dialog).getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234.56' }))
  })

  it('splits and sends installments typed with a decimal comma as plain decimals', async () => {
    display.locale = 'pt-BR'
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '3.000,00')
    await user.click(within(dialog).getByRole('switch'))
    // Seeded in the reader's notation: "1500.00" reads as 150000 in pt-BR.
    expect(within(dialog).getByTestId('installment-amount-0')).toHaveValue('1500,00')
    await user.clear(within(dialog).getByTestId('installment-amount-0'))
    await user.type(within(dialog).getByTestId('installment-amount-0'), '1.000,50')
    await user.clear(within(dialog).getByTestId('installment-amount-1'))
    await user.type(within(dialog).getByTestId('installment-amount-1'), '1999,50')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    const body = api.invoices.create.mock.calls[0][0]
    expect(body.total).toBe('3000.00')
    expect(body.installments.map((row: { amount: string }) => row.amount)).toEqual(['1000.50', '1999.50'])
  })

  it('holds both buttons while an installment amount cannot be read', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '100')
    await user.click(within(dialog).getByRole('switch'))
    await user.clear(within(dialog).getByTestId('installment-amount-1'))
    await user.type(within(dialog).getByTestId('installment-amount-1'), '50abc')

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
    // A draft would save without the schedule.
    expect(within(dialog).getByTestId('invoice-save-draft')).toBeDisabled()
    expect(within(dialog).getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234.56' }))
  })

  it('holds both buttons while an installment has no date or is worth nothing', async () => {
    const { user, dialog } = await openWithClient()
    const create = within(dialog).getByTestId('invoice-create-submit')
    const draft = within(dialog).getByTestId('invoice-save-draft')

    await user.type(within(dialog).getByTestId('invoice-total-input'), '100')
    await user.click(within(dialog).getByRole('switch'))
    expect(create).toBeEnabled()

    const due = within(dialog).getByTestId('installment-due-0')
    await user.clear(due)
    expect(create).toBeDisabled()
    expect(draft).toBeDisabled()
    expect(within(dialog).getByRole('alert')).toHaveTextContent(t('invoices.errors.installment_due_required'))
    await user.type(due, '2026-10-01')
    expect(create).toBeEnabled()

    // Still adds up to the total, so the check below the rows is happy.
    for (const [index, amount] of [[0, '0'], [1, '100']] as const) {
      await user.clear(within(dialog).getByTestId(`installment-amount-${index}`))
      await user.type(within(dialog).getByTestId(`installment-amount-${index}`), amount)
    }
    expect(create).toBeDisabled()
    expect(draft).toBeDisabled()
    expect(within(dialog).getByRole('alert')).toHaveTextContent(t('invoices.errors.installment_amount_not_positive'))
    expect(api.invoices.create).not.toHaveBeenCalled()
  })

  // The size of a form is a promise: filling it must not change it (jsdom has
  // no layout, so the classes that set the size are compared).
  it('keeps one size while the client, items and installments change', async () => {
    const { user, dialog, client } = await openWithClient()
    const size = dialog.className
    const field = client.className
    expect(client).toHaveClass('w-full')

    await user.click(within(dialog).getByTestId('invoice-add-line'))
    expect(dialog.className).toBe(size)
    await user.click(within(dialog).getByRole('switch'))
    expect(dialog.className).toBe(size)
    await user.click(client)
    await user.click(await screen.findByRole('option', { name: 'Beta Ltd' }))
    expect(client.className).toBe(field)
    await user.click(within(dialog).getByTestId('invoice-remove-line-0'))
    expect(dialog.className).toBe(size)
  })

  it('finds a client by typing part of the name', async () => {
    const { user, dialog } = await openWithClient()
    const client = within(dialog).getByRole('button', { name: new RegExp(t('invoices.field.client')) })

    await user.click(client)
    await user.keyboard('bet')
    expect(screen.queryByRole('option', { name: 'Acme Supplies' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: 'Beta Ltd' }))

    expect(client).toHaveTextContent('Beta Ltd')
  })

  it('says what the items add up to in one place', async () => {
    const { user, dialog } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-add-line'))
    await user.type(within(dialog).getByTestId('invoice-line-price-0'), '{selectall}12.50')

    expect(within(dialog).getByTestId('invoice-total-input')).toHaveValue('12.50')
    expect(within(dialog).getByTestId('invoice-total-input')).toHaveAccessibleDescription(t('invoices.field.totalFromLines'))
    expect(within(dialog).queryByTestId('invoice-lines-total')).not.toBeInTheDocument()
  })

  it('says why an amount cannot be read, in the room its hint already has', async () => {
    const { user, dialog } = await openWithClient()
    const total = within(dialog).getByTestId('invoice-total-input')
    const note = document.getElementById('invoice-total-note')
    expect(note).toBeInTheDocument()

    await user.type(total, '12abc')

    expect(document.getElementById('invoice-total-note')).toBe(note)
    expect(total).toHaveAttribute('aria-invalid', 'true')
    expect(total).toHaveAccessibleDescription(t('common.invalidAmount', { example: '1234.56' }))
  })

  // jsdom has no layout, so this checks the classes that make the body the
  // part that scrolls: without min-h-0 a flex child never shrinks below its
  // content, and the buttons end up below the bottom of the screen.
  it('scrolls the body and keeps the title and the buttons outside it', async () => {
    const { dialog } = await openWithClient()
    const body = within(dialog).getByTestId('invoice-dialog-body')
    expect(body).toHaveClass('min-h-0', 'flex-1', 'overflow-y-auto')
    expect(body.parentElement).toBe(dialog)
    expect(dialog).toHaveClass('flex', 'flex-col', 'max-h-[calc(100dvh-2rem)]')
    expect(body).toContainElement(within(dialog).getByTestId('invoice-installments-editor'))
    expect(body).not.toContainElement(within(dialog).getByRole('heading'))
    expect(body).not.toContainElement(within(dialog).getByTestId('invoice-create-submit'))
    expect(body).not.toContainElement(within(dialog).getByTestId('invoice-save-draft'))
  })
})

describe('fiscal document setup', () => {
  beforeEach(() => {
    api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
    api.fiscalDocuments.issuers.mockResolvedValue([{ key: 'nfse-nacional' }])
    api.fiscalDocuments.choices.mockResolvedValue({ enabled: true })
  })

  it('is one click away where documents can be issued', async () => {
    renderWithProviders(<InvoicesPage />)
    expect(await screen.findByTestId('invoice-fiscal-button')).toHaveTextContent(t('fiscalDocuments.title'))
  })

  it.each([
    ['the feature is off', () => api.info.get.mockResolvedValue({ features: {} })],
    ['nobody issues for this workspace', () => api.fiscalDocuments.issuers.mockResolvedValue([])],
    ['it cannot be known', () => api.fiscalDocuments.issuers.mockRejectedValue(new Error('down'))],
  ])('does not show when %s', async (_, arrange) => {
    arrange()
    const { queryClient } = renderWithProviders(<InvoicesPage />)
    expect(await screen.findByTestId('invoice-new-button')).toBeInTheDocument()
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(screen.queryByTestId('invoice-fiscal-button')).not.toBeInTheDocument()
  })
})

describe('open invoices from another year', () => {
  const year = new Date().getFullYear()
  const old = {
    id: 'inv-old', payee: { id: 'payee-old', name: 'Last Year Ltd' }, state: 'overdue', number: 1,
    total: '700.00', balance: '700.00', currency: 'USD', due_date: `${year - 1}-12-20`,
    next_due_date: null, days_overdue: 9, schedule_id: null, installments: [],
  }
  const recent = { ...old, id: 'inv-new', payee: { id: 'payee-new', name: 'This Year Ltd' }, state: 'paid', balance: '0', days_overdue: 0 }

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.invoices.settings.mockResolvedValue({ default_payment_terms_days: 30, tax_fields: 'hidden' })
    api.invoices.summary.mockResolvedValue({
      outstanding: '700', overdue_amount: '700', overdue_count: 1, received_this_month: '0', buckets: {}, upcoming: [],
    })
    api.invoices.facets.mockImplementation(async (picked?: number) => ({
      years: [year, year - 1],
      counts: { all: picked ? 1 : 2, open: 1, overdue: 1, paid: 1, draft: 0 },
      open_other_years: picked === year ? 1 : 0,
    }))
    api.invoices.list.mockImplementation(async (params: { state?: string; year?: number }) => {
      const found = params.year === year ? [recent] : [recent, old]
      if (params.state === 'outstanding' || params.state === 'overdue') return found.filter((row) => row === old)
      return params.state ? found.filter((row) => row.state === params.state) : found
    })
  })

  it.each(['receivable', 'payable'])('lists them under open and overdue in the %s ledger, and says it is every year', async (direction) => {
    const { user } = renderWithProviders(<InvoicesPage />, { route: '/invoices' })
    await user.click(await screen.findByTestId(`invoice-direction-${direction}`))
    const picker = screen.getByTestId('invoice-year-trigger')

    for (const filter of ['open', 'overdue']) {
      await user.click(screen.getByTestId(`invoice-filter-${filter}`))
      expect(await screen.findByText('Last Year Ltd')).toBeInTheDocument()
      expect(picker).toHaveTextContent(t('invoices.allYears'))
      expect(picker).toBeDisabled()
      expect(screen.queryByTestId('invoice-open-other-years')).not.toBeInTheDocument()
    }

    // The year picked before is still there for the filters it narrows.
    await user.click(screen.getByTestId('invoice-filter-paid'))
    expect(await screen.findByText('This Year Ltd')).toBeInTheDocument()
    expect(picker).toHaveTextContent(t('invoices.fiscalYear', { year }))
    expect(picker).toBeEnabled()
    expect(api.invoices.list).toHaveBeenLastCalledWith(expect.objectContaining({ direction, state: 'paid', year }))
  })

  it('loads the rest of every year, a page at a time', async () => {
    const all = Array.from({ length: 101 }, (_, i) => ({ ...old, id: `old-${i}`, payee: { id: `p-${i}`, name: `Client ${i}` } }))
    api.invoices.list.mockImplementation(async ({ limit, offset, year: asked }: { limit: number; offset: number; year?: number }) =>
      asked ? [recent] : all.slice(offset, offset + limit))
    const { user } = renderWithProviders(<InvoicesPage />, { route: '/invoices' })

    for (const [filter, state] of [['open', 'outstanding'], ['overdue', 'overdue']]) {
      await user.click(await screen.findByTestId(`invoice-filter-${filter}`))
      expect(await screen.findByText('Client 99')).toBeInTheDocument()
      expect(screen.queryByText('Client 100')).not.toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: t('accessLog.loadMore') }))
      expect(await screen.findByText('Client 100')).toBeInTheDocument()
      expect(api.invoices.list).toHaveBeenLastCalledWith({ direction: 'receivable', state, limit: 100, offset: 100 })
      expect(screen.queryByRole('button', { name: t('accessLog.loadMore') })).not.toBeInTheDocument()
    }
  })

  it.each([
    ['has invoices of its own', [recent]],
    ['is empty', []],
  ])('warns in All when the year %s, and opens every year', async (_, thisYear) => {
    api.invoices.list.mockImplementation(async (params: { year?: number }) => (params.year ? thisYear : [recent, old]))
    const { user } = renderWithProviders(<InvoicesPage />, { route: '/invoices' })

    const notice = await screen.findByTestId('invoice-open-other-years')
    expect(notice).toHaveTextContent(t('invoices.openOtherYears', { count: 1 }))
    expect(screen.queryByText('Last Year Ltd')).not.toBeInTheDocument()
    // One way out, not the same button twice.
    await user.click(await screen.findByRole('button', { name: t('invoices.showAllYears') }))

    expect(await screen.findByText('Last Year Ltd')).toBeInTheDocument()
    expect(screen.queryByTestId('invoice-open-other-years')).not.toBeInTheDocument()
  })
})

describe('the filters in the address', () => {
  const year = new Date().getFullYear()
  const Address = () => <output data-testid="address">{useLocation().search}</output>
  const open = (route: string) => renderWithProviders(<><InvoicesPage /><Address /></>, { route })
  const counts = { all: 0, open: 0, overdue: 0, paid: 0, draft: 0 }

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    api.invoices.settings.mockResolvedValue({ default_payment_terms_days: 30, tax_fields: 'hidden' })
    api.invoices.summary.mockResolvedValue({
      outstanding: '0', overdue_amount: '0', overdue_count: 0, received_this_month: '0', buckets: {}, upcoming: [],
    })
    api.invoices.facets.mockResolvedValue({ years: [year, year - 1], counts: { ...counts, no_document: 1 } })
    api.invoices.list.mockResolvedValue([])
  })

  it('opens the list a link names', async () => {
    open(`/invoices?ledger=payable&year=${year - 1}&status=paid`)
    await waitFor(() => expect(api.invoices.list).toHaveBeenCalledWith(
      expect.objectContaining({ direction: 'payable', state: 'paid', year: year - 1 })))
    expect(api.invoices.list).toHaveBeenCalledTimes(1)
    expect(api.invoices.summary).toHaveBeenCalledWith('payable')
    expect(screen.getByTestId('invoice-year-trigger')).toHaveTextContent(t('invoices.fiscalYear', { year: year - 1 }))
  })

  it('writes what is picked, leaves out the defaults and keeps what it does not know', async () => {
    const { user } = open('/invoices?ref=mail')
    const address = screen.getByTestId('address')
    await user.click(await screen.findByTestId('invoice-direction-payable'))
    expect(address).toHaveTextContent('?ref=mail&ledger=payable')
    await user.click(screen.getByTestId('invoice-filter-draft'))
    expect(address).toHaveTextContent('?ref=mail&ledger=payable&status=draft')
    await user.click(screen.getByTestId('invoice-year-trigger'))
    await user.click(await screen.findByTestId('invoice-year-all'))
    expect(address).toHaveTextContent('?ref=mail&ledger=payable&status=draft&year=all')
    await waitFor(() => expect(api.invoices.list).toHaveBeenLastCalledWith(
      { direction: 'payable', state: 'draft', limit: 100, offset: 0 }))

    await user.click(screen.getByTestId('invoice-year-trigger'))
    await user.click(await screen.findByTestId(`invoice-year-${year}`))
    await user.click(screen.getByTestId('invoice-filter-all'))
    await user.click(screen.getByTestId('invoice-direction-receivable'))
    expect(address.textContent).toBe('?ref=mail')
  })

  it.each(['ledger=x&year=99999&status=constructor', 'year=9999', 'year=', 'status=toString'])(
    'opens as usual for an address that names nothing (%s)', async (search) => {
      open(`/invoices?${search}`)
      await waitFor(() => expect(api.invoices.list).toHaveBeenCalledWith({ direction: 'receivable', year, limit: 100, offset: 0 }))
      expect(api.invoices.list).toHaveBeenCalledTimes(1)
    })

  it.each([
    ['none are issued', () => api.invoices.facets.mockResolvedValue({ years: [year], counts })],
    ['the counts cannot be read', () => api.invoices.facets.mockRejectedValue(new Error('no'))],
  ])('drops the filter for missing documents where %s', async (_, answer) => {
    answer()
    open('/invoices?status=no_document')
    await waitFor(() => expect(api.invoices.list).toHaveBeenLastCalledWith({ direction: 'receivable', year, limit: 100, offset: 0 }))
    expect(screen.getByTestId('invoice-filter-all')).toHaveAttribute('aria-pressed', 'true')
  })
})
