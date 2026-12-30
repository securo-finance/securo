import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { PayeeFormDialog, type PayeeFormDialogProps } from '@/components/payee-form-dialog'
import { renderWithProviders, t } from '@/test/utils'
import type { FiscalClientCheck, Payee } from '@/types'

const api = vi.hoisted(() => ({
  info: { get: vi.fn() },
  payees: { create: vi.fn(), update: vi.fn() },
  fiscal: { taxIdKinds: vi.fn() },
  fiscalDocuments: { issuers: vi.fn(), choices: vi.fn(), client: vi.fn(), options: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: {} } }) }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

const nfse = (key: string) => t(`fiscalDocuments.nfse.${key}`)
const heading = () => t('fiscalDocuments.client.title')
const bistro: Payee = {
  id: 'p-1',
  user_id: null,
  name: 'Bistrô Central',
  type: 'company',
  source: 'manual',
  is_favorite: false,
  notes: null,
  email: null,
  phone: null,
  address: null,
  website: null,
  tax_ids: [{ kind: 'cnpj', value: '11222333000181' }],
  fiscal_details: null,
  created_at: '2026-01-01T00:00:00Z',
  transaction_count: 0,
}
const HERE = {
  postal_code: '01001000', street: 'Praça da Sé', number: '1', district: 'Sé', municipality: '3550308',
}

let check: FiscalClientCheck

function show(props: Partial<PayeeFormDialogProps> = {}) {
  const onSaved = vi.fn()
  return {
    onSaved,
    ...renderWithProviders(
      <PayeeFormDialog open onOpenChange={vi.fn()} payee={bistro} onSaved={onSaved} {...props} />,
    ),
  }
}
const save = () => screen.getByRole('button', { name: t('common.save') })

beforeEach(() => {
  vi.resetAllMocks()
  check = { missing: [], details: {} }
  api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
  api.fiscal.taxIdKinds.mockResolvedValue({
    jurisdiction: 'BR',
    kinds: [{ kind: 'cnpj', label_key: 'fiscal.kind.cnpj', mask: '##.###.###/####-##', offered: true }],
    jurisdictions: [],
  })
  api.fiscalDocuments.issuers.mockResolvedValue([
    { key: 'nfse-nacional', document_type: 'nfse', document_name: 'NFS-e', kinds: ['service'], config_fields: [], item_codes: [] },
  ])
  api.fiscalDocuments.choices.mockResolvedValue({
    enabled: true, service_document: 'nfse', product_document: 'none',
  })
  api.fiscalDocuments.client.mockImplementation(async () => check)
  api.fiscalDocuments.options.mockResolvedValue([])
  api.payees.create.mockImplementation(async (data) => ({ ...bistro, ...data, id: 'p-new' }))
  api.payees.update.mockImplementation(async (_id, data) => ({ ...bistro, ...data }))
})

describe('fiscal data on the client record', () => {
  it('is nowhere while the workspace has the documents off', async () => {
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: false, service_document: 'nfse', product_document: 'none',
    })
    const { queryClient, user } = show()
    await waitFor(() => expect(api.fiscalDocuments.choices).toHaveBeenCalled())
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(screen.queryByText(heading())).not.toBeInTheDocument()
    // Nor does it look any different, on a phone either.
    expect(screen.getByRole('dialog').innerHTML).not.toContain('max-sm:')
    await user.click(save())
    await waitFor(() => expect(api.payees.update).toHaveBeenCalled())
    expect(api.payees.update.mock.calls[0][1]).not.toHaveProperty('fiscal_details')
  })

  it('waits closed on a client who has none, and is saved once filled in', async () => {
    const { user } = show()
    const more = await screen.findByRole('button', { name: heading() })
    expect(more).toHaveAttribute('aria-expanded', 'false')
    await user.click(more)
    await user.type(screen.getByLabelText(nfse('customer.street')), 'Rua Um')
    await user.click(save())
    await waitFor(() => expect(api.payees.update).toHaveBeenCalled())
    expect(api.payees.update.mock.calls[0][1].fiscal_details).toEqual({ street: 'Rua Um' })
  })

  it('opens on what the record has and leaves it out when nothing changed', async () => {
    const { user } = show({ payee: { ...bistro, address: 'Praça da Sé, 1', fiscal_details: HERE } })
    expect(await screen.findByLabelText(nfse('customer.street'))).toHaveValue('Praça da Sé')
    expect(screen.getByLabelText(t('payees.address'))).toHaveValue('Praça da Sé, 1')
    await user.click(save())
    await waitFor(() => expect(api.payees.update).toHaveBeenCalled())
    expect(api.payees.update.mock.calls[0][1]).not.toHaveProperty('fiscal_details')
    expect(api.payees.update.mock.calls[0][1].address).toBe('Praça da Sé, 1')
  })

  it('starts from the last document of a client from before the record kept it', async () => {
    check = { missing: [], details: HERE }
    const { user } = show()
    const number = await screen.findByLabelText(nfse('customer.number'))
    expect(number).toHaveValue('1')
    await user.clear(number)
    await user.type(number, '20')
    await user.click(save())
    await waitFor(() => expect(api.payees.update).toHaveBeenCalled())
    expect(api.payees.update.mock.calls[0][1].fiscal_details).toEqual({ ...HERE, number: '20' })
  })

  it('is not saved over what could not be loaded, until it is', async () => {
    check = { missing: [], details: HERE }
    api.fiscalDocuments.client.mockRejectedValueOnce(new Error('down'))
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: heading() }))
    expect(await screen.findByText(t('fiscalDocuments.client.loadFailed'))).toBeVisible()
    // The rest of the record has nothing to do with it.
    expect(save()).toBeEnabled()
    await user.type(screen.getByLabelText(nfse('customer.number')), '20')
    expect(save()).toBeDisabled()
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    await waitFor(() => expect(save()).toBeEnabled())
    expect(screen.queryByText(t('fiscalDocuments.client.loadFailed'))).not.toBeInTheDocument()
    await user.click(save())
    await waitFor(() => expect(api.payees.update).toHaveBeenCalled())
    expect(api.payees.update.mock.calls[0][1].fiscal_details).toEqual({ ...HERE, number: '20' })
  })

  it('points at what a document needs until it is filled in', async () => {
    check = {
      missing: [{ field: 'counterparty.details.postal_code', message: 'fiscalDocuments.nfse.missing.postalCode' }],
      details: {},
    }
    const { user } = show({ documentType: 'nfse' })
    expect(await screen.findByText(nfse('missing.postalCode'))).toBeVisible()
    expect(api.fiscalDocuments.client).toHaveBeenCalledWith('p-1', 'nfse')
    // One address to fill in, not two.
    expect(screen.queryByLabelText(t('payees.address'))).not.toBeInTheDocument()
    await user.type(screen.getByLabelText(nfse('customer.postal_code')), '01001000')
    expect(screen.queryByText(nfse('missing.postalCode'))).not.toBeInTheDocument()
  })

  it('has the tax id ready to type into, however late its kinds arrive', async () => {
    let arrive: (meta: unknown) => void = () => {}
    api.fiscal.taxIdKinds.mockReturnValue(new Promise((resolve) => (arrive = resolve)))
    show({ payee: null, documentType: null })
    const name = await screen.findByLabelText(t('payees.name'))
    expect(screen.queryByLabelText(t('payees.taxIds'))).not.toBeInTheDocument()
    arrive({
      jurisdiction: 'BR',
      kinds: [{ kind: 'cnpj', label_key: 'fiscal.kind.cnpj', mask: '##.###.###/####-##', offered: true }],
      jurisdictions: [],
    })
    expect(await screen.findByLabelText(t('payees.taxIds'))).toBeVisible()
    expect(name).toBeVisible()
  })

  it('asks first for what the document needs, and for the rest after', async () => {
    show({ payee: null, documentType: null })
    const street = await screen.findByLabelText(nfse('customer.street'))
    const taxId = await screen.findByLabelText(t('payees.taxIds'))
    const email = screen.getByLabelText(t('payees.email'))
    const follows = Node.DOCUMENT_POSITION_FOLLOWING
    expect(taxId.compareDocumentPosition(street) & follows).toBeTruthy()
    expect(street.compareDocumentPosition(email) & follows).toBeTruthy()
  })

  it('has no tax id of this country waiting on a client abroad', async () => {
    const { user } = show({ payee: null, documentType: null })
    expect(await screen.findByLabelText(t('payees.taxIds'))).toBeVisible()
    await user.click(await screen.findByLabelText(t('fiscalDocuments.issue.customerAbroad')))
    expect(screen.queryByLabelText(t('payees.taxIds'))).not.toBeInTheDocument()
  })

  it('takes a client abroad, once their country is known', async () => {
    const { user } = show({ payee: null, initialName: 'Harbor Tools', documentType: 'nfse' })
    await user.click(await screen.findByLabelText(t('fiscalDocuments.issue.customerAbroad')))
    expect(screen.queryByLabelText(nfse('config.municipality'))).toHaveAttribute('id', 'fiscal-counterparty-details-city')
    await user.click(save())
    expect(await screen.findByText(nfse('missing.country'))).toBeVisible()
    // The form is long: what holds the save is brought to the person.
    expect(screen.getByLabelText(nfse('customer.country'))).toHaveFocus()
    expect(api.payees.create).not.toHaveBeenCalled()
    await user.type(screen.getByLabelText(nfse('customer.foreign_tax_id')), 'US-123')
    await user.click(screen.getByLabelText(nfse('customer.country')))
    await user.click(await screen.findByRole('option', { name: /United States/ }))
    await user.click(save())
    await waitFor(() => expect(api.payees.create).toHaveBeenCalled())
    expect(api.payees.create.mock.calls[0][0].fiscal_details).toMatchObject({
      country: 'US', foreign_tax_id: 'US-123',
    })
  })

  it('remembers the federal taxes a company withholds, with the usual rates', async () => {
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: heading() }))
    const rate = () => screen.queryByLabelText(nfse('customer.irrf_rate'))
    expect(rate()).not.toBeInTheDocument()
    await user.click(screen.getByRole('switch', { name: nfse('customer.federal_withholding') }))
    await user.clear(rate()!)
    await user.type(rate()!, '1.0')
    await user.click(save())
    await waitFor(() => expect(api.payees.update).toHaveBeenCalled())
    expect(api.payees.update.mock.calls[0][1].fiscal_details).toEqual({
      federal_withholding: true,
      irrf_rate: '1',
      social_withheld: true,
    })
  })

  it('has no withholding to answer for a client without a company number', async () => {
    const { user } = show({ payee: { ...bistro, tax_ids: [] } })
    await user.click(await screen.findByRole('button', { name: heading() }))
    expect(screen.getByLabelText(nfse('customer.street'))).toBeVisible()
    expect(screen.queryByText(nfse('customer.federal_withholding'))).not.toBeInTheDocument()
  })
})
