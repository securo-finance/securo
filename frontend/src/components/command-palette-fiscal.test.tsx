import { useState } from 'react'
import { screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useLocation } from 'react-router-dom'

import { CommandPalette } from '@/components/command-palette'
import { renderWithProviders, t } from '@/test/utils'
import type { SearchHit } from '@/lib/api'

const api = vi.hoisted(() => ({ query: vi.fn() }))
vi.mock('@/lib/api', () => ({ search: api }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ hasModule: () => true }) }))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US' }))

const hit: SearchHit = {
  type: 'fiscal_document', id: 'doc-1', label: '42', subtitle: 'Acme', amount: 1500, currency: 'BRL',
  date: '2026-11-30', icon: null, color: null,
  meta: { document_name: 'NFS-e', status: 'issued', environment: 'production', invoice_id: 'inv-1' },
}

function Harness() {
  const [open, setOpen] = useState(true)
  return (
    <>
      <CommandPalette open={open} onOpenChange={setOpen} />
      <output data-testid="where">{useLocation().pathname}</output>
    </>
  )
}

beforeEach(() => vi.clearAllMocks())
afterEach(() => vi.unstubAllEnvs())

it('finds a fiscal document, says how it stands and opens its invoice', async () => {
  api.query.mockResolvedValue([
    hit,
    { ...hit, id: 'doc-2', label: '', meta: { ...hit.meta, status: 'refused', environment: 'test' } },
  ])
  const { user } = renderWithProviders(<Harness />)
  await user.type(screen.getByRole('combobox'), 'acme')
  const issued = await screen.findByRole('option', { name: /NFS-e 42/ })
  expect(issued).toHaveTextContent(t('fiscalDocuments.list.status.issued'))
  expect(issued).not.toHaveTextContent(t('fiscalDocuments.document.testBadge'))
  const refused = screen.getAllByRole('option').find((each) => each !== issued && /NFS-e/.test(each.textContent!))
  expect(refused).toHaveTextContent(t('fiscalDocuments.list.status.refused'))
  expect(refused).toHaveTextContent(t('fiscalDocuments.document.testBadge'))
  await user.click(issued)
  // The palette closes first and leaves for the page on the next tick.
  await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/invoices/inv-1'))
})

it('shows the day of a result as it is, west of Greenwich too', async () => {
  vi.stubEnv('TZ', 'America/Sao_Paulo')
  api.query.mockResolvedValue([{ ...hit, label: '43' }])
  const { user } = renderWithProviders(<Harness />)
  await user.type(screen.getByRole('combobox'), 'acme')
  expect(await screen.findByRole('option', { name: /NFS-e 43/ })).toHaveTextContent('Nov 30')
})
