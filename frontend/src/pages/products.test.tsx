import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import ProductsPage from '@/pages/products'
import { InvoiceLineEditor } from '@/components/invoice-line-editor'
import { renderWithProviders, t } from '@/test/utils'
import type { InvoiceLineInput, Product } from '@/types'

const api = vi.hoisted(() => ({
  products: {
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    remove: vi.fn(),
    addPrice: vi.fn(),
    updatePrice: vi.fn(),
    removePrice: vi.fn(),
  },
  invoices: { settings: vi.fn() },
  fiscal: { productFields: vi.fn() },
  fiscalDocuments: { issuers: vi.fn(), choices: vi.fn() },
  info: { get: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  products: api.products,
  invoices: api.invoices,
  fiscal: api.fiscal,
  fiscalDocuments: api.fiscalDocuments,
  info: api.info,
}))

const shown = vi.hoisted(() => ({ locale: 'en-US', settled: true, failed: false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => shown.locale,
  useDisplayLocaleSettled: () => shown.settled,
  useDisplayLocaleFailed: () => shown.failed,
  useDateLocale: () => 'en-US',
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

let canWrite = true
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite }),
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))

function product(overrides: Partial<Product> = {}): Product {
  return {
    id: 'hour',
    name: 'Consulting hour',
    description: 'Senior engineer',
    kind: 'service',
    unit: 'h',
    active: true,
    origin: 'local',
    external_source: null,
    external_id: null,
    custom_fields: null,
    fiscal_refs: null,
    fiscal_document_type: null,
    prices: [
      {
        id: 'usd', product_id: 'hour', currency: 'USD', unit_price: '200.00', tax_rate: null,
        billing: 'one_time', interval: null, nickname: null, lookup_key: null, active: true,
        external_source: null, external_id: null, created_at: '2026-01-01T00:00:00Z',
      },
      {
        id: 'eur', product_id: 'hour', currency: 'EUR', unit_price: '900.00', tax_rate: null,
        billing: 'recurring', interval: 'monthly', nickname: 'Monthly', lookup_key: null, active: true,
        external_source: null, external_id: null, created_at: '2026-01-02T00:00:00Z',
      },
    ],
    created_at: '2026-01-01T00:00:00Z',
    invoice_count: 3,
    ...overrides,
  }
}

describe('ProductsPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    canWrite = true
    api.products.list.mockResolvedValue([
      product(),
      product({ id: 'logo', name: 'Logo design', kind: 'product', description: null, unit: null, prices: [], invoice_count: 0 }),
    ])
    api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
    api.fiscal.productFields.mockResolvedValue({ jurisdiction: null, fields: [] })
  })

  it('lists the catalog with every live price and what each product is worth to invoices', async () => {
    renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    const rows = await screen.findAllByTestId('product-row')
    expect(rows).toHaveLength(2)
    expect(within(rows[0]).getByText('Consulting hour')).toBeInTheDocument()
    expect(within(rows[0]).getByText(t('invoices.products.kind.service'))).toBeInTheDocument()
    expect(within(rows[0]).getByText('$200.00 · €900.00 / month')).toBeInTheDocument()
    expect(within(rows[0]).getByText('3')).toBeInTheDocument()
    expect(within(rows[1]).getByText(t('invoices.products.noPrice'))).toBeInTheDocument()
    expect(api.products.list).toHaveBeenLastCalledWith({ active: true })
  })

  it('offers archive to a named product and delete only to an unnamed one', async () => {
    renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    const rows = await screen.findAllByTestId('product-row')
    expect(within(rows[0]).getByLabelText(t('invoices.products.action.archive'))).toBeInTheDocument()
    expect(within(rows[0]).queryByLabelText(t('common.delete'))).not.toBeInTheDocument()
    expect(within(rows[1]).getByLabelText(t('common.delete'))).toBeInTheDocument()
  })

  it('switches to the archived list through the server', async () => {
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findAllByTestId('product-row')
    await user.click(screen.getByTestId('product-filter-archived'))
    expect(api.products.list).toHaveBeenLastCalledWith({ active: false })
  })

  it('hides every write from a viewer', async () => {
    canWrite = false
    renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findAllByTestId('product-row')
    expect(screen.queryByTestId('product-new-button')).not.toBeInTheDocument()
    expect(screen.queryByLabelText(t('common.edit'))).not.toBeInTheDocument()
  })

  it('creates a product with its prices in one call', async () => {
    api.products.create.mockResolvedValue(product())
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findAllByTestId('product-row')
    await user.click(screen.getByTestId('product-new-button'))
    await screen.findByTestId('product-name-input')
    expect(screen.getByTestId('product-save')).toBeDisabled()
    await user.type(screen.getByTestId('product-name-input'), 'Retainer')
    await user.type(screen.getByTestId('product-unit-input'), 'month')
    await user.type(screen.getByTestId('price-amount-0'), '3000')
    await user.click(screen.getByTestId('product-save'))
    expect(api.products.create).toHaveBeenCalledWith({
      name: 'Retainer',
      kind: 'service',
      unit: 'month',
      description: null,
      fiscal_refs: null,
      prices: [{ currency: 'USD', unit_price: '3000', tax_rate: null, billing: 'one_time', interval: null, nickname: null }],
    })
  })

  describe('a price typed with a decimal comma', () => {
    beforeEach(() => {
      shown.locale = 'pt-BR'
      api.products.create.mockResolvedValue(product())
    })
    afterEach(() => {
      shown.locale = 'en-US'
      shown.settled = true
      shown.failed = false
    })

    async function typePrice(amount: string, tax?: string) {
      api.invoices.settings.mockResolvedValue({ tax_fields: tax === undefined ? 'hidden' : 'shown' })
      const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
      await screen.findAllByTestId('product-row')
      await user.click(screen.getByTestId('product-new-button'))
      await user.type(await screen.findByTestId('product-name-input'), 'Coffee')
      await user.type(screen.getByTestId('price-amount-0'), amount)
      if (tax !== undefined) await user.type(await screen.findByTestId('price-tax-0'), tax)
      return user
    }

    it('saves "12,50" as 12.50 instead of failing on the server', async () => {
      const user = await typePrice('12,50', '7,5')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '12.5', tax_rate: '7.5' })] }),
      )
    })

    it('reads grouping in the display locale', async () => {
      const user = await typePrice('1.234,56')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '1234.56' })] }),
      )
    })

    it('shows a saved price with a comma and sends an edited one as a decimal', async () => {
      api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
      api.products.update.mockResolvedValue(product())
      api.products.updatePrice.mockResolvedValue(product())
      const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
      const [row] = await screen.findAllByTestId('product-row')
      await user.click(within(row).getByLabelText(t('common.edit')))
      const amount = await screen.findByTestId('price-amount-1')
      expect(amount).toHaveValue('900,00')
      await user.clear(amount)
      await user.type(amount, '950,75')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.updatePrice).toHaveBeenCalledWith('hour', 'eur', expect.objectContaining({ unit_price: '950.75' }))
      expect(api.products.updatePrice).toHaveBeenCalledWith('hour', 'usd', expect.objectContaining({ unit_price: '200' }))
    })

    it('reads "1,234.56" in en-US as the same value', async () => {
      shown.locale = 'en-US'
      const user = await typePrice('1,234.56')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '1234.56' })] }),
      )
    })

    it('names a price that is not a number and does not send it', async () => {
      await typePrice('12,5x')
      expect(screen.getByText(t('common.invalidAmount', { example: '1234,56' }))).toHaveAttribute('role', 'alert')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      expect(api.products.create).not.toHaveBeenCalled()
    })

    it('refuses a price whose grouping is malformed instead of reading it as another number', async () => {
      await typePrice('1.234.5')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      expect(api.products.create).not.toHaveBeenCalled()
    })

    it('refuses a first group wider than the locale writes', async () => {
      await typePrice('1234.567.890,12')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      expect(api.products.create).not.toHaveBeenCalled()
    })

    it('sends every typed digit, without a float rounding the last one', async () => {
      shown.locale = 'en-US'
      const user = await typePrice('9,000,000,000,000.005')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '9000000000000.005' })] }),
      )
    })

    it('marks a negative price or tax rate instead of sending it', async () => {
      const user = await typePrice('-5', '\u22121')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('price-tax-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).not.toHaveBeenCalled()
    })

    it('keeps "1.234.567,89" as a grouped price', async () => {
      const user = await typePrice('1.234.567,89')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '1234567.89' })] }),
      )
    })

    it('accepts en-IN grouping', async () => {
      shown.locale = 'en-IN'
      const user = await typePrice('12,34,567.89')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '1234567.89' })] }),
      )
    })

    it('checks space grouping under fr-FR', async () => {
      shown.locale = 'fr-FR'
      const user = await typePrice('1 234 5')
      const amount = screen.getByTestId('price-amount-0')
      expect(amount).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      await user.clear(amount)
      await user.type(amount, '1 234 567,89')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '1234567.89' })] }),
      )
    })

    it('keeps a four-digit tax rate under a malformed locale', async () => {
      shown.locale = 'a'
      api.invoices.settings.mockResolvedValue({ tax_fields: 'shown' })
      const taxed = product()
      taxed.prices[0].tax_rate = '0.0750'
      api.products.list.mockResolvedValue([taxed])
      const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
      const [row] = await screen.findAllByTestId('product-row')
      await user.click(within(row).getByLabelText(t('common.edit')))
      expect(await screen.findByTestId('price-tax-0')).toHaveValue('0.0750')
    })

    it('marks a price instead of crashing under a malformed locale', async () => {
      shown.locale = 'a'
      await typePrice('12x')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
    })

    it('keeps the open form when the number format goes back to loading', async () => {
      api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
      const { user, rerender } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
      const [row] = await screen.findAllByTestId('product-row')
      await user.click(within(row).getByLabelText(t('common.edit')))
      const amount = await screen.findByTestId('price-amount-1')
      await user.clear(amount)
      await user.type(amount, '950,75')
      shown.settled = false
      rerender(<ProductsPage />)
      expect(screen.getByTestId('price-amount-1')).toHaveValue('950,75')
    })

    it('marks the tax rate, not the price, when only the tax is not a number', async () => {
      await typePrice('12,50', 'oops')
      expect(screen.getByTestId('price-tax-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('price-amount-0')).not.toHaveAttribute('aria-invalid')
      const error = screen.getByText(t('common.invalidAmount', { example: '7,5' }))
      expect(error).toHaveAttribute('role', 'alert')
      expect(screen.getByTestId('price-tax-0')).toHaveAttribute('aria-describedby', error.id)
      expect(screen.getByTestId('product-save')).toBeDisabled()
    })

    it('marks a tax rate above 100% before any price is saved', async () => {
      const user = await typePrice('12,50', '150,5')
      const tax = screen.getByTestId('price-tax-0')
      expect(tax).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('price-amount-0')).not.toHaveAttribute('aria-invalid')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      for (const over of ['100,01', '1.000']) {
        await user.clear(tax)
        await user.type(tax, over)
        expect(tax).toHaveAttribute('aria-invalid', 'true')
      }
      await user.clear(tax)
      await user.type(tax, '100,00')
      expect(tax).not.toHaveAttribute('aria-invalid')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '12.5', tax_rate: '100' })] }),
      )
    })

    it('refuses a space inside the number where the locale does not group with spaces', async () => {
      shown.locale = 'en-US'
      await typePrice('12 34')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      expect(api.products.create).not.toHaveBeenCalled()
    })

    it('refuses a group mark before three digits instead of reading 0.075 as 75', async () => {
      // pt-BR groups with a dot: "0.075" and "2.500" were read as 75 and 2500.
      const user = await typePrice('2.500', '0.075')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('price-tax-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      const amount = screen.getByTestId('price-amount-0')
      await user.clear(amount)
      await user.type(amount, '2,50')
      const tax = screen.getByTestId('price-tax-0')
      await user.clear(tax)
      await user.type(tax, '0,075')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '2.5', tax_rate: '0.075' })] }),
      )
    })

    it('never reads a space as the decimal mark under fr-FR', async () => {
      shown.locale = 'fr-FR'
      await typePrice('12 34')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      expect(api.products.create).not.toHaveBeenCalled()
    })

    it('refuses a mark before three digits when the number format failed to load', async () => {
      // The workspace may write dot-comma: "0,075" there is 0.075, not 75.
      shown.locale = 'en-US'
      shown.failed = true
      const user = await typePrice('1.234', '0,075')
      expect(screen.getByTestId('price-amount-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('price-tax-0')).toHaveAttribute('aria-invalid', 'true')
      expect(screen.getByTestId('product-save')).toBeDisabled()
      const amount = screen.getByTestId('price-amount-0')
      await user.clear(amount)
      await user.type(amount, '12,50')
      const tax = screen.getByTestId('price-tax-0')
      await user.clear(tax)
      await user.type(tax, '0.0750')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.create).toHaveBeenCalledWith(
        expect.objectContaining({ prices: [expect.objectContaining({ unit_price: '12.5', tax_rate: '0.075' })] }),
      )
    })

    it('shows a saved three-decimal tax rate so it saves again when the number format failed to load', async () => {
      shown.locale = 'en-US'
      shown.failed = true
      api.invoices.settings.mockResolvedValue({ tax_fields: 'shown' })
      api.products.update.mockResolvedValue(product())
      api.products.updatePrice.mockResolvedValue(product())
      const taxed = product()
      taxed.prices[0].tax_rate = '0.0750'
      api.products.list.mockResolvedValue([taxed])
      const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
      const [row] = await screen.findAllByTestId('product-row')
      await user.click(within(row).getByLabelText(t('common.edit')))
      const tax = await screen.findByTestId('price-tax-0')
      expect(tax).toHaveValue('0.0750')
      expect(tax).not.toHaveAttribute('aria-invalid')
      await user.click(screen.getByTestId('product-save'))
      expect(api.products.updatePrice).toHaveBeenCalledWith('hour', 'usd', expect.objectContaining({ tax_rate: '0.075' }))
    })

    it('does not fill the drafts before the number format has loaded', async () => {
      shown.settled = false
      api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
      const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
      const [row] = await screen.findAllByTestId('product-row')
      await user.click(within(row).getByLabelText(t('common.edit')))
      expect(await screen.findByText(t('common.loading'))).toBeInTheDocument()
      expect(screen.queryByTestId('price-amount-0')).not.toBeInTheDocument()
      expect(screen.queryByTestId('product-save')).not.toBeInTheDocument()
    })
  })
})

describe('ProductsPage dialog on a short screen', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    canWrite = true
    api.products.list.mockResolvedValue([product()])
    api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
    api.fiscal.productFields.mockResolvedValue({ jurisdiction: null, fields: [] })
  })

  // jsdom has no layout, so the test pins the classes that make the
  // body the part that scrolls: without min-h-0 a flex child never
  // shrinks below its content and the footer leaves the screen.
  async function expectScrollableBody(open: (user: ReturnType<typeof renderWithProviders>['user']) => Promise<void>) {
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findAllByTestId('product-row')
    await open(user)
    const body = await screen.findByTestId('product-dialog-body')
    expect(body).toHaveClass('min-h-0', 'flex-1', 'overflow-y-auto')
    // The cap is what makes the body shrink: without it the dialog grows
    // past the screen and the body never needs to scroll.
    expect(screen.getByRole('dialog')).toHaveClass('flex', 'flex-col', 'max-h-[calc(100dvh-2rem)]', 'overflow-hidden')
    expect(body).toContainElement(screen.getByTestId('product-name-input'))
    expect(body).not.toContainElement(screen.getByTestId('product-save'))
  }

  it('scrolls the body of the new product dialog and keeps Save outside it', async () => {
    await expectScrollableBody((user) => user.click(screen.getByTestId('product-new-button')))
  })

  it('scrolls the body of the edit dialog too', async () => {
    await expectScrollableBody(async (user) => {
      const [row] = screen.getAllByTestId('product-row')
      await user.click(within(row).getByLabelText(t('common.edit')))
    })
  })
})

describe('ProductsPage editing', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    canWrite = true
    api.products.list.mockResolvedValue([product()])
    api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
    api.products.update.mockResolvedValue(product())
    api.products.updatePrice.mockResolvedValue(product())
    api.fiscal.productFields.mockResolvedValue({ jurisdiction: null, fields: [] })
  })

  it('archives an existing price instead of deleting it, and never deletes from the dialog', async () => {
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    const [row] = await screen.findAllByTestId('product-row')
    await user.click(within(row).getByLabelText(t('common.edit')))
    await screen.findByTestId('product-name-input')
    await user.click(screen.getByTestId('price-archive-1'))
    expect(screen.getByTestId('price-restore-1')).toBeInTheDocument()
    await user.click(screen.getByTestId('product-save'))
    expect(api.products.removePrice).not.toHaveBeenCalled()
    expect(api.products.updatePrice).toHaveBeenCalledWith('hour', 'eur', expect.objectContaining({ active: false }))
    expect(api.products.updatePrice).toHaveBeenCalledWith('hour', 'usd', expect.objectContaining({ active: true }))
  })

  it('closes on the server state when a request in the sequence fails', async () => {
    // The product update commits, the price update fails: the list must
    // then show what the server holds (the new name), and the dialog
    // must be gone so a retry does not replay the committed part.
    const updated = product({ name: 'Updated consulting hour' })
    api.products.list.mockReset()
    api.products.list.mockResolvedValueOnce([product()]).mockResolvedValue([updated])
    api.products.update.mockResolvedValue(updated)
    api.products.updatePrice.mockRejectedValueOnce({ response: { data: { detail: { code: 'negative_price' } } } })
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    const [row] = await screen.findAllByTestId('product-row')
    await user.click(within(row).getByLabelText(t('common.edit')))
    const nameInput = await screen.findByTestId('product-name-input')
    await user.clear(nameInput)
    await user.type(nameInput, updated.name)
    await user.click(screen.getByTestId('product-save'))
    await screen.findByText(updated.name)
    expect(screen.queryByTestId('product-name-input')).not.toBeInTheDocument()
  })
})

describe('ProductsPage fiscal references', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    canWrite = true
    api.products.list.mockResolvedValue([])
    api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
    api.products.create.mockResolvedValue(product())
    api.fiscal.productFields.mockResolvedValue({
      jurisdiction: 'BR',
      fields: [
        { key: 'ncm', label_key: 'fiscal.productField.ncm', kinds: ['product'] },
        { key: 'service_code', label_key: 'fiscal.productField.service_code', kinds: ['service'] },
      ],
    })
  })

  it('offers the keys the jurisdiction suggests for the kind, plus any key by hand', async () => {
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findByTestId('products-empty')
    await user.click(screen.getByTestId('product-new-button'))
    // A service: the service code is offered, the goods code is not.
    expect(await screen.findByTestId('product-ref-service_code')).toBeInTheDocument()
    expect(screen.queryByTestId('product-ref-ncm')).not.toBeInTheDocument()
    await user.type(screen.getByTestId('product-name-input'), 'Design')
    await user.type(screen.getByTestId('product-ref-service_code'), ' 1.05 ')
    // A key the pack never mentions, typed in any case.
    await user.type(screen.getByTestId('product-ref-custom-key'), 'HS_code')
    await user.click(screen.getByTestId('product-ref-add'))
    await user.type(screen.getByTestId('product-ref-hs_code'), '8471')
    await user.click(screen.getByTestId('product-save'))
    expect(api.products.create).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'Design', fiscal_refs: { service_code: '1.05', hs_code: '8471' } }),
    )
  })

  it('refuses a key that is not a key', async () => {
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findByTestId('products-empty')
    await user.click(screen.getByTestId('product-new-button'))
    await screen.findByTestId('product-ref-custom-key')
    await user.type(screen.getByTestId('product-ref-custom-key'), 'has space')
    expect(screen.getByTestId('product-ref-add')).toBeDisabled()
  })

  it('shows the section with an add row when the jurisdiction suggests nothing', async () => {
    api.fiscal.productFields.mockResolvedValue({ jurisdiction: null, fields: [] })
    const { user } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findByTestId('products-empty')
    await user.click(screen.getByTestId('product-new-button'))
    expect(await screen.findByTestId('product-ref-custom-key')).toBeInTheDocument()
    expect(screen.getByText(t('invoices.products.field.fiscalRefsNone'))).toBeInTheDocument()
  })
})

describe('InvoiceLineEditor with the catalog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.products.list.mockResolvedValue([product()])
  })

  function Harness({ currency, initial }: { currency: string; initial: InvoiceLineInput[] }) {
    const [lines, setLines] = useState<InvoiceLineInput[]>(initial)
    return <InvoiceLineEditor lines={lines} onChange={setLines} currency={currency} showTax={false} required />
  }

  it('fills the line from the product at the price in the invoice currency, and marks it', async () => {
    const { user } = renderWithProviders(<Harness currency="USD" initial={[{ description: '', quantity: '2', unit_price: '0' }]} />)
    await user.click(screen.getByTestId('invoice-line-pick-product'))
    await user.click(await screen.findByTestId('product-option-hour'))
    expect(screen.getByTestId('invoice-line-description-0')).toHaveValue('Consulting hour')
    expect(screen.getByTestId('invoice-line-unit-0')).toHaveValue('h')
    expect(screen.getByTestId('invoice-line-price-0')).toHaveValue('200.00')
    expect(screen.getByTestId('invoice-line-quantity-0')).toHaveValue('2')
    expect(screen.getByTestId('invoice-line-amount-0')).toHaveTextContent('$400.00')
    expect(screen.getByTestId('invoice-line-from-catalog-0')).toBeInTheDocument()
  })

  it('fills only the name when the product has no price in the currency', async () => {
    const { user } = renderWithProviders(<Harness currency="BRL" initial={[{ description: '', quantity: '1', unit_price: '50' }]} />)
    await user.click(screen.getByTestId('invoice-line-pick-product'))
    const option = await screen.findByTestId('product-option-hour')
    expect(option).toHaveTextContent(t('invoices.products.noPriceIn', { currency: 'BRL' }))
    await user.click(option)
    expect(screen.getByTestId('invoice-line-description-0')).toHaveValue('Consulting hour')
    expect(screen.getByTestId('invoice-line-price-0')).toHaveValue('50')
  })
})

describe('ProductsPage fiscal document', () => {
  const NFSE = { key: 'nfse', document_type: 'nfse', document_name: 'NFS-e', kinds: ['service'] }
  const says = (key: string, what?: Record<string, string>) => t(`fiscalDocuments.choices.${key}`, what)

  beforeEach(() => {
    vi.clearAllMocks()
    canWrite = true
    api.products.list.mockResolvedValue([product({ prices: [] })])
    api.products.create.mockResolvedValue(product())
    api.products.update.mockResolvedValue(product())
    api.invoices.settings.mockResolvedValue({ tax_fields: 'hidden' })
    api.fiscal.productFields.mockResolvedValue({ jurisdiction: null, fields: [] })
    api.info.get.mockResolvedValue({ features: { fiscal_documents: true } })
    api.fiscalDocuments.issuers.mockResolvedValue([NFSE])
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: true, service_document: 'nfse', product_document: 'none',
    })
  })

  const open = async () => {
    const rendered = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await screen.findAllByTestId('product-row')
    await rendered.user.click(screen.getByTestId('product-new-button'))
    await rendered.user.type(await screen.findByTestId('product-name-input'), 'Site')
    return rendered
  }
  const select = () => screen.findByTestId('product-fiscal-document')

  it('follows the workspace, or says that it needs none', async () => {
    const { user } = await open()
    expect(await select()).toHaveTextContent(says('pick.workspace', { what: 'NFS-e' }))
    await user.click(await select())
    await user.click(await screen.findByRole('option', { name: says('pick.none') }))
    await user.click(screen.getByTestId('product-save'))
    await waitFor(() =>
      expect(api.products.create).toHaveBeenCalledWith(expect.objectContaining({ fiscal_document_type: 'none' })),
    )
  })

  it('never offers a document nobody issues, and offers it once someone does', async () => {
    api.fiscalDocuments.issuers.mockResolvedValue([
      NFSE,
      { key: 'goods', document_type: 'goods', document_name: 'Goods note', kinds: ['product'] },
    ])
    const { user } = await open()
    await user.click(await select())
    expect(await screen.findByRole('option', { name: 'NFS-e' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Goods note' })).not.toBeInTheDocument()
    await user.keyboard('{Escape}')
    await user.click(screen.getByTestId('product-kind-select'))
    await user.click(await screen.findByRole('option', { name: t('invoices.products.kind.product') }))
    expect(await select()).toHaveTextContent(says('pick.workspace', { what: says('defaults.none') }))
    await user.click(await select())
    expect(await screen.findByRole('option', { name: 'Goods note' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'NFS-e' })).not.toBeInTheDocument()
  })

  it('does not ask where the workspace has them off, and keeps what was there', async () => {
    api.products.list.mockResolvedValue([product({ prices: [], fiscal_document_type: 'none' })])
    api.fiscalDocuments.choices.mockResolvedValue({
      enabled: false, service_document: 'nfse', product_document: 'none',
    })
    const { user, queryClient } = renderWithProviders(<ProductsPage />, { route: '/invoices/products' })
    await user.click(await screen.findByLabelText(t('common.edit')))
    await screen.findByTestId('product-name-input')
    await waitFor(() => expect(queryClient.isFetching()).toBe(0))
    expect(screen.queryByTestId('product-fiscal-document')).not.toBeInTheDocument()
    await user.type(screen.getByTestId('product-name-input'), '!')
    await user.click(screen.getByTestId('product-save'))
    await waitFor(() => expect(api.products.update).toHaveBeenCalled())
    expect(api.products.update.mock.calls[0][1].fiscal_document_type ?? 'none').toBe('none')
  })
})
