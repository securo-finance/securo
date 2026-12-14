import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import { CardRecurringSection } from '@/components/card-recurring-section'
import { renderWithProviders, t } from '@/test/utils'
import type { CardRecurringItem, CardRecurringResponse } from '@/types'

const api = vi.hoisted(() => ({ recurring: { cardDetected: vi.fn() } }))
vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US' }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '••••' }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ current: { id: 'ws-1' } }),
}))

const item = (over: Partial<CardRecurringItem>): CardRecurringItem => ({
  key: 'netflix:44.90', brand: 'netflix', kind: 'subscription',
  merchant_names: ['NETFLIX.COM'], account_id: 'card', occurrence_count: 12,
  months_with_charges: 12, first_seen_date: '2025-12-17', last_seen_date: '2026-11-17',
  last_amount: '44.90', monthly_cost: '44.90', annual_cost: '538.80', amount_varies: false,
  currency: 'BRL', is_active: true, ...over,
})

const response = (items: CardRecurringItem[]): CardRecurringResponse => ({
  workspace_id: 'ws-1', currency: 'BRL', items,
  active_subscriptions_monthly: '0', active_subscriptions_annual: '0', habits_annual: '0',
  installment_rows_left_out: 7, unconverted_currencies: ['USD'],
})

describe('CardRecurringSection', () => {
  beforeEach(() => {
    localStorage.clear()
    api.recurring.cardDetected.mockResolvedValue(response([
      item({}),
      item({ key: 'shop:88.99', brand: 'shop', merchant_names: ['PET SHOP'], monthly_cost: '88.99', last_amount: '88.99' }),
      item({ key: 'uber:habit', brand: 'uber', kind: 'habit', merchant_names: ['DL*UberRides'], annual_cost: '4435.20' }),
    ]))
  })

  it('lists subscriptions and habits with what was left out', async () => {
    renderWithProviders(<CardRecurringSection />)

    expect(await screen.findByText('NETFLIX.COM')).toBeInTheDocument()
    expect(screen.getByText('DL*UberRides')).toBeInTheDocument()
    expect(screen.getByText(t('cardRecurring.unconverted', { currencies: 'USD' }))).toBeInTheDocument()
    expect(screen.getByText(t('cardRecurring.installmentsLeftOut', { count: 7 }))).toBeInTheDocument()
  })

  it('says a bill that varies is an average, with its last charge visible on touch too', async () => {
    api.recurring.cardDetected.mockResolvedValue(response([
      item({}),
      item({
        key: 'embalagens:monthly', brand: 'embalagens', merchant_names: ['EMBALAGENS PAULISTA'],
        monthly_cost: '1046.09', last_amount: '843.76', amount_varies: true,
      }),
    ]))
    renderWithProviders(<CardRecurringSection />)

    const amounts = await screen.findAllByTestId('card-recurring-amount')
    const [netflix, supplier] = amounts
    expect(netflix).toHaveTextContent(t('cardRecurring.perMonth', { amount: 'R$44.90' }))
    expect(netflix).not.toHaveAttribute('title')
    expect(supplier).toHaveTextContent(t('cardRecurring.perMonthAverage', { amount: 'R$1,046.09' }))
    expect(supplier).not.toHaveAttribute('title')
    expect(screen.getByText(t('cardRecurring.lastCharge', { amount: 'R$843.76' }))).toBeInTheDocument()
    // The card no longer promises the same amount every month.
    expect(screen.getByText(t('cardRecurring.subscriptionsHint'))).toBeInTheDocument()
  })

  it('hides a false subscription, keeps it hidden, and shows it again on request', async () => {
    const { user, unmount } = renderWithProviders(<CardRecurringSection />)

    const shop = (await screen.findByText('PET SHOP')).closest('li')!
    await user.click(within(shop).getByRole('button', { name: t('cardRecurring.hide') }))
    expect(screen.queryByText('PET SHOP')).not.toBeInTheDocument()
    unmount()

    // Remembered in this browser for the workspace.
    const again = renderWithProviders(<CardRecurringSection />)
    await screen.findByText('NETFLIX.COM')
    expect(screen.queryByText('PET SHOP')).not.toBeInTheDocument()

    await again.user.click(screen.getByRole('button', { name: t('cardRecurring.showHidden', { count: 1 }) }))
    const back = (await screen.findByText('PET SHOP')).closest('li')!
    await again.user.click(within(back).getByRole('button', { name: t('cardRecurring.unhide') }))
    // Nothing hidden any more: the row stays and the toggle goes away.
    expect(screen.getByText('PET SHOP')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('cardRecurring.hideHidden') })).not.toBeInTheDocument()
    expect(JSON.parse(localStorage.getItem('securo.cardRecurring.hidden.ws-1')!)).toEqual([])
  })

  it('shows only the active ones on request', async () => {
    api.recurring.cardDetected.mockResolvedValue(response([
      item({}),
      item({ key: 'gym:99.00', brand: 'gym', merchant_names: ['GYM CLUB'], is_active: false }),
    ]))
    const { user } = renderWithProviders(<CardRecurringSection />)

    expect(await screen.findByText('GYM CLUB')).toBeInTheDocument()
    const filter = screen.getByRole('button', { name: t('cardRecurring.onlyActive') })
    expect(filter).toHaveAttribute('aria-pressed', 'false')
    await user.click(filter)
    expect(filter).toHaveAttribute('aria-pressed', 'true')
    // Button's outline variant has its own dark fill/hover; selected state
    // must override both or dark text ends up on a dark surface.
    expect(filter).toHaveClass('bg-foreground', 'text-card', 'dark:bg-foreground', 'dark:hover:bg-accent', 'hover:text-accent-foreground')
    expect(filter).not.toHaveClass('dark:bg-input/30', 'dark:hover:bg-input/50')
    expect(screen.queryByText('GYM CLUB')).not.toBeInTheDocument()
    expect(screen.getByText('NETFLIX.COM')).toBeInTheDocument()
  })

  it('hides a row again after the last hidden one was restored', async () => {
    const { user } = renderWithProviders(<CardRecurringSection />)

    const shop = () => screen.getByText('PET SHOP').closest('li')!
    await screen.findByText('PET SHOP')
    await user.click(within(shop()).getByRole('button', { name: t('cardRecurring.hide') }))
    await user.click(screen.getByRole('button', { name: t('cardRecurring.showHidden', { count: 1 }) }))
    await user.click(within(shop()).getByRole('button', { name: t('cardRecurring.unhide') }))
    await user.click(within(shop()).getByRole('button', { name: t('cardRecurring.hide') }))

    expect(screen.queryByText('PET SHOP')).not.toBeInTheDocument()
  })

  it('turns "show hidden" off even when a stale key is stored', async () => {
    localStorage.setItem('securo.cardRecurring.hidden.ws-1', JSON.stringify(['gone:9.90']))
    const { user } = renderWithProviders(<CardRecurringSection />)

    const shop = () => screen.getByText('PET SHOP').closest('li')!
    await screen.findByText('PET SHOP')
    await user.click(within(shop()).getByRole('button', { name: t('cardRecurring.hide') }))
    await user.click(screen.getByRole('button', { name: t('cardRecurring.showHidden', { count: 1 }) }))
    await user.click(within(shop()).getByRole('button', { name: t('cardRecurring.unhide') }))
    await user.click(within(shop()).getByRole('button', { name: t('cardRecurring.hide') }))

    expect(screen.queryByText('PET SHOP')).not.toBeInTheDocument()
  })

  it('gives the name its own line on a phone, so it is not cut to one letter', async () => {
    renderWithProviders(<CardRecurringSection />)

    await screen.findByText('PET SHOP')
    // jsdom has no layout: the class is what puts the name on a line of its
    // own below sm and leaves the desktop row as it was.
    for (const name of screen.getAllByTestId('card-recurring-name')) {
      expect(name).toHaveClass('max-sm:basis-full', 'flex-1', 'sm:truncate')
    }
  })

  it('wraps the status on a phone instead of cutting it, so active and stopped stay readable', async () => {
    renderWithProviders(<CardRecurringSection />)

    await screen.findByText('PET SHOP')
    for (const status of screen.getAllByTestId('card-recurring-status')) {
      expect(status).toHaveClass('max-sm:flex-1', 'max-sm:break-words')
      expect(status.className).not.toMatch(/truncate/)
    }
  })

  it('never lets the status shrink below its longest word, so it only breaks between words', async () => {
    renderWithProviders(<CardRecurringSection />)

    await screen.findByText('PET SHOP')
    for (const status of screen.getAllByTestId('card-recurring-status')) {
      // min-w-0 let the status shrink to 1-15 px, and break-words then split
      // "Active" into "Ac/ti/ve"; break-all or wrap-anywhere would do the same.
      expect(status.className).not.toMatch(/(^|\s)(max-sm:)?min-w-0(\s|$)/)
      expect(status.className).not.toMatch(/break-all|wrap-anywhere/)
    }
  })
})
