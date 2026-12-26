/**
 * Asset quantities follow the account's language and never use an exponent.
 *
 * Units keep 8 decimals since #2028, and interpolating the number raw rendered
 * anything below 0.000001 as "1e-8", with a dot whatever the language. The
 * holdings list, the holding's own ledger, the Transactions tab and the edit
 * form all show the plain decimal instead.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import AssetsPage, { AddHoldingTransactionDialog, HoldingLedger } from '@/pages/assets'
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
  },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/lib/api', () => ({
  assets: api.assets,
  assetGroups: api.assetGroups,
  accounts: api.accounts,
  currencies: api.currencies,
  fxRates: api.fxRates,
}))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => display.locale,
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))

vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))

const ONE_SATOSHI = 0.00000001

function makeHolding(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1',
    user_id: 'user-1',
    name: 'Bitcoin',
    type: 'crypto',
    currency: 'USD',
    units: ONE_SATOSHI,
    valuation_method: 'market_price',
    purchase_date: '2025-01-15',
    purchase_price: 100000,
    sell_date: null,
    sell_price: null,
    growth_type: null,
    growth_rate: null,
    growth_frequency: null,
    growth_start_date: null,
    is_archived: false,
    position: 0,
    current_value: 0.001,
    current_value_primary: 0.001,
    gain_loss: 0,
    gain_loss_primary: 0,
    value_count: 1,
    source: 'manual',
    connection_id: null,
    isin: null,
    maturity_date: null,
    group_id: null,
    ticker: 'BTC-USD',
    ticker_exchange: null,
    last_price: 100000,
    last_price_at: null,
    logo_url: null,
    provider_value_date: null,
    average_price: 100000,
    total_invested: 0.001,
    realized_gain: 0,
    transaction_count: 1,
    is_sold: false,
    ...overrides,
  }
}

function makeTransaction(overrides: Partial<AssetTransaction> = {}): AssetTransaction {
  return {
    id: 'tx-1',
    asset_id: 'asset-1',
    kind: 'buy',
    quantity: ONE_SATOSHI,
    price: 20,
    fee: 0,
    date: '2026-01-15',
    source: 'manual',
    notes: null,
    old_units: null,
    new_units: null,
    asset_name: 'Bitcoin',
    ticker: 'BTC-USD',
    currency: 'USD',
    logo_url: null,
    ...overrides,
  }
}

function renderLedger(locale: string, transactions: AssetTransaction[]) {
  api.assets.transactions.mockResolvedValue(transactions)
  return renderWithProviders(
    <HoldingLedger
      asset={makeHolding()}
      locale={locale}
      dateLocale={locale}
      mask={(value) => value}
      canWrite
      onAdd={vi.fn()}
      onChanged={vi.fn()}
    />,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  display.locale = 'en-US'
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: true })
})

describe('HoldingLedger', () => {
  it.each([
    ['pt-BR', '0,00000001 ×'],
    ['en-US', '0.00000001 ×'],
  ])('shows a satoshi as a plain decimal in %s', async (locale, expected) => {
    renderLedger(locale, [makeTransaction()])

    const row = (await screen.findByText(t('assets.txBuy'))).parentElement!
    expect(row).toHaveTextContent(expected)
    expect(row).not.toHaveTextContent('e-')
  })

  it('keeps whole and two-decimal quantities as they were', async () => {
    renderLedger('en-US', [
      makeTransaction({ id: 'tx-whole', quantity: 10, date: '2026-01-16' }),
      makeTransaction({ id: 'tx-cents', quantity: 2.5, date: '2026-01-15' }),
    ])

    const [whole, cents] = (await screen.findAllByText(t('assets.txBuy'))).map((el) => el.parentElement!)
    expect(whole).toHaveTextContent('10 × $20.00')
    expect(cents).toHaveTextContent('2.5 × $20.00')
  })
})

describe('Assets page', () => {
  it('shows a satoshi in the holdings list in the account language', async () => {
    display.locale = 'pt-BR'
    api.assets.list.mockResolvedValue([makeHolding()])
    api.assets.allTransactions.mockResolvedValue([])
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Bitcoin')
    expect(screen.getByText('0,00000001')).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('1e-8')
  })

  it('lists and edits a satoshi trade on the Transactions tab without an exponent', async () => {
    api.assets.list.mockResolvedValue([makeHolding()])
    api.assets.allTransactions.mockResolvedValue([makeTransaction()])
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Bitcoin')
    await user.click(screen.getByRole('button', { name: t('assets.tabTransactions') }))
    const row = (await screen.findByText(t('assets.txBuy'))).parentElement!
    expect(row).toHaveTextContent('0.00000001 ×')

    await user.click(screen.getByTitle(t('common.edit')))
    const quantity = screen.getByLabelText(t('assets.quantity')) as HTMLInputElement
    expect(quantity.value).toBe('0.00000001')
    expect(document.body).not.toHaveTextContent('1e-8')
  })
})

describe('Transactions tab with Show archived off', () => {
  it('offers edits on a provider trade of an archived holding whose connection is gone', async () => {
    const archived = makeHolding({ id: 'asset-2', name: 'Old broker stock', is_archived: true, source: 'pluggy' })
    api.assets.list.mockImplementation(async (includeArchived?: boolean) =>
      includeArchived ? [makeHolding(), archived] : [makeHolding()],
    )
    api.assets.allTransactions.mockResolvedValue([
      makeTransaction({ asset_id: 'asset-2', source: 'pluggy', asset_name: 'Old broker stock', ticker: null }),
    ])
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Bitcoin')
    await user.click(screen.getByRole('button', { name: t('assets.tabTransactions') }))
    expect(await screen.findByTitle(t('common.edit'))).toBeInTheDocument()
  })
})

describe('Oversell warning', () => {
  const THREE_SATOSHIS = 0.00000003

  it.each([
    ['pt-BR', '0,00000003'],
    ['en-US', '0.00000003'],
  ])('names a tiny holding as a plain decimal in the add-transaction dialog in %s', async (locale, held) => {
    const { user } = renderWithProviders(
      <AddHoldingTransactionDialog
        assetId="asset-1"
        holding={makeHolding({ units: THREE_SATOSHIS })}
        locale={locale}
        onClose={vi.fn()}
        onChanged={vi.fn()}
      />,
    )

    await user.click(screen.getByRole('button', { name: t('assets.txSell') }))
    await user.type(screen.getByLabelText(t('assets.quantity')), '1')

    expect(screen.getByText(t('assets.oversellWarning', { available: held }))).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('3e-8')
  })

  it.each([
    ['pt-BR', '0,00000003'],
    ['en-US', '0.00000003'],
  ])('names a tiny holding as a plain decimal in the Transactions tab form in %s', async (locale, held) => {
    display.locale = locale
    api.assets.list.mockResolvedValue([makeHolding({ units: THREE_SATOSHIS })])
    api.assets.allTransactions.mockResolvedValue([])
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Bitcoin')
    await user.click(screen.getByRole('button', { name: t('assets.tabTransactions') }))
    await user.click(await screen.findByRole('button', { name: t('assets.addTransaction') }))
    await user.click(await screen.findByRole('button', { name: t('assets.txSell') }))
    await user.type(screen.getByLabelText(t('assets.quantity')), '1')

    expect(screen.getByText(t('assets.oversellWarning', { available: held }))).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('3e-8')
  })
})
