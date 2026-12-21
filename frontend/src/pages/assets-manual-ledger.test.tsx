/**
 * Manual holdings valued from their trades (ADR 0095): what the screens ask
 * for and send.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import AssetsPage, { AddHoldingTransactionDialog } from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(), archivedCount: vi.fn(), portfolioTrend: vi.fn(), refreshPrice: vi.fn(), delete: vi.fn(), update: vi.fn(),
    values: vi.fn(), addValue: vi.fn(), addTransaction: vi.fn(), create: vi.fn(), valueTrend: vi.fn(), transactions: vi.fn(), marketSearch: vi.fn(),
  },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), info: vi.fn(), error: vi.fn() }))
const workspace = vi.hoisted(() => ({ canWrite: true }))

vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { is_superuser: false, preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: workspace.canWrite }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))
vi.mock('@/lib/page-chat-context', () => ({
  useRegisterPageChatContext: () => {},
}))

function asset(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1', user_id: 'user-1', name: 'Apple Inc.', type: 'stock', currency: 'USD',
    units: 2, valuation_method: 'market_price', purchase_date: null, purchase_price: null,
    sell_date: null, sell_price: null, is_sold: false, growth_type: null, growth_rate: null,
    growth_frequency: null, growth_start_date: null, is_archived: false, position: 0,
    current_value: 400, current_value_primary: 400, gain_loss: null, gain_loss_primary: null,
    value_count: 0, source: 'manual', connection_id: null, isin: null, maturity_date: null,
    group_id: null, ticker: 'AAPL', ticker_exchange: null, last_price: 200, last_price_at: null,
    logo_url: null, provider_value_date: null, average_price: 150, total_invested: 300,
    realized_gain: null, transaction_count: 1,
    ...overrides,
  }
}

const HOLDING = asset({
  name: 'Private Co', ticker: null, valuation_method: 'manual', units: null, average_price: null,
  total_invested: null, last_price: null, purchase_price: 200, purchase_date: '2026-01-01',
  transaction_count: 0,
})
const TRADED = asset({
  name: 'Private Co', ticker: null, valuation_method: 'manual', units: 100,
  average_price: 2, last_price: 4, transaction_count: 1,
})

beforeEach(() => {
  vi.clearAllMocks()
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assets.transactions.mockResolvedValue([])
  api.assets.addValue.mockResolvedValue({})
  api.assets.addTransaction.mockResolvedValue(TRADED)
  api.assets.create.mockResolvedValue(TRADED)
  api.assets.update.mockResolvedValue(TRADED)
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

const field = (label: string) => screen.getByLabelText(label)
const type = (label: string, value: string) => fireEvent.change(field(label), { target: { value } })
const save = () => screen.getByRole('button', { name: t('common.save') })

function dialog(holding: Asset) {
  return renderWithProviders(
    <AddHoldingTransactionDialog
      assetId={holding.id} holding={holding} locale="en-US" onClose={() => {}} onChanged={() => {}}
    />,
  )
}

describe('first trade of a holding added with a purchase price', () => {
  it('asks how many units the purchase was and sends it with the trade', async () => {
    dialog(HOLDING)
    fireEvent.change(screen.getByLabelText(t('assets.quantity')), { target: { value: '10' } })
    fireEvent.change(screen.getByLabelText(t('assets.unitPrice')), { target: { value: '2' } })
    expect(save()).toBeDisabled()

    type(t('assets.openingQuantity'), '100')
    type(t('assets.unitValue'), '4')
    fireEvent.click(save())

    await waitFor(() => expect(api.assets.addTransaction).toHaveBeenCalledWith(
      HOLDING.id,
      expect.objectContaining({ quantity: 10, price: 2, unit_value: 4, opening_quantity: 100 }),
    ))
  })

  it('does not ask once the holding has trades, and leaves an empty value out', async () => {
    dialog(TRADED)
    expect(screen.queryByLabelText(t('assets.openingQuantity'))).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText(t('assets.quantity')), { target: { value: '10' } })
    fireEvent.change(screen.getByLabelText(t('assets.unitPrice')), { target: { value: '2' } })
    fireEvent.click(save())

    await waitFor(() => expect(api.assets.addTransaction).toHaveBeenCalled())
    const sent = api.assets.addTransaction.mock.calls[0][1]
    expect(sent).not.toHaveProperty('unit_value')
    expect(sent).not.toHaveProperty('opening_quantity')
  })
})

describe('valuing a holding with trades', () => {
  async function open() {
    api.assets.list.mockResolvedValue([TRADED])
    renderWithProviders(<AssetsPage />)
    fireEvent.click(await screen.findByText('Private Co'))
    return await screen.findByTestId('asset-add-value-form')
  }

  it.each([
    ['assets.valuePerUnit', { price: 5 }],
    ['assets.valueTotal', { amount: 5 }],
  ])('sends what was picked (%s)', async (mode, figure) => {
    const form = await open()
    expect(screen.getByText(t('assets.valueReplacesDay'))).toBeInTheDocument()
    fireEvent.click(within(form).getByRole('button', { name: t(mode) }))
    fireEvent.change(within(form).getByRole('spinbutton'), { target: { value: '5' } })
    fireEvent.click(within(form).getByRole('button', { name: t('assets.addValue') }))

    await waitFor(() => expect(api.assets.addValue).toHaveBeenCalledWith(
      TRADED.id, expect.objectContaining(figure),
    ))
  })
})

describe('adding a manual holding', () => {
  it('sends the quantity when one is given', async () => {
    api.assets.list.mockResolvedValue([])
    renderWithProviders(<AssetsPage />)
    fireEvent.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    fireEvent.change(within(screen.getByRole('dialog')).getAllByRole('textbox')[0], { target: { value: 'Private Co' } })
    type(t('assets.quantityOptional'), '100')
    expect(save()).toBeDisabled()
    expect(screen.getByText(t('assets.quantityNeedsPrice'))).toBeInTheDocument()
    fireEvent.change(
      screen.getByText(t('assets.purchasePrice')).parentElement!.querySelector('input')!,
      { target: { value: '200' } },
    )
    fireEvent.click(save())

    await waitFor(() => expect(api.assets.create).toHaveBeenCalledWith(
      expect.objectContaining({ units: 100, valuation_method: 'manual' }),
    ))
  })
})

describe('editing a manual holding', () => {
  async function edit(holding: Asset) {
    api.assets.list.mockResolvedValue([holding])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Private Co')
    fireEvent.pointerDown(screen.getByRole('button', { name: `${t('common.more')}: Private Co` }), {
      button: 0, ctrlKey: false, pointerType: 'mouse',
    })
    fireEvent.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
  }

  it('takes the quantity of a holding without trades', async () => {
    await edit(HOLDING)
    type(t('assets.quantityOptional'), '100')
    fireEvent.click(save())

    await waitFor(() => expect(api.assets.update).toHaveBeenCalled())
    const sent = api.assets.update.mock.calls[0][1]
    expect(sent).toMatchObject({ opening_quantity: 100 })
    expect(sent).not.toHaveProperty('units')
  })

  it('does not offer it once the holding has trades', async () => {
    await edit(TRADED)
    expect(screen.queryByLabelText(t('assets.quantityOptional'))).not.toBeInTheDocument()
  })
})
