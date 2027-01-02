import type { ReactElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { toast } from 'sonner'

import {
  AssetIncomeLinkDialog,
  AssetIncomeSection,
  AssetLinkChip,
  TransactionAssetIncomeSection,
} from '@/components/asset-income'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { assets } from '@/lib/api'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'
import type { Asset, AssetIncome, AssetIncomeLink, AssetIncomeList, Transaction, TransactionAssetLinks } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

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

function asRole(ui: ReactElement, canWrite = true): ReactElement {
  return (
    <WorkspaceContext.Provider value={{ canWrite, hasModule: () => true } as never}>{ui}</WorkspaceContext.Provider>
  )
}

const acme = {
  id: 'acme',
  name: 'Acme',
  ticker: 'ACME3',
  currency: 'BRL',
  type: 'stock',
  isin: null,
  is_archived: false,
} as unknown as Asset

const beta = { ...acme, id: 'beta', name: 'Beta', ticker: 'BETA11' } as Asset
const usd = { ...acme, id: 'usd', name: 'US Corp', ticker: 'USC', currency: 'USD' } as Asset

const credit = {
  id: 'credit',
  description: 'DIVIDENDO ACME',
  amount: 55,
  currency: 'BRL',
  type: 'credit',
  category: { id: 'cat', name: 'Dividends' },
} as unknown as Transaction

function links(over: Partial<TransactionAssetLinks> = {}): TransactionAssetLinks {
  return { transaction_id: 'credit', currency: 'BRL', amount: '55.00', unallocated: '55.00', links: [], version: 'v1', ...over }
}

const linkedAcme: AssetIncomeLink = {
  income_id: 'i1', asset_id: 'acme', asset_name: 'Acme', ticker: 'ACME3', asset_type: 'stock', isin: null,
  is_archived: false, currency: 'BRL', income_type: 'interest_on_equity', cash_amount: '40.00', cash_basis: 'net',
  converted_part: '40.00', amount: '40.00', tax_withheld: '0.00', net_amount: '40.00', ex_date: null,
}
const linkedBeta: AssetIncomeLink = {
  ...linkedAcme, income_id: 'i2', asset_id: 'beta', asset_name: 'Beta', ticker: 'BETA11', income_type: 'dividend',
  cash_amount: '15.00', converted_part: '15.00', amount: '15.00', net_amount: '15.00',
}

function openLinks(transaction: Transaction = credit, canWrite = true) {
  return renderWithProviders(asRole(<AssetIncomeLinkDialog open transaction={transaction} onClose={vi.fn()} />, canWrite))
}

describe('AssetIncomeLinkDialog', () => {
  afterEach(() => vi.resetAllMocks())

  it('keeps the credit category and saves the tax on top of the part', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const onClose = vi.fn()
    const { user } = renderWithProviders(asRole(<AssetIncomeLinkDialog open transaction={credit} onClose={onClose} />))

    expect(await screen.findByText(/Keeps its category, Dividends/)).toBeInTheDocument()
    const tax = await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))
    await user.type(tax, '6')
    expect(screen.getByText(t('assetIncome.grossLine', { gross: 'R$46.00', net: 'R$40.00' }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.left', { amount: 'R$15.00' }))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        {
          asset_id: 'acme', income_type: 'interest_on_equity', cash_amount: '40.00', tax_withheld: '6.00',
          ex_date: null, cash_basis: 'net', currency: 'BRL',
        },
      ], 'v1'),
    )
    await waitFor(() => expect(onClose).toHaveBeenCalled())
  })

  it('saves a credit that holds the payout before tax as the gross', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    await user.click(await screen.findByRole('switch', { name: t('assetIncome.grossBasis') }))
    expect(screen.getByText(t('assetIncome.grossBasisHint'))).toBeInTheDocument()
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '6')
    expect(screen.getByText(t('assetIncome.grossLine', { gross: 'R$40.00', net: 'R$34.00' }))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        expect.objectContaining({ asset_id: 'acme', cash_amount: '40.00', tax_withheld: '6.00', cash_basis: 'gross' }),
      ], 'v1'),
    )
  })

  it('refuses a tax as large as a gross credit', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [{ ...linkedAcme, cash_basis: 'gross' }] }))
    const { user } = openLinks()

    await user.type(await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '40')

    expect(screen.getByText(t('assetIncome.taxTooHigh'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('refuses parts above the credit', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    const { user } = openLinks()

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
    const { user } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.type(screen.getByPlaceholderText(t('assetIncome.searchHolding')), 'japao')
    expect(screen.queryByRole('option', { name: /ACME3/ })).not.toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: /Cofrinho Japão/ }))

    expect(screen.getByRole('combobox', { name: t('assetIncome.holding') })).toHaveTextContent('Cofrinho Japão')
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        expect.objectContaining({ asset_id: 'japao', cash_amount: '55.00' }),
      ], 'v1'),
    )
  })

  it('keeps a linked payout in the currency it was recorded in', async () => {
    vi.mocked(assets.list).mockResolvedValue([{ ...acme, currency: 'USD' } as Asset])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
    openLinks()

    expect(await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))).toBeInTheDocument()
    expect(screen.queryByLabelText(t('assetIncome.convertedPart', { currency: 'USD' }))).not.toBeInTheDocument()
  })

  it('links a credit in another currency, at the rate or at the amount the broker states', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, usd])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /USC/ }))

    // Nothing stated: the server converts, so no figure is guessed here.
    expect(screen.getByText(t('assetIncome.converted', { from: 'BRL', to: 'USD' }))).toBeInTheDocument()
    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' }))).toBeInTheDocument()
    expect(screen.queryByText(/^Gross /)).not.toBeInTheDocument()

    await user.type(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' })), '10')
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' })), '1.5')
    expect(screen.getByText(t('assetIncome.grossLine', { gross: '$11.50', net: '$10.00' }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.convertedStated', { from: 'BRL', to: 'USD' }))).toBeInTheDocument()

    await user.click(screen.getByRole('switch', { name: t('assetIncome.grossBasis') }))
    expect(screen.getByText(t('assetIncome.grossLine', { gross: '$10.00', net: '$8.50' }))).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        {
          asset_id: 'usd', income_type: 'dividend', cash_amount: '55.00', tax_withheld: '1.50', ex_date: null,
          cash_basis: 'gross', converted_part: '10.00', currency: 'USD',
        },
      ], 'v1'),
    )
  })

  it('removes a holding before saving', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '0.00', links: [linkedAcme, linkedBeta] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    // Each row has an icon button from `sm` up and a labelled one on a phone.
    const remove = await screen.findAllByRole('button', { name: t('assetIncome.removeHolding') })
    expect(remove).toHaveLength(4)
    await user.click(remove[2])

    expect(screen.queryByRole('button', { name: t('assetIncome.removeHolding') })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [
        expect.objectContaining({ asset_id: 'acme', cash_amount: '40.00' }),
      ], 'v1'),
    )
  })

  it('shows an archived holding a credit stays linked to, in the payout currency', async () => {
    const old = { ...acme, id: 'old', name: 'Old Co', ticker: 'OLD3', is_archived: true } as Asset
    vi.mocked(assets.list).mockResolvedValue([old, beta])
    const archivedLink = { ...linkedAcme, is_archived: true, currency: 'USD', converted_part: '7.50', amount: '7.50', net_amount: '7.50' }
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [archivedLink] }))
    const { user } = openLinks()

    const picker = await screen.findByRole('combobox', { name: t('assetIncome.holding') })
    expect(picker).toHaveTextContent('ACME3')
    expect(picker).toHaveTextContent(t('assetIncome.archived'))
    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' }))).toBeInTheDocument()
    // The recorded figure stays as long as the part does.
    expect(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' }))).toHaveAttribute('placeholder', '7.50')
    expect(screen.getByText(t('assetIncome.grossLine', { gross: '$7.50', net: '$7.50' }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.convertedKept', { to: 'USD' }))).toBeInTheDocument()

    // Current holdings first, then the archived ones, marked.
    await user.click(picker)
    const names = screen.getAllByRole('option').map((o) => o.textContent ?? '')
    expect(names[0]).toMatch(/BETA11/)
    expect(names.slice(1).every((n) => n.includes(t('assetIncome.archived')))).toBe(true)
    expect(assets.list).toHaveBeenCalledWith(true)
  })

  it('shows an alert, and nothing to save, when the links cannot be read', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockRejectedValue(new Error('boom'))
    openLinks()

    expect(await screen.findByRole('alert')).toHaveTextContent(t('assetIncome.linksLoadFailed'))
    expect(screen.queryByRole('button', { name: t('common.save') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('assetIncome.addHolding') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('assetIncome.unlink') })).not.toBeInTheDocument()
    expect(screen.queryByText(/not linked/)).not.toBeInTheDocument()
  })

  it('lets a viewer read the links and change nothing', async () => {
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    openLinks(credit, false)

    expect(await screen.findByText('ACME3')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('common.save') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('assetIncome.unlink') })).not.toBeInTheDocument()
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument()
    expect(assets.list).not.toHaveBeenCalled()
  })

  it('reads the links again on every opening instead of a cached copy', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { retry: false, staleTime: Infinity, gcTime: Infinity } })
    // What the cache held before the payout was edited on the holding.
    queryClient.setQueryData(['asset-income-links', 'credit'], links({ links: [linkedAcme] }))
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [{ ...linkedAcme, cash_amount: '30.00' }] }))
    const onClose = vi.fn()
    const view = renderWithProviders(asRole(<AssetIncomeLinkDialog open transaction={credit} onClose={onClose} />), { queryClient })

    expect(screen.getByTestId('asset-income-links-loading')).toBeInTheDocument()
    expect(await screen.findByLabelText(t('assetIncome.part', { currency: 'BRL' }))).toHaveValue('30.00')

    // Typed and then closed: the next opening starts from the server again.
    await view.user.clear(screen.getByLabelText(t('assetIncome.part', { currency: 'BRL' })))
    await view.user.type(screen.getByLabelText(t('assetIncome.part', { currency: 'BRL' })), '12')
    view.rerender(asRole(<AssetIncomeLinkDialog open={false} transaction={null} onClose={onClose} />))
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [{ ...linkedAcme, cash_amount: '25.00' }] }))
    view.rerender(asRole(<AssetIncomeLinkDialog open transaction={credit} onClose={onClose} />))

    await waitFor(() =>
      expect(screen.getByLabelText(t('assetIncome.part', { currency: 'BRL' }))).toHaveValue('25.00'),
    )
  })

  it('keeps what the user typed when the links are read again in the background', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
    const { user, queryClient } = renderWithProviders(asRole(<AssetIncomeLinkDialog open transaction={credit} onClose={vi.fn()} />))

    const tax = await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))
    await user.type(tax, '6')
    // A window focus or another mutation on the page refetches the links; the
    // second read fails, which must not hide the form either.
    vi.mocked(assets.incomeLinks).mockRejectedValue(new Error('offline'))
    await queryClient.invalidateQueries({ queryKey: ['asset-income-links'] })
    await waitFor(() => expect(assets.incomeLinks).toHaveBeenCalledTimes(2))

    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))).toHaveValue('6')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('shows the server refusal in the user language', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, usd])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    vi.mocked(assets.replaceIncomeLinks).mockRejectedValue({
      response: {
        data: {
          detail: {
            code: 'asset_income_no_rate', message: 'No exchange rate', from: 'BRL', to: 'USD', date: '2026-03-10',
          },
        },
      },
    })
    const { user } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /USC/ }))
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        t('assetIncome.errors.noRate', { from: 'BRL', to: 'USD', date: '2026-03-10' }),
      ),
    )
  })

  it('shows the current links when they changed since the form opened', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks)
      .mockResolvedValueOnce(links())
      .mockResolvedValue(links({ links: [linkedAcme], unallocated: '15.00', version: 'v2' }))
    vi.mocked(assets.replaceIncomeLinks).mockRejectedValue({
      isAxiosError: true,
      response: {
        status: 409,
        data: { detail: { code: 'asset_income_links_changed', message: 'These links changed' } },
      },
    })
    const { user } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /Acme/ }))
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('assetIncome.errors.linksChanged')))
    // The form now holds what was saved meanwhile, and saves on its version.
    expect(await screen.findByText(t('assetIncome.left', { amount: 'R$15.00' }))).toBeInTheDocument()
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links({ version: 'v3' }))
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenLastCalledWith(
        'credit', [expect.objectContaining({ asset_id: 'acme', cash_amount: '40.00' })], 'v2',
      ),
    )
  })

  it('keeps the figures in the currency the tax was typed in when a refresh brings another', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, usd])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user, queryClient } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /USC/ }))
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' })), '2')
    // A sync moved the holding to EUR while the form was open.
    vi.mocked(assets.list).mockResolvedValue([acme, { ...usd, currency: 'EUR' } as Asset])
    const listed = vi.mocked(assets.list).mock.calls.length
    await queryClient.invalidateQueries({ queryKey: ['assets', 'archived'] })
    await waitFor(() => expect(vi.mocked(assets.list).mock.calls.length).toBeGreaterThan(listed))
    // Both figures stay labelled in the currency the first was typed in.
    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' }))).toHaveValue('2')
    expect(screen.queryByLabelText(t('assetIncome.taxIn', { currency: 'EUR' }))).not.toBeInTheDocument()
    await user.type(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' })), '10')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith(
        'credit',
        [expect.objectContaining({ asset_id: 'usd', tax_withheld: '2.00', converted_part: '10.00', currency: 'USD' })],
        'v1',
      ),
    )
  })

  it('starts the figures over on a holding in another currency than they were typed in', async () => {
    const eur = { ...acme, id: 'eur', name: 'EU Corp', ticker: 'EUC', currency: 'EUR' } as Asset
    vi.mocked(assets.list).mockResolvedValue([acme, usd, eur])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    const { user, queryClient } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /USC/ }))
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' })), '2')
    // A sync moved the holding to EUR while the form was open.
    vi.mocked(assets.list).mockResolvedValue([acme, { ...usd, currency: 'EUR' } as Asset, eur])
    const listed = vi.mocked(assets.list).mock.calls.length
    await queryClient.invalidateQueries({ queryKey: ['assets', 'archived'] })
    await waitFor(() => expect(vi.mocked(assets.list).mock.calls.length).toBeGreaterThan(listed))
    // The tax was typed in USD, so a EUR holding does not take it.
    await user.click(screen.getByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /EUC/ }))

    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'EUR' }))).toHaveValue('')
  })

  it('stops adding holdings at the most one save takes', async () => {
    const many = Array.from({ length: 50 }, (_, i) => ({ ...acme, id: `h${i}`, name: `Holding ${i}`, ticker: `H${i}` }) as Asset)
    vi.mocked(assets.list).mockResolvedValue(many)
    vi.mocked(assets.incomeLinks).mockResolvedValue(
      links({
        amount: '50.00', unallocated: '0.00',
        links: many.map((h, i) => ({
          ...linkedAcme, income_id: `i${i}`, asset_id: h.id, asset_name: h.name, ticker: h.ticker,
          cash_amount: '1.00', converted_part: '1.00', amount: '1.00', net_amount: '1.00',
        })),
      }),
    )
    openLinks()

    expect(await screen.findByRole('button', { name: t('assetIncome.addHolding') })).toBeDisabled()
    expect(screen.getByText(t('assetIncome.maxHoldings', { max: 50 }))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled()
  })

  it('keeps saved amounts hidden in privacy mode until the user shows them', async () => {
    localStorage.setItem('privacyMode', 'true')
    try {
      vi.mocked(assets.list).mockResolvedValue([acme, beta])
      vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
      const { user } = openLinks()

      const show = await screen.findByRole('button', { name: t('privacy.show') })
      expect(screen.queryByText(/55\.00/)).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: t('common.save') })).not.toBeInTheDocument()

      await user.click(show)
      expect(await screen.findByLabelText(t('assetIncome.part', { currency: 'BRL' }))).toHaveValue('40.00')
      expect(screen.getByRole('button', { name: t('common.save') })).toBeInTheDocument()
    } finally {
      localStorage.removeItem('privacyMode')
    }
  })

  it('unlinks every holding at once', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    await user.click(await screen.findByRole('button', { name: t('assetIncome.unlink') }))

    await waitFor(() => expect(assets.replaceIncomeLinks).toHaveBeenCalledWith('credit', [], 'v1'))
  })

  it('takes the amount and currency from the links read, not from the list row', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    // The list row is from before the credit was edited to 60.00 USD.
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ amount: '60.00', unallocated: '60.00', currency: 'USD' }))
    openLinks()

    const part = await screen.findByLabelText(t('assetIncome.part', { currency: 'USD' }))
    expect(part).toHaveValue('60.00')
    expect(screen.getByText(/DIVIDENDO ACME · \$60\.00/)).toBeInTheDocument()
    expect(screen.queryByLabelText(t('assetIncome.part', { currency: 'BRL' }))).not.toBeInTheDocument()
  })

  it('checks the parts in the cents it saves', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ amount: '0.01', unallocated: '0.01' }))
    const { user } = openLinks({ ...credit, amount: 0.01 } as Transaction)

    const part = await screen.findByLabelText(t('assetIncome.part', { currency: 'BRL' }))
    await user.clear(part)
    await user.type(part, '0.005')
    await user.click(screen.getByRole('button', { name: t('assetIncome.addHolding') }))
    const parts = screen.getAllByLabelText(t('assetIncome.part', { currency: 'BRL' }))
    await user.type(parts[1], '0.005')
    const pickers = screen.getAllByRole('combobox', { name: t('assetIncome.holding') })
    await user.click(pickers[0])
    await user.click(screen.getByRole('option', { name: /ACME3/ }))
    await user.click(pickers[1])
    await user.click(screen.getByRole('option', { name: /BETA11/ }))

    // Each part is saved as 0.01: together they are more than the credit.
    expect(screen.getByText(t('assetIncome.overBy', { amount: 'R$0.01' }))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('refuses a tax that rounds up to the gross', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(
      links({ links: [{ ...linkedAcme, cash_basis: 'gross', cash_amount: '1.00', converted_part: '1.00', amount: '1.00', net_amount: '1.00' }] }),
    )
    const { user } = openLinks()

    await user.type(await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '0.999')

    expect(screen.getByText(t('assetIncome.taxTooHigh'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('starts the tax and the stated amount over when the holding pays in another currency', async () => {
    const usd2 = { ...usd, id: 'usd2', name: 'Other US', ticker: 'OUS' } as Asset
    vi.mocked(assets.list).mockResolvedValue([acme, usd, usd2])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    const picker = await screen.findByRole('combobox', { name: t('assetIncome.holding') })
    await user.click(picker)
    await user.click(screen.getByRole('option', { name: /USC/ }))
    await user.type(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' })), '10')
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' })), '1.5')

    // Another holding paid in dollars keeps them.
    await user.click(picker)
    await user.click(screen.getByRole('option', { name: /OUS/ }))
    expect(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' }))).toHaveValue('10')
    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' }))).toHaveValue('1.5')

    // One paid in reais does not; the part, in the credit's currency, stays.
    await user.click(picker)
    await user.click(screen.getByRole('option', { name: /ACME3/ }))
    expect(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))).toHaveValue('')
    expect(screen.getByLabelText(t('assetIncome.part', { currency: 'BRL' }))).toHaveValue('55.00')

    await user.click(picker)
    await user.click(screen.getByRole('option', { name: /USC/ }))
    expect(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' }))).toHaveValue('')
  })

  it('says when the holdings cannot be read and reads them again, keeping the rows', async () => {
    vi.mocked(assets.list).mockRejectedValue(new Error('offline'))
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    expect(await screen.findByRole('alert')).toHaveTextContent(t('assetIncome.holdingsLoadFailed'))
    const part = screen.getByLabelText(t('assetIncome.part', { currency: 'BRL' }))
    await user.clear(part)
    await user.type(part, '30')
    await user.click(screen.getByRole('combobox', { name: t('assetIncome.holding') }))
    // The picker says so too, instead of "No results".
    expect(screen.getAllByText(t('assetIncome.holdingsLoadFailed'))).toHaveLength(2)
    expect(screen.queryByText(t('common.noResults'))).not.toBeInTheDocument()
    await user.keyboard('{Escape}')

    vi.mocked(assets.list).mockResolvedValue([acme, beta])
    await user.click(screen.getByRole('button', { name: t('common.retry') }))

    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
    expect(screen.getByLabelText(t('assetIncome.part', { currency: 'BRL' }))).toHaveValue('30')
    await user.click(screen.getByRole('combobox', { name: t('assetIncome.holding') }))
    expect(screen.getByRole('option', { name: /BETA11/ })).toBeInTheDocument()
  })

  it('does not close a newer opening when an earlier save returns late', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    let finish: (value: TransactionAssetLinks) => void = () => {}
    vi.mocked(assets.replaceIncomeLinks).mockReturnValue(new Promise((resolve) => { finish = resolve }))
    const onClose = vi.fn()
    const view = renderWithProviders(asRole(<AssetIncomeLinkDialog open transaction={credit} onClose={onClose} />))

    await view.user.click(await screen.findByRole('button', { name: t('common.save') }))
    await waitFor(() => expect(assets.replaceIncomeLinks).toHaveBeenCalled())
    // Dismissed while saving, then opened again.
    view.rerender(asRole(<AssetIncomeLinkDialog open={false} transaction={null} onClose={onClose} />))
    view.rerender(asRole(<AssetIncomeLinkDialog open transaction={credit} onClose={onClose} />))
    await screen.findByLabelText(t('assetIncome.part', { currency: 'BRL' }))

    finish(links())
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(t('assetIncome.linkSaved')))
    expect(onClose).not.toHaveBeenCalled()
  })

  it('offers every payout type', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    const { user } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.type') }))
    const types = screen.getAllByRole('option').map((o) => o.textContent)
    expect(types).toEqual(
      ['dividend', 'interest_on_equity', 'interest', 'distribution', 'return_of_capital', 'other'].map((k) =>
        t(`assetIncome.types.${k}`),
      ),
    )
  })
})

describe('AssetIncomeSection', () => {
  afterEach(() => vi.resetAllMocks())

  const payout: AssetIncome = {
    id: 'p1', asset_id: 'acme', income_type: 'dividend', amount: '100.00', tax_withheld: '15.00',
    net_amount: '85.00', currency: 'BRL', date: '2026-03-10', ex_date: null, notes: null,
    cash_transaction_id: null, cash_amount: null, cash_currency: null, cash_description: null,
    cash_basis: 'net', is_received: true,
  }
  const linkedPayout: AssetIncome = {
    ...payout, id: 'p2', cash_transaction_id: 'credit', cash_amount: '85.00', cash_currency: 'BRL',
    cash_description: 'DIVIDENDO ACME',
  }

  function list(items: AssetIncome[], over: Partial<AssetIncomeList> = {}): AssetIncomeList {
    return { asset_id: 'acme', currency: 'BRL', received_gross: '100.00', received_net: '85.00', items, ...over }
  }

  it('shows what the holding received and adds a payout', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([payout]))
    vi.mocked(assets.createIncome).mockResolvedValue(payout)
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    expect(await screen.findByText(t('assetIncome.received', { net: 'R$85.00', gross: 'R$100.00' }))).toBeInTheDocument()
    expect(await screen.findByText(t('assetIncome.types.dividend'))).toBeInTheDocument()
    expect(screen.getByText(/tax R\$15.00/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('assetIncome.add') }))
    await user.type(screen.getByLabelText(t('assetIncome.grossIn', { currency: 'BRL' })), '20')
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '3')
    expect(screen.getByText('R$17.00')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(assets.createIncome).toHaveBeenCalledWith('acme', expect.objectContaining({
        income_type: 'dividend', amount: '20.00', tax_withheld: '3.00', ex_date: null, currency: 'BRL',
      })),
    )
  })

  it('marks a payout whose credit has not been received yet', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(
      list([{ ...linkedPayout, is_received: false }], { received_gross: null, received_net: null }),
    )
    renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    expect(await screen.findByText(t('assetIncome.notReceived'))).toBeInTheDocument()
    expect(screen.queryByText(/^Received /)).not.toBeInTheDocument()
  })

  it('edits the tax of a linked payout without sending its amount or date', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([linkedPayout]))
    vi.mocked(assets.updateIncome).mockResolvedValue(linkedPayout)
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    await user.click(await screen.findByRole('button', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    const tax = within(dialog).getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))
    await user.clear(tax)
    await user.type(tax, '20')
    // The credit holds the net: the gross follows the tax.
    expect(dialog).toHaveTextContent('R$105.00')
    expect(dialog).toHaveTextContent('R$85.00')
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(assets.updateIncome).toHaveBeenCalled())
    const sent = vi.mocked(assets.updateIncome).mock.calls[0][1]
    expect(sent).toEqual(expect.objectContaining({ tax_withheld: '20.00' }))
    expect(sent).not.toHaveProperty('amount')
    expect(sent).not.toHaveProperty('date')
  })

  it('keeps the gross of a payout whose credit holds it before tax', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([{ ...linkedPayout, cash_basis: 'gross' }]))
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    await user.click(await screen.findByRole('button', { name: t('common.edit') }))
    const dialog = await screen.findByRole('dialog')
    const tax = within(dialog).getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))
    await user.clear(tax)
    await user.type(tax, '20')

    expect(dialog).toHaveTextContent('R$100.00')
    expect(dialog).toHaveTextContent('R$80.00')
  })

  it('edits a payout in the currency it was recorded in', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([payout]))
    const { user } = renderWithProviders(
      <AssetIncomeSection asset={{ ...acme, currency: 'USD' } as Asset} canWrite mask={(v) => v} />,
    )

    await user.click(await screen.findByRole('button', { name: t('common.edit') }))

    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent('R$85.00')
    expect(within(dialog).getByLabelText(t('assetIncome.grossIn', { currency: 'BRL' }))).toBeInTheDocument()
  })

  it('starts every opening from the payout, not from what was typed before', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([payout]))
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    await user.click(await screen.findByRole('button', { name: t('common.edit') }))
    await user.type(within(await screen.findByRole('dialog')).getByLabelText(t('assetIncome.notes')), 'draft')
    await user.click(screen.getByRole('button', { name: t('common.cancel') }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await user.click(screen.getByRole('button', { name: t('common.edit') }))
    expect(within(await screen.findByRole('dialog')).getByLabelText(t('assetIncome.notes'))).toHaveValue('')
  })

  it('says when the payouts cannot be read, to an editor and a viewer, and reads them again', async () => {
    vi.mocked(assets.incomes).mockRejectedValue(new Error('offline'))
    const viewer = renderWithProviders(<AssetIncomeSection asset={acme} canWrite={false} mask={(v) => v} />)
    expect(await screen.findByRole('alert')).toHaveTextContent(t('assetIncome.incomeLoadFailed'))
    viewer.unmount()

    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)
    expect(await screen.findByRole('alert')).toHaveTextContent(t('assetIncome.incomeLoadFailed'))
    expect(screen.queryByText(t('assetIncome.none'))).not.toBeInTheDocument()

    vi.mocked(assets.incomes).mockResolvedValue(list([payout]))
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    expect(await screen.findByText(t('assetIncome.types.dividend'))).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('refuses a tax that rounds up to the gross', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([]))
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    await user.click(await screen.findByRole('button', { name: t('assetIncome.add') }))
    await user.type(screen.getByLabelText(t('assetIncome.grossIn', { currency: 'BRL' })), '1.00')
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '0.999')

    expect(screen.getByText(t('assetIncome.taxTooHigh'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('does not close a newer opening when an earlier save returns late', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([payout]))
    let finish: (value: AssetIncome) => void = () => {}
    vi.mocked(assets.updateIncome).mockReturnValue(new Promise((resolve) => { finish = resolve }))
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    await user.click(await screen.findByRole('button', { name: t('common.edit') }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('common.save') }))
    await waitFor(() => expect(assets.updateIncome).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('common.cancel') }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: t('assetIncome.add') }))
    expect(await screen.findByRole('dialog')).toHaveTextContent(t('assetIncome.addTitle'))

    finish(payout)
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith(t('assetIncome.saved')))
    expect(screen.getByRole('dialog')).toHaveTextContent(t('assetIncome.addTitle'))
  })

  it('shows the yield on cost, hidden in privacy mode like other figures', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([payout]))
    const { rerender } = renderWithProviders(
      <AssetIncomeSection asset={{ ...acme, yield_on_cost: 5.25 }} canWrite mask={(v) => v} />,
    )
    expect(await screen.findByText(t('assetIncome.yieldOnCost', { value: '5.25%' }))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('assetIncome.yieldOnCostHelp') })).toBeInTheDocument()

    rerender(<AssetIncomeSection asset={{ ...acme, yield_on_cost: 5.25 }} canWrite mask={() => '••••'} />)
    expect(screen.getByText(t('assetIncome.yieldOnCost', { value: '••••' }))).toBeInTheDocument()

    rerender(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)
    expect(screen.queryByRole('button', { name: t('assetIncome.yieldOnCostHelp') })).not.toBeInTheDocument()
  })

  it('stays out of the way of a viewer when there is nothing to show', async () => {
    vi.mocked(assets.incomes).mockResolvedValue(list([], { received_gross: null, received_net: null }))
    renderWithProviders(<AssetIncomeSection asset={beta} canWrite={false} mask={(v) => v} />)
    await waitFor(() => expect(assets.incomes).toHaveBeenCalled())
    await waitFor(() => expect(screen.queryByTestId('asset-income-section')).not.toBeInTheDocument())
  })
})

describe('TransactionAssetIncomeSection', () => {
  afterEach(() => vi.resetAllMocks())

  it('shows a viewer the links and no way to change them', async () => {
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    renderWithProviders(asRole(<TransactionAssetIncomeSection transaction={credit} />, false))

    expect(await screen.findByText('Interest on equity · ACME3')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('assetIncome.editLink') })).not.toBeInTheDocument()
  })

  it('offers an editor to link the credit', async () => {
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    const { user } = renderWithProviders(asRole(<TransactionAssetIncomeSection transaction={credit} />))

    await user.click(await screen.findByRole('button', { name: t('assetIncome.linkAction') }))
    expect(await screen.findByRole('dialog')).toHaveTextContent(t('assetIncome.linkTitle'))
  })
})

describe('AssetLinkChip', () => {
  const link = {
    asset_id: 'acme', asset_name: 'Acme', ticker: 'ACME3', asset_type: 'stock', isin: null, income_type: 'dividend' as const,
  }

  it('names the holding for one link and counts several', () => {
    const one = renderWithProviders(<AssetLinkChip links={[link]} />)
    expect(screen.getByText('Dividend · ACME3')).toBeInTheDocument()
    one.unmount()

    renderWithProviders(
      <AssetLinkChip links={[link, { ...link, asset_id: 'beta', asset_name: 'Beta', ticker: null }]} />,
    )
    expect(screen.getByText('Income · 2 holdings')).toBeInTheDocument()
    expect(t('assetIncome.chipMany', { count: 1 })).toBe('Income · 1 holding')
  })

  it('names a fund the way the holdings list does', () => {
    renderWithProviders(
      <AssetLinkChip
        links={[{ ...link, asset_name: 'Global Equity Fund', ticker: '0P0001XF40.F', asset_type: 'fund', isin: 'LU0000000001' }]}
      />,
    )
    expect(screen.getByText('Dividend · Global Equity Fund')).toBeInTheDocument()
  })
})

describe('a tax typed as a rate', () => {
  afterEach(() => vi.resetAllMocks())

  const taxField = () => screen.getByLabelText(t('assetIncome.taxIn', { currency: 'BRL' }))

  it('works out the tax on a net part and saves the amount', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ unallocated: '15.00', links: [linkedAcme] }))
    vi.mocked(assets.replaceIncomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    await user.type(await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '15%')

    // 40 ÷ 0.85 = 47.0588: the gross is 47.06, the tax 7.06.
    expect(screen.getByText(t('assetIncome.rateWorksOut', { rate: '15%', tax: '7.06' }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.grossLine', { gross: 'R$47.06', net: 'R$40.00' }))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.replaceIncomeLinks).toHaveBeenCalledWith(
        'credit',
        [expect.objectContaining({ asset_id: 'acme', tax_withheld: '7.06', cash_basis: 'net' })],
        'v1',
      ),
    )
  })

  it('takes the rate of the gross when the credit holds the payout before tax', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    const { user } = openLinks()

    await user.click(await screen.findByRole('switch', { name: t('assetIncome.grossBasis') }))
    await user.type(taxField(), '15%')

    expect(screen.getByText(t('assetIncome.rateWorksOut', { rate: '15%', tax: '6.00' }))).toBeInTheDocument()
    expect(screen.getByText(t('assetIncome.grossLine', { gross: 'R$40.00', net: 'R$34.00' }))).toBeInTheDocument()
  })

  it('refuses a rate outside 0% and 100%', async () => {
    vi.mocked(assets.list).mockResolvedValue([acme])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links({ links: [linkedAcme] }))
    const { user } = openLinks()

    await user.type(await screen.findByLabelText(t('assetIncome.taxIn', { currency: 'BRL' })), '100%')

    expect(screen.getByText(t('common.invalidAmount', { example: '1234.56' }))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('asks for the amount in the holding currency before working out a rate', async () => {
    vi.mocked(assets.list).mockResolvedValue([usd])
    vi.mocked(assets.incomeLinks).mockResolvedValue(links())
    const { user } = openLinks()

    await user.click(await screen.findByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(screen.getByRole('option', { name: /USC/ }))
    await user.type(screen.getByLabelText(t('assetIncome.taxIn', { currency: 'USD' })), '15%')

    expect(screen.getByText(t('assetIncome.rateNeedsAmount'))).toBeInTheDocument()
    await user.type(screen.getByLabelText(t('assetIncome.convertedPart', { currency: 'USD' })), '10')
    expect(screen.getByText(t('assetIncome.rateWorksOut', { rate: '15%', tax: '1.76' }))).toBeInTheDocument()
  })

  it('works out the tax on the gross of a payout entered on the holding', async () => {
    vi.mocked(assets.incomes).mockResolvedValue({
      asset_id: 'acme', currency: 'BRL', received_gross: null, received_net: null, items: [],
    })
    vi.mocked(assets.createIncome).mockResolvedValue({} as AssetIncome)
    const { user } = renderWithProviders(<AssetIncomeSection asset={acme} canWrite mask={(v) => v} />)

    await user.click(await screen.findByRole('button', { name: t('assetIncome.add') }))
    await user.type(screen.getByLabelText(t('assetIncome.grossIn', { currency: 'BRL' })), '20')
    await user.type(taxField(), '15%')

    expect(screen.getByText(t('assetIncome.rateWorksOut', { rate: '15%', tax: '3.00' }))).toBeInTheDocument()
    expect(screen.getByText('R$17.00')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() =>
      expect(assets.createIncome).toHaveBeenCalledWith('acme', expect.objectContaining({
        amount: '20.00', tax_withheld: '3.00',
      })),
    )
  })
})
