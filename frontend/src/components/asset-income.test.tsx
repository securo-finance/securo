import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { AssetIncomeLinkDialog, AssetIncomeSection, AssetLinkChip } from '@/components/asset-income'
import { assets } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset, AssetIncome, Transaction, TransactionAssetLinks } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

vi.mock('@/lib/api', () => ({
  assets: {
    list: vi.fn(),
    incomes: vi.fn(),
    createIncome: vi.fn(),
    updateIncome: vi.fn(),
    deleteIncome: vi.fn(),
    incomeLinks: vi.fn(),
    replaceIncomeLinks: vi.fn(),
  },
}))

const acme = {
  id: 'acme',
  name: 'Acme',
  ticker: 'ACME3',
  currency: 'BRL',
  is_archived: false,
  income_gross: '100.00',
  income_net: '85.00',
} as unknown as Asset

const beta = { ...acme, id: 'beta', name: 'Beta', ticker: 'BETA11', income_gross: null, income_net: null } as Asset

const credit = {
  id: 'credit',
  description: 'DIVIDENDO ACME',
  amount: 55,
  currency: 'BRL',
  type: 'credit',
  category: { id: 'cat', name: 'Dividends' },
} as unknown as Transaction

function links(over: Partial<TransactionAssetLinks> = {}): TransactionAssetLinks {
  return { transaction_id: 'credit', currency: 'BRL', amount: '55.00', unallocated: '55.00', links: [], ...over }
}

const linkedAcme = {
  income_id: 'i1', asset_id: 'acme', asset_name: 'Acme', ticker: 'ACME3', asset_currency: 'BRL',
  income_type: 'interest_on_equity' as const, cash_amount: '40.00', amount: '40.00', tax_withheld: '0.00',
  net_amount: '40.00', ex_date: null,
}

describe('AssetIncomeLinkDialog', () => {
  afterEach(() => vi.resetAllMocks())

  it('keeps the credit category and saves the tax on top of the part', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const onClose = vi.fn()
    const { user } = renderWithProviders(<AssetIncomeLinkDialog open transaction={credit} onClose={onClose} />)

    expect(await screen.findByText(/Keeps its category, Dividends/)).toBeInTheDocument()
    const tax = await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))
    await user.type(tax, '6')
    expect(screen.getByText(t('assetIncome.grossLine', { gross: 'R$46.00', net: 'R$40.00' }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.left', { amount: 'R$15.00' }))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        { asset_id: 'acme', income_type: 'interest_on_equity', cash_amount: '40.00', tax_withheld: '6.00', ex_date: null },
      ]),
    )
    await waitFor(() => expect(onClose).toHaveBeenCalled())
  })

  it('refuses parts above the credit', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    const { user } = renderWithProviders(<AssetIncomeLinkDialog open transaction={credit} onClose={vi.fn()} />)

    const part = await screen.findByLabelText(t('assetIncome.part', { currency: 'BRL' }))
    await user.clear(part)
    await user.type(part, '60')

    expect(screen.getByText(t('assetIncome.overBy', { amount: 'R$5.00' }))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('finds a holding by part of its name, ignoring accents', async () => {
    const japao = { ...acme, id: 'japao', name: 'Cofrinho Japão', ticker: null } as unknown as Asset
    vi.mocked(assets.list).mockResolvedValue([acme, beta, japao])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = renderWithProviders(<AssetIncomeLinkDialog open transaction={credit} onClose={vi.fn()} />)

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.type(screen.getByPlaceholderText(t('assetIncome.searchHolding')), 'japao')
    expect(screen.queryByRole('option', { name: /ACME3/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: /Cofrinho Japão/ }))

    expect(screen.getByRole('combobox', { name: t('assetIncome.holding') })).toHaveTextContent('Cofrinho Japão')
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        expect.objectContaining({ asset_id: 'japao', cash_amount: '55.00' }),
      ]),
    )
  })

  it('keeps a linked payout in the currency it was recorded in', async () => {
    vi.mocked(assets.list).mockResolvedValue([{ ...acme, currency: 'USD' } as Asset])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
    renderWithProviders(<AssetIncomeLinkDialog open transaction={credit} onClose={vi.fn()} />)

    expect(await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))).toBeInTheDocument()
    expect(screen.queryByText(t('assetIncome.converted', { from: 'BRL', to: 'USD' }))).not.toBeInTheDocument()
  })

  it('unlinks every holding at once', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = renderWithProviders(<AssetIncomeLinkDialog open transaction={credit} onClose={vi.fn()} />)

    await user.click(await screen.findByRole('button', { name: t('assetIncome.unlink') }))

    await waitFor(() => expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', []))
  })
})

describe('AssetIncomeSection', () => {
  afterEach(() => vi.resetAllMocks())

  const payout: AssetIncome = {
    id: 'p1', asset_id: 'acme', income_type: 'dividend', amount: '100.00', tax_withheld: '15.00',
    net_amount: '85.00', currency: 'BRL', date: '2026-03-10', ex_date: null, notes: null,
    cash_transaction_id: null, cash_amount: null, cash_currency: null, cash_description: null,
  }

  it('shows what the holding received and adds a payout', async () => {
    vi.mocked(assets.incomes).mockResolvedValue([payout])
    vi.mocked(assets.createIncome).mockResolvedValue(payout)
    const { user } = renderWithProviders(
      <AssetIncomeSection asset={acme} canWrite mask={(v) => v} onChanged={vi.fn()} />,
    )

    expect(await screen.findByText(t('assetIncome.received', { net: 'R$85.00', gross: 'R$100.00' }))).toBeInTheDocument()
    expect(await screen.findByText(t('assetIncome.types.dividend'))).toBeInTheDocument()
    expect(screen.getByText(/tax R\$15.00/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('assetIncome.add') }))
    await user.type(screen.getByLabelText(t('assetIncome.gross')), '20')
    await user.type(screen.getByLabelText(t('assetIncome.taxWithheld')), '3')
    expect(screen.getByText('R$17.00')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(assets.createIncome).toHaveBeenCalledWith('acme', expect.objectContaining({
        income_type: 'dividend', amount: '20.00', tax_withheld: '3.00', ex_date: null,
      })),
    )
  })

  it('edits a payout in the currency it was recorded in', async () => {
    vi.mocked(assets.incomes).mockResolvedValue([payout])
    const { user } = renderWithProviders(
      <AssetIncomeSection asset={{ ...acme, currency: 'USD' } as Asset} canWrite mask={(v) => v} onChanged={vi.fn()} />,
    )

    await user.click(await screen.findByRole('button', { name: t('common.edit') }))

    expect(await screen.findByRole('dialog')).toHaveTextContent('R$85.00')
  })

  it('stays out of the way of a viewer when there is nothing to show', async () => {
    vi.mocked(assets.incomes).mockResolvedValue([])
    renderWithProviders(<AssetIncomeSection asset={beta} canWrite={false} mask={(v) => v} onChanged={vi.fn()} />)
    await waitFor(() => expect(assets.incomes).toHaveBeenCalled())
    await waitFor(() => expect(screen.queryByTestId('asset-income-section')).not.toBeInTheDocument())
  })
})

describe('AssetLinkChip', () => {
  it('names the holding for one link and counts several', () => {
    const one = renderWithProviders(
      <AssetLinkChip links={[{ asset_id: 'acme', asset_name: 'Acme', ticker: 'ACME3', income_type: 'dividend' }]} />,
    )
    expect(screen.getByText('Dividend · ACME3')).toBeInTheDocument()
    one.unmount()

    renderWithProviders(
      <AssetLinkChip
        links={[
          { asset_id: 'acme', asset_name: 'Acme', ticker: 'ACME3', income_type: 'dividend' },
          { asset_id: 'beta', asset_name: 'Beta', ticker: null, income_type: 'dividend' },
        ]}
      />,
    )
    expect(screen.getByText(t('assetIncome.chipMany', { n: 2 }))).toBeInTheDocument()
  })
})
