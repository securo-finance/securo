import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { EditDraftDialog, LinkPaymentDialog, RecordDeductionDialog } from '@/pages/invoice-detail'
import { renderWithProviders, t } from '@/test/utils'
import type { Invoice, Transaction } from '@/types'

const api = vi.hoisted(() => ({
  invoices: { allocate: vi.fn(), deduct: vi.fn(), update: vi.fn() },
  payees: { list: vi.fn() },
  transactions: { list: vi.fn() },
  fiscalDocuments: { issuers: vi.fn(), choices: vi.fn() },
  info: { get: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  invoices: api.invoices,
  payees: api.payees,
  transactions: api.transactions,
  fiscalDocuments: api.fiscalDocuments,
  info: api.info,
}))

const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDateLocale: () => display.locale,
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))

const payment = {
  id: 'tx-1',
  description: 'Wire from Beta',
  amount: 1000,
  currency: 'USD',
  date: '2026-10-12',
  type: 'credit',
} as Transaction

function draftInvoice(patch: Partial<Invoice> = {}): Invoice {
  return {
    id: 'draft-1',
    payee_id: null,
    payee: null,
    document_type: 'invoice',
    fiscal_document_type: null,
    direction: 'receivable',
    origin: 'local',
    external_source: null,
    external_id: null,
    number: null,
    series: null,
    external_number: null,
    status: 'draft',
    state: 'draft',
    total: '275.00',
    subtotal: '250.00',
    discount: '0.00',
    tax_total: '25.00',
    amount_paid: '0.00',
    amount_deducted: '0.00',
    balance: '275.00',
    days_overdue: 0,
    next_due_date: null,
    currency: 'USD',
    issue_date: '2026-10-01',
    due_date: '2026-10-31',
    competence_date: null,
    sent_at: null,
    notes: null,
    internal_notes: null,
    custom_fields: null,
    snapshot: null,
    share_token: null,
    schedule_id: null,
    schedule: null,
    sequence: null,
    period_start: null,
    period_end: null,
    installments: [],
    deductions: [],
    allocations: [],
    lines: [],
    created_at: '2026-10-01T00:00:00Z',
    ...patch,
  }
}

beforeEach(() => {
  display.locale = 'en-US'
  api.info.get.mockResolvedValue({ features: {} })
})

describe('EditDraftDialog', () => {
  it('preserves the full catalog line when only the notes change', async () => {
    const line = {
      description: 'Design work',
      quantity: '2',
      unit: 'h',
      unit_price: '125.00',
      tax_rate: '10',
      product_id: 'product-1',
      price_id: 'price-1',
      fiscal_refs: { service_code: 'design' },
      fiscal_document_type: 'nfse',
    }
    const invoice = draftInvoice({ lines: [{ ...line, id: 'line-1', total: '275.00', position: 0 }] })
    api.payees.list.mockResolvedValue([])
    api.invoices.update.mockResolvedValue(invoice)
    const onSaved = vi.fn()
    const { user } = renderWithProviders(
      <EditDraftDialog
        open
        onOpenChange={vi.fn()}
        invoice={invoice}
        showTax
        currency="USD"
        onSaved={onSaved}
      />,
    )

    await user.type(screen.getByTestId('edit-notes-input'), 'Thanks for your business')
    await user.click(screen.getByTestId('edit-submit'))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(api.invoices.update).toHaveBeenCalledWith('draft-1', {
      payee_id: null,
      due_date: '2026-10-31',
      notes: 'Thanks for your business',
      installments: [],
      lines: [line],
    })
  })

  it('changes which fiscal document it generates, where the workspace issues them', async () => {
    api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
    api.fiscalDocuments.issuers.mockResolvedValue([
      { key: 'nfse', document_type: 'nfse', document_name: 'NFS-e', kinds: ['service'] },
    ])
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: true, service_document: 'nfse', product_document: 'none',
    })
    const invoice = draftInvoice({ lines: [] })
    api.payees.list.mockResolvedValue([])
    api.invoices.update.mockResolvedValue(invoice)
    const { user } = renderWithProviders(
      <EditDraftDialog open onOpenChange={vi.fn()} invoice={invoice} showTax={false} currency="BRL" onSaved={vi.fn()} />,
    )
    const select = await screen.findByTestId('edit-fiscal-document')
    expect(select).toHaveTextContent(t('fiscalDocuments.choices.pick.items'))
    await user.click(select)
    await user.click(await screen.findByRole('option', { name: t('fiscalDocuments.choices.pick.none') }))
    await user.click(screen.getByTestId('edit-submit'))
    await waitFor(() =>
      expect(api.invoices.update).toHaveBeenCalledWith(
        'draft-1', expect.objectContaining({ fiscal_document_type: 'none' }),
      ),
    )
  })

  it('shows the installments in the reader\'s notation and sends them as plain decimals', async () => {
    display.locale = 'pt-BR'
    const row = (id: string, due_date: string, amount: string) => ({
      id, position: 0, label: null, due_date, amount, settled: '0.00', withheld: '0.00', state: 'draft' as const,
    })
    const invoice = draftInvoice({
      total: '3000.00',
      installments: [row('i-1', '2026-10-31', '1500.00'), row('i-2', '2026-11-30', '1500.00')],
    })
    api.payees.list.mockResolvedValue([])
    api.invoices.update.mockResolvedValue(invoice)
    const onSaved = vi.fn()
    const { user } = renderWithProviders(
      <EditDraftDialog open onOpenChange={vi.fn()} invoice={invoice} showTax={false} currency="BRL" onSaved={onSaved} />,
    )

    expect(screen.getByTestId('installment-amount-0')).toHaveValue('1500,00')
    await user.clear(screen.getByTestId('installment-amount-0'))
    await user.type(screen.getByTestId('installment-amount-0'), '1.000,50')
    await user.clear(screen.getByTestId('installment-amount-1'))
    await user.type(screen.getByTestId('installment-amount-1'), '1999,50')
    await user.click(screen.getByTestId('edit-submit'))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(api.invoices.update.mock.calls[0][1].installments).toEqual([
      { due_date: '2026-10-31', amount: '1000.50', label: null },
      { due_date: '2026-11-30', amount: '1999.50', label: null },
    ])
  })

  it('holds Save while an installment has no date or is worth nothing', async () => {
    const row = (id: string, due_date: string, amount: string) => ({
      id, position: 0, label: null, due_date, amount, settled: '0.00', withheld: '0.00', state: 'draft' as const,
    })
    const invoice = draftInvoice({
      total: '100.00',
      installments: [row('i-1', '2026-10-31', '50.00'), row('i-2', '2026-11-30', '50.00')],
    })
    api.payees.list.mockResolvedValue([])
    const { user } = renderWithProviders(
      <EditDraftDialog open onOpenChange={vi.fn()} invoice={invoice} showTax={false} currency="USD" onSaved={vi.fn()} />,
    )
    expect(screen.getByTestId('edit-submit')).toBeEnabled()

    await user.clear(screen.getByTestId('installment-due-1'))
    expect(screen.getByTestId('edit-submit')).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(t('invoices.errors.installment_due_required'))
    await user.type(screen.getByTestId('installment-due-1'), '2026-11-30')
    expect(screen.getByTestId('edit-submit')).toBeEnabled()

    for (const [index, amount] of [[0, '0'], [1, '100']] as const) {
      await user.clear(screen.getByTestId(`installment-amount-${index}`))
      await user.type(screen.getByTestId(`installment-amount-${index}`), amount)
    }
    expect(screen.getByTestId('edit-submit')).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(t('invoices.errors.installment_amount_not_positive'))
  })

  it('scrolls the body and keeps the title and Save outside it', () => {
    api.payees.list.mockResolvedValue([])
    renderWithProviders(
      <EditDraftDialog open onOpenChange={vi.fn()} invoice={draftInvoice()} showTax={false} currency="USD" onSaved={vi.fn()} />,
    )
    const dialog = screen.getByRole('dialog')
    const body = screen.getByTestId('edit-draft-dialog-body')
    expect(body).toHaveClass('min-h-0', 'flex-1', 'overflow-y-auto')
    expect(body.parentElement).toBe(dialog)
    expect(dialog).toHaveClass('flex', 'flex-col', 'max-h-[calc(100dvh-2rem)]')
    expect(body).toContainElement(screen.getByTestId('edit-notes-input'))
    expect(body).not.toContainElement(screen.getByRole('heading'))
    expect(body).not.toContainElement(screen.getByTestId('edit-submit'))
  })

  it('opens a stored four-place price without a padded digit once the format is known', () => {
    display.locale = 'pt-BR'
    const invoice = draftInvoice({
      lines: [{ id: 'line-1', position: 0, product_id: null, price_id: null, fiscal_refs: null, fiscal_document_type: null, description: 'Bolts', quantity: '1000.0000', unit: null, unit_price: '0.1250', tax_rate: null, total: '125.00' }],
    })
    api.payees.list.mockResolvedValue([])
    renderWithProviders(
      <EditDraftDialog open onOpenChange={vi.fn()} invoice={invoice} showTax={false} currency="BRL" onSaved={vi.fn()} />,
    )

    expect(screen.getByTestId('invoice-line-price-0')).toHaveValue('0,125')
  })
})

describe('RecordDeductionDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  function renderDeduction() {
    const onRecorded = vi.fn()
    const rendered = renderWithProviders(
      <RecordDeductionDialog open onOpenChange={vi.fn()} invoiceId="inv-1" balance="1500.00" currency="BRL" onRecorded={onRecorded} />,
    )
    return { ...rendered, onRecorded }
  }

  it('reads a deduction typed with a decimal comma and sends it as a plain decimal', async () => {
    display.locale = 'pt-BR'
    api.invoices.deduct.mockResolvedValue({})
    const { user, onRecorded } = renderDeduction()

    // Seeded with the balance in the reader's notation.
    expect(screen.getByTestId('deduction-amount')).toHaveValue('1500,00')
    await user.clear(screen.getByTestId('deduction-amount'))
    await user.type(screen.getByTestId('deduction-amount'), '1.012,50')
    await user.click(screen.getByTestId('deduction-submit'))

    await waitFor(() => expect(onRecorded).toHaveBeenCalled())
    expect(api.invoices.deduct).toHaveBeenCalledWith('inv-1', expect.objectContaining({ amount: '1012.50' }))
  })

  it('holds the deduction and says why while the amount cannot be read', async () => {
    const { user } = renderDeduction()

    await user.clear(screen.getByTestId('deduction-amount'))
    await user.type(screen.getByTestId('deduction-amount'), '12abc')

    expect(screen.getByTestId('deduction-submit')).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234.56' }))
  })

  it.each(['0', '-5'])('holds the deduction and says why when the amount is %s', async (typed) => {
    const { user } = renderDeduction()

    await user.clear(screen.getByTestId('deduction-amount'))
    await user.type(screen.getByTestId('deduction-amount'), typed)

    expect(screen.getByTestId('deduction-submit')).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(t('invoices.errors.amount_not_positive'))
    expect(screen.getByTestId('deduction-amount')).toHaveAttribute('aria-invalid', 'true')
  })
})

function apiError(code: string) {
  return { response: { data: { detail: { code } } } }
}

function renderDialog() {
  const onOpenChange = vi.fn()
  const onLinked = vi.fn()
  const { user } = renderWithProviders(
    <LinkPaymentDialog
      open
      onOpenChange={onOpenChange}
      invoiceId="inv-1"
      direction="receivable"
      balance="3000.00"
      settleTarget="1500.00"
      currency="USD"
      onLinked={onLinked}
    />,
  )
  return { user, onOpenChange, onLinked }
}

async function pickPaymentAndDifference(user: ReturnType<typeof renderDialog>['user']) {
  await user.click(await screen.findByTestId('invoice-candidate'))
  // 1500 expected, 1000 paid: the dialog offers to record the 500.
  expect(screen.getByTestId('invoice-difference')).toHaveTextContent('$500.00')
  await user.click(screen.getByTestId('invoice-difference-kind'))
  await user.click(screen.getByRole('option', { name: t('invoices.deductions.kind.withholding_tax') }))
}

describe('LinkPaymentDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.transactions.list.mockResolvedValue({ items: [payment], total: 1 })
  })

  it('reads a settle amount typed with a decimal comma and sends it as a plain decimal', async () => {
    display.locale = 'pt-BR'
    api.invoices.allocate.mockResolvedValue({})
    const { user, onLinked } = renderDialog()
    await user.click(await screen.findByTestId('invoice-candidate'))

    expect(screen.getByTestId('invoice-allocation-amount')).toHaveAttribute('placeholder', '3000,00')
    await user.type(screen.getByTestId('invoice-allocation-amount'), '800,50')
    // 1500 expected, 800,50 applied: the "short by" reading follows it.
    expect(screen.getByTestId('invoice-difference')).toHaveTextContent(/699,50/)
    await user.click(screen.getByTestId('invoice-allocation-submit'))

    await waitFor(() => expect(onLinked).toHaveBeenCalled())
    expect(api.invoices.allocate).toHaveBeenCalledWith('inv-1', 'tx-1', '800.50')
  })

  it('holds the link and says why while the settle amount cannot be read', async () => {
    const { user } = renderDialog()
    await user.click(await screen.findByTestId('invoice-candidate'))

    await user.type(screen.getByTestId('invoice-allocation-amount'), '12abc')

    expect(screen.getByTestId('invoice-allocation-submit')).toBeDisabled()
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234.56' }))
  })

  it('links the payment and records the difference as a deduction', async () => {
    api.invoices.allocate.mockResolvedValue({})
    api.invoices.deduct.mockResolvedValue({})
    const { user, onOpenChange, onLinked } = renderDialog()
    await pickPaymentAndDifference(user)

    await user.click(screen.getByTestId('invoice-allocation-submit'))

    await waitFor(() => expect(onLinked).toHaveBeenCalled())
    expect(api.invoices.allocate).toHaveBeenCalledWith('inv-1', 'tx-1', undefined)
    expect(api.invoices.deduct).toHaveBeenCalledWith('inv-1', {
      kind: 'withholding_tax',
      amount: '500.00',
      transaction_id: 'tx-1',
    })
    expect(onOpenChange).toHaveBeenCalledWith(false)
    expect(toast.success).toHaveBeenCalledWith(t('invoices.linked'))
  })

  it('stays open when the link itself fails, so the person can retry', async () => {
    api.invoices.allocate.mockRejectedValue(apiError('over_allocation'))
    const { user, onOpenChange, onLinked } = renderDialog()
    await pickPaymentAndDifference(user)

    await user.click(screen.getByTestId('invoice-allocation-submit'))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('invoices.errors.over_allocation')))
    expect(api.invoices.deduct).not.toHaveBeenCalled()
    expect(onLinked).not.toHaveBeenCalled()
    expect(onOpenChange).not.toHaveBeenCalled()
  })

  it('closes and refreshes when the payment linked but the deduction failed', async () => {
    // Left open, a second "link" would allocate the same payment twice.
    api.invoices.allocate.mockResolvedValue({})
    api.invoices.deduct.mockRejectedValue(apiError('over_allocation'))
    const { user, onOpenChange, onLinked } = renderDialog()
    await pickPaymentAndDifference(user)

    await user.click(screen.getByTestId('invoice-allocation-submit'))

    await waitFor(() => expect(onLinked).toHaveBeenCalled())
    expect(onOpenChange).toHaveBeenCalledWith(false)
    expect(toast.error).toHaveBeenCalledWith(t('invoices.errors.over_allocation'))
    expect(toast.success).toHaveBeenCalledWith(t('invoices.linked'))
  })
})


describe('LinkPaymentDialog candidates', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('leaves out money already linked here or spent in full elsewhere', async () => {
    const link = (invoice_id: string, amount: string) => ({
      invoice_id, amount, number: 1, series: null, external_number: null,
    })
    api.transactions.list.mockResolvedValue({
      items: [
        { ...payment, id: 'here', description: 'Already on this invoice', invoice_links: [link('inv-1', '1000.00')] },
        { ...payment, id: 'spent', description: 'Spent on another', invoice_links: [link('inv-9', '1000.00')] },
        { ...payment, id: 'part', description: 'Half used elsewhere', invoice_links: [link('inv-9', '400.00')] },
        { ...payment, id: 'free', description: 'Untouched' },
      ],
      total: 4,
    })
    renderDialog()
    expect(await screen.findByText('Untouched')).toBeInTheDocument()
    expect(screen.getByText('Half used elsewhere')).toBeInTheDocument()
    expect(screen.queryByText('Already on this invoice')).not.toBeInTheDocument()
    expect(screen.queryByText('Spent on another')).not.toBeInTheDocument()
  })

  it('measures the difference against what is left of a payment used elsewhere', async () => {
    api.transactions.list.mockResolvedValue({
      items: [
        {
          ...payment,
          invoice_links: [{ invoice_id: 'inv-9', amount: '400.00', number: 1, series: null, external_number: null }],
        },
      ],
      total: 1,
    })
    const { user } = renderDialog()
    await user.click(await screen.findByTestId('invoice-candidate'))
    // 1500 expected; 1000 arrived, but 400 of it already settled another
    // invoice, so linking it here covers 600 and leaves 900.
    expect(screen.getByTestId('invoice-difference')).toHaveTextContent('$900.00')
  })
})
