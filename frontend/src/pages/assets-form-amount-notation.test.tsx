/**
 * The asset form reads its numbers in the display format (#2518).
 *
 * Its fields were browser number inputs, which read "1.234,50" with the
 * browser's separators: under pt-BR it reached the API as nothing, or as
 * another number, while the transaction dialog on the same account read it
 * as 1234.5. Money is rounded to cents; a unit price and a growth rate keep
 * six decimals and a quantity eight, the scale of their columns.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(),
    archivedCount: vi.fn(),
    portfolioTrend: vi.fn(),
    allTransactions: vi.fn(),
    values: vi.fn(),
    valueTrend: vi.fn(),
    marketSearch: vi.fn(),
    marketQuote: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
  },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

const display = vi.hoisted(() => ({ locale: 'pt-BR', settled: true }))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDateLocale: () => display.locale,
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { is_superuser: false, preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))
vi.mock('@/lib/page-chat-context', () => ({
  useRegisterPageChatContext: () => {},
}))

function makeAsset(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1',
    user_id: 'user-1',
    name: 'Old Car',
    type: 'vehicle',
    currency: 'BRL',
    units: null,
    valuation_method: 'manual',
    purchase_date: '2025-01-15',
    purchase_price: 1234.5,
    sell_date: null,
    sell_price: null,
    growth_type: null,
    growth_rate: null,
    growth_frequency: null,
    growth_start_date: null,
    is_archived: false,
    position: 0,
    current_value: 1000,
    current_value_primary: 1000,
    gain_loss: 0,
    gain_loss_primary: 0,
    value_count: 1,
    source: 'manual',
    connection_id: null,
    isin: null,
    maturity_date: null,
    group_id: null,
    ticker: null,
    ticker_exchange: null,
    last_price: null,
    last_price_at: null,
    logo_url: null,
    provider_value_date: null,
    average_price: null,
    total_invested: null,
    realized_gain: 0,
    transaction_count: 0,
    is_sold: false,
    ...overrides,
  } as Asset
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  display.locale = 'pt-BR'
  display.settled = true
  api.assets.list.mockResolvedValue([])
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.allTransactions.mockResolvedValue([])
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assets.marketSearch.mockResolvedValue([])
  api.assets.create.mockImplementation(async (payload) => makeAsset(payload))
  api.assets.update.mockImplementation(async (id, payload) => makeAsset({ id, ...payload }))
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

const field = (label: string) => screen.getByLabelText(label) as HTMLInputElement
const type = (label: string, value: string) => fireEvent.change(field(label), { target: { value } })
const saveButton = () => within(screen.getByRole('dialog')).getByRole('button', { name: t('common.save') })

async function openCreate(method: 'manual' | 'growthRule' | 'marketPrice' = 'manual') {
  const view = renderWithProviders(<AssetsPage />, { route: '/assets' })
  await view.user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
  if (method !== 'manual') {
    await view.user.click(await screen.findByRole('button', { name: t(`assets.${method}`) }))
  }
  const [name] = within(screen.getByRole('dialog')).getAllByRole('textbox')
  fireEvent.change(name, { target: { value: 'Old Car' } })
  return view
}

describe('asset form numbers', () => {
  it('reads the purchase, sell and current values in the display format', async () => {
    const { user } = await openCreate()
    type(t('assets.purchasePrice'), '1.234,50')
    type(t('assets.sellPrice'), '1.500,25')
    type(t('assets.currentValue'), '2.000,75')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalled())
    expect(api.assets.create).toHaveBeenCalledWith(expect.objectContaining({
      purchase_price: 1234.5,
      sell_price: 1500.25,
      current_value: 2000.75,
    }))
  })

  it('rounds money to cents', async () => {
    const { user } = await openCreate()
    type(t('assets.purchasePrice'), '10,255')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalled())
    expect(api.assets.create).toHaveBeenCalledWith(expect.objectContaining({ purchase_price: 10.26 }))
  })

  it('reads a growth rate with its decimals', async () => {
    const { user } = await openCreate('growthRule')
    type(t('assets.purchasePrice'), '1.000,00')
    type(t('assets.growthRate'), '0,125')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalled())
    expect(api.assets.create).toHaveBeenCalledWith(expect.objectContaining({
      purchase_price: 1000,
      growth_rate: 0.125,
    }))
  })

  it('reads the quantity and unit price of a ticker in the display format', async () => {
    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    api.assets.marketQuote.mockResolvedValue({
      symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', currency: 'BRL', price: 38.5, quote_type: 'EQUITY',
    })
    const { user } = await openCreate('marketPrice')
    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 3000 }))

    // The live quote fills the unit price in the display format too.
    await waitFor(() => expect(field(t('assets.unitPrice')).value).toBe('38,5'))
    type(t('assets.quantity'), '1.000,123456789')
    type(t('assets.unitPrice'), '38,1234567')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalled())
    expect(api.assets.create).toHaveBeenCalledWith(expect.objectContaining({
      units: 1000.12345679,
      unit_price: 38.123457,
    }))
  })

  it('keeps a quantity below 1e-6', async () => {
    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'BTC-BRL', name: 'Bitcoin', exchange: 'CCC', quote_type: 'CRYPTOCURRENCY' },
    ])
    api.assets.marketQuote.mockResolvedValue({
      symbol: 'BTC-BRL', name: 'Bitcoin', exchange: 'CCC', currency: 'BRL', price: 500000, quote_type: 'CRYPTOCURRENCY',
    })
    const { user } = await openCreate('marketPrice')
    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'btc')
    await user.click(await screen.findByText('BTC-BRL', {}, { timeout: 3000 }))
    await waitFor(() => expect(field(t('assets.unitPrice')).value).toBe('500000'))
    type(t('assets.quantity'), '0,0000001')
    type(t('assets.unitPrice'), '0,0000009')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalled())
    expect(api.assets.create).toHaveBeenCalledWith(expect.objectContaining({
      units: 1e-7,
      unit_price: 0.000001,
    }))
  })

  it('fills a quote that lands after the format settled in the settled format', async () => {
    // Asked while the format was still loading (fallback en-US).
    display.settled = false
    display.locale = 'en-US'
    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    let resolveQuote: (quote: unknown) => void = () => {}
    api.assets.marketQuote.mockReturnValue(new Promise(resolve => { resolveQuote = resolve }))
    const { user, rerender } = await openCreate('marketPrice')
    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 3000 }))

    display.settled = true
    display.locale = 'pt-BR'
    rerender(<AssetsPage />)
    await act(async () => {
      resolveQuote({
        symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', currency: 'BRL', price: 38.5, quote_type: 'EQUITY',
      })
    })

    await waitFor(() => expect(field(t('assets.unitPrice')).value).toBe('38,5'))
  })

  it('leaves a draft in a field the method hides out of the check', async () => {
    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    api.assets.marketQuote.mockResolvedValue({
      symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', currency: 'BRL', price: 38.5, quote_type: 'EQUITY',
    })
    const { user } = await openCreate()
    type(t('assets.purchasePrice'), '12abc')
    expect(saveButton()).toBeDisabled()

    await user.click(screen.getByRole('button', { name: t('assets.marketPrice') }))
    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 3000 }))
    await waitFor(() => expect(field(t('assets.unitPrice')).value).toBe('38,5'))
    type(t('assets.quantity'), '10')

    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(saveButton()).toBeEnabled()
  })

  it('keeps reading a draft in the format it was typed in when another one arrives', async () => {
    // The format setting failed (settled, fallback en-US) and loads later.
    display.locale = 'en-US'
    const { user, rerender } = await openCreate()
    type(t('assets.purchasePrice'), '1.000')

    display.locale = 'pt-BR'
    rerender(<AssetsPage />)
    await user.click(saveButton())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalled())
    expect(api.assets.create).toHaveBeenCalledWith(expect.objectContaining({ purchase_price: 1 }))
  })

  it('totals a buy with the price typed even when it rounds to zero', async () => {
    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    api.assets.marketQuote.mockResolvedValue({
      symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', currency: 'BRL', price: 38.5, quote_type: 'EQUITY',
    })
    const { user } = await openCreate('marketPrice')
    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 3000 }))
    await waitFor(() => expect(field(t('assets.unitPrice')).value).toBe('38,5'))
    type(t('assets.quantity'), '10')
    expect(screen.getByText(t('assets.txTotal')).parentElement).toHaveTextContent('385,00')

    type(t('assets.unitPrice'), '0,0000004')

    expect(screen.getByText(t('assets.txTotal')).parentElement).toHaveTextContent('0,00')
    expect(screen.getByText(t('assets.txTotal')).parentElement).not.toHaveTextContent('385')
  })

  it.each([
    ['assets.purchasePrice', '12abc'],
    ['assets.sellPrice', '1.2345'],
    ['assets.currentValue', '1,2,3'],
  ])('refuses unreadable text in %s with a message', async (label, typed) => {
    await openCreate()
    type(t(label), typed)

    expect(field(t(label))).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    expect(saveButton()).toBeDisabled()
  })

  it('keeps the numbers and Save closed until the number format settles', async () => {
    display.settled = false
    await openCreate()

    expect(field(t('assets.purchasePrice'))).toBeDisabled()
    expect(field(t('assets.sellPrice'))).toBeDisabled()
    expect(field(t('assets.currentValue'))).toBeDisabled()
    expect(saveButton()).toBeDisabled()
  })

  it('writes an edit opened before the format settled again in the settled format', async () => {
    display.settled = false
    display.locale = 'en-US'
    api.assets.list.mockResolvedValue([makeAsset()])
    const { user, rerender } = renderWithProviders(<AssetsPage />, { route: '/assets' })
    await screen.findByText('Old Car')
    fireEvent.pointerDown(screen.getByRole('button', { name: `${t('common.more')}: Old Car` }), {
      button: 0, ctrlKey: false, pointerType: 'mouse',
    })
    await user.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
    expect(field(t('assets.purchasePrice')).value).toBe('1234.5')
    expect(field(t('assets.purchasePrice'))).toBeDisabled()

    display.settled = true
    display.locale = 'pt-BR'
    rerender(<AssetsPage />)

    await waitFor(() => expect(field(t('assets.purchasePrice')).value).toBe('1234,5'))
    expect(field(t('assets.purchasePrice'))).toBeEnabled()
  })

  it('opens an edit with the stored numbers in the display format', async () => {
    api.assets.list.mockResolvedValue([
      makeAsset({ valuation_method: 'growth_rule', purchase_price: 1234.5, growth_type: 'percentage', growth_rate: 0.75, growth_frequency: 'monthly' }),
    ])
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })
    await screen.findByText('Old Car')
    fireEvent.pointerDown(screen.getByRole('button', { name: `${t('common.more')}: Old Car` }), {
      button: 0, ctrlKey: false, pointerType: 'mouse',
    })
    await user.click(await screen.findByRole('menuitem', { name: t('common.edit') }))

    expect(field(t('assets.purchasePrice')).value).toBe('1234,5')
    expect(field(t('assets.growthRate')).value).toBe('0,75')

    type(t('assets.growthRate'), '0,8')
    await user.click(saveButton())
    // A changed rate on a holding with values asks before regenerating them.
    await user.click(await screen.findByRole('button', { name: t('assets.regenerate') }))

    await waitFor(() => expect(api.assets.update).toHaveBeenCalled())
    expect(api.assets.update).toHaveBeenCalledWith(
      'asset-1',
      expect.objectContaining({ purchase_price: 1234.5, growth_rate: 0.8 }),
      expect.anything(),
    )
  })
})
