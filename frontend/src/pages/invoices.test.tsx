import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import InvoicesPage from '@/pages/invoices'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  invoices: {
    settings: vi.fn(),
    summary: vi.fn(),
    facets: vi.fn(),
    list: vi.fn(),
    create: vi.fn(),
  },
  payees: { list: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  invoices: api.invoices,
  payees: api.payees,
  fiscal: api.fiscal,
}))

const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDateLocale: () => display.locale,
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))

describe('new invoice dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    display.locale = 'en-US'
    api.invoices.settings.mockResolvedValue({ default_payment_terms_days: 30, tax_fields: 'hidden' })
    api.invoices.summary.mockResolvedValue({
      outstanding: '0', overdue_amount: '0', overdue_count: 0, received_this_month: '0', buckets: {}, upcoming: [],
    })
    api.invoices.facets.mockResolvedValue({ years: [], counts: {} })
    api.invoices.list.mockResolvedValue([])
    api.invoices.create.mockResolvedValue({ id: 'inv-1', status: 'open' })
    api.payees.list.mockResolvedValue([
      { id: 'payee-acme', name: 'Acme Supplies' },
      { id: 'payee-beta', name: 'Beta Ltd' },
    ])
    api.fiscal.taxIdKinds.mockResolvedValue([])
  })

  async function openWithClient() {
    const rendered = renderWithProviders(<InvoicesPage />, { route: '/invoices' })
    const { user } = rendered
    await user.click(await screen.findByTestId('invoice-new-button'))
    const dialog = await screen.findByRole('dialog')
    const client = within(dialog).getByTestId('invoice-client-select')
    await waitFor(() => expect(api.payees.list).toHaveBeenCalled())
    await user.click(client)
    await user.click(await screen.findByRole('option', { name: 'Acme Supplies' }))
    expect(client).toHaveTextContent('Acme Supplies')
    return { user, dialog, client }
  }

  it('keeps the chosen client while the other fields are filled and sends it', async () => {
    const { user, dialog, client } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-total-input'))
    await user.type(within(dialog).getByTestId('invoice-total-input'), '150')
    await user.click(within(dialog).getByTestId('invoice-due-input'))
    await user.type(within(dialog).getByTestId('invoice-notes-input'), 'March')

    expect(client).toHaveTextContent('Acme Supplies')
    await user.click(within(dialog).getByRole('button', { name: /^create/i }))
    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ payee_id: 'payee-acme', total: '150.00' })
  })
  it('sends a total typed with a decimal comma as a plain decimal', async () => {
    display.locale = 'pt-BR'
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '1.234,50')
    await user.click(within(dialog).getByTestId('invoice-create-submit'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    expect(api.invoices.create.mock.calls[0][0]).toMatchObject({ payee_id: 'payee-acme', total: '1234.50' })
  })

  it('leaves the total out of a draft saved without one', async () => {
    const { user, dialog } = await openWithClient()

    await user.click(within(dialog).getByTestId('invoice-save-draft'))

    await waitFor(() => expect(api.invoices.create).toHaveBeenCalled())
    const body = api.invoices.create.mock.calls[0][0]
    expect(body).toMatchObject({ payee_id: 'payee-acme', as_draft: true })
    expect(body).not.toHaveProperty('total')
  })

  it('keeps Create off while the total cannot be read', async () => {
    const { user, dialog } = await openWithClient()

    await user.type(within(dialog).getByTestId('invoice-total-input'), '12abc')

    expect(within(dialog).getByTestId('invoice-create-submit')).toBeDisabled()
  })
})
