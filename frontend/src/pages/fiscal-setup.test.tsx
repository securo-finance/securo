import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'

import FiscalSetupPage from '@/pages/fiscal-setup'
import { renderWithProviders, t } from '@/test/utils'
import type { FiscalChoices, FiscalConfigField, FiscalIssuer, FiscalIssuerSetup } from '@/types'

const api = vi.hoisted(() => ({
  info: { get: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
  invoices: { issuer: vi.fn(), updateIssuer: vi.fn() },
  fiscalDocuments: {
    issuers: vi.fn(),
    choices: vi.fn(),
    saveChoices: vi.fn(),
    saveMode: vi.fn(),
    setup: vi.fn(),
    saveSetup: vi.fn(),
    saveSealed: vi.fn(),
    removeSealed: vi.fn(),
    options: vi.fn(),
    check: vi.fn(),
  },
}))
vi.mock('@/lib/api', () => api)

const shown = vi.hoisted(() => ({ locale: 'en-US' }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => shown.locale,
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
  useDateLocale: () => 'en-US',
}))

let canWrite = true
let workspaceId = 'one'
vi.mock('@/contexts/workspace-context', async () => {
  const { createContext } = await import('react')
  const workspace = {
    get canWrite() {
      return canWrite
    },
    get current() {
      return { id: workspaceId }
    },
  }
  return { WorkspaceContext: createContext(workspace), useWorkspace: () => workspace }
})

const field = (key: string, kind: FiscalConfigField['kind'], rest: Partial<FiscalConfigField> = {}) => ({
  key,
  kind,
  label: `fiscalDocuments.nfse.config.${key}`,
  required: false,
  choices: [],
  ...rest,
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
    field('certificate', 'certificate', { required: true }),
    field('password', 'secret', { required: true }),
    field('municipality', 'lookup', { required: true }),
    field('tax_regime', 'select', { required: true, choices: ['mei', 'simples', 'normal'] }),
    field('simples_regime', 'select', { choices: ['1', '2', '3'] }),
    field('simples_rate', 'percentage'),
    field('federal_tax_share', 'percentage'),
    field('state_tax_share', 'percentage'),
    field('municipal_tax_share', 'percentage'),
    field('special_regime', 'select', { choices: ['0', '1', '2', '3', '4', '5', '6', '9'] }),
    field('send_municipal_registration', 'boolean'),
    field('service_code', 'lookup'),
    field('municipal_service_code', 'text'),
    field('nbs', 'lookup'),
    field('tax_class', 'lookup'),
    field('operation_code', 'lookup'),
  ],
  item_codes: ['service_code', 'municipal_service_code', 'nbs', 'tax_class', 'operation_code'],
  can_cancel: true,
  can_replace: true,
  can_check: true,
}

const inDays = (days: number) => new Date(Date.now() + days * 24 * 60 * 60 * 1000).toISOString()

const sealed = (days = 200) => [
  { key: 'certificate', holder: 'ACME LTDA', tax_id: '11222333000181', valid_until: inDays(days) },
  { key: 'password', holder: null, tax_id: null, valid_until: null },
]

/** The server, as far as this page can tell. */
let server: FiscalIssuerSetup
let choices: FiscalChoices
let taxIds: { kind: string; value: string }[]

const COMPLETE = { municipality: '3550308', tax_regime: 'mei' }

beforeEach(() => {
  vi.clearAllMocks()
  canWrite = true
  workspaceId = 'one'
  shown.locale = 'en-US'
  server = {
    issuer: NFSE.key,
    is_active: false,
    environment: 'test',
    automatic: false,
    config: {},
    credentials: [],
    missing: [],
  }
  choices = { enabled: true, service_document: 'nfse', product_document: 'none' }
  taxIds = []
  api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
  api.fiscal.taxIdKinds.mockResolvedValue({
    jurisdiction: 'BR',
    kinds: [
      { kind: 'cnpj', label_key: 'fiscal.kind.cnpj', mask: '##.###.###/####-##', offered: true },
      { kind: 'im', label_key: 'fiscal.kind.im', mask: null, offered: true },
    ],
    jurisdictions: [],
  })
  const profile = () => ({ legal_name: 'Acme', address: null, tax_jurisdiction: 'BR', tax_ids: taxIds })
  api.invoices.issuer.mockImplementation(async () => profile())
  api.invoices.updateIssuer.mockImplementation(async (payload) => {
    taxIds = payload.tax_ids.map((each: { kind: string; value: string }) => ({
      ...each,
      value: each.value.replace(/\D/g, ''),
    }))
    return profile()
  })
  api.fiscalDocuments.issuers.mockResolvedValue([NFSE])
  api.fiscalDocuments.choices.mockImplementation(async () => choices)
  api.fiscalDocuments.saveChoices.mockImplementation(async (payload) => {
    choices = { ...choices, ...payload }
    return choices
  })
  api.fiscalDocuments.saveMode.mockImplementation(async (_issuer, { automatic }) => {
    server = { ...server, automatic }
    return server
  })
  api.fiscalDocuments.setup.mockImplementation(async () => server)
  api.fiscalDocuments.saveSetup.mockImplementation(async (_issuer, payload) => {
    server = { ...server, ...payload, is_active: true }
    return server
  })
  api.fiscalDocuments.saveSealed.mockImplementation(async () => {
    server = { ...server, credentials: sealed() }
    return server
  })
  api.fiscalDocuments.removeSealed.mockImplementation(async () => {
    server = { ...server, credentials: [] }
  })
  api.fiscalDocuments.check.mockImplementation(async (_issuer, environment) => ({
    environment,
    problems: [],
  }))
  api.fiscalDocuments.options.mockImplementation(async (_issuer, { field: key }) =>
    key === 'municipality'
      ? [{ value: '3550308', label: 'São Paulo, SP', sets: {}, review: [] }]
      : key === 'service_code'
        ? [
            {
              value: '010701',
              label: '01.07.01 Suporte técnico',
              sets: { nbs: '115013000', tax_class: '000001', operation_code: '' },
              review: [],
            },
            {
              value: '010801',
              label: '01.08.01 Sites',
              sets: { nbs: '115013000', tax_class: '000001', operation_code: '100301' },
              review: ['tax_class'],
            },
          ]
        : [{ value: '100301', label: '100301 Fornecimento', sets: {}, review: [] }],
  )
})

const page = () => (
  <Routes>
    <Route path="/invoices" element={<p>the invoices</p>} />
    <Route path="/invoices/fiscal-setup" element={<FiscalSetupPage />} />
  </Routes>
)
const show = () => renderWithProviders(page(), { route: '/invoices/fiscal-setup' })

const stepButton = (id: string) => screen.findByTestId(`fiscal-step-button-${id}`)
const label = (key: string) => t(`fiscalDocuments.nfse.config.${key}`)
const saveNext = () => screen.getByRole('button', { name: t('fiscalDocuments.setup.saveNext') })

function refuse(status: number, detail: unknown) {
  return Object.assign(new Error('refused'), { isAxiosError: true, response: { status, data: { detail } } })
}

describe('fiscal document setup', () => {
  it('goes from nothing to ready without leaving the page', async () => {
    const { user } = show()
    expect(await stepButton('company')).toHaveAttribute('aria-expanded', 'true')

    await user.type(screen.getByLabelText('CNPJ'), '11222333000181')
    expect(screen.getByLabelText('CNPJ')).toHaveValue('11.222.333/0001-81')
    await user.click(screen.getByRole('combobox', { name: label('municipality') }))
    await user.type(screen.getByPlaceholderText(t('fiscalDocuments.setup.searchPlaceholder')), 'sao paulo')
    await user.click(await screen.findByRole('option', { name: 'São Paulo, SP' }))
    await user.click(saveNext())

    await waitFor(async () => expect(await stepButton('taxes')).toHaveFocus())
    expect(api.invoices.updateIssuer).toHaveBeenCalledWith({
      tax_ids: [{ kind: 'cnpj', value: '11.222.333/0001-81' }],
    })
    expect(await stepButton('company')).toHaveTextContent('11.222.333/0001-81 · São Paulo, SP')

    await user.click(screen.getByRole('radio', { name: /^MEI/ }))
    await user.click(saveNext())
    await waitFor(async () => expect(await stepButton('service')).toHaveAttribute('aria-expanded', 'true'))
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.setup.skip') }))

    expect(await stepButton('certificate')).toHaveAttribute('aria-expanded', 'true')
    const file = new File(['pfx'], 'acme.pfx')
    await user.upload(screen.getByTestId('fiscal-certificate-file'), file)
    expect(screen.getByText('acme.pfx')).toBeInTheDocument()
    await user.type(screen.getByLabelText(label('password')), 'one two')
    await user.click(saveNext())

    expect(await screen.findByText(t('fiscalDocuments.check.ok'))).toBeInTheDocument()
    expect(api.fiscalDocuments.saveSealed).toHaveBeenCalledWith(NFSE.key, {
      certificate: file,
      password: 'one two',
    })
    expect(api.fiscalDocuments.check).toHaveBeenCalledWith(NFSE.key, 'test')
    expect(server.environment).toBe('test')
    expect(server.config).toEqual(COMPLETE)
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(t('fiscalDocuments.setup.title'))
    expect(screen.getByRole('heading', { name: t('fiscalDocuments.environment.testReady') })).toBeInTheDocument()
    expect(screen.getByTestId('fiscal-certificate')).toHaveTextContent('ACME LTDA')
    expect(screen.getByTestId('fiscal-certificate')).toHaveTextContent('11.222.333/0001-81')
  })

  it('opens at the first step still missing, with what was saved before', async () => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { municipality: '3550308' }
    const { user } = show()
    expect(await stepButton('taxes')).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText(t('fiscalDocuments.setup.progress', { done: 1, total: 4 }))).toBeInTheDocument()
    await user.click(await stepButton('company'))
    expect(screen.getByLabelText('CNPJ')).toHaveValue('11.222.333/0001-81')
    expect(await screen.findByRole('combobox', { name: label('municipality') })).toHaveTextContent('São Paulo, SP')
    // Nothing talks to the government just because the page was opened.
    expect(api.fiscalDocuments.check).not.toHaveBeenCalled()
  })

  it('goes back to the invoice that was waiting, ready to issue', async () => {
    const Invoice = () => <p>invoice, {JSON.stringify(useLocation().state)}</p>
    const fromInvoice = () =>
      renderWithProviders(
        <Routes>
          <Route path="/" element={<Navigate to="/invoices/fiscal-setup" state={{ invoice: 'inv-1' }} />} />
          <Route path="/invoices/inv-1" element={<Invoice />} />
          <Route path="/invoices/fiscal-setup" element={<FiscalSetupPage />} />
        </Routes>,
      )
    const carryOn = () => screen.queryByRole('button', { name: t('fiscalDocuments.issue.continue') })

    const { unmount } = fromInvoice()
    await stepButton('company')
    // Nothing to carry on with until everything is there.
    expect(carryOn()).not.toBeInTheDocument()
    expect(screen.getByText(t('fiscalDocuments.issue.backToInvoice'))).toBeInTheDocument()
    unmount()

    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server = { ...server, is_active: true, config: { ...COMPLETE }, credentials: sealed() }
    const { user } = fromInvoice()
    await waitFor(() => expect(carryOn()).toBeInTheDocument())
    await user.click(carryOn()!)
    expect(await screen.findByText('invoice, {"issue":true}')).toBeInTheDocument()
  })

  describe('with another issuer', () => {
    const other = (config_fields: FiscalConfigField[] = []): FiscalIssuer => ({
      ...NFSE,
      jurisdiction: 'XX',
      key: 'another',
      name: 'Another',
      environments: ['test'],
      config_fields,
      item_codes: [],
      can_check: false,
    })
    let saved: Record<string, FiscalIssuerSetup>
    const start = (issuer: FiscalIssuer) => {
      taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
      saved = {
        [NFSE.key]: { ...server, is_active: true, config: { ...COMPLETE }, credentials: sealed() },
        another: { ...server, issuer: 'another' },
      }
      api.fiscalDocuments.issuers.mockResolvedValue([NFSE, issuer])
      api.fiscalDocuments.setup.mockImplementation(async (key: string) => saved[key])
      api.fiscalDocuments.saveSetup.mockImplementation(async (key: string, payload) => {
        for (const each of Object.keys(saved)) saved[each] = { ...saved[each], is_active: each === key }
        saved[key] = { ...saved[key], ...payload }
        return saved[key]
      })
      api.fiscalDocuments.saveSealed.mockImplementation(async (key: string) => {
        const credentials = [{ key: 'access', holder: null, tax_id: null, valid_until: null }]
        saved[key] = { ...saved[key], credentials }
        return saved[key]
      })
    }
    const pick = async (user: ReturnType<typeof show>['user'], name: string) => {
      await user.click(await screen.findByRole('combobox', { name: t('fiscalDocuments.setup.issuer') }))
      await user.click(await screen.findByRole('option', { name }))
    }
    const useIt = () => screen.queryByRole('button', { name: t('fiscalDocuments.setup.use') })
    const testReady = () =>
      screen.queryByRole('heading', { name: t('fiscalDocuments.environment.testReady') })

    it('is chosen by a click when it asks for nothing, and so is the one before', async () => {
      start(other())
      const { user } = show()
      await stepButton('company')
      expect(useIt()).not.toBeInTheDocument()

      await pick(user, 'Another')
      expect(
        screen.queryByText(t('fiscalDocuments.setup.progress', { done: 0, total: 0 })),
      ).not.toBeInTheDocument()
      // Not in use, so nothing says it is ready to issue.
      expect(testReady()).not.toBeInTheDocument()
      await user.click(useIt()!)
      await waitFor(() => expect(testReady()).toHaveFocus())
      expect(api.fiscalDocuments.saveSetup).toHaveBeenCalledWith('another', {
        environment: 'test',
        config: {},
      })

      await pick(user, NFSE.name)
      await waitFor(() => expect(useIt()).toBeInTheDocument())
      await user.click(useIt()!)
      await waitFor(() => expect(saved[NFSE.key].is_active).toBe(true))
      // Changing who issues keeps how it was set up.
      expect(saved[NFSE.key]).toMatchObject({ environment: 'test', config: COMPLETE })
    })

    it('asks for its key as a key, not as a certificate', async () => {
      start(other([field('access', 'secret', { required: true, label: 'Access key' })]))
      const { user } = show()
      await pick(user, 'Another')
      expect(await stepButton('certificate')).toHaveTextContent(t('fiscalDocuments.step.access'))
      expect(screen.getByText(t('fiscalDocuments.step.accessHint'))).toBeInTheDocument()
      expect(useIt()).not.toBeInTheDocument()
      await user.type(screen.getByLabelText('Access key'), 'abc')
      await user.click(saveNext())
      await waitFor(() => expect(useIt()).toBeInTheDocument())
      expect(screen.getByTestId('fiscal-certificate')).toHaveTextContent(t('fiscalDocuments.step.access'))
      await user.click(screen.getByRole('button', { name: t('common.remove') }))
      expect(await screen.findByText(t('fiscalDocuments.certificate.removeAccessTitle'))).toBeInTheDocument()
      expect(screen.getByText(t('fiscalDocuments.certificate.removeAccessText'))).toBeInTheDocument()
    })

    it('leaves who issues to who can edit', async () => {
      canWrite = false
      start(other())
      const { user } = show()
      await pick(user, 'Another')
      expect(await screen.findByText(t('fiscalDocuments.setup.notInUse'))).toBeInTheDocument()
      expect(useIt()).not.toBeInTheDocument()
    })
  })

  it('keeps the other documents of the company', async () => {
    taxIds = [
      { kind: 'cnpj', value: '45997418000153' },
      { kind: 'ie', value: '123' },
    ]
    server.config = { ...COMPLETE }
    const { user } = show()
    await user.click(await stepButton('company'))
    await user.clear(screen.getByLabelText('CNPJ'))
    await user.type(screen.getByLabelText('CNPJ'), '11222333000181')
    await user.click(saveNext())
    await waitFor(() =>
      expect(api.invoices.updateIssuer).toHaveBeenCalledWith({
        tax_ids: [
          { kind: 'ie', value: '123' },
          { kind: 'cnpj', value: '11.222.333/0001-81' },
        ],
      }),
    )
  })

  it('says what is missing where it is missing', async () => {
    const { user } = show()
    await stepButton('company')
    await user.click(saveNext())
    const cnpj = screen.getByLabelText('CNPJ')
    expect(cnpj).toHaveFocus()
    expect(cnpj).toBeInvalid()
    expect(cnpj).toHaveAccessibleDescription(t('fiscalDocuments.setup.needed'))
    expect(api.fiscalDocuments.saveSetup).not.toHaveBeenCalled()
  })

  it('points at a CNPJ the server refuses', async () => {
    server.config = { municipality: '3550308' }
    api.invoices.updateIssuer.mockRejectedValue(
      refuse(400, { code: 'invalid_tax_id:cnpj:check_digit', message: 'no' }),
    )
    const { user } = show()
    await stepButton('company')
    await user.type(screen.getByLabelText('CNPJ'), '11222333000100')
    await user.click(saveNext())
    expect(await screen.findByText(t('payees.invalidTaxId'))).toBeInTheDocument()
    expect(screen.getByLabelText('CNPJ')).toHaveFocus()
  })

  it('reads a percentage the way the person writes it', async () => {
    shown.locale = 'pt-BR'
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { municipality: '3550308' }
    const { user } = show()
    await stepButton('taxes')
    await user.click(screen.getByRole('radio', { name: /^Simples Nacional/ }))
    const rate = screen.getByLabelText(label('simples_rate'))
    await user.type(rate, '160')
    await user.click(saveNext())
    expect(await screen.findByText(t('fiscalDocuments.setup.percentage'))).toBeInTheDocument()
    await user.clear(rate)
    await user.type(rate, '6,54')
    await user.click(saveNext())
    await waitFor(() =>
      expect(server.config).toEqual({
        municipality: '3550308',
        tax_regime: 'simples',
        simples_rate: '6.54',
        simples_regime: '1',
      }),
    )
    await user.click(await stepButton('taxes'))
    expect(screen.getByLabelText(label('simples_rate'))).toHaveValue('6,54')
  })

  it('leaves out of another step what was typed in a field no longer there', async () => {
    shown.locale = 'pt-BR'
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { ...COMPLETE }
    const { user } = show()
    await user.click(await stepButton('taxes'))
    await user.click(screen.getByRole('radio', { name: /^Simples Nacional/ }))
    await user.type(screen.getByLabelText(label('simples_rate')), '6,54')
    await user.click(screen.getByRole('radio', { name: /^MEI/ }))
    await user.click(await stepButton('service'))
    await user.click(await screen.findByRole('combobox', { name: label('service_code') }))
    await user.click(await screen.findByRole('option', { name: /01\.08\.01/ }))
    await user.click(saveNext())
    await waitFor(() => expect(server.config.service_code).toBe('010801'))
    expect(server.config).not.toHaveProperty('simples_rate')
    // Back to the regime that asks for it, what was typed is still there.
    await user.click(await stepButton('taxes'))
    await user.click(screen.getByRole('radio', { name: /^Simples Nacional/ }))
    expect(screen.getByLabelText(label('simples_rate'))).toHaveValue('6,54')
  })

  it('offers a special regime only where the government takes one', async () => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = {
      municipality: '3550308',
      tax_regime: 'normal',
      federal_tax_share: '10',
      state_tax_share: '0',
      municipal_tax_share: '3',
      special_regime: '6',
    }
    const { user } = show()
    await user.click(await stepButton('taxes'))
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.setup.more') }))
    expect(screen.getByRole('combobox', { name: label('special_regime') })).toBeInTheDocument()
    await user.click(screen.getByRole('radio', { name: /^MEI/ }))
    expect(screen.queryByRole('combobox', { name: label('special_regime') })).not.toBeInTheDocument()
    await user.click(saveNext())
    await waitFor(() => expect(server.config.tax_regime).toBe('mei'))
    expect(server.config).not.toHaveProperty('special_regime')
  })

  it('asks only what the service leaves open', async () => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { ...COMPLETE }
    const { user } = show()
    await user.click(await stepButton('service'))
    await user.click(screen.getByRole('combobox', { name: label('service_code') }))
    await user.click(await screen.findByRole('option', { name: '01.07.01 Suporte técnico' }))
    expect(screen.queryByRole('combobox', { name: label('nbs') })).not.toBeInTheDocument()
    await user.click(saveNext())
    const operation = screen.getByRole('combobox', { name: label('operation_code') })
    expect(operation).toHaveFocus()
    await user.click(operation)
    await user.click(await screen.findByRole('option', { name: '100301 Fornecimento' }))
    // Answered, it stays where it was.
    expect(screen.getByRole('combobox', { name: label('operation_code') })).toBeInTheDocument()
    await user.click(saveNext())
    await waitFor(() =>
      expect(server.config).toEqual({
        ...COMPLETE,
        service_code: '010701',
        nbs: '115013000',
        tax_class: '000001',
        operation_code: '100301',
      }),
    )
  })

  it('picks the first thing found with Enter, however late it was found', async () => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { ...COMPLETE }
    const found = { label: '13.03.01 Photography', sets: { nbs: '1', tax_class: '000001', operation_code: '1' }, review: [] }
    api.fiscalDocuments.options.mockImplementation(async (_issuer, { query }) => {
      if (!query) return ['010101', '010102'].map((value) => ({ ...found, value, label: `Another ${value}` }))
      await new Promise((done) => setTimeout(done, 50))
      return [{ ...found, value: '130301' }]
    })
    const { user } = show()
    await user.click(await stepButton('service'))
    await user.click(screen.getByRole('combobox', { name: label('service_code') }))
    await screen.findByRole('option', { name: 'Another 010101' })
    await user.keyboard('{ArrowDown}')
    await user.keyboard('photo')
    expect(await screen.findByRole('option', { name: found.label })).toHaveAttribute('aria-selected', 'true')
    await user.keyboard('{Enter}')
    await user.click(saveNext())
    await waitFor(() => expect(server.config).toMatchObject({ service_code: '130301' }))
  })

  it('fills in the usual answer and leaves it in sight while there are others', async () => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { ...COMPLETE }
    const { user } = show()
    await user.click(await stepButton('service'))
    await user.click(screen.getByRole('combobox', { name: label('service_code') }))
    await user.click(await screen.findByRole('option', { name: '01.08.01 Sites' }))
    expect(screen.getByRole('combobox', { name: label('tax_class') })).toHaveTextContent('000001')
    await user.click(saveNext())
    await waitFor(() => expect(server.config).toMatchObject({ service_code: '010801', tax_class: '000001' }))
  })

  it.each([
    { from: 'mei', to: 'normal', asks: true },
    { from: 'mei', to: 'simples', asks: false },
  ])('asks for the tax class again only when IBS and CBS leave the Simples payment: $to', async ({ from, to, asks }) => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = {
      ...COMPLETE,
      tax_regime: from,
      service_code: '171401',
      nbs: '1',
      tax_class: '000001',
      operation_code: '1',
    }
    const { user } = show()
    await user.click(await stepButton('taxes'))
    await user.click(
      screen.getByRole('radio', { name: new RegExp(`^${t(`fiscalDocuments.nfse.config.tax_regime_${to}`)}`) }),
    )
    for (const box of screen.getAllByRole('textbox')) await user.type(box, '1')
    await user.click(saveNext())
    await waitFor(() => expect(server.config.tax_regime).toBe(to))
    expect(server.config.tax_class).toBe(asks ? '' : '000001')
    if (asks) {
      await waitFor(async () => expect(await stepButton('service')).toHaveAttribute('aria-expanded', 'true'))
      expect(screen.getByRole('combobox', { name: label('tax_class') })).toBeInTheDocument()
    }
  })

  it('asks for the city registration only when the city wants it', async () => {
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.config = { ...COMPLETE }
    const { user } = show()
    await user.click(await stepButton('taxes'))
    await user.click(screen.getByRole('button', { name: t('fiscalDocuments.setup.more') }))
    expect(screen.queryByLabelText(t('fiscal.kind.im'))).not.toBeInTheDocument()
    await user.click(screen.getByRole('switch', { name: label('send_municipal_registration') }))
    await user.click(saveNext())
    expect(screen.getByLabelText(t('fiscal.kind.im'))).toHaveFocus()
    await user.type(screen.getByLabelText(t('fiscal.kind.im')), '998877')
    await user.click(saveNext())
    await waitFor(() => expect(taxIds).toContainEqual({ kind: 'im', value: '998877' }))
  })

  describe('certificate', () => {
    beforeEach(() => {
      taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
      server.config = { ...COMPLETE }
    })

    it.each([
      ['wrong_password', 'password', 'password'],
      ['other_holder', 'certificate', 'certificate'],
    ])('says why it was refused: %s', async (reason, on, key) => {
      api.fiscalDocuments.saveSealed.mockRejectedValue(
        refuse(400, { code: 'invalid_credential', reason, field: on, message: 'x' }),
      )
      const { user } = show()
      await stepButton('certificate')
      await user.upload(screen.getByTestId('fiscal-certificate-file'), new File(['x'], 'a.pfx'))
      await user.type(screen.getByLabelText(label('password')), 'nope')
      await user.click(saveNext())
      const said = await screen.findByText(t(`fiscalDocuments.certificate.error.${reason}`))
      expect(document.getElementById(`fiscal-${key}`)).toHaveFocus()
      expect(document.getElementById(`fiscal-${key}`)).toHaveAttribute('aria-describedby', said.id)
      // The file stays, so only what was wrong is done again.
      expect(screen.getByText('a.pfx')).toBeInTheDocument()
    })

    it('warns before it expires', async () => {
      server.credentials = sealed(20)
      const { user } = show()
      // Said on the closed step too: nobody opens what is marked as done.
      await waitFor(async () => expect(await stepButton('certificate')).toHaveTextContent(/expires on/))
      await user.click(await stepButton('certificate'))
      expect(screen.getByTestId('fiscal-certificate')).toHaveTextContent(/expires on/)
    })

    it('counts for nothing once expired', async () => {
      server.credentials = sealed(-1)
      show()
      expect(await stepButton('certificate')).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByTestId('fiscal-certificate')).toHaveTextContent(/expired on/)
      expect(screen.getByRole('button', { name: t('fiscalDocuments.environment.goLive') })).toBeDisabled()
    })

    it('is replaced or removed', async () => {
      server.credentials = sealed()
      const { user } = show()
      await user.click(await stepButton('certificate'))
      await user.click(screen.getByRole('button', { name: t('fiscalDocuments.certificate.replace') }))
      expect(screen.getByLabelText(label('password'))).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: t('common.cancel') }))
      await user.click(screen.getByRole('button', { name: t('common.remove') }))
      const dialog = await screen.findByRole('dialog')
      await user.click(within(dialog).getByRole('button', { name: t('common.remove') }))
      await waitFor(() => expect(api.fiscalDocuments.removeSealed).toHaveBeenCalledWith(NFSE.key))
      expect(await screen.findByLabelText(label('password'))).toBeInTheDocument()
    })
  })

  describe('test and production', () => {
    beforeEach(() => {
      taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
      server.is_active = true
      server.config = { ...COMPLETE }
      server.credentials = sealed()
    })
    const goLive = () => screen.findByRole('button', { name: t('fiscalDocuments.environment.goLive') })

    it('issues for real only after a check and a confirmation', async () => {
      const { user } = show()
      await user.click(await goLive())
      const dialog = await screen.findByRole('dialog')
      expect(api.fiscalDocuments.check).toHaveBeenCalledWith(NFSE.key, 'production')
      expect(dialog).toHaveTextContent(t('fiscalDocuments.environment.confirmText'))
      expect(api.fiscalDocuments.saveSetup).not.toHaveBeenCalled()
      await user.click(within(dialog).getByRole('button', { name: t('fiscalDocuments.environment.confirm') }))
      await waitFor(() =>
        expect(api.fiscalDocuments.saveSetup).toHaveBeenCalledWith(NFSE.key, {
          environment: 'production',
          config: COMPLETE,
        }),
      )
      const now = await screen.findByRole('heading', { name: t('fiscalDocuments.environment.production') })
      await waitFor(() => expect(now).toHaveFocus())
      await user.click(
        await screen.findByRole('button', { name: t('fiscalDocuments.environment.backToTest') }),
      )
      await waitFor(() => expect(server.environment).toBe('test'))
    })

    // Each save writes the environment too: the later of two would undo the other.
    it('saves one thing at a time', async () => {
      server.environment = 'production'
      const { user } = show()
      const toTest = () => screen.findByRole('button', { name: t('fiscalDocuments.environment.backToTest') })
      const saved: (() => void)[] = []
      const hold = async (_issuer: string, payload: object) => {
        await new Promise<void>((resolve) => saved.push(resolve))
        server = { ...server, ...payload, is_active: true }
        return server
      }
      api.fiscalDocuments.saveSetup.mockImplementation(hold)

      await user.click(await stepButton('taxes'))
      await user.click(saveNext())
      await waitFor(async () => expect(await toTest()).toBeDisabled())
      saved.pop()!()
      await waitFor(async () => expect(await toTest()).toBeEnabled())

      await user.click(await stepButton('taxes'))
      await user.click(await toTest())
      await waitFor(() => expect(saveNext()).toBeDisabled())
      saved.pop()!()
      await waitFor(() => expect(saveNext()).toBeEnabled())
      expect(server.environment).toBe('test')
      expect(api.fiscalDocuments.saveSetup).toHaveBeenCalledTimes(2)
    })

    it('stays in test mode when the check finds a problem, and leads to it', async () => {
      api.fiscalDocuments.check.mockResolvedValue({
        environment: 'production',
        problems: [
          { field: 'config.municipality', message: 'fiscalDocuments.nfse.missing.cityNotJoined' },
        ],
      })
      const { user } = show()
      await user.click(await goLive())
      expect(
        await screen.findByText(t('fiscalDocuments.nfse.missing.cityNotJoined'), { exact: false }),
      ).toBeInTheDocument()
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: t('fiscalDocuments.check.fix') }))
      expect(await stepButton('company')).toHaveAttribute('aria-expanded', 'true')
    })

    it('tells an outage from a mistake', async () => {
      api.fiscalDocuments.check.mockRejectedValue(refuse(503, { code: 'unavailable' }))
      const { user } = show()
      await user.click(await screen.findByRole('button', { name: t('fiscalDocuments.check.action') }))
      expect(await screen.findByText(t('fiscalDocuments.check.unavailable'))).toBeInTheDocument()
    })
  })

  describe('what the workspace wants', () => {
    const turn = () => screen.findByRole('switch', { name: t('fiscalDocuments.choices.switch') })
    const mode = (name: string) =>
      screen.findByRole('radio', { name: t(`fiscalDocuments.choices.mode.${name}`) })
    const ready = () => {
      taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
      server = { ...server, is_active: true, config: { ...COMPLETE }, credentials: sealed() }
    }

    it('starts with a switch and nothing else, and goes on from there', async () => {
      choices.enabled = false
      const { user } = show()
      const off = await turn()
      expect(off).not.toBeChecked()
      expect(screen.queryByText(t('fiscalDocuments.step.company'))).not.toBeInTheDocument()
      expect(screen.queryByText(t('fiscalDocuments.choices.defaults.title'))).not.toBeInTheDocument()
      await user.click(off)
      expect(api.fiscalDocuments.saveChoices.mock.calls[0][0]).toEqual({ enabled: true })
      expect(await stepButton('company')).toBeInTheDocument()
      expect(await turn()).toBeChecked()
    })

    it('asks when to issue only once everything is ready', async () => {
      const { unmount } = show()
      await stepButton('company')
      expect(screen.queryByText(t('fiscalDocuments.choices.mode.title'))).not.toBeInTheDocument()
      unmount()

      ready()
      const { user } = show()
      expect(await mode('manual')).toBeChecked()
      await user.click(await mode('automatic'))
      await waitFor(() =>
        expect(api.fiscalDocuments.saveMode).toHaveBeenCalledWith(NFSE.key, {
          automatic: true,
          environment: 'test',
          confirmed: false,
        }),
      )
      await waitFor(async () => expect(await mode('automatic')).toBeChecked())
      // Tests have no legal value: nothing to confirm.
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })

    it('confirms on its own that nobody checks each real one', async () => {
      ready()
      server.environment = 'production'
      const { user } = show()
      await user.click(await mode('automatic'))
      let dialog = await screen.findByRole('dialog')
      expect(dialog).toHaveTextContent(t('fiscalDocuments.choices.mode.confirmText'))
      await user.click(within(dialog).getByRole('button', { name: t('common.cancel') }))
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
      expect(api.fiscalDocuments.saveMode).not.toHaveBeenCalled()
      expect(await mode('manual')).toBeChecked()

      await user.click(await mode('automatic'))
      dialog = await screen.findByRole('dialog')
      await user.click(
        within(dialog).getByRole('button', { name: t('fiscalDocuments.choices.mode.confirm') }),
      )
      await waitFor(() =>
        expect(api.fiscalDocuments.saveMode).toHaveBeenCalledWith(NFSE.key, {
          automatic: true,
          environment: 'production',
          confirmed: true,
        }),
      )
    })

    const pick = (kind: string) =>
      screen.findByRole('combobox', { name: t(`fiscalDocuments.choices.defaults.${kind}`) })

    it('says what a service generates, and that there is nothing for a product yet', async () => {
      const { user } = show()
      expect(await pick('service')).toHaveTextContent('NFS-e')
      expect(screen.getByText(t('fiscalDocuments.choices.defaults.unavailable'))).toBeInTheDocument()
      await user.click(await pick('service'))
      await user.click(
        await screen.findByRole('option', { name: t('fiscalDocuments.choices.defaults.none') }),
      )
      await waitFor(() =>
        expect(api.fiscalDocuments.saveChoices.mock.calls[0][0]).toEqual({
          service_document: 'none',
        }),
      )
    })

    it('stays off when an earlier change is slow to answer', async () => {
      const answers: (() => void)[] = []
      const { user } = show()
      const service = await pick('service')
      api.fiscalDocuments.saveChoices.mockImplementation((payload) => {
        choices = { ...choices, ...payload }
        const saved = choices
        return new Promise((resolve) => answers.push(() => resolve(saved)))
      })
      await user.click(service)
      await user.click(
        await screen.findByRole('option', { name: t('fiscalDocuments.choices.defaults.none') }),
      )
      await user.click(await turn())
      expect(await turn()).not.toBeChecked()

      // The last one asked answers first whenever both are out.
      while (answers.length > 0) {
        const last = answers.pop()
        await act(async () => last?.())
        expect(await turn()).not.toBeChecked()
      }
      expect(api.fiscalDocuments.saveChoices).toHaveBeenCalledTimes(2)
      expect(choices).toMatchObject({ enabled: false, service_document: 'none' })
      await waitFor(async () => expect(await turn()).toBeEnabled())
      expect(await turn()).not.toBeChecked()
    })

    it('saves in the workspace where it was changed, even after switching', async () => {
      const answers: (() => void)[] = []
      const { user, rerender } = show()
      const service = await pick('service')
      api.fiscalDocuments.saveChoices.mockImplementation((payload) => {
        const saved = { ...choices, ...payload }
        return new Promise((resolve) => answers.push(() => resolve(saved)))
      })
      await user.click(service)
      await user.click(
        await screen.findByRole('option', { name: t('fiscalDocuments.choices.defaults.none') }),
      )
      await user.click(await turn())
      expect(api.fiscalDocuments.saveChoices).toHaveBeenCalledTimes(1)

      workspaceId = 'two'
      rerender(page())
      await act(async () => answers.shift()?.())
      await waitFor(() => expect(api.fiscalDocuments.saveChoices).toHaveBeenCalledTimes(2))
      expect(api.fiscalDocuments.saveChoices.mock.calls.map((call) => call[1])).toEqual(['one', 'one'])
      await act(async () => answers.shift()?.())
      // What the first workspace answered says nothing of this one.
      await waitFor(async () => expect(await turn()).toBeEnabled())
      expect(await turn()).toBeChecked()
    })

    it('offers another kind of document as soon as someone issues it', async () => {
      api.fiscalDocuments.issuers.mockResolvedValue([
        NFSE,
        { ...NFSE, key: 'goods', document_type: 'goods', document_name: 'Goods note', kinds: ['product'] },
      ])
      const { user } = show()
      await user.click(await pick('product'))
      expect(screen.queryByRole('option', { name: 'NFS-e' })).not.toBeInTheDocument()
      await user.click(await screen.findByRole('option', { name: 'Goods note' }))
      await waitFor(() =>
        expect(api.fiscalDocuments.saveChoices.mock.calls[0][0]).toEqual({
          product_document: 'goods',
        }),
      )
    })
  })

  it('shows a viewer how it is, and nothing to change', async () => {
    canWrite = false
    taxIds = [{ kind: 'cnpj', value: '11222333000181' }]
    server.is_active = true
    server.config = { ...COMPLETE }
    server.credentials = sealed()
    const { user } = show()
    await waitFor(async () => expect(await stepButton('company')).toHaveTextContent('São Paulo, SP'))
    await user.click(await stepButton('company'))
    expect(screen.getByText(t('fiscalDocuments.setup.readOnly'))).toBeInTheDocument()
    expect(screen.getByLabelText('CNPJ')).toBeDisabled()
    await user.click(await stepButton('certificate'))
    expect(screen.getByTestId('fiscal-certificate')).toHaveTextContent('ACME LTDA')
    expect(screen.queryByRole('button', { name: t('common.remove') })).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: t('fiscalDocuments.environment.goLive') }),
    ).not.toBeInTheDocument()
  })

  it('asks for the settings of an issuer it knows nothing about', async () => {
    api.fiscalDocuments.issuers.mockResolvedValue([
      {
        ...NFSE,
        key: 'other',
        name: 'Other',
        config_fields: [
          { key: 'token', label: 'Token', kind: 'secret', required: true, choices: [] },
          { key: 'office', label: 'Office number', kind: 'text', required: true, choices: [] },
        ],
      },
    ])
    const { user } = show()
    expect(await stepButton('settings')).toHaveAttribute('aria-expanded', 'true')
    // Whoever issues does it for a company, so its CNPJ is asked for here too.
    await user.type(screen.getByLabelText('CNPJ'), '11222333000181')
    await user.type(screen.getByLabelText('Office number'), '7')
    await user.click(saveNext())
    expect(await screen.findByLabelText('Token')).toBeInTheDocument()
    expect(server.config).toEqual({ office: '7' })
    expect(taxIds).toEqual([{ kind: 'cnpj', value: '11222333000181' }])
  })

  it.each([
    ['the feature is off', () => api.info.get.mockResolvedValue({ features: {} })],
    ['nobody issues in this country', () => api.fiscalDocuments.issuers.mockResolvedValue([])],
  ])('goes back to the invoices when %s', async (_, arrange) => {
    arrange()
    show()
    expect(await screen.findByText('the invoices')).toBeInTheDocument()
  })

  it('offers to try again when it could not load', async () => {
    api.fiscalDocuments.setup.mockRejectedValueOnce(new Error('down'))
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: t('common.retry') }))
    expect(await stepButton('company')).toBeInTheDocument()
  })

  it('asks again whether the server has it when that is what failed', async () => {
    api.info.get.mockRejectedValueOnce(new Error('down'))
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: t('common.retry') }))
    expect(await stepButton('company')).toBeInTheDocument()
  })
})
