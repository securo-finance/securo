import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { useLocation } from 'react-router-dom'

import FiscalDocumentsPage from '@/pages/fiscal-documents'
import { renderWithProviders, t } from '@/test/utils'
import type { FiscalDocument, FiscalDocumentFacets } from '@/types'

const api = vi.hoisted(() => ({
  issuers: vi.fn(),
  choices: vi.fn(),
  list: vi.fn(),
  facets: vi.fn(),
  downloadArchive: vi.fn(),
}))
const toast = vi.hoisted(() => ({ warning: vi.fn(), error: vi.fn() }))

vi.mock('@/lib/api', () => ({ fiscalDocuments: api }))
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ fiscalDocumentsEnabled: true, isLoading: false, isError: false }),
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))

const document = (patch: Partial<FiscalDocument> = {}): FiscalDocument => ({
  id: 'doc-1',
  invoice_id: 'inv-1',
  issuer: 'nfse-nacional',
  document_type: 'nfse',
  document_name: 'NFS-e',
  environment: 'production',
  status: 'issued',
  series: '1',
  number: 1,
  external_id: null,
  document_number: '42',
  verification_url: null,
  refusals: [],
  files: [],
  customer_name: 'Acme',
  currency: 'BRL',
  total: '1500.00',
  competence_date: '2026-11-30',
  created_at: '2026-12-01T12:00:00Z',
  requested_at: '2026-12-01T12:00:00Z',
  issued_at: '2026-12-01T12:00:00Z',
  cancelled_at: null,
  can_cancel: true,
  cancel_requested_at: null,
  cancel_reason: null,
  cancel_refusals: [],
  ...patch,
})

const facets = (patch: Partial<FiscalDocumentFacets> = {}): FiscalDocumentFacets => ({
  environment: 'production',
  environments: ['production'],
  counts: { all: 3, refused: 1, waiting: 0, issued: 2, cancelled: 0 },
  ...patch,
})

function Where() {
  const { pathname, search } = useLocation()
  return <output data-testid="where">{pathname + search}</output>
}

const show = (route = '/invoices/fiscal-documents') =>
  renderWithProviders(
    <>
      <FiscalDocumentsPage />
      <Where />
    </>,
    { route },
  )
const text = (key: string, values?: Record<string, unknown>) => t(`fiscalDocuments.list.${key}`, values)
const download = () => screen.getByRole('button', { name: text('download') })

describe('fiscal documents page', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.issuers.mockResolvedValue([{ key: 'nfse-nacional' }])
    api.choices.mockResolvedValue({ enabled: true })
    api.facets.mockResolvedValue(facets())
    api.list.mockResolvedValue({ items: [document()], total: 1 })
    api.downloadArchive.mockResolvedValue({ missing: 0 })
  })

  it('lists documents and leads to the invoice of each', async () => {
    const { user } = show()
    const row = await screen.findByTestId('fiscal-document-row')
    expect(row).toHaveTextContent('42')
    expect(row).toHaveTextContent('11/30/2026')
    expect(within(row).getByTestId('fiscal-status-issued')).toBeVisible()
    await user.click(within(row).getByRole('link', { name: 'Acme' }))
    expect(screen.getByTestId('where')).toHaveTextContent('/invoices/inv-1')
  })

  it('leads straight to reading each issued one', async () => {
    const files = [
      { id: 'f-xml', format: 'xml', filename: 'x.xml' },
      { id: 'f-pdf', format: 'pdf', filename: 'x.pdf' },
    ]
    api.list.mockResolvedValue({
      items: [document({ files }), document({ id: 'doc-2', status: 'refused', document_number: null })],
      total: 2,
    })
    const { user } = show()
    const [issued, refused] = await screen.findAllByTestId('fiscal-document-row')
    const name = new RegExp(t('fiscalDocuments.files.view'))
    expect(within(refused).queryByRole('link', { name })).not.toBeInTheDocument()
    await user.click(within(issued).getByRole('link', { name }))
    expect(screen.getByTestId('where')).toHaveTextContent('/invoices/inv-1?document=f-pdf')
  })

  it('searches once the typing stops, keeping the focus and the address', async () => {
    const { user } = show()
    await screen.findByTestId('fiscal-document-row')
    const box = screen.getByRole('searchbox', { name: text('search') })
    await user.type(box, 'acme')
    await waitFor(() => expect(api.list).toHaveBeenLastCalledWith({ q: 'acme', limit: 50, offset: 0 }))
    expect(api.list.mock.calls.map(([params]) => params.q)).not.toContain('ac')
    expect(screen.getByTestId('where')).toHaveTextContent('?q=acme')
    expect(box).toHaveFocus()
    expect(screen.getByRole('searchbox')).toBe(box)
  })

  it('downloads what the filters show', async () => {
    const { user } = show(
      '/invoices/fiscal-documents?status=issued&period=custom&from=2026-11-01&to=2026-11-30&q=acme',
    )
    await waitFor(() => expect(download()).toBeEnabled())
    await user.click(download())
    const filters = { start: '2026-11-01', end: '2026-11-30', q: 'acme', status: 'issued' }
    expect(api.downloadArchive).toHaveBeenCalledWith(filters)
    expect(api.list).toHaveBeenLastCalledWith({ ...filters, limit: 50, offset: 0 })
    expect(toast.warning).not.toHaveBeenCalled()
  })

  it('says when files were left out, and when the period is too long', async () => {
    api.downloadArchive.mockResolvedValueOnce({ missing: 2 })
    const { user } = show()
    await waitFor(() => expect(download()).toBeEnabled())
    await user.click(download())
    await waitFor(() =>
      expect(toast.warning).toHaveBeenCalledWith(text('filesMissing', { total: 2 })),
    )
    api.downloadArchive.mockRejectedValueOnce({ response: { data: { detail: { code: 'too_many' } } } })
    await user.click(download())
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(text('tooMany')))
  })

  it('has nothing to download among the refused', async () => {
    show('/invoices/fiscal-documents?status=refused')
    await screen.findByTestId('fiscal-document-row')
    expect(download()).toBeDisabled()
  })

  it('loads the next page after what is shown', async () => {
    api.list.mockImplementation(({ offset }) =>
      Promise.resolve({ items: [document({ id: `doc-${offset}` })], total: 2 }),
    )
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: t('accessLog.loadMore') }))
    await waitFor(() => expect(screen.getAllByTestId('fiscal-document-row')).toHaveLength(2))
    expect(api.list).toHaveBeenLastCalledWith({ limit: 50, offset: 1 })
    expect(screen.queryByRole('button', { name: t('accessLog.loadMore') })).not.toBeInTheDocument()
  })

  it('keeps tests apart and says that they are tests', async () => {
    api.facets.mockResolvedValue(facets({ environments: ['production', 'test'] }))
    const { user } = show()
    await screen.findByTestId('fiscal-document-row')
    expect(screen.queryByTestId('fiscal-document-test')).not.toBeInTheDocument()
    await user.click(await screen.findByTestId('fiscal-environment-test'))
    await waitFor(() =>
      expect(api.list).toHaveBeenLastCalledWith({ environment: 'test', limit: 50, offset: 0 }),
    )
    expect(screen.getByTestId('fiscal-document-test')).toBeVisible()
  })

  it('offers no choice of environment where there is only one', async () => {
    show()
    await screen.findByTestId('fiscal-document-row')
    expect(screen.queryByTestId('fiscal-environment-test')).not.toBeInTheDocument()
  })

  it('tells a list that is empty from a search with no result', async () => {
    api.list.mockResolvedValue({ items: [], total: 0 })
    const { user } = show('/invoices/fiscal-documents?q=nobody')
    expect(await screen.findByText(t('invoices.emptyFiltered'))).toBeVisible()
    await user.click(screen.getByRole('button', { name: t('transactions.clearFilters') }))
    expect(await screen.findByText(text('empty'))).toBeVisible()
    expect(screen.getByRole('searchbox')).toHaveValue('')
  })

  it('says when the list could not be loaded and tries again', async () => {
    api.list.mockRejectedValue(new Error('offline'))
    const { user } = show()
    expect(await screen.findByRole('alert')).toHaveTextContent(text('loadFailed'))
    api.list.mockResolvedValue({ items: [document()], total: 1 })
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    expect(await screen.findByTestId('fiscal-document-row')).toBeVisible()
  })

  it('goes back to the invoices where nothing issues documents', async () => {
    api.issuers.mockResolvedValue([])
    show()
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent(/^\/invoices$/))
    expect(api.list).not.toHaveBeenCalled()
  })

  it('goes back to the invoices where the workspace has them off', async () => {
    api.choices.mockResolvedValue({ enabled: false })
    show()
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent(/^\/invoices$/))
    expect(api.list).not.toHaveBeenCalled()
  })
})
