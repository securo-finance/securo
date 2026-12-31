import { beforeEach, describe, expect, it, vi } from 'vitest'
import { onlineManager } from '@tanstack/react-query'
import { act, screen, waitFor, within } from '@testing-library/react'
import { AxiosError, type AxiosResponse } from 'axios'
import { Route, Routes, useLocation } from 'react-router-dom'

import InvoiceDetailPage from '@/pages/invoice-detail'
import { renderWithProviders, t } from '@/test/utils'
import type {
  FiscalConfig,
  FiscalDocument,
  FiscalIssuePayload,
  FiscalIssuer,
  FiscalIssuerSetup,
  FiscalNeed,
  FiscalPreview,
  Invoice,
} from '@/types'

const api = vi.hoisted(() => ({
  info: { get: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
  invoices: {
    get: vi.fn(),
    settings: vi.fn(),
    void: vi.fn(),
    attachments: { list: vi.fn(), blobUrl: vi.fn() },
    suggestions: vi.fn(),
  },
  payees: { list: vi.fn(), get: vi.fn(), update: vi.fn() },
  transactions: { list: vi.fn() },
  fiscalDocuments: {
    issuers: vi.fn(),
    choices: vi.fn(),
    need: vi.fn(),
    saveNeed: vi.fn(),
    setup: vi.fn(),
    client: vi.fn(),
    options: vi.fn(),
    preview: vi.fn(),
    issue: vi.fn(),
    cancel: vi.fn(),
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
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite }),
}))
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
  document_name: 'NFS-e',
  kinds: ['service'],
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
  can_replace: false,
  can_check: true,
}

const INVOICE = {
  id: 'inv-1',
  payee_id: 'p-1',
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
  withheld: [],
  missing: [],
}

const made = (rest: Partial<FiscalDocument> = {}): FiscalDocument => ({
  id: 'doc-1',
  competence_date: null,
  invoice_id: 'inv-1',
  issuer: NFSE.key,
  document_type: 'nfse',
  document_name: 'NFS-e',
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
  can_cancel: true,
  cancel_requested_at: null,
  cancel_reason: null,
  cancel_refusals: [],
  ...rest,
})

const answer = (status: number, detail: unknown) =>
  new AxiosError('failed', undefined, undefined, undefined, {
    status,
    data: { detail },
  } as AxiosResponse)

let documents: FiscalDocument[]
let need: FiscalNeed
let setup: FiscalIssuerSetup
let preview: (payload: FiscalIssuePayload) => FiscalPreview

beforeEach(() => {
  vi.clearAllMocks()
  canWrite = true
  documents = []
  need = { chosen: null, document_type: 'nfse', mixed: false, can_change: true, automatic: null }
  preview = () => PREVIEW
  setup = {
    issuer: NFSE.key,
    is_active: true,
    environment: 'test',
    automatic: false,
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
  api.fiscalDocuments.choices.mockResolvedValue({
    enabled: true, service_document: 'nfse', product_document: 'none',
  })
  api.fiscalDocuments.need.mockImplementation(async () => need)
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

/** A company in the normal regime, billing another company. */
const toCompany = (customer: FiscalConfig = {}) => {
  setup = { ...setup, config: { tax_regime: 'normal' } }
  const start = {
    ...PREVIEW,
    customer_tax_ids: [{ kind: 'cnpj', value: '11222333000181' }],
    customer,
  }
  preview = (payload) => {
    const said = payload.customer ?? customer
    if (said.federal_withholding !== true) return start
    const withheld = [
      ...(said.irrf_rate ? [{ tax: 'IRRF', amount: '22.50' }] : []),
      ...(said.social_withheld ? [{ tax: 'PIS/COFINS/CSLL', amount: '69.75' }] : []),
    ]
    const missing =
      withheld.length > 0 || said.inss_rate
        ? []
        : [{ field: 'counterparty.details.federal_withholding', message: 'fiscalDocuments.nfse.missing.chooseWithheld' }]
    return { ...start, withheld, missing }
  }
}
const withholds = () => t('fiscalDocuments.nfse.customer.federal_withholding')
const socialSwitch = () =>
  screen.getByRole('switch', { name: t('fiscalDocuments.nfse.customer.social_withheld') })
const totals = () => screen.getByRole('region', { name: t('invoices.label.total') })

describe('federal taxes the client withholds', () => {
  it('shows nothing new to whoever has none', async () => {
    toCompany()
    const { user } = show()
    await user.click(await action())
    await submit()
    expect(screen.queryByText(withholds())).not.toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.issue.netToReceive'))).not.toBeInTheDocument()
  })

  it('suggests the usual rates, shows what is left and sends the answers', async () => {
    toCompany()
    const { user } = show()
    await user.click(await action())
    await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.setup.more') }))
    await user.click(screen.getByRole('switch', { name: withholds() }))
    expect(screen.getByLabelText(t('fiscalDocuments.nfse.customer.irrf_rate'))).toHaveValue('1.5')
    expect(socialSwitch()).toBeChecked()

    expect(await within(totals()).findByText(t('fiscalDocuments.issue.withheld', { tax: 'IRRF' }))).toBeInTheDocument()
    expect(within(totals()).getByText(t('fiscalDocuments.issue.withheld', { tax: 'PIS/COFINS/CSLL' }))).toBeInTheDocument()
    expect(within(totals()).getByText('R$1,407.75')).toBeInTheDocument()
    // The rest of what is known of the client isn't opened for that.
    expect(screen.getByTestId('fiscal-customer')).toBeInTheDocument()

    await user.click(await submit())
    await waitFor(() => expect(api.fiscalDocuments.issue).toHaveBeenCalledOnce())
    expect(api.fiscalDocuments.issue.mock.calls[0][0].customer).toEqual({
      federal_withholding: true,
      irrf_rate: '1.5',
      social_withheld: true,
    })
  })

  it('is in sight for a client who withheld before, and can be turned off', async () => {
    toCompany({ federal_withholding: true, irrf_rate: '1.0', social_withheld: false })
    const { user } = show()
    await user.click(await action())
    const answer = await within(await screen.findByRole('dialog')).findByRole('switch', { name: withholds() })
    expect(totals()).toContainElement(answer)
    expect(screen.getByLabelText(t('fiscalDocuments.nfse.customer.irrf_rate'))).toHaveValue('1')
    expect(within(totals()).getByText(t('fiscalDocuments.issue.netToReceive'))).toBeInTheDocument()
    await user.click(answer)
    await waitFor(() =>
      expect(within(totals()).queryByText(t('fiscalDocuments.issue.netToReceive'))).not.toBeInTheDocument(),
    )
    // Where it was, to be turned on again.
    expect(totals()).toContainElement(answer)
  })

  it('shows no amount worked out from the answers before', async () => {
    toCompany({ federal_withholding: true, irrf_rate: '1.0', social_withheld: false })
    const { user } = show()
    await user.click(await action())
    await within(await screen.findByRole('dialog')).findByRole('switch', { name: withholds() })
    expect(within(totals()).getByText('R$1,477.50')).toBeInTheDocument()
    let arrive = () => {}
    api.fiscalDocuments.preview.mockImplementation(
      (payload) => new Promise((done) => (arrive = () => done(preview(payload)))),
    )
    api.fiscalDocuments.preview.mockClear()
    await user.click(socialSwitch())
    expect(within(totals()).queryByText('R$1,477.50')).not.toBeInTheDocument()
    await waitFor(() => expect(api.fiscalDocuments.preview).toHaveBeenCalled())
    // Its line stays where it was.
    expect(within(totals()).getByText(t('fiscalDocuments.issue.netToReceive'))).toBeInTheDocument()
    expect(within(totals()).queryByText('R$1,477.50')).not.toBeInTheDocument()
    await act(async () => arrive())
    expect(await within(totals()).findByText('R$1,407.75')).toBeInTheDocument()
  })

  it('shows no amount from the answers before while offline', async () => {
    toCompany({ federal_withholding: true, irrf_rate: '1.0', social_withheld: false })
    const { user } = show()
    await user.click(await action())
    await within(await screen.findByRole('dialog')).findByRole('switch', { name: withholds() })
    // A first answer comes back, and is what a paused request would leave on the screen.
    await user.click(socialSwitch())
    expect(await within(totals()).findByText('R$1,407.75')).toBeInTheDocument()
    api.fiscalDocuments.preview.mockClear()
    try {
      onlineManager.setOnline(false)
      await user.click(socialSwitch())
      await act(() => new Promise((done) => setTimeout(done, 1000)))
      expect(api.fiscalDocuments.preview).not.toHaveBeenCalled()
      expect(within(totals()).queryByText('R$1,407.75')).not.toBeInTheDocument()
    } finally {
      await act(async () => onlineManager.setOnline(true))
    }
    expect(await within(totals()).findByText('R$1,477.50')).toBeInTheDocument()
  })

  it('points at the answer that is missing without opening the client', async () => {
    toCompany({ federal_withholding: true })
    const { user } = show()
    await user.click(await action())
    await user.click(await submit())
    expect(await screen.findByText(t('fiscalDocuments.nfse.missing.chooseWithheld'))).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: withholds() })).toHaveFocus()
    expect(screen.getByTestId('fiscal-customer')).toBeInTheDocument()
    expect(api.fiscalDocuments.issue).not.toHaveBeenCalled()
  })

  it('asks a company in the DAS only for social security', async () => {
    toCompany()
    setup = { ...setup, config: { tax_regime: 'simples', simples_regime: '1' } }
    const { user } = show()
    await user.click(await action())
    await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.setup.more') }))
    await user.click(screen.getByRole('switch', { name: withholds() }))
    expect(screen.getByLabelText(t('fiscalDocuments.nfse.customer.inss_rate'))).toHaveValue('')
    expect(screen.queryByLabelText(t('fiscalDocuments.nfse.customer.irrf_rate'))).not.toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.nfse.customer.social_withheld'))).not.toBeInTheDocument()
  })

  it('is not offered for a person or by a MEI', async () => {
    setup = { ...setup, config: { tax_regime: 'normal' } }
    const { user, unmount } = show()
    await user.click(await action())
    await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.setup.more') }))
    expect(screen.queryByText(withholds())).not.toBeInTheDocument()
    unmount()

    toCompany()
    setup = { ...setup, config: { tax_regime: 'mei' } }
    const again = show()
    await again.user.click(await action())
    await again.user.click(await screen.findByRole('button', { name: t('fiscalDocuments.setup.more') }))
    expect(screen.queryByText(withholds())).not.toBeInTheDocument()
  })

  it('leaves the total to receive out while a tax is the city\'s to work out', async () => {
    toCompany()
    const start = preview({ invoice_id: 'inv-1' })
    preview = () => ({ ...start, withheld: [{ tax: 'ISS', amount: null }] })
    const { user } = show()
    await user.click(await action())
    expect(await within(await screen.findByRole('dialog')).findByText(t('fiscalDocuments.issue.withheldUnknown'))).toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.issue.netToReceive'))).not.toBeInTheDocument()
  })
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
    expect(await screen.findByText(t('fiscalDocuments.document.issued', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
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
    // What a service settles depends on how the company pays its taxes.
    expect(api.fiscalDocuments.options).toHaveBeenCalledWith(
      NFSE.key,
      expect.objectContaining({
        field: 'service_code',
        config: expect.objectContaining({ tax_regime: 'mei' }),
      }),
    )
  })

  it('looks for the usual codes of the service in the regime of the company', async () => {
    setup = { ...setup, config: { tax_regime: 'simples', simples_regime: '2' } }
    preview = () => ({
      ...PREVIEW,
      applied: { service_code: '010801' },
      missing: [{ field: 'details.nbs', message: 'fiscalDocuments.nfse.missing.nbs' }],
    })
    const { user } = show()
    await user.click(await action())
    await submit()
    await waitFor(() =>
      expect(api.fiscalDocuments.options).toHaveBeenCalledWith(
        NFSE.key,
        expect.objectContaining({
          field: 'service_code',
          query: '010801',
          config: { tax_regime: 'simples', simples_regime: '2', customer_country: '', service_country: '' },
        }),
      ),
    )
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

  it('takes back the tax number of a client abroad', async () => {
    preview = (payload) => ({
      ...PREVIEW,
      customer_tax_ids: [{ kind: 'eu_vat', value: 'PT123456789' }],
      customer: { country: 'PT', city: 'Porto', ...payload.customer },
    })
    const { user } = show()
    await user.click(await action())
    await user.click(await screen.findByTestId('fiscal-customer-edit'))
    const number = screen.getByLabelText(t('fiscalDocuments.nfse.customer.foreign_tax_id'))
    expect(number).toHaveValue('PT123456789')
    await user.clear(number)
    expect(number).toHaveValue('')
    await user.click(
      screen.getByRole('combobox', { name: t('fiscalDocuments.nfse.customer.no_tax_id_reason') }),
    )
    await user.click((await screen.findAllByRole('option'))[1])
    await user.click(await submit())
    await waitFor(() => expect(api.fiscalDocuments.issue).toHaveBeenCalledOnce())
    expect(api.fiscalDocuments.issue.mock.calls[0][0]).toMatchObject({
      customer: { country: 'PT', foreign_tax_id: '' },
      customer_tax_ids: [{ kind: 'eu_vat', value: '' }],
    })
  })

  it('looks at the invoice again when its document changes on the server', async () => {
    documents = [made({ status: 'pending', files: [] })]
    const { queryClient } = show()
    await waitFor(() => expect(api.fiscalDocuments.ofInvoice).toHaveBeenCalled())
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    const elsewhere = [
      ['invoices', 'all'],
      ['invoice-summary', 'receivable'],
      ['invoice-facets', 2026],
      ['invoice-schedule-invoices', 'schedule-1'],
      ['invoice-document', INVOICE.id],
    ]
    for (const key of elsewhere) {
      queryClient.setQueryDefaults(key, { gcTime: Infinity })
      queryClient.setQueryData(key, [])
    }
    api.invoices.get.mockClear()
    // What the client withheld is off the balance now.
    api.invoices.get.mockResolvedValue({ ...INVOICE, amount_deducted: '92.25', balance: '1407.75' })
    documents = [made({ files: [] })]
    await act(() => queryClient.invalidateQueries({ queryKey: ['fiscal-documents'] }))
    await waitFor(() => expect(api.invoices.get).toHaveBeenCalledOnce())
    for (const key of elsewhere) expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true)
    expect((await screen.findAllByText(/1,407\.75/)).length).toBeGreaterThan(0)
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

describe('cancelling the document', () => {
  const cancelled = (rest: Partial<FiscalDocument> = {}) =>
    made({
      status: 'cancelled',
      cancelled_at: new Date().toISOString(),
      files: [
        { id: 'f-event', format: 'cancellation', filename: 'cancel.xml' },
        { id: 'f-xml', format: 'xml', filename: 'nfse.xml' },
        { id: 'f-pdf', format: 'pdf', filename: 'nfse.pdf' },
      ],
      ...rest,
    })
  const button = () => screen.findByRole('button', { name: t('fiscalDocuments.cancel.action') })
  const reason = (code: string) =>
    screen.findByRole('radio', { name: new RegExp(t(`fiscalDocuments.cancel.reason_${code}`)) })
  const answersWith = (now: FiscalDocument) =>
    api.fiscalDocuments.cancel.mockImplementation(async () => {
      documents = [now]
      return now
    })

  beforeEach(() => {
    documents = [made()]
  })

  it('shows what is cancelled, takes a ready reason, and offers another after', async () => {
    answersWith(cancelled())
    const { user } = show()
    await user.click(await button())
    const summary = await screen.findByTestId('fiscal-cancel-summary')
    expect(summary).toHaveTextContent('NFS-e 12')
    expect(summary).toHaveTextContent('Bistrô Central')
    expect(summary).toHaveTextContent('R$1,500.00')

    await user.click(await reason('2'))
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    expect(await screen.findByText(t('fiscalDocuments.document.cancelled', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
    expect(api.fiscalDocuments.cancel).toHaveBeenCalledExactlyOnceWith('doc-1', {
      reason: 'O serviço não foi prestado.',
      reason_code: '2',
    })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await waitFor(() => expect(document.getElementById('fiscal-document')).toHaveFocus())
    const card = within(screen.getByTestId('fiscal-document-card'))
    const files = card.getAllByRole('button').map((each) => each.textContent)
    expect(files.slice(0, 4)).toEqual([
      t('fiscalDocuments.files.view'),
      t('invoices.action.downloadPdf'),
      t('fiscalDocuments.document.downloadXml'),
      t('fiscalDocuments.cancel.download'),
    ])
    expect(card.getByRole('button', { name: t('fiscalDocuments.document.issueAnother') })).toBeInTheDocument()
  })

  it('asks for a reason and its words before sending', async () => {
    answersWith(cancelled())
    const { user } = show()
    await user.click(await button())
    await user.click(await screen.findByTestId('fiscal-cancel-submit'))
    expect(await reason('1')).toHaveFocus()
    await user.click(await reason('9'))
    const text = await screen.findByLabelText(t('fiscalDocuments.cancel.text'))
    expect(text).toHaveValue('')
    await user.type(text, 'Mistake')
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    expect(await screen.findByText(t('fiscalDocuments.cancel.needsReason'))).toBeInTheDocument()
    expect(text).toHaveFocus()
    expect(api.fiscalDocuments.cancel).not.toHaveBeenCalled()

    // What was written survives another choice; only our suggestions change.
    await user.click(await reason('1'))
    expect(text).toHaveValue('Mistake')
    await user.clear(text)
    await user.click(await reason('2'))
    expect(text).toHaveValue('O serviço não foi prestado.')
    await user.click(await reason('1'))
    expect(text).toHaveValue('Nota emitida com erro nos dados.')
  })

  it('says why it was refused and that the city can still do it', async () => {
    answersWith(made({ cancel_refusals: [{ code: 'E0822', message: 'Prazo expirado' }] }))
    const { user } = show()
    await user.click(await button())
    await user.click(await reason('1'))
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    expect(await screen.findByText(t('fiscalDocuments.cancel.why.deadline'))).toBeInTheDocument()
    expect(screen.getByText(t('fiscalDocuments.cancel.askCity'))).toBeInTheDocument()
    expect(screen.getByText(t('fiscalDocuments.document.issued', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
    expect(screen.queryByText('Prazo expirado')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.document.original') }))
    expect(screen.getByText('Prazo expirado')).toBeInTheDocument()
  })

  it('follows one on its way, without a way to ask twice', async () => {
    documents = [made({ cancel_requested_at: new Date().toISOString() })]
    show()
    expect(await screen.findByText(t('fiscalDocuments.cancel.sending'))).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('fiscalDocuments.cancel.action') })).not.toBeInTheDocument()
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
  })

  it('says it is waiting when the government is down, and looks again when asked', async () => {
    documents = [made({ cancel_requested_at: new Date(Date.now() - 180_000).toISOString() })]
    api.fiscalDocuments.refresh.mockImplementation(async () => {
      documents = [cancelled()]
      return documents[0]
    })
    const { user } = show()
    expect(await screen.findByText(t('fiscalDocuments.cancel.waiting'))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.document.checkNow') }))
    expect(await screen.findByText(t('fiscalDocuments.document.cancelled', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
  })

  it('tells a lost answer from a request that never left', async () => {
    api.fiscalDocuments.cancel.mockRejectedValueOnce(new AxiosError('Network Error'))
    const { user } = show()
    await user.click(await button())
    await user.click(await reason('1'))
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    expect(await screen.findByText(t('fiscalDocuments.cancel.failed'))).toBeInTheDocument()

    api.fiscalDocuments.cancel.mockImplementationOnce(async () => {
      documents = [made({ cancel_requested_at: new Date().toISOString() })]
      throw new AxiosError('Network Error')
    })
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    expect(await screen.findByText(t('fiscalDocuments.cancel.sending'))).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('sends a bad certificate to the settings', async () => {
    api.fiscalDocuments.cancel.mockRejectedValue(
      answer(400, { code: 'invalid_credential', reason: 'expired' }),
    )
    const { user } = show()
    await user.click(await button())
    await user.click(await reason('1'))
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    expect(await screen.findByText(t('fiscalDocuments.certificate.error.expired'))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.issue.openSetup') }))
    expect(await screen.findByText('settings for inv-1')).toBeInTheDocument()
  })

  it('has no button when the issuer does not cancel', async () => {
    documents = [made({ can_cancel: false, document_name: 'Goods note' })]
    show()
    await screen.findByText(t('fiscalDocuments.document.issued', { document: 'Goods note', number: '12' }))
    expect(screen.queryByRole('button', { name: t('fiscalDocuments.cancel.action') })).not.toBeInTheDocument()
  })

  it('offers to cancel a real one before voiding the invoice', async () => {
    documents = [made({ environment: 'production' })]
    api.invoices.get.mockResolvedValue({ ...INVOICE, status: 'open' })
    api.invoices.void.mockResolvedValue(INVOICE)
    answersWith(cancelled({ environment: 'production' }))
    const { user } = show()
    await button()
    const voidIt = async () => {
      await user.click(screen.getByTestId('invoice-more-actions'))
      await user.click(await screen.findByTestId('invoice-void'))
    }
    await voidIt()
    expect(await screen.findByText(t('invoices.errors.void_with_fiscal_document'))).toBeInTheDocument()
    expect(api.invoices.void).not.toHaveBeenCalled()
    await user.click(await reason('2'))
    await user.click(screen.getByTestId('fiscal-cancel-submit'))
    await screen.findByText(t('fiscalDocuments.document.cancelled', { document: 'NFS-e', number: '12' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await voidIt()
    await waitFor(() => expect(api.invoices.void).toHaveBeenCalledOnce())
  })

  it('voids at once when the document is only a test', async () => {
    api.invoices.get.mockResolvedValue({ ...INVOICE, status: 'open' })
    api.invoices.void.mockResolvedValue(INVOICE)
    const { user } = show()
    await button()
    await user.click(screen.getByTestId('invoice-more-actions'))
    await user.click(await screen.findByTestId('invoice-void'))
    await waitFor(() => expect(api.invoices.void).toHaveBeenCalledOnce())
  })
})

describe('following the document', () => {
  it.each([
    ['cancellation', { status: 'issued' as const }, 'cancel.sending', 'cancel.waiting'],
    ['document', { status: 'pending' as const }, 'document.pending', 'document.waiting'],
  ])('stops spinning on a page left open while the %s gets no answer', async (_, on, before, after) => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const asked = new Date().toISOString()
      documents = [
        made({ ...on, requested_at: asked, cancel_requested_at: on.status === 'issued' ? asked : null }),
      ]
      show()
      expect(await screen.findByText(t(`fiscalDocuments.${before}`))).toBeInTheDocument()
      await act(() => vi.advanceTimersByTimeAsync(70_000))
      expect(screen.getByText(t(`fiscalDocuments.${after}`))).toBeInTheDocument()
      expect(screen.getByRole('button', { name: t('fiscalDocuments.document.checkNow') })).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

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
    expect(await screen.findByText(t('fiscalDocuments.document.issued', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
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

  it('says a test is one from the moment it is sent', async () => {
    api.fiscalDocuments.issue.mockReturnValue(new Promise(() => {}))
    const { user } = show()
    await user.click(await action())
    await user.click(await submit())
    await user.click(screen.getAllByRole('button', { name: t('common.close') })[0])
    expect(await screen.findByText(t('fiscalDocuments.document.pending'))).toBeInTheDocument()
    expect(screen.getByTestId('fiscal-document-test')).toBeInTheDocument()
  })

  it('lets a refused test be sent again beside an older real one', async () => {
    documents = [
      made({ id: 'doc-2', status: 'refused', refusals: [{ code: 'E0206', message: 'x' }] }),
      made({ id: 'doc-3', status: 'refused', refusals: [{ code: 'E0206', message: 'x' }] }),
      made({ environment: 'production', status: 'cancelled', cancelled_at: '2026-12-20T15:00:00Z' }),
    ]
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.document.others') }))
    await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.document.fixAndIssue') }))
    expect(await submit()).toBeInTheDocument()
  })

  it('offers another after a cancelled one', async () => {
    documents = [made({ status: 'cancelled', cancelled_at: '2026-12-20T15:00:00Z' })]
    const { user } = show()
    expect(await screen.findByText(t('fiscalDocuments.document.cancelled', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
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
      expect(
        within(card).queryByRole('button', { name: t('fiscalDocuments.cancel.action') }),
      ).not.toBeInTheDocument()
      for (const name of ['checkNow', 'fixAndIssue', 'issueAnother']) {
        expect(
          within(card).queryByRole('button', { name: t(`fiscalDocuments.document.${name}`) }),
        ).not.toBeInTheDocument()
      }
      expect(api.fiscalDocuments.preview).not.toHaveBeenCalled()
    },
  )
})

describe('what the invoice needs', () => {
  const says = (key: string) => t(`fiscalDocuments.choices.need.${key}`)
  const stands = () => screen.findByTestId('fiscal-need')

  it('shows nothing about documents while the workspace has them off', async () => {
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: false, service_document: 'nfse', product_document: 'none',
    })
    const { queryClient } = show()
    await waitFor(() => expect(api.fiscalDocuments.ofInvoice).toHaveBeenCalled())
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    expect(screen.queryByTestId('fiscal-need')).not.toBeInTheDocument()
    expect(api.fiscalDocuments.need).not.toHaveBeenCalled()
  })

  it('offers to try again when the settings could not load, and no button that does nothing', async () => {
    api.fiscalDocuments.setup.mockRejectedValueOnce(new Error('down'))
    const { user } = show()
    expect(await screen.findByText(t('fiscalDocuments.setup.loadFailed'))).toBeInTheDocument()
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    await user.click(await action())
    expect(await submit()).toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.setup.loadFailed'))).not.toBeInTheDocument()
  })

  it('still issues when only an issuer not in use could not load', async () => {
    api.fiscalDocuments.issuers.mockResolvedValue([NFSE, { ...NFSE, key: 'other' }])
    api.fiscalDocuments.setup.mockImplementation(async (key: string) => {
      if (key === 'other') throw new Error('down')
      return setup
    })
    show()
    expect(await action()).toBeInTheDocument()
    expect(screen.queryByText(t('fiscalDocuments.setup.loadFailed'))).not.toBeInTheDocument()
  })

  it('says nothing about settings that could not load on a draft', async () => {
    api.invoices.get.mockImplementation(async () => ({ ...INVOICE, status: 'draft', state: 'draft' }))
    api.fiscalDocuments.setup.mockRejectedValue(new Error('down'))
    const { queryClient } = show()
    await waitFor(() => expect(api.fiscalDocuments.setup).toHaveBeenCalled())
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(screen.queryByText(t('fiscalDocuments.setup.loadFailed'))).not.toBeInTheDocument()
  })

  it('keeps what was issued before it was turned off, to download and cancel', async () => {
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: false, service_document: 'nfse', product_document: 'none',
    })
    documents = [made({ environment: 'production' })]
    show()
    const card = await screen.findByTestId('fiscal-document-card')
    expect(await within(card).findByRole('button', { name: t('invoices.action.downloadPdf') })).toBeInTheDocument()
    expect(within(card).getByRole('button', { name: t('fiscalDocuments.cancel.action') })).toBeInTheDocument()
    expect(within(card).queryByRole('button', { name: t('fiscalDocuments.document.issueAnother') })).not.toBeInTheDocument()
  })

  it('shows one on its way by itself, without a button to issue it twice', async () => {
    need.automatic = { status: 'queued', environment: 'test', code: null, missing: [] }
    show()
    expect(await stands()).toHaveTextContent(says('queued'))
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
  })

  it('shows the document as soon as it left by itself', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      need.automatic = { status: 'queued', environment: 'test', code: null, missing: [] }
      show()
      expect(await stands()).toHaveTextContent(says('queued'))
      need = { ...need, automatic: null }
      documents = [made()]
      await act(() => vi.advanceTimersByTimeAsync(5_000))
      expect(await screen.findByText(t('fiscalDocuments.document.issued', { document: 'NFS-e', number: '12' }))).toBeInTheDocument()
      expect(screen.queryByTestId('fiscal-need')).not.toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('says what stopped it and where to put it right', async () => {
    need.automatic = {
      status: 'blocked',
      environment: 'test',
      code: 'missing_data',
      missing: [
        { field: 'counterparty.details.postal_code', message: 'fiscalDocuments.nfse.missing.postalCode' },
        { field: 'items.0.fiscal_refs.service_code', message: 'fiscalDocuments.nfse.missing.serviceCode' },
      ],
    }
    const { user } = show()
    const card = await stands()
    expect(card).toHaveTextContent(says('blocked'))
    expect(card).toHaveTextContent(t('fiscalDocuments.nfse.missing.postalCode'))
    await user.click(within(card).getByRole('button', { name: says('complete') }))
    expect(await submit()).toBeInTheDocument()
  })

  it('completes the client first when nothing else is missing, then issues', async () => {
    const problem = { field: 'counterparty.details.street', message: 'fiscalDocuments.nfse.missing.street' }
    need.automatic = { status: 'blocked', environment: 'test', code: 'missing_data', missing: [problem] }
    const record = { id: 'p-1', name: 'Bistrô Central', type: 'company', address: null, tax_ids: [], fiscal_details: null }
    api.payees.get.mockResolvedValue(record)
    api.payees.update.mockResolvedValue(record)
    api.fiscalDocuments.client.mockResolvedValue({ missing: [problem], details: {} })
    const { user } = show()
    await user.click(
      within(await stands()).getByRole('button', { name: t('fiscalDocuments.client.complete') }),
    )
    await user.type(await screen.findByLabelText(t('fiscalDocuments.nfse.customer.street')), 'Rua Um')
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    expect(await submit()).toBeInTheDocument()
    expect(api.payees.update.mock.calls[0][1].fiscal_details).toEqual({ street: 'Rua Um' })
  })

  it('says the client could not be read, and reads it again when asked', async () => {
    const problem = { field: 'counterparty.details.street', message: 'fiscalDocuments.nfse.missing.street' }
    need.automatic = { status: 'blocked', environment: 'test', code: 'missing_data', missing: [problem] }
    api.payees.get.mockRejectedValueOnce(new Error('down')).mockResolvedValue({
      id: 'p-1', name: 'Bistrô Central', type: 'company', address: null, tax_ids: [], fiscal_details: null,
    })
    api.fiscalDocuments.client.mockResolvedValue({ missing: [problem], details: {} })
    const { user } = show()
    const card = await stands()
    const complete = () => within(card).getByRole('button', { name: t('fiscalDocuments.client.complete') })
    await user.click(complete())
    expect(await within(card).findByRole('alert')).toHaveTextContent(t('fiscalDocuments.client.loadFailed'))
    await user.click(complete())
    expect(await screen.findByLabelText(t('fiscalDocuments.nfse.customer.street'))).toBeInTheDocument()
  })

  it('never offers to issue one with different documents in it', async () => {
    need = { ...need, document_type: null, mixed: true }
    api.fiscalDocuments.saveNeed.mockImplementation(async () => {
      need = { ...need, chosen: 'none', mixed: false }
      return need
    })
    const { user } = show()
    const card = await stands()
    expect(card).toHaveTextContent(says('mixedText'))
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    await user.click(within(card).getByRole('button', { name: t('fiscalDocuments.choices.pick.none') }))
    expect(await screen.findByText(says('notNeeded'))).toBeInTheDocument()
    expect(api.fiscalDocuments.saveNeed).toHaveBeenCalledWith('inv-1', 'none')
  })

  it('is said not to need one from the menu, and to need one after all', async () => {
    api.fiscalDocuments.saveNeed.mockImplementation(async (_id, chosen) => {
      need = { ...need, chosen, document_type: chosen === 'none' ? null : chosen }
      return need
    })
    const { user } = show()
    await action()
    await user.click(screen.getByTestId('invoice-more-actions'))
    await user.click(await screen.findByTestId('invoice-fiscal-not-needed'))
    expect(await screen.findByText(says('notNeeded'))).toBeInTheDocument()
    expect(screen.queryByTestId('invoice-fiscal-issue')).not.toBeInTheDocument()
    await user.click(
      screen.getByRole('button', { name: t('fiscalDocuments.choices.need.needsOne', { document: 'NFS-e' }) }),
    )
    expect(await action()).toBeInTheDocument()
    expect(api.fiscalDocuments.saveNeed).toHaveBeenLastCalledWith('inv-1', 'nfse')
  })

  it('leaves a viewer looking', async () => {
    canWrite = false
    need = { ...need, document_type: null, mixed: true }
    show()
    expect(within(await stands()).queryByRole('button')).not.toBeInTheDocument()
  })
})

describe('installments of an invoice whose tax is withheld', () => {
  const row = (id: string, settled: string, withheld: string, state: string) => ({
    id, position: 0, label: null, due_date: '2026-12-31', amount: '500.00', settled, withheld, state,
  })

  it('says only what arrived was received', async () => {
    api.invoices.get.mockResolvedValue({
      ...INVOICE,
      installments: [row('i-1', '130.75', '30.75', 'partial'), row('i-2', '30.75', '30.75', 'open')],
    } as unknown as Invoice)
    show()
    const [first, second] = await screen.findAllByTestId('invoice-installment-row')
    expect(first).toHaveTextContent('100.00')
    expect(first).not.toHaveTextContent('130.75')
    expect(second).not.toHaveTextContent('30.75')
  })
})
