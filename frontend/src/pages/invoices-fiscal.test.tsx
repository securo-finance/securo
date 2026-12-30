import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { useLocation } from 'react-router-dom'

import { WorkspaceContext } from '@/contexts/workspace-context'
import InvoicesPage from '@/pages/invoices'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  invoices: { issuer: vi.fn(), settings: vi.fn(), summary: vi.fn(), facets: vi.fn(), list: vi.fn(), create: vi.fn() },
  payees: { list: vi.fn(), create: vi.fn(), update: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
  info: { get: vi.fn() },
  fiscalDocuments: { issuers: vi.fn(), choices: vi.fn(), client: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ fiscalDocumentsEnabled: true, isLoading: false, isError: false }),
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))

const invoice = (id: string, fiscal_status: string | null = null) => ({
  id, fiscal_status, number: id, payee: { name: `Client ${id}` }, payee_name: `Client ${id}`,
  direction: 'receivable', state: 'open', status: 'open', total: '10.00', balance: '10.00',
  amount_paid: '0', currency: 'BRL', issue_date: '2026-12-01', due_date: '2026-12-31',
  schedule_id: null, installments: [], items: [], allocations: [],
})

const Where = () => <output data-testid="where">{useLocation().pathname}</output>
const writes = { canWrite: true } as React.ContextType<typeof WorkspaceContext>
const show = () =>
  renderWithProviders(
    <WorkspaceContext.Provider value={writes}><InvoicesPage /><Where /></WorkspaceContext.Provider>,
    { route: '/invoices' },
  )

describe('fiscal documents in the invoice list', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.invoices.settings.mockResolvedValue({ default_payment_terms_days: 30, tax_fields: 'hidden' })
    api.invoices.summary.mockResolvedValue({
      outstanding: '0', overdue_amount: '0', overdue_count: 0, received_this_month: '0', buckets: {}, upcoming: [],
    })
    api.invoices.facets.mockResolvedValue({
      years: [2026], counts: { all: 3, open: 3, overdue: 0, paid: 0, draft: 0, no_document: 1 },
    })
    api.invoices.list.mockResolvedValue([
      invoice('a', 'issued'), invoice('b', 'refused'), invoice('c', 'missing'), invoice('d'),
    ])
    api.payees.list.mockResolvedValue([])
    api.fiscal.taxIdKinds.mockResolvedValue({ jurisdiction: null, kinds: [], jurisdictions: [] })
    api.fiscalDocuments.client.mockResolvedValue({ missing: [], details: {} })
    api.fiscalDocuments.issuers.mockResolvedValue([
      { key: 'nfse-nacional', document_type: 'nfse', document_name: 'NFS-e', kinds: ['service'] },
    ])
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: true, service_document: 'nfse', product_document: 'none',
    })
  })

  it('marks each invoice, naming the mark, and leaves the others alone', async () => {
    show()
    expect(await screen.findByTestId('invoice-row-fiscal-issued')).toHaveAccessibleName(
      t('fiscalDocuments.list.status.issued'),
    )
    expect(screen.getByTestId('invoice-row-fiscal-refused')).toBeVisible()
    expect(screen.getByTestId('invoice-row-fiscal-missing')).toBeVisible()
    const plain = screen.getAllByText('Client d')[0].closest('tr')!
    expect(within(plain).queryByTestId(/invoice-row-fiscal/)).not.toBeInTheDocument()
  })

  it.each([
    ['again where documents are issued, as they settle on the server', 1, 1],
    ['but not otherwise', null, 0],
  ])('is asked for on coming back to it, %s', async (_, no_document, times) => {
    api.invoices.facets.mockResolvedValue({
      years: [2026], counts: { all: 3, open: 3, overdue: 0, paid: 0, draft: 0, no_document },
    })
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { retry: false, staleTime: 300_000 } })
    const first = renderWithProviders(<InvoicesPage />, { queryClient })
    await screen.findAllByText('Client a')
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    first.unmount()
    api.invoices.list.mockClear()
    api.invoices.facets.mockClear()
    renderWithProviders(<InvoicesPage />, { queryClient })
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(api.invoices.list).toHaveBeenCalledTimes(times)
    expect(api.invoices.facets).toHaveBeenCalledTimes(times)
  })

  it('asks the server for those without a document, a page at a time', async () => {
    const all = Array.from({ length: 101 }, (_, i) => invoice(`n${i}`, 'missing'))
    api.invoices.list.mockImplementation(({ limit, offset }) =>
      Promise.resolve(all.slice(offset, offset + limit)),
    )
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: new RegExp(t('fiscalDocuments.list.withoutOne')) }))
    await waitFor(() =>
      expect(api.invoices.list).toHaveBeenLastCalledWith({
        direction: 'receivable', year: new Date().getFullYear(), fiscal: 'missing', limit: 100, offset: 0,
      }),
    )
    expect(screen.queryByText('Client n100')).not.toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: t('accessLog.loadMore') }))
    expect(await screen.findByText('Client n100')).toBeVisible()
    expect(screen.queryByRole('button', { name: t('accessLog.loadMore') })).not.toBeInTheDocument()
  })

  it('opens the documents once set up, and the settings before that', async () => {
    const { user, unmount } = show()
    await screen.findByRole('button', { name: new RegExp(t('fiscalDocuments.list.withoutOne')) })
    await user.click(await screen.findByTestId('invoice-fiscal-button'))
    expect(screen.getByTestId('where')).toHaveTextContent('/invoices/fiscal-documents')
    unmount()

    api.invoices.facets.mockResolvedValue({ years: [2026], counts: { all: 3, no_document: null } })
    show()
    const button = await screen.findByTestId('invoice-fiscal-button')
    expect(screen.queryByText(t('fiscalDocuments.list.withoutOne'))).not.toBeInTheDocument()
    await user.click(button)
    expect(screen.getByTestId('where')).toHaveTextContent('/invoices/fiscal-setup')
  })

  it('says nothing about them while the workspace has them off, but in the settings', async () => {
    api.invoices.facets.mockResolvedValue({ years: [2026], counts: { all: 3, no_document: null } })
    api.invoices.list.mockResolvedValue([invoice('a')])
    api.invoices.issuer.mockResolvedValue({ tax_ids: [] })
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: false, service_document: 'nfse', product_document: 'none',
    })
    const { user, queryClient } = show()
    await screen.findAllByText('Client a')
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(screen.queryByTestId('invoice-fiscal-button')).not.toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(t('fiscalDocuments.title'))

    await user.click(screen.getByTestId('invoice-settings-button'))
    const configure = await screen.findByTestId('invoice-settings-fiscal')
    expect(screen.getByText(t('fiscalDocuments.choices.off'))).toBeVisible()
    await user.click(configure)
    expect(screen.getByTestId('where')).toHaveTextContent('/invoices/fiscal-setup')
  })

  it('lets a new invoice say it needs none', async () => {
    api.invoices.create.mockResolvedValue(invoice('new'))
    const { user } = show()
    await screen.findAllByText('Client a')
    await user.click(screen.getByTestId('invoice-new-button'))
    const select = await screen.findByTestId('invoice-fiscal-document')
    expect(select).toHaveTextContent(t('fiscalDocuments.choices.pick.items'))
    await user.click(select)
    expect(await screen.findByRole('option', { name: 'NFS-e' })).toBeVisible()
    await user.click(screen.getByRole('option', { name: t('fiscalDocuments.choices.pick.none') }))
    await user.click(screen.getByTestId('invoice-add-line'))
    await user.type(screen.getByTestId('invoice-line-description-0'), 'Design')
    await user.type(screen.getByTestId('invoice-line-price-0'), '100')
    await user.click(screen.getByTestId('invoice-create-submit'))
    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ fiscal_document_type: 'none' })
  })

  const client = (id: string, name: string) => ({
    id, name, type: 'company', address: null, tax_ids: [], fiscal_details: null,
  })
  const missing = [
    { field: 'counterparty.details.street', message: 'fiscalDocuments.nfse.missing.street' },
  ]

  it('creates the client without leaving the new invoice or losing what was typed', async () => {
    api.payees.create.mockImplementation(async () => {
      api.payees.list.mockResolvedValue([client('p-new', 'Ateliê Sol')])
      return client('p-new', 'Ateliê Sol')
    })
    const { user } = show()
    await screen.findAllByText('Client a')
    await user.click(screen.getByTestId('invoice-new-button'))
    await user.type(await screen.findByLabelText(t('invoices.field.notes')), 'Thank you')
    await user.click(screen.getByTestId('invoice-client-add'))
    await user.type(await screen.findByLabelText(t('payees.name')), 'Ateliê Sol')
    // Its fiscal details are asked for right there, and hold nothing back.
    expect(screen.getByRole('button', { name: t('fiscalDocuments.client.title') })).toHaveAttribute('aria-expanded', 'true')
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() => expect(screen.getByTestId('invoice-client-select')).toHaveTextContent('Ateliê Sol'))
    expect(screen.getByLabelText(t('invoices.field.notes'))).toHaveValue('Thank you')
  })

  it('says beside the client that the record lacks something, and opens it there', async () => {
    api.payees.list.mockResolvedValue([client('p-1', 'Bistrô Central')])
    api.fiscalDocuments.client.mockResolvedValue({ missing, details: {} })
    api.payees.update.mockImplementation(async () => {
      api.fiscalDocuments.client.mockResolvedValue({ missing: [], details: { street: 'Rua Um' } })
      return client('p-1', 'Bistrô Central')
    })
    const { user } = show()
    await screen.findAllByText('Client a')
    await user.click(screen.getByTestId('invoice-new-button'))
    await user.click(await screen.findByTestId('invoice-client-select'))
    await user.click(await screen.findByRole('option', { name: /Bistrô Central/ }))
    const warning = await screen.findByRole('button', { name: t('fiscalDocuments.client.incomplete') })
    await user.click(warning)
    expect(await screen.findByText(t('fiscalDocuments.nfse.missing.street'))).toBeVisible()
    await user.type(screen.getByLabelText(t('fiscalDocuments.nfse.customer.street')), 'Rua Um')
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(screen.queryByText(t('fiscalDocuments.client.incomplete'))).not.toBeInTheDocument(),
    )
    expect(api.payees.update.mock.calls[0][1].fiscal_details).toEqual({ street: 'Rua Um' })
  })

  it('does not ask about a client whose invoice needs no document', async () => {
    api.payees.list.mockResolvedValue([client('p-1', 'Bistrô Central')])
    api.fiscalDocuments.client.mockResolvedValue({ missing, details: {} })
    const { user } = show()
    await screen.findAllByText('Client a')
    await user.click(screen.getByTestId('invoice-new-button'))
    await user.click(await screen.findByTestId('invoice-fiscal-document'))
    await user.click(await screen.findByRole('option', { name: t('fiscalDocuments.choices.pick.none') }))
    await user.click(screen.getByTestId('invoice-client-select'))
    await user.click(await screen.findByRole('option', { name: /Bistrô Central/ }))
    expect(await screen.findByTestId('invoice-client-edit')).toHaveAccessibleName(t('payees.edit'))
    expect(api.fiscalDocuments.client).not.toHaveBeenCalled()
  })
})
