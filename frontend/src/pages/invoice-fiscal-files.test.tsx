import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import InvoiceDetailPage from '@/pages/invoice-detail'
import { renderWithProviders, t } from '@/test/utils'
import type { FiscalDocument, Invoice, InvoiceAttachment } from '@/types'

const api = vi.hoisted(() => ({
  info: { get: vi.fn() },
  invoices: {
    get: vi.fn(),
    settings: vi.fn(),
    document: vi.fn(),
    pdf: vi.fn(),
    attachments: { list: vi.fn(), blobUrl: vi.fn(), remove: vi.fn() },
  },
  fiscalDocuments: { issuers: vi.fn(), choices: vi.fn(), need: vi.fn(), setup: vi.fn(), ofInvoice: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/components/invoice-suggestions', () => ({ InvoiceSuggestions: () => null }))
vi.mock('@/components/invoice-document', () => ({ InvoiceDocumentView: () => <p>our page</p> }))
vi.mock('@/components/pdf-pages', () => ({
  default: ({ title }: { title: string }) => <p>pages of {title}</p>,
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))
let canWrite = true
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite }),
}))

const INVOICE = {
  id: 'inv-1',
  payee: { id: 'p-1', name: 'Bistro' },
  document_type: 'invoice',
  direction: 'receivable',
  origin: 'local',
  number: '7',
  status: 'issued',
  state: 'open',
  total: '1500.00',
  subtotal: '1500.00',
  discount: '0.00',
  tax_total: '0.00',
  amount_paid: '0.00',
  amount_deducted: '0.00',
  balance: '1500.00',
  days_overdue: 0,
  currency: 'BRL',
  issue_date: '2026-12-01',
  due_date: '2026-12-31',
  installments: [],
  deductions: [],
  allocations: [],
  lines: [],
} as unknown as Invoice

const file = (id: string, rest: Partial<InvoiceAttachment> = {}): InvoiceAttachment => ({
  id,
  invoice_id: 'inv-1',
  source: 'nfse-nacional',
  external_id: id,
  kind: 'fiscal',
  is_primary: false,
  document_number: '3304557221122233300018100000000000012612',
  issued_at: '2026-12-01',
  filename: `${id}.pdf`,
  content_type: 'application/pdf',
  size: 2048,
  created_at: '2026-12-01T12:00:00Z',
  ...rest,
})
const XML = { content_type: 'application/xml' }
const UPLOADED = file('contract', { source: null, external_id: null, kind: 'contract' })
const BILL = file('bill', { source: 'issued', kind: 'bill', is_primary: true, filename: '7.pdf' })

const note = (rest: Partial<FiscalDocument> = {}): FiscalDocument => ({
  id: 'doc-1',
  competence_date: null,
  invoice_id: 'inv-1',
  issuer: 'nfse-nacional',
  document_type: 'nfse',
  document_name: 'NFS-e',
  environment: 'production',
  status: 'issued',
  series: '1',
  number: 1,
  external_id: null,
  document_number: '12',
  verification_url: null,
  refusals: [],
  files: [
    { id: 'f-xml', format: 'xml', filename: 'f-xml.xml' },
    { id: 'f-pdf', format: 'pdf', filename: 'f-pdf.pdf' },
  ],
  customer_name: 'Bistro',
  currency: 'BRL',
  total: '1500.00',
  created_at: '2026-12-01T12:00:00Z',
  requested_at: '2026-12-01T12:00:00Z',
  issued_at: '2026-12-01T12:00:00Z',
  cancelled_at: null,
  can_cancel: true,
  cancel_requested_at: null,
  cancel_reason: null,
  cancel_refusals: [],
  ...rest,
})

let documents: FiscalDocument[]
let attachments: InvoiceAttachment[]
const saved = vi.fn()

beforeEach(() => {
  vi.clearAllMocks()
  canWrite = true
  documents = [note()]
  attachments = [BILL, UPLOADED, file('f-xml', XML), file('f-pdf')]
  api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
  api.invoices.get.mockResolvedValue(INVOICE)
  api.invoices.settings.mockResolvedValue({ number_prefix: '' })
  api.invoices.document.mockResolvedValue({})
  api.invoices.attachments.list.mockImplementation(async () => attachments)
  api.invoices.attachments.blobUrl.mockImplementation(async (_: string, id: string) => `blob:${id}`)
  api.fiscalDocuments.issuers.mockResolvedValue([{ key: 'nfse-nacional', document_type: 'nfse', kinds: ['service'], environments: ['production'], config_fields: [], item_codes: [] }])
  api.fiscalDocuments.choices.mockResolvedValue({ enabled: false })
  api.fiscalDocuments.setup.mockResolvedValue({ is_active: true, environment: 'production', config: {}, credentials: [], missing: [] })
  api.fiscalDocuments.ofInvoice.mockImplementation(async () => documents)
  URL.revokeObjectURL = vi.fn()
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    saved(this.download)
  })
  Object.defineProperty(navigator, 'pdfViewerEnabled', { value: true, configurable: true })
})

const show = (search = '') =>
  renderWithProviders(
    <Routes>
      <Route path="/invoices/:id" element={<InvoiceDetailPage />} />
    </Routes>,
    { route: `/invoices/inv-1${search}` },
  )
const says = (key: string, number = '12') => t(`fiscalDocuments.files.${key}`, { number })
const card = () => screen.findByTestId('fiscal-document-card')
const view = async () => within(await card()).findByRole('button', { name: says('view') })
const reading = () => screen.findByRole('region', { name: says('note') })
const toDocuments = async (user: ReturnType<typeof show>['user']) => {
  await card()
  await user.click(screen.getByTestId('invoice-tab-document'))
  return screen.findAllByTestId('invoice-document-row')
}

describe('the fiscal document among the invoice files', () => {
  it('is read on the page with one click', async () => {
    const { user } = show()
    await user.click(await view())
    const area = await reading()
    expect(await within(area).findByTitle(says('note'))).toHaveAttribute('src', expect.stringMatching(/^blob:f-pdf#.*navpanes=0/))
    expect(area).toHaveFocus()
    expect(Element.prototype.scrollIntoView).toHaveBeenCalled()
    expect(saved).not.toHaveBeenCalled()
  })

  it('opens again after something else was read', async () => {
    const { user } = show()
    await user.click(await view())
    await reading()
    await user.click(screen.getByRole('button', { name: /contract\.pdf/ }))
    expect(await screen.findByTitle('contract.pdf')).toBeInTheDocument()
    await user.click(await view())
    expect(await within(await reading()).findByTitle(says('note'))).toBeInTheDocument()
  })

  it('opens from an address, for who comes from the list', async () => {
    show('?document=f-pdf')
    expect(await within(await reading()).findByTitle(says('note'))).toBeInTheDocument()
  })

  it('lets a read-only role read and download it', async () => {
    canWrite = false
    const { user } = show()
    await user.click(await view())
    const area = await reading()
    await user.click(await within(area).findByRole('button', { name: t('invoices.action.downloadPdf') }))
    await waitFor(() => expect(saved).toHaveBeenCalledWith('f-pdf.pdf'))
  })

  it('draws the pages where the browser has no reader', async () => {
    Object.defineProperty(navigator, 'pdfViewerEnabled', { value: false, configurable: true })
    show('?document=f-pdf')
    expect(await screen.findByText(`pages of ${says('note')}`)).toBeInTheDocument()
  })

  it('goes by its number, with the XML right below and nothing to remove', async () => {
    const { user } = show()
    const rows = await toDocuments(user)
    expect(rows.map((row) => within(row).getAllByRole('button')[0].textContent)).toEqual([
      expect.stringContaining('7.pdf'),
      expect.stringContaining(says('note')),
      expect.stringContaining(says('xml')),
      expect.stringContaining('contract.pdf'),
    ])
    expect(rows[2]).toHaveTextContent(says('accountant'))
    const remove = { name: t('invoices.documents.remove') }
    expect(within(rows[1]).queryByRole('button', remove)).not.toBeInTheDocument()
    expect(within(rows[2]).queryByRole('button', remove)).not.toBeInTheDocument()
    expect(within(rows[3]).getByRole('button', remove)).toBeInTheDocument()
    expect(rows[1]).not.toHaveTextContent('33045572')
    expect(screen.queryByTestId('fiscal-document-test')).not.toBeInTheDocument()
  })

  it.each([
    ['a test', { environment: 'test' }, 'fiscalDocuments.document.testBadge'],
    ['a cancelled one', { status: 'cancelled' }, 'fiscalDocuments.list.status.cancelled'],
  ] as const)('marks %s in the list and while it is read', async (_, rest, mark) => {
    documents = [note(rest)]
    const { user } = show()
    const rows = await toDocuments(user)
    expect(rows[1]).toHaveTextContent(t(mark))
    expect(rows[0]).not.toHaveTextContent(t(mark))
    await user.click(await view())
    expect(await reading()).toHaveTextContent(t(mark))
  })

  it('hands the XML over instead of saying it has no preview', async () => {
    const { user } = show()
    const rows = await toDocuments(user)
    await user.click(within(rows[2]).getAllByRole('button')[0])
    const area = await screen.findByRole('region', { name: says('xml') })
    expect(area).toHaveTextContent(says('accountantHint'))
    expect(screen.queryByText(t('invoices.documents.cannotPreview'))).not.toBeInTheDocument()
    await user.click(
      within(area).getByRole('button', { name: t('fiscalDocuments.document.downloadXml') }),
    )
    await waitFor(() => expect(saved).toHaveBeenCalledWith('f-xml.xml'))
  })

  it('is offered where the invoice is downloaded', async () => {
    const { user } = show()
    await card()
    await user.click(screen.getByTestId('invoice-download-pdf'))
    expect(screen.getByTestId('invoice-download-issued')).toBeInTheDocument()
    expect(screen.queryByTestId('invoice-download-statement')).not.toBeInTheDocument()
    await user.click(screen.getByRole('menuitem', { name: new RegExp(says('note')) }))
    await waitFor(() => expect(saved).toHaveBeenCalledWith('f-pdf.pdf'))
    expect(api.invoices.pdf).not.toHaveBeenCalled()
  })

  it('changes nothing on an invoice without one', async () => {
    documents = []
    attachments = [BILL, UPLOADED, file('sent', { filename: 'sent.xml', ...XML })]
    api.invoices.pdf.mockResolvedValue(new Blob())
    URL.createObjectURL = vi.fn(() => 'blob:pdf')
    const { user } = show()
    await user.click(await screen.findByTestId('invoice-download-pdf'))
    await waitFor(() => expect(saved).toHaveBeenCalledWith('7.pdf'))
    await user.click(screen.getByTestId('invoice-tab-document'))
    const rows = await screen.findAllByTestId('invoice-document-row')
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringContaining('7.pdf'),
      expect.stringContaining('contract.pdf'),
      expect.stringContaining('sent.xml'),
    ])
    expect(within(rows[2]).getByRole('button', { name: t('invoices.documents.remove') })).toBeInTheDocument()
    await user.click(within(rows[2]).getAllByRole('button')[0])
    expect(await screen.findByText(t('invoices.documents.cannotPreview'))).toBeInTheDocument()
    expect(screen.queryByRole('region')).not.toBeInTheDocument()
  })
})
