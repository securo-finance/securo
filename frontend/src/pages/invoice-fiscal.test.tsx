import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { AxiosError, type AxiosResponse } from 'axios'
import { Route, Routes, useLocation } from 'react-router-dom'

import InvoiceDetailPage from '@/pages/invoice-detail'
import { renderWithProviders, t } from '@/test/utils'
import type {
  FiscalDocument,
  FiscalIssuePayload,
  FiscalIssuer,
  FiscalIssuerSetup,
  FiscalPreview,
  Invoice,
} from '@/types'

const api = vi.hoisted(() => ({
  info: { get: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
  invoices: {
    get: vi.fn(),
    settings: vi.fn(),
    attachments: { list: vi.fn(), blobUrl: vi.fn() },
    suggestions: vi.fn(),
  },
  payees: { list: vi.fn() },
  transactions: { list: vi.fn() },
  fiscalDocuments: {
    issuers: vi.fn(),
    setup: vi.fn(),
    options: vi.fn(),
    preview: vi.fn(),
    issue: vi.fn(),
    ofInvoice: vi.fn(),
    refresh: vi.fn(),
  },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/components/invoice-suggestions', () => ({ InvoiceSuggestions: () => null }))
vi.mock('@/components/invoice-documents', () => ({ InvoiceDocumentBrowser: () => null }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))
let canWrite = true
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite }) }))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))

const field = (key: string, kind: 'lookup' | 'select' | 'text', choices: string[] = []) => ({
  key,
  kind,
  label: `fiscalDocuments.nfse.config.${key}`,
  required: false,
  choices,
})

const NFSE: FiscalIssuer = {
  key: 'nfse-nacional',
  name: 'NFS-e Nacional',
  jurisdiction: 'BR',
  document_type: 'nfse',
  environments: ['test', 'production'],
  config_fields: [
    field('tax_regime', 'select', ['mei', 'simples', 'normal']),
    field('service_code', 'lookup'),
    field('nbs', 'lookup'),
    field('tax_class', 'lookup'),
    field('operation_code', 'lookup'),
    field('municipal_service_code', 'text'),
  ],
  item_codes: ['service_code', 'municipal_service_code', 'nbs', 'tax_class', 'operation_code'],
  can_cancel: true,
  can_replace: true,
  can_check: true,
}

const INVOICE = {
  id: 'inv-1',
  payee: { id: 'p-1', name: 'Bistrô Central' },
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

const PREVIEW: FiscalPreview = {
  issuer: NFSE.key,
  environment: 'test',
  customer_name: 'Bistrô Central',
  customer_tax_ids: [{ kind: 'cpf', value: '52998224725' }],
  customer_address: null,
  customer_saved: true,
  currency: 'BRL',
  subtotal: '1500.00',
  discount: '0.00',
  total: '1500.00',
  details: {},
  customer: {},
  applied: { service_code: '010801', nbs: '115022000', description: 'New website' },
  codes_kept_in: 'product',
  missing: [],
}

const made = (rest: Partial<FiscalDocument> = {}): FiscalDocument => ({
  id: 'doc-1',
  competence_date: null,
  invoice_id: 'inv-1',
  issuer: NFSE.key,
  document_type: 'nfse',
  environment: 'test',
  status: 'issued',
  series: '900',
  number: 1,
  external_id: '33045572211222333000181000000000000126129',
  document_number: '12',
  verification_url: null,
  refusals: [],
  files: [
    { id: 'f-xml', format: 'xml', filename: 'nfse.xml' },
    { id: 'f-pdf', format: 'pdf', filename: 'nfse.pdf' },
  ],
  customer_name: 'Bistrô Central',
  currency: 'BRL',
  total: '1500.00',
  created_at: new Date().toISOString(),
  requested_at: new Date().toISOString(),
  issued_at: new Date().toISOString(),
  cancelled_at: null,
  ...rest,
})

const answer = (status: number, detail: unknown) =>
  new AxiosError('failed', undefined, undefined, undefined, {
    status,
    data: { detail },
  } as AxiosResponse)

let documents: FiscalDocument[]
let setup: FiscalIssuerSetup
let preview: (payload: FiscalIssuePayload) => FiscalPreview

beforeEach(() => {
  vi.clearAllMocks()
  canWrite = true
  documents = []
  preview = () => PREVIEW
  setup = {
    issuer: NFSE.key,
    is_active: true,
    environment: 'test',
    config: { tax_regime: 'mei' },
    credentials: [],
    missing: [],
  }
  api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
  api.fiscal.taxIdKinds.mockResolvedValue({
    jurisdiction: 'BR',
    kinds: [
      { kind: 'cpf', label_key: 'fiscal.kind.cpf', mask: '###.###.###-##', offered: true },
      { kind: 'cnpj', label_key: 'fiscal.kind.cnpj', mask: '##.###.###/####-##', offered: true },
    ],
    jurisdictions: [],
  })
  api.invoices.get.mockImplementation(async () => INVOICE)
  api.invoices.settings.mockResolvedValue({ number_prefix: '' })
  api.invoices.attachments.list.mockResolvedValue([])
  api.fiscalDocuments.issuers.mockResolvedValue([NFSE])
  api.fiscalDocuments.setup.mockImplementation(async () => setup)
  api.fiscalDocuments.options.mockResolvedValue([])
  api.fiscalDocuments.ofInvoice.mockImplementation(async () => documents)
  api.fiscalDocuments.preview.mockImplementation(async (payload) => preview(payload))
  api.fiscalDocuments.issue.mockImplementation(async () => {
    documents = [made()]
    return documents[0]
  })
})

function Settings() {
  return <p>settings for {useLocation().state?.invoice}</p>
}

const show = (route: string | { pathname: string; state: unknown } = '/invoices/inv-1') =>
  renderWithProviders(
    <Routes>
      <Route path="/invoices/fiscal-setup" element={<Settings />} />
      <Route path="/invoices/:id" element={<InvoiceDetailPage />} />
    </Routes>,
    { route: route as string },
  )

const action = () => screen.findByTestId('invoice-fiscal-issue')
const submit = () => screen.findByTestId('fiscal-issue-submit')
const customerMissing = (payload: FiscalIssuePayload) => ({
  ...PREVIEW,
  customer_tax_ids: [],
  missing: payload.customer_tax_ids?.[0]?.value
    ? []
    : [{ field: 'counterparty.tax_ids', message: 'fiscalDocuments.nfse.missing.customerTaxId' }],
})

describe('issuing from an invoice', () => {
  it('takes two clicks when nothing is missing', async () => {
    const { user } = show()
    await user.click(await action())
    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText('529.982.247-25')).toBeInTheDocument()
    expect(within(dialog).getByText('R$1,500.00')).toBeInTheDocument()
    expect(within(dialog).getByText(t('fiscalDocuments.environment.test'))).toBeInTheDocument()

    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.document.issued', { number: '12' }))).toBeInTheDocument()
    expect(api.fiscalDocuments.issue).toHaveBeenCalledExactlyOnceWith({
      invoice_id: 'inv-1',
      environment: 'test',
    })
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    await waitFor(() => expect(document.getElementById('fiscal-document')).toHaveFocus())
  })

  it('asks for what is missing right there, and sends it along', async () => {
    preview = customerMissing
    const { user } = show()
    await user.click(await action())
    const taxId = await screen.findByLabelText(t('fiscalDocuments.nfse.customer.tax_id'))
    // Nothing is wrong yet for someone who has just arrived.
    expect(screen.queryByText(t('fiscalDocuments.nfse.missing.customerTaxId'))).not.toBeInTheDocument()

    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.nfse.missing.customerTaxId'))).toBeInTheDocument()
    expect(taxId).toHaveFocus()
    expect(api.fiscalDocuments.issue).not.toHaveBeenCalled()

    await user.type(taxId, '52998224725')
    expect(taxId).toHaveValue('529.982.247-25')
    await waitFor(() =>
      expect(screen.queryByText(t('fiscalDocuments.nfse.missing.customerTaxId'))).not.toBeInTheDocument(),
    )
    // Answered, and still in sight.
    expect(taxId).toBeInTheDocument()
    await user.click(await submit())
    await waitFor(() => expect(api.fiscalDocuments.issue).toHaveBeenCalledOnce())
    const sent = api.fiscalDocuments.issue.mock.calls[0][0]
    expect(sent.customer_tax_ids[0].kind).toBe('cpf')
    expect(sent.customer_tax_ids[0].value.replace(/\D/g, '')).toBe('52998224725')
  })

  it('sends the codes that come with a chosen service', async () => {
    preview = (payload) => ({
      ...PREVIEW,
      applied: { description: 'New website', ...payload.details },
      missing: payload.details?.service_code
        ? []
        : [{ field: 'config.service_code', message: 'fiscalDocuments.nfse.missing.serviceCode' }],
    })
    api.fiscalDocuments.options.mockImplementation(async (_issuer, { field: key }) =>
      key === 'service_code'
        ? [{ value: '010801', label: 'Websites', sets: { nbs: '115022000', tax_class: '000001' }, review: [] }]
        : [],
    )
    const { user } = show()
    await user.click(await action())
    await user.click(await screen.findByRole('combobox', { name: new RegExp(t('fiscalDocuments.nfse.config.service_code')) }))
    await user.click(await screen.findByRole('option', { name: /Websites/ }))
    expect(await screen.findByText(t('fiscalDocuments.issue.kept.product'))).toBeInTheDocument()
    await user.click(await submit())
    await waitFor(() => expect(api.fiscalDocuments.issue).toHaveBeenCalledOnce())
    expect(api.fiscalDocuments.issue.mock.calls[0][0].details).toMatchObject({
      service_code: '010801',
      nbs: '115022000',
      tax_class: '000001',
    })
  })

  it('asks for the service before the codes that depend on it, and for each once', async () => {
    const codes = ['service_code', 'nbs', 'tax_class']
    preview = (payload) => ({
      ...PREVIEW,
      applied: { description: 'New website', ...payload.details },
      missing: codes
        .filter((code) => !payload.details?.[code])
        .map((code) => ({ field: `config.${code}`, message: 'fiscalDocuments.nfse.missing.serviceCode' })),
    })
    api.fiscalDocuments.options.mockImplementation(async (_issuer, { field: key }) =>
      key === 'service_code'
        ? [{ value: '010801', label: 'Websites', sets: { nbs: '115022000' }, review: ['tax_class', 'nbs'] }]
        : [],
    )
    const code = (key: string) => new RegExp(t(`fiscalDocuments.nfse.config.${key}`).replace(/[()]/g, '\\$&'))
    const { user } = show()
    await user.click(await action())
    const service = await screen.findByRole('combobox', { name: code('service_code') })
    expect(screen.getByText(t('fiscalDocuments.issue.stillMissing', { total: 1 }))).toBeInTheDocument()
    expect(screen.queryByRole('combobox', { name: code('tax_class') })).not.toBeInTheDocument()

    await user.click(service)
    await user.click(await screen.findByRole('option', { name: /Websites/ }))
    await waitFor(() => expect(screen.getAllByRole('combobox', { name: code('tax_class') })).toHaveLength(1))
    expect(screen.getAllByRole('combobox', { name: code('nbs') })).toHaveLength(1)
  })

  it('asks for the country of a client abroad before their address', async () => {
    preview = (payload) => ({
      ...PREVIEW,
      customer_tax_ids: [],
      missing: payload.customer?.country
        ? [{ field: 'counterparty.details.city', message: 'fiscalDocuments.nfse.missing.city' }]
        : [
            { field: 'counterparty.tax_ids', message: 'fiscalDocuments.nfse.missing.customerTaxId' },
            { field: 'counterparty.details.postal_code', message: 'fiscalDocuments.nfse.missing.postalCode' },
          ],
    })
    const { user } = show()
    await user.click(await action())
    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.nfse.missing.postalCode'))).toBeInTheDocument()

    await user.click(screen.getByRole('switch', { name: t('fiscalDocuments.issue.customerAbroad') }))
    expect(screen.getByText(t('fiscalDocuments.nfse.missing.country'))).toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.nfse.missing.postalCode'))).not.toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.nfse.missing.customerTaxId'))).not.toBeInTheDocument()

    await user.click(screen.getByRole('combobox', { name: t('fiscalDocuments.nfse.customer.country') }))
    await user.click(await screen.findByRole('option', { name: 'Portugal' }))
    expect(await screen.findByText(t('fiscalDocuments.nfse.missing.city'))).toBeInTheDocument()
  })

  it('asks for the tax class again when the client turns out to be abroad', async () => {
    preview = (payload) => ({
      ...PREVIEW,
      details: { tax_class: '000001' },
      applied: { ...PREVIEW.applied, service_code: '010801', tax_class: '000001' },
      missing:
        payload.details?.tax_class === ''
          ? [{ field: 'details.tax_class', message: 'fiscalDocuments.nfse.missing.taxClassAbroad' }]
          : [],
    })
    const { user } = show()
    await user.click(await action())
    await user.click(await screen.findByTestId('fiscal-customer-edit'))
    await user.click(await screen.findByRole('switch', { name: t('fiscalDocuments.issue.customerAbroad') }))
    const name = new RegExp(t('fiscalDocuments.nfse.config.tax_class').replace(/[()]/g, '\\$&'))
    const taxClass = await screen.findByRole('combobox', { name })
    expect(taxClass).toHaveAccessibleDescription(
      expect.stringContaining(t('fiscalDocuments.nfse.details.tax_class_abroad_hint')),
    )
    await user.click(taxClass)
    await waitFor(() =>
      expect(api.fiscalDocuments.options).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({
          field: 'tax_class',
          config: expect.objectContaining({ customer_country: 'ZZ' }),
        }),
      ),
    )
  })

  it('points at what the server finds missing only on issuing', async () => {
    let known = false
    preview = (payload) => (known ? customerMissing(payload) : PREVIEW)
    api.fiscalDocuments.issue.mockImplementation(async () => {
      known = true
      throw answer(422, { code: 'missing_data', fields: [] })
    })
    const { user } = show()
    await user.click(await action())
    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.nfse.missing.customerTaxId'))).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('sends a company not set up to the settings, to come back here', async () => {
    preview = () => {
      throw answer(409, { code: 'not_set_up' })
    }
    const { user } = show()
    await user.click(await action())
    expect(await screen.findByText(t('fiscalDocuments.issue.setupNeeded'))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.issue.openSetup') }))
    expect(await screen.findByText('settings for inv-1')).toBeInTheDocument()
  })

  it('opens by itself when coming back from the settings', async () => {
    show({ pathname: '/invoices/inv-1', state: { issue: true } })
    expect(await submit()).toBeInTheDocument()
  })

  it('shows the one already on its way instead of issuing again', async () => {
    api.fiscalDocuments.issue.mockImplementation(async () => {
      documents = [made({ status: 'processing', files: [], issued_at: null })]
      throw answer(409, { code: 'already_requested' })
    })
    const { user } = show()
    await user.click(await action())
    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.document.pending'))).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('says so when no answer comes, and keeps the way out', async () => {
    api.fiscalDocuments.issue.mockRejectedValue(new AxiosError('Network Error'))
    const { user } = show()
    await user.click(await action())
    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.issue.error.no_answer'))).toBeInTheDocument()
  })

  it('goes back to the button when given up', async () => {
    const { user } = show()
    const button = await action()
    await user.click(button)
    await submit()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(button).toHaveFocus())
    expect(api.fiscalDocuments.issue).not.toHaveBeenCalled()
  })

  it.each([
    ['a draft', { status: 'draft', state: 'draft' }],
    ['a bill received', { direction: 'payable' }],
    ['a voided one', { status: 'void', state: 'void' }],
    ['a credit note', { document_type: 'credit_note' }],
  ])('is not offered on %s', async (_name, rest) => {
    api.invoices.get.mockResolvedValue({ ...INVOICE, ...rest })
    show()
    await waitFor(() => expect(api.fiscalDocuments.ofInvoice).toHaveBeenCalled())
    await screen.findByRole('heading', { level: 1 })
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
  })

  it('is nowhere when the server has it off', async () => {
    api.info.get.mockResolvedValue({ features: { fiscal_documents: false } })
    show()
    await screen.findByRole('heading', { level: 1 })
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    expect(api.fiscalDocuments.issuers).not.toHaveBeenCalled()
  })
})

describe('following the document', () => {
  const minutesAgo = (count: number) => new Date(Date.now() - count * 60_000).toISOString()

  it('tracks one on its way after a refresh, without a way to issue twice', async () => {
    documents = [made({ status: 'processing', files: [], issued_at: null })]
    show()
    expect(await screen.findByText(t('fiscalDocuments.document.pending'))).toBeInTheDocument()
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('fiscalDocuments.document.fixAndIssue') })).not.toBeInTheDocument()
  })

  it('says it is waiting when the government is down', async () => {
    documents = [made({ status: 'pending', files: [], issued_at: null, requested_at: minutesAgo(3) })]
    show()
    expect(await screen.findByText(t('fiscalDocuments.document.waiting'))).toBeInTheDocument()
  })

  it('never offers to issue while the result is unknown, only to look again', async () => {
    documents = [made({ status: 'unknown', files: [], issued_at: null })]
    api.fiscalDocuments.refresh.mockImplementation(async () => {
      documents = [made()]
      return documents[0]
    })
    const { user } = show()
    expect(await screen.findByText(t('fiscalDocuments.document.unknown'))).toBeInTheDocument()
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.document.checkNow') }))
    expect(await screen.findByText(t('fiscalDocuments.document.issued', { number: '12' }))).toBeInTheDocument()
  })

  it('explains a refusal and keeps the original words one click away', async () => {
    documents = [
      made({
        status: 'refused',
        files: [],
        issued_at: null,
        refusals: [{ code: 'E0206', message: 'CNPJ do tomador inexistente' }],
      }),
    ]
    const { user } = show()
    expect(await screen.findByText(t('fiscalDocuments.refusal.customerTaxId'))).toBeInTheDocument()
    expect(screen.queryByText('CNPJ do tomador inexistente')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.document.original') }))
    expect(screen.getByText('CNPJ do tomador inexistente')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.document.fixAndIssue') }))
    expect(await submit()).toBeInTheDocument()
  })

  it('shows the original words at once when there are no simpler ones', async () => {
    documents = [
      made({ status: 'refused', files: [], refusals: [{ code: 'E9999', message: 'Rejeitada' }] }),
    ]
    show()
    expect(await screen.findByText('Rejeitada')).toBeInTheDocument()
  })

  it('hands over the files, the key and the public page', async () => {
    documents = [
      made({ environment: 'production', verification_url: 'https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave=1' }),
    ]
    api.invoices.attachments.blobUrl.mockResolvedValue('blob:file')
    URL.revokeObjectURL = vi.fn()
    const { user } = show()
    await user.click(
      await within(await screen.findByTestId('fiscal-document-card')).findByRole('button', {
        name: t('invoices.action.downloadPdf'),
      }),
    )
    expect(api.invoices.attachments.blobUrl).toHaveBeenCalledWith('inv-1', 'f-pdf')
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.document.copyKey') }))
    expect(await navigator.clipboard.readText()).toBe(documents[0].external_id)
    expect(screen.getByRole('link', { name: t('fiscalDocuments.document.verify') })).toHaveAttribute(
      'href',
      documents[0].verification_url,
    )
    expect(screen.queryByTestId('fiscal-document-test')).not.toBeInTheDocument()
  })

  it('marks a test and lets the real one be issued after it', async () => {
    documents = [made()]
    setup = { ...setup, environment: 'production' }
    show()
    expect(await screen.findByTestId('fiscal-document-test')).toBeInTheDocument()
    expect(await action()).toBeInTheDocument()
  })

  it('offers another after a cancelled one', async () => {
    documents = [made({ status: 'cancelled', cancelled_at: '2026-12-20T15:00:00Z' })]
    const { user } = show()
    expect(await screen.findByText(t('fiscalDocuments.document.cancelled', { number: '12' }))).toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.document.issueAnother') }))
    expect(await submit()).toBeInTheDocument()
  })

  it.each(['issued', 'refused', 'unknown', 'cancelled'] as const)(
    'lets a read-only role see one %s and nothing else',
    async (status) => {
      canWrite = false
      documents = [made({ status, refusals: [{ code: 'E0206', message: 'x' }] })]
      show()
      const card = await screen.findByTestId('fiscal-document-card')
      expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
      for (const name of ['checkNow', 'fixAndIssue', 'issueAnother']) {
        expect(
          within(card).queryByRole('button', { name: t(`fiscalDocuments.document.${name}`) }),
        ).not.toBeInTheDocument()
      }
      expect(api.fiscalDocuments.preview).not.toHaveBeenCalled()
    },
  )
})
