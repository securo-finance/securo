/**
 * A buy or sell reads its quantity, unit price and fee in the display format
 * (#2518).
 *
 * Both trade dialogs (the holding's own one and the Transactions tab's) had
 * browser number inputs, which read "1.000,5" with the browser's separators:
 * under pt-BR it reached the API as nothing, or as another number. The fee is
 * rounded to cents; a quantity keeps eight decimals and a unit price six.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import AssetsPage, { AddHoldingTransactionDialog } from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset, AssetTransaction } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(),
    archivedCount: vi.fn(),
    portfolioTrend: vi.fn(),
    allTransactions: vi.fn(),
    transactions: vi.fn(),
    values: vi.fn(),
    valueTrend: vi.fn(),
    addTransaction: vi.fn(),
    updateTransaction: vi.fn(),
    buy: vi.fn(),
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

function makeHolding(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1',
    user_id: 'user-1',
    name: 'Petrobras',
    type: 'stock',
    currency: 'BRL',
    units: 5000,
    valuation_method: 'market_price',
    purchase_date: '2025-01-15',
    purchase_price: null,
    sell_date: null,
    sell_price: null,
    growth_type: null,
    growth_rate: null,
    growth_frequency: null,
    growth_start_date: null,
    is_archived: false,
    position: 0,
    current_value: 190000,
    current_value_primary: 190000,
    gain_loss: 0,
    gain_loss_primary: 0,
    value_count: 1,
    source: 'manual',
    connection_id: null,
    isin: null,
    maturity_date: null,
    group_id: null,
    ticker: 'PETR4.SA',
    ticker_exchange: null,
    last_price: 38,
    last_price_at: null,
    logo_url: null,
    provider_value_date: null,
    average_price: 30,
    total_invested: 150000,
    realized_gain: 0,
    transaction_count: 1,
    is_sold: false,
    ...overrides,
  } as Asset
}

function makeTransaction(overrides: Partial<AssetTransaction> = {}): AssetTransaction {
  return {
    id: 'tx-1',
    asset_id: 'asset-1',
    kind: 'buy',
    quantity: 1000.5,
    price: 38.25,
    fee: 4.9,
    date: '2026-01-15',
    source: 'manual',
    notes: null,
    old_units: null,
    new_units: null,
    asset_name: 'Petrobras',
    ticker: 'PETR4.SA',
    currency: 'BRL',
    logo_url: null,
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  display.locale = 'pt-BR'
  display.settled = true
  api.assets.list.mockResolvedValue([makeHolding()])
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.allTransactions.mockResolvedValue([])
  api.assets.transactions.mockResolvedValue([])
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assets.addTransaction.mockResolvedValue(makeTransaction())
  api.assets.updateTransaction.mockResolvedValue(makeTransaction())
  api.assets.buy.mockResolvedValue(makeTransaction())
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

const field = (label: string) => screen.getByLabelText(t(label)) as HTMLInputElement
const type = (label: string, value: string) => fireEvent.change(field(label), { target: { value } })
const saveButton = () => within(screen.getByRole('dialog')).getByRole('button', { name: t('common.save') })

function renderHoldingDialog(locale = 'pt-BR') {
  return renderWithProviders(
    <AddHoldingTransactionDialog
      assetId="asset-1"
      holding={makeHolding()}
      locale={locale}
      onClose={vi.fn()}
      onChanged={vi.fn()}
    />,
  )
}

async function openTransactionsTab() {
  const view = renderWithProviders(<AssetsPage />, { route: '/assets' })
  await screen.findAllByText('PETR4.SA')
  await view.user.click(screen.getByRole('button', { name: t('assets.tabTransactions') }))
  return view
}

describe("a holding's buy and sell dialog", () => {
  it('reads the quantity, unit price and fee in the display format', async () => {
    const { user } = renderHoldingDialog()
    type('assets.quantity', '1.000,5')
    type('assets.unitPrice', '38,25')
    type('assets.fee', '4,90')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.addTransaction).toHaveBeenCalled())
    expect(api.assets.addTransaction).toHaveBeenCalledWith('asset-1', expect.objectContaining({
      kind: 'buy',
      quantity: 1000.5,
      price: 38.25,
      fee: 4.9,
    }))
  })

  it('keeps the decimals of a quantity and a unit price and rounds the fee to cents', async () => {
    const { user } = renderHoldingDialog()
    type('assets.quantity', '0,123456789')
    type('assets.unitPrice', '1,1234567')
    type('assets.fee', '4,905')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.addTransaction).toHaveBeenCalled())
    expect(api.assets.addTransaction).toHaveBeenCalledWith('asset-1', expect.objectContaining({
      quantity: 0.12345679,
      price: 1.123457,
      fee: 4.91,
    }))
  })

  it('reads a sell in the display format too', async () => {
    const { user } = renderHoldingDialog()
    await user.click(screen.getByRole('button', { name: t('assets.txSell') }))
    type('assets.quantity', '1.000')
    type('assets.unitPrice', '40,5')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.addTransaction).toHaveBeenCalled())
    expect(api.assets.addTransaction).toHaveBeenCalledWith('asset-1', expect.objectContaining({
      kind: 'sell',
      quantity: 1000,
      price: 40.5,
      fee: 0,
    }))
  })

  it.each([
    ['assets.quantity', '12abc'],
    ['assets.unitPrice', '1,2,3'],
    ['assets.fee', '1.2345'],
  ])('refuses unreadable text in %s with a message', (label, typed) => {
    renderHoldingDialog()
    type('assets.quantity', '10')
    type('assets.unitPrice', '38,25')
    type(label, typed)

    expect(field(label)).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    expect(saveButton()).toBeDisabled()
  })

  it('keeps reading a draft in the format it was typed in when another one arrives', async () => {
    // The format setting failed (settled, fallback en-US) and loads later.
    const { user, rerender } = renderHoldingDialog('en-US')
    type('assets.quantity', '1.000')
    type('assets.unitPrice', '38.25')

    rerender(
      <AddHoldingTransactionDialog
        assetId="asset-1"
        holding={makeHolding()}
        locale="pt-BR"
        onClose={vi.fn()}
        onChanged={vi.fn()}
      />,
    )
    await user.click(saveButton())

    await waitFor(() => expect(api.assets.addTransaction).toHaveBeenCalled())
    expect(api.assets.addTransaction).toHaveBeenCalledWith('asset-1', expect.objectContaining({
      quantity: 1,
      price: 38.25,
    }))
  })

  it('keeps the numbers and Save closed until the number format settles', () => {
    display.settled = false
    renderHoldingDialog()

    expect(field('assets.quantity')).toBeDisabled()
    expect(field('assets.unitPrice')).toBeDisabled()
    expect(field('assets.fee')).toBeDisabled()
    expect(saveButton()).toBeDisabled()
  })
})

describe('the Transactions tab trade dialog', () => {
  it('reads a new ticker buy in the display format', async () => {
    api.assets.list.mockResolvedValue([makeHolding({ units: null, average_price: null, transaction_count: 0 })])
    const { user } = await openTransactionsTab()
    await user.click(await screen.findByRole('button', { name: t('assets.addTransaction') }))
    const dialog = screen.getByRole('dialog')
    fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: '__new__' } })
    fireEvent.change(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), { target: { value: 'vale3.sa' } })
    type('assets.quantity', '1.000,5')
    type('assets.unitPrice', '62,75')
    type('assets.fee', '9,99')

    await user.click(saveButton())

    await waitFor(() => expect(api.assets.buy).toHaveBeenCalled())
    expect(api.assets.buy).toHaveBeenCalledWith(expect.objectContaining({
      ticker: 'VALE3.SA',
      quantity: 1000.5,
      price: 62.75,
      fee: 9.99,
    }))
  })

  it('opens an edit with the stored numbers in the display format', async () => {
    api.assets.allTransactions.mockResolvedValue([makeTransaction()])
    const { user } = await openTransactionsTab()
    await user.click(await screen.findByTitle(t('common.edit')))

    expect(field('assets.quantity').value).toBe('1000,5')
    expect(field('assets.unitPrice').value).toBe('38,25')
    expect(field('assets.fee').value).toBe('4,9')

    type('assets.unitPrice', '39,1')
    await user.click(saveButton())

    await waitFor(() => expect(api.assets.updateTransaction).toHaveBeenCalled())
    expect(api.assets.updateTransaction).toHaveBeenCalledWith('tx-1', expect.objectContaining({
      quantity: 1000.5,
      price: 39.1,
      fee: 4.9,
    }))
  })

  it('sends a stored price back as it was when an edit leaves it alone', async () => {
    api.assets.allTransactions.mockResolvedValue([makeTransaction({ price: 0.123456789012 })])
    const { user } = await openTransactionsTab()
    await user.click(await screen.findByTitle(t('common.edit')))
    expect(field('assets.unitPrice').value).toBe('0,123457')

    type('assets.fee', '5,10')
    await user.click(saveButton())

    await waitFor(() => expect(api.assets.updateTransaction).toHaveBeenCalled())
    expect(api.assets.updateTransaction).toHaveBeenCalledWith('tx-1', expect.objectContaining({
      price: 0.123456789012,
      fee: 5.1,
    }))
  })

  it('totals an untouched edit with the stored price it will send', async () => {
    api.assets.allTransactions.mockResolvedValue([
      makeTransaction({ quantity: 1000000, price: 0.0000004, fee: 0 }),
    ])
    const { user } = await openTransactionsTab()
    await user.click(await screen.findByTitle(t('common.edit')))
    expect(field('assets.unitPrice').value).toBe('0')

    type('assets.fee', '1')

    expect(await screen.findByText(/1,40/)).toBeInTheDocument()
  })

  it('writes an edit opened before the format settled again in the settled format', async () => {
    display.settled = false
    display.locale = 'en-US'
    api.assets.allTransactions.mockResolvedValue([makeTransaction()])
    const { user, rerender } = await openTransactionsTab()
    await user.click(await screen.findByTitle(t('common.edit')))
    expect(field('assets.quantity').value).toBe('1000.5')
    expect(field('assets.quantity')).toBeDisabled()

    display.settled = true
    display.locale = 'pt-BR'
    rerender(<AssetsPage />)

    await waitFor(() => expect(field('assets.quantity').value).toBe('1000,5'))
    expect(field('assets.unitPrice').value).toBe('38,25')
    expect(field('assets.fee').value).toBe('4,9')
    expect(field('assets.quantity')).toBeEnabled()
  })

  it('refills an edit only once, not over what was typed when the format loads again', async () => {
    display.settled = false
    api.assets.allTransactions.mockResolvedValue([makeTransaction()])
    const { user, rerender } = await openTransactionsTab()
    await user.click(await screen.findByTitle(t('common.edit')))

    display.settled = true
    rerender(<AssetsPage />)
    await waitFor(() => expect(field('assets.quantity')).toBeEnabled())
    type('assets.quantity', '7,5')

    // A refetch of a failed setting goes back to pending, then settles.
    display.settled = false
    rerender(<AssetsPage />)
    display.settled = true
    rerender(<AssetsPage />)

    await waitFor(() => expect(field('assets.quantity')).toBeEnabled())
    expect(field('assets.quantity').value).toBe('7,5')
  })
})
