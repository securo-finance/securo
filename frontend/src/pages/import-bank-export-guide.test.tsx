import { fireEvent, screen } from '@testing-library/react'
import { Toaster, toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ImportPage from '@/pages/import'
import { renderWithProviders, t } from '@/test/utils'

// A hosted instance reads no PDF statements (ADR 0064): the import screen says
// so, points to connecting the bank, and opens the OFX/CSV export guide, also
// from the address (/import?guide=1) the assistant links to.

const api = vi.hoisted(() => ({
  transactions: { previewImport: vi.fn(), import: vi.fn() },
  accounts: { list: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
}))
vi.mock('@/lib/api', () => api)

// `available`: the instance reads documents. `connected`: this workspace
// picked a connection to read them with.
// `known`: the instance's flags were read (false while app-info loads).
const flags = vi.hoisted(() => ({ known: true, managed: true, available: false, connected: false }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({
    isKnown: flags.known, managedInstance: flags.managed, documentAiEnabled: flags.available,
  }),
}))

const BANKS = ['Nubank', 'Itaú', 'Bradesco', 'Banco do Brasil', 'Caixa', 'Inter', 'Santander']

// The preview route's answer to a PDF where reading is not set up.
const SETUP_DETAIL =
  'PDF and image files are not statement formats. Export the statement as OFX, CSV, QIF or CAMT, ' +
  'or turn on document reading (an LLM connection under Agents) to read it with a model.'

const docStart = vi.hoisted(() => vi.fn())
vi.mock('@/hooks/use-document-extraction', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/use-document-extraction')>()),
  useDocumentAiStatus: () => ({
    available: flags.available, enabled: flags.available && flags.connected, status: undefined,
  }),
  useDocumentExtraction: () => ({
    extraction: undefined, uploadError: null, reading: false, retrying: false,
    reset: vi.fn(), start: docStart, retry: vi.fn(),
  }),
}))

// The bank list follows the workspace's own country and currency.
const workspace = vi.hoisted(() => ({
  current: { tax_jurisdiction: 'BR' as string | null, default_currency: 'BRL' },
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, hasModule: () => true, current: workspace.current }),
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: {} } }) }))
vi.mock('@/components/import-history', () => ({ ImportHistory: () => null }))
vi.mock('@/components/asset-import-panel', () => ({ AssetImportPanel: () => null }))

beforeEach(() => {
  vi.clearAllMocks()
  // Sonner keeps its toasts in a module store: one test's toast would show
  // up in the next one's Toaster.
  toast.dismiss()
  flags.known = true
  flags.managed = true
  flags.available = false
  flags.connected = false
  workspace.current = { tax_jurisdiction: 'BR', default_currency: 'BRL' }
  api.accounts.list.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.transactions.previewImport.mockRejectedValue(new Error('not set up'))
})

/** The page with the real toast host, so a test reads what the person sees. */
function renderPage(route = '/import') {
  return renderWithProviders(<><ImportPage /><Toaster /></>, { route })
}

function dropPdf(container: HTMLElement) {
  const input = container.querySelector('input[type="file"]') as HTMLInputElement
  fireEvent.change(input, { target: { files: [new File(['%PDF'], 'extrato.pdf', { type: 'application/pdf' })] } })
}

describe('import screen without PDF reading', () => {
  it('says PDFs are not read yet and points to the bank connection', () => {
    renderPage()

    expect(screen.getByText(t('bankExportGuide.pdfNotYet'))).toBeInTheDocument()
    expect(screen.getByRole('link', { name: t('bankExportGuide.connectBank') })).toHaveAttribute('href', '/accounts')
  })

  it('opens the export guide with the Brazilian banks for a Brazilian workspace', async () => {
    const { user } = renderPage()

    await user.click(screen.getByRole('button', { name: t('bankExportGuide.open') }))

    const guide = await screen.findByRole('dialog', { name: t('bankExportGuide.title') })
    for (const bank of BANKS) {
      expect(guide).toHaveTextContent(bank)
    }
    expect(guide).toHaveTextContent(t('bankExportGuide.banks.nubank'))
    expect(guide).not.toHaveTextContent(t('bankExportGuide.generic'))
  })

  it('shows any other workspace only the general steps, with no bank names', async () => {
    workspace.current = { tax_jurisdiction: 'US', default_currency: 'USD' }
    const { user } = renderPage()

    await user.click(screen.getByRole('button', { name: t('bankExportGuide.open') }))

    const guide = await screen.findByRole('dialog', { name: t('bankExportGuide.title') })
    expect(guide).toHaveTextContent(t('bankExportGuide.generic'))
    for (const bank of BANKS) {
      expect(guide).not.toHaveTextContent(bank)
    }
    expect(guide).not.toHaveTextContent(t('bankExportGuide.tip'))
  })

  it('goes by the country the workspace files in over its currency', async () => {
    workspace.current = { tax_jurisdiction: 'PT', default_currency: 'BRL' }
    renderPage('/import?guide=1')

    const guide = await screen.findByRole('dialog', { name: t('bankExportGuide.title') })
    expect(guide).toHaveTextContent(t('bankExportGuide.generic'))
    expect(guide).not.toHaveTextContent('Nubank')
  })

  it('opens the guide from the address the assistant links to', async () => {
    renderPage('/import?guide=1')

    expect(await screen.findByRole('dialog', { name: t('bankExportGuide.title') })).toBeInTheDocument()
  })

  it('refuses a PDF with the way that works instead of sending it', async () => {
    const { container } = renderPage()

    dropPdf(container)

    expect(await screen.findByText(t('bankExportGuide.fileRefused'))).toBeInTheDocument()
    expect(api.transactions.previewImport).not.toHaveBeenCalled()
    expect(docStart).not.toHaveBeenCalled()
  })
})

describe('import screen where the instance reads PDFs', () => {
  it('offers the guide without saying PDFs are not read, even before a connection is picked', () => {
    flags.managed = true
    flags.available = true
    renderPage()

    expect(screen.getByText(t('bankExportGuide.lead'))).toBeInTheDocument()
    expect(screen.queryByText(t('bankExportGuide.pdfNotYet'))).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: t('bankExportGuide.connectBank') })).not.toBeInTheDocument()
  })

  it('leaves a PDF to the preview, whose answer says how to set reading up', async () => {
    flags.managed = false
    flags.available = true
    api.transactions.previewImport.mockRejectedValue({ response: { data: { detail: SETUP_DETAIL } } })
    const { container } = renderPage()

    dropPdf(container)

    expect(await screen.findByText(SETUP_DETAIL)).toBeInTheDocument()
    expect(api.transactions.previewImport).toHaveBeenCalled()
  })
})

describe('import screen before the instance flags are read', () => {
  it('sends a PDF to the preview instead of refusing it on a guess', async () => {
    flags.known = false
    flags.managed = false
    flags.available = false
    api.transactions.previewImport.mockRejectedValue({ response: { data: { detail: SETUP_DETAIL } } })
    const { container } = renderPage()

    dropPdf(container)

    expect(await screen.findByText(SETUP_DETAIL)).toBeInTheDocument()
    expect(screen.queryByText(t('bankExportGuide.fileRefused'))).not.toBeInTheDocument()
  })
})
