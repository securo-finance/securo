import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(), archivedCount: vi.fn(), portfolioTrend: vi.fn(), refreshPrice: vi.fn(), delete: vi.fn(), update: vi.fn(),
    values: vi.fn(), valueTrend: vi.fn(), transactions: vi.fn(), marketSearch: vi.fn(),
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

const MANUAL = asset({ id: 'asset-manual', name: 'Old Car', ticker: null, valuation_method: 'manual', type: 'vehicle' })

function openMenu(label: string) {
  fireEvent.pointerDown(screen.getByRole('button', { name: `${t('common.more')}: ${label}` }), {
    button: 0, ctrlKey: false, pointerType: 'mouse',
  })
}

const menuNames = () => screen.getAllByRole('menuitem').map((i) => i.textContent)

beforeEach(() => {
  vi.clearAllMocks()
  workspace.canWrite = true
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assets.transactions.mockResolvedValue([])
  api.assets.refreshPrice.mockResolvedValue(asset({ last_price: 210 }))
  api.assets.marketSearch.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Holding row actions menu', () => {
  it('replaces the loose icons with one "more" button', async () => {
    api.assets.list.mockResolvedValue([asset()])
    renderWithProviders(<AssetsPage />)

    await screen.findByText('Apple Inc.')
    expect(screen.getByRole('button', { name: `${t('common.more')}: AAPL` })).toBeVisible()
    expect(screen.queryByRole('button', { name: t('common.delete') })).not.toBeInTheDocument()
  })

  it('lists every action for a market-priced holding', async () => {
    api.assets.list.mockResolvedValue([asset()])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Apple Inc.')

    openMenu('AAPL')

    await screen.findByRole('menu')
    expect(menuNames()).toEqual([
      t('common.edit'), t('assets.addTransaction'), t('assets.refreshPrice'),
      t('assets.moveToWallet'), t('common.delete'),
    ])
  })

  it('leaves out the quote actions for a manual holding', async () => {
    api.assets.list.mockResolvedValue([MANUAL])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    openMenu('Old Car')

    await screen.findByRole('menu')
    expect(menuNames()).toEqual([t('common.edit'), t('assets.moveToWallet'), t('common.delete')])
  })

  it('takes back a sale the user confirmed on a synced holding', async () => {
    const synced = asset({
      name: 'Bank Fund', type: 'fund', ticker: null, valuation_method: 'manual',
      source: 'pluggy', connection_id: 'connection-1',
    })
    let listed: Asset = {
      ...synced, is_sold: true, sell_date: '2026-01-10', sell_price: 390, sale_can_be_undone: true,
    }
    api.assets.list.mockImplementation(async () => [listed])
    api.assets.update.mockImplementation(async () => (listed = synced))
    renderWithProviders(<AssetsPage />)
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(t('assets.soldAssets')) }))
    await screen.findByText('Bank Fund')

    openMenu('Bank Fund')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('assets.unconfirmedWithdrawal.undo') }))

    await waitFor(() =>
      expect(api.assets.update).toHaveBeenCalledWith('asset-1', { sell_date: null, sell_price: null }))
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(t('assets.unconfirmedWithdrawal.undone')))
    // Back among the holdings, with nothing left in the sold section.
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: new RegExp(t('assets.soldAssets')) })).not.toBeInTheDocument())
    expect(screen.getByText('Bank Fund')).toBeVisible()
  })

  it('offers no quote refresh while a withdrawal is unconfirmed', async () => {
    api.assets.list.mockResolvedValue([
      asset({ source: 'pluggy', connection_id: 'connection-1', unconfirmed_withdrawal: true }),
    ])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Apple Inc.')

    openMenu('AAPL')

    await screen.findByRole('menu')
    expect(menuNames()).not.toContain(t('assets.refreshPrice'))
    expect(menuNames()).not.toContain(t('assets.unconfirmedWithdrawal.undo'))
  })

  it('does not expand the row when the menu opens', async () => {
    api.assets.list.mockResolvedValue([MANUAL])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    // The whole click, not only the pointer-down that opens the menu: it is
    // the click that would reach the row and expand it.
    const trigger = screen.getByRole('button', { name: `${t('common.more')}: Old Car` })
    openMenu('Old Car')
    fireEvent.click(trigger)
    const menu = await screen.findByRole('menu')
    fireEvent.click(within(menu).getByRole('menuitem', { name: t('assets.moveToWallet') }))

    await screen.findByRole('dialog')
    expect(api.assets.values).not.toHaveBeenCalled()
  })

  it('opens the same menu on right-click', async () => {
    api.assets.list.mockResolvedValue([asset()])
    renderWithProviders(<AssetsPage />)
    const row = (await screen.findByText('Apple Inc.')).closest('.grid') as HTMLElement

    fireEvent.contextMenu(row)

    await screen.findByRole('menu')
    expect(menuNames()).toContain(t('assets.refreshPrice'))
  })

  it('disables Edit for a holding a provider owns', async () => {
    api.assets.list.mockResolvedValue([asset({ ...MANUAL, source: 'pluggy', connection_id: 'conn-1' })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    openMenu('Old Car')

    const edit = await screen.findByRole('menuitem', { name: new RegExp(`^${t('common.edit')}`) })
    expect(edit).toHaveAttribute('data-disabled')
    // Shown as text: a disabled item gets no hover for a tooltip.
    expect(within(edit).getByText(t('assets.syncedReadOnly'))).toBeVisible()
  })

  it('renames a provider-owned holding without unlocking provider fields', async () => {
    const holding = asset({
      ...MANUAL,
      id: 'asset-cdb',
      name: 'CDB - BANCO BTG PACTUAL S.A.',
      display_name: 'Reserve',
      source: 'pluggy',
      connection_id: 'conn-1',
    })
    api.assets.list.mockResolvedValue([holding])
    api.assets.update.mockResolvedValue(MANUAL)
    const { user } = renderWithProviders(<AssetsPage />)
    await screen.findByText('Reserve')

    openMenu('Reserve')
    await user.click(await screen.findByRole('menuitem', { name: t('assets.renameHolding') }))

    const dialog = await screen.findByRole('dialog')
    const input = within(dialog).getByLabelText(t('assets.displayName'))
    await user.clear(input)
    await user.type(input, 'BTG CDB 2028')
    api.assets.list.mockResolvedValue([{ ...holding, display_name: 'BTG CDB 2028' }])
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.assets.update).toHaveBeenCalledWith(
      'asset-cdb',
      { display_name: 'BTG CDB 2028' },
    ))
    expect(await screen.findByText('BTG CDB 2028')).toBeVisible()
    expect(toast.success).toHaveBeenCalledWith(t('assets.renamed'))
  })

  it('keeps Rename available for an unlinked non-manual holding', async () => {
    api.assets.list.mockResolvedValue([asset({
      name: 'Petrobras PN',
      display_name: null,
      ticker: 'PETR4.SA',
      source: 'pluggy',
      connection_id: null,
    })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Petrobras PN')

    openMenu('PETR4.SA')

    await screen.findByRole('menu')
    expect(menuNames()).toContain(t('assets.renameHolding'))
  })

  it('edits the displayed name instead of the provider name on an unlinked holding', async () => {
    const holding = asset({
      name: 'Apple Inc.',
      display_name: 'Alpha',
      ticker: 'AAPL',
      source: 'pluggy',
      connection_id: null,
    })
    api.assets.list.mockResolvedValue([holding])
    api.assets.update.mockResolvedValue({ ...holding, display_name: 'Beta' })
    const { user } = renderWithProviders(<AssetsPage />)
    await screen.findByText('Alpha')

    openMenu('AAPL')
    await user.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    const name = within(dialog).getByLabelText(t('assets.name'))
    await user.clear(name)
    await user.type(name, 'Beta')
    api.assets.list.mockResolvedValue([{ ...holding, display_name: 'Beta' }])
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.assets.update).toHaveBeenCalledWith(
      'asset-1',
      expect.objectContaining({ display_name: 'Beta' }),
      { regenerateGrowth: undefined },
    ))
    expect(api.assets.update.mock.calls[0][1]).not.toHaveProperty('name')
    expect(api.assets.update.mock.calls[0][1]).not.toHaveProperty('valuation_method')
    expect(await screen.findByText('Beta')).toBeVisible()
  })

  it('does not create an alias when an unlinked holding is edited without renaming it', async () => {
    const holding = asset({
      name: 'Apple Inc.',
      display_name: null,
      ticker: 'AAPL',
      source: 'pluggy',
      connection_id: null,
    })
    api.assets.list.mockResolvedValue([holding])
    api.assets.update.mockResolvedValue(holding)
    const { user } = renderWithProviders(<AssetsPage />)
    await screen.findByText('Apple Inc.')

    openMenu('AAPL')
    await user.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.assets.update).toHaveBeenCalled())
    expect(api.assets.update.mock.calls[0][1]).not.toHaveProperty('display_name')
    expect(api.assets.update.mock.calls[0][1]).not.toHaveProperty('name')
  })

  it('keeps a manual edit on the provider-stored name field', async () => {
    const holding = { ...MANUAL, display_name: 'Everyday car' }
    api.assets.list.mockResolvedValue([holding])
    api.assets.update.mockResolvedValue(holding)
    const { user } = renderWithProviders(<AssetsPage />)
    await screen.findByText('Everyday car')

    openMenu('Everyday car')
    await user.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    const name = within(dialog).getByLabelText(t('assets.name'))
    expect(name).toHaveValue('Old Car')
    await user.clear(name)
    await user.type(name, 'New Car')
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.assets.update).toHaveBeenCalled())
    expect(api.assets.update.mock.calls[0][1]).toMatchObject({ name: 'New Car' })
    expect(api.assets.update.mock.calls[0][1]).not.toHaveProperty('display_name')
  })

  it('offers no price refresh for a sold holding', async () => {
    api.assets.list.mockResolvedValue([asset({ sell_date: '2026-01-10', sell_price: 210, is_sold: true })])
    // Sold holdings sit in a collapsed section until it is opened.
    localStorage.setItem('securo:assets:showSold', '1')
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Apple Inc.')

    openMenu('AAPL')

    await screen.findByRole('menu')
    expect(menuNames()).toContain(t('assets.addTransaction'))
    expect(menuNames()).not.toContain(t('assets.refreshPrice'))
  })

  it('refreshes the price from the row', async () => {
    api.assets.list.mockResolvedValue([asset()])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Apple Inc.')
    expect(screen.queryByText('$210.00')).not.toBeInTheDocument()
    api.assets.list.mockResolvedValue([asset({ last_price: 210 })])

    openMenu('AAPL')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('assets.refreshPrice') }))

    await waitFor(() => expect(api.assets.refreshPrice).toHaveBeenCalledWith('asset-1'))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(t('assets.priceRefreshed')))
    // The row shows the new quote once the list is fetched again.
    expect(await screen.findByText('$210.00')).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('keeps a refresh from the row out of another holding\'s edit dialog', async () => {
    api.assets.list.mockResolvedValue([asset(), MANUAL])
    api.assets.update.mockResolvedValue(MANUAL)
    let answer: (value: Asset) => void = () => {}
    api.assets.refreshPrice.mockReturnValue(new Promise<Asset>((resolve) => { answer = resolve }))
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    // The quote arrives while the user is already editing another holding.
    openMenu('AAPL')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('assets.refreshPrice') }))
    openMenu('Old Car')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    answer(asset({ last_price: 210 }))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(t('assets.priceRefreshed')))

    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))
    await waitFor(() => expect(api.assets.update).toHaveBeenCalled())
    expect(api.assets.update.mock.calls[0][0]).toBe('asset-manual')
  })

  it('does not send the stored valuation method when editing', async () => {
    api.assets.list.mockResolvedValue([MANUAL])
    api.assets.update.mockResolvedValue(MANUAL)
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    openMenu('Old Car')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(api.assets.update).toHaveBeenCalled())
    // An edit cannot change the method (the buttons are disabled and the
    // service drops the field), so sending the stored value back would only
    // let a row outside the accepted set fail every later save with a 422.
    expect(api.assets.update.mock.calls[0][1]).not.toHaveProperty('valuation_method')
    expect(api.assets.update.mock.calls[0][1]).toMatchObject({ name: 'Old Car' })
  })

  it('asks for confirmation before deleting', async () => {
    api.assets.list.mockResolvedValue([MANUAL])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    openMenu('Old Car')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('common.delete') }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(t('assets.confirmDelete'))).toBeVisible()
    expect(api.assets.delete).not.toHaveBeenCalled()
  })

  it('opens the wallet picker from Move to wallet', async () => {
    api.assets.list.mockResolvedValue([MANUAL])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Old Car')

    openMenu('Old Car')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('assets.moveToWallet') }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(t('assets.moveToWallet'))).toBeVisible()
  })

  it('shows no menu to a viewer', async () => {
    workspace.canWrite = false
    api.assets.list.mockResolvedValue([asset()])
    renderWithProviders(<AssetsPage />)
    const row = (await screen.findByText('Apple Inc.')).closest('.grid') as HTMLElement

    expect(screen.queryByRole('button', { name: `${t('common.more')}: AAPL` })).not.toBeInTheDocument()
    fireEvent.contextMenu(row)
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })
  it('offers a ticker link and manual buys for a bank-synced holding', async () => {
    // A Pluggy B3 position priced by its ticker: the connection still owns
    // the units, and buys typed by hand give it a cost (#2683).
    api.assets.list.mockResolvedValue([asset({ name: 'Petrobras PN', ticker: 'PETR4.SA', source: 'pluggy', connection_id: 'conn-1', has_provider_units: true })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Petrobras PN')

    openMenu('PETR4.SA')

    await screen.findByRole('menu')
    expect(menuNames()).toEqual([
      expect.stringContaining(t('common.edit')), t('assets.renameHolding'), t('assets.linkTicker'),
      t('assets.addTransaction'), t('assets.refreshPrice'), t('assets.moveToWallet'), t('common.delete'),
    ])
  })

  it('says in the trade dialog that a synced holding keeps its units', async () => {
    api.assets.list.mockResolvedValue([asset({ name: 'Petrobras PN', ticker: 'PETR4.SA', source: 'pluggy', connection_id: 'conn-1', has_provider_units: true })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Petrobras PN')

    openMenu('PETR4.SA')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('assets.addTransaction') }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(t('assets.syncedTradesSetCost'))).toBeVisible()
    expect(within(dialog).queryByRole('button', { name: t('assets.txSplit') })).toBeNull()
  })

  it.each([
    ['no units', null],
    ['only the units an import left', 5],
  ])('leaves manual buys out for a bank-synced holding with %s', async (_label, units) => {
    api.assets.list.mockResolvedValue([asset({ name: 'Petrobras PN', ticker: 'PETR4.SA', source: 'pluggy', connection_id: 'conn-1', has_provider_units: false, units })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Petrobras PN')

    openMenu('PETR4.SA')

    await screen.findByRole('menu')
    expect(menuNames()).not.toContain(t('assets.addTransaction'))
  })

  it('leaves manual buys out for a bank-synced holding whose trades come from the connection', async () => {
    api.assets.list.mockResolvedValue([asset({ name: 'Petrobras PN', ticker: 'PETR4.SA', source: 'pluggy', connection_id: 'conn-1', has_provider_units: true, has_provider_trades: true })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Petrobras PN')

    openMenu('PETR4.SA')

    await screen.findByRole('menu')
    expect(menuNames()).not.toContain(t('assets.addTransaction'))
  })

  it('offers + add buys on a bank-synced holding without a cost, with no warning badge', async () => {
    api.assets.list.mockResolvedValue([asset({
      name: 'Petrobras PN', ticker: 'PETR4.SA', source: 'pluggy', connection_id: 'conn-1', has_provider_units: true,
      average_price: null, total_invested: null, purchase_price: null, transaction_count: 0,
    })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Petrobras PN')

    expect(screen.getByRole('button', { name: `+ ${t('assets.addBuys')}` })).toBeVisible()
    expect(screen.queryByText(t('assets.noPriceBadge'))).toBeNull()
  })

  it('opens the ticker dialog from Link ticker', async () => {
    api.assets.list.mockResolvedValue([asset({ ...MANUAL, type: 'fund', name: 'Some FII', source: 'pluggy', connection_id: 'conn-1' })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Some FII')

    openMenu('Some FII')
    fireEvent.click(await screen.findByRole('menuitem', { name: t('assets.linkTicker') }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(t('assets.linkTickerTitle'))).toBeVisible()
  })

  it('offers a ticker link for an untyped synced holding that carries a symbol', async () => {
    // SimpleFIN sends the broker's symbol but no type, so it stays 'investment'.
    api.assets.list.mockResolvedValue([asset({ ...MANUAL, type: 'investment', name: 'Apple', ticker: 'AAPL', source: 'simplefin', connection_id: 'conn-1' })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('Apple')

    openMenu('AAPL')

    await screen.findByRole('menu')
    expect(menuNames()).toContain(t('assets.linkTicker'))
  })

  it('offers no ticker link for a synced holding a ticker cannot price', async () => {
    api.assets.list.mockResolvedValue([asset({ ...MANUAL, type: 'investment', name: 'CDB 110%', source: 'pluggy', connection_id: 'conn-1' })])
    renderWithProviders(<AssetsPage />)
    await screen.findByText('CDB 110%')

    openMenu('CDB 110%')

    await screen.findByRole('menu')
    expect(menuNames()).not.toContain(t('assets.linkTicker'))
  })
})
