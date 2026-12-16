/**
 * A spreadsheet goes through the same column mapping as a CSV, but the panel
 * names it as what it is: an .xlsx upload reads "XLSX Options" and asks to
 * map the XLSX columns, while a .csv keeps the CSV texts.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'

import ImportPage from '@/pages/import'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  transactions: { previewImport: vi.fn(), import: vi.fn() },
  accounts: { list: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: () => true }) }
})
vi.mock('@/hooks/use-document-extraction', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/use-document-extraction')>()
  return {
    ...actual,
    useDocumentAiStatus: () => ({ enabled: false, status: undefined }),
    useDocumentExtraction: () => ({
      reading: false, extraction: undefined, error: null,
      start: vi.fn(), reset: vi.fn(), retry: vi.fn(),
    }),
  }
})
vi.mock('@/components/import-history', () => ({ ImportHistory: () => null }))

beforeEach(() => {
  vi.clearAllMocks()
  api.accounts.list.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

async function upload(name: string) {
  api.transactions.previewImport.mockResolvedValueOnce({
    transactions: [],
    detected_format: name.endsWith('.xlsx') ? 'xlsx' : 'csv',
    csv_columns: ['Data', 'Historico'],
    parse_error: 'Could not detect the date and description columns.',
    failed_rows: [],
  })
  const { container } = renderWithProviders(<ImportPage />, { route: '/import' })
  const input = container.querySelector('input[type="file"]') as HTMLInputElement
  fireEvent.change(input, { target: { files: [new File(['x'], name)] } })
  return screen.findByText(/Options$/)
}

describe('import panel wording by file type', () => {
  it('lists XLSX among the accepted formats', () => {
    renderWithProviders(<ImportPage />, { route: '/import' })
    expect(screen.getByText('Accepted formats: OFX, CSV, XLSX, QIF, CAMT')).toBeInTheDocument()
  })

  it('names an .xlsx file as XLSX, not CSV', async () => {
    expect((await upload('statement.xlsx')).textContent).toBe('XLSX Options')
    expect(screen.getByText(/couldn't recognize your XLSX columns/)).toBeInTheDocument()
    expect(screen.queryByText(/CSV/)).not.toBeInTheDocument()
  })

  it('keeps the CSV texts for a .csv file', async () => {
    expect((await upload('statement.csv')).textContent).toBe('CSV Options')
    expect(screen.getByText(/couldn't recognize your CSV columns/)).toBeInTheDocument()
  })
})
