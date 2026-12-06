import { fireEvent, screen, waitFor } from '@testing-library/react'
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

const flags = vi.hoisted(() => ({ managed: true, documentAi: false }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ managedInstance: flags.managed, documentAiEnabled: flags.documentAi }),
}))

const docStart = vi.hoisted(() => vi.fn())
vi.mock('@/hooks/use-document-extraction', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/use-document-extraction')>()),
  useDocumentAiStatus: () => ({ available: flags.documentAi, enabled: flags.documentAi, status: undefined }),
  useDocumentExtraction: () => ({
    extraction: undefined, uploadError: null, reading: false, retrying: false,
    reset: vi.fn(), start: docStart, retry: vi.fn(),
  }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, hasModule: () => true }),
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: {} } }) }))
vi.mock('@/components/import-history', () => ({ ImportHistory: () => null }))
vi.mock('@/components/asset-import-panel', () => ({ AssetImportPanel: () => null }))

const toastError = vi.hoisted(() => vi.fn())
vi.mock('sonner', async (importOriginal) => {
  const actual = await importOriginal<typeof import('sonner')>()
  return { ...actual, toast: Object.assign(vi.fn(), actual.toast, { error: toastError }) }
})

beforeEach(() => {
  vi.clearAllMocks()
  flags.managed = true
  flags.documentAi = false
  api.accounts.list.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

describe('import screen without PDF reading', () => {
  it('says PDFs are not read yet and points to the bank connection', () => {
    renderWithProviders(<ImportPage />, { route: '/import' })

    expect(screen.getByText(t('bankExportGuide.pdfNotYet'))).toBeInTheDocument()
    expect(screen.getByRole('link', { name: t('bankExportGuide.connectBank') })).toHaveAttribute('href', '/accounts')
  })

  it('opens the export guide from the button', async () => {
    const { user } = renderWithProviders(<ImportPage />, { route: '/import' })

    await user.click(screen.getByRole('button', { name: t('bankExportGuide.open') }))

    const guide = await screen.findByRole('dialog', { name: t('bankExportGuide.title') })
    for (const bank of ['Nubank', 'Itaú', 'Bradesco', 'Banco do Brasil', 'Caixa', 'Inter', 'Santander']) {
      expect(guide).toHaveTextContent(bank)
    }
    expect(guide).toHaveTextContent(t('bankExportGuide.banks.nubank'))
  })

  it('opens the guide from the address the assistant links to', async () => {
    renderWithProviders(<ImportPage />, { route: '/import?guide=1' })

    expect(await screen.findByRole('dialog', { name: t('bankExportGuide.title') })).toBeInTheDocument()
  })

  it('refuses a PDF with the way that works instead of sending it', async () => {
    const { container } = renderWithProviders(<ImportPage />, { route: '/import' })
    const input = container.querySelector('input[type="file"]') as HTMLInputElement

    fireEvent.change(input, { target: { files: [new File(['%PDF'], 'extrato.pdf', { type: 'application/pdf' })] } })

    await waitFor(() => expect(toastError).toHaveBeenCalledWith(t('bankExportGuide.fileRefused')))
    expect(api.transactions.previewImport).not.toHaveBeenCalled()
    expect(docStart).not.toHaveBeenCalled()
  })
})

describe('import screen where PDFs are read', () => {
  it('offers the guide without saying PDFs are not read', () => {
    flags.managed = false
    flags.documentAi = true
    renderWithProviders(<ImportPage />, { route: '/import' })

    expect(screen.getByText(t('bankExportGuide.lead'))).toBeInTheDocument()
    expect(screen.queryByText(t('bankExportGuide.pdfNotYet'))).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: t('bankExportGuide.connectBank') })).not.toBeInTheDocument()
  })
})
