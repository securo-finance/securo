/**
 * The amount range of the transactions filter is typed in the workspace number
 * format (#2518). The URL and the list request keep plain dot numbers.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import { TransactionsAmountRange } from '@/components/transactions-amount-range'
import TransactionsPage from '@/pages/transactions'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn(), bulkFlag: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: {
    get: vi.fn(), list: vi.fn(), bills: vi.fn(), summary: vi.fn(),
    update: vi.fn(), runningBalance: vi.fn(),
  },
  recurring: { list: vi.fn() },
  payees: { list: vi.fn() },
  admin: { accountingMode: vi.fn() },
  groups: { get: vi.fn(), list: vi.fn() },
  rules: { create: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  transactions: api.transactions,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  accounts: api.accounts,
  recurring: api.recurring,
  payees: api.payees,
  admin: api.admin,
  groups: api.groups,
  rules: api.rules,
  reconciliation: api.reconciliation,
  currencies: api.currencies,
  settings: api.settings,
}))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
const display = vi.hoisted(() => ({ locale: 'pt-BR', settled: true, failed: false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDisplayLocaleFailed: () => display.failed,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: () => true }) }
})
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

beforeEach(() => {
  vi.clearAllMocks()
  display.locale = 'pt-BR'
  display.settled = true
  display.failed = false
  api.transactions.list.mockResolvedValue({ items: [], total: 0, page: 1, limit: 50 })
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue(false)
  api.groups.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.settings.attachments.mockResolvedValue(false)
})

type User = ReturnType<typeof renderWithProviders>['user']

// The dropdown holds the phone list and the desktop submenus (CSS shows one per
// breakpoint). Only the desktop trigger has a state.
async function openRange(user: User, layout: 'desktop' | 'phone' = 'desktop') {
  await user.click(screen.getByRole('button', { name: new RegExp(`^${t('transactions.filtersBar.filters')}`) }))
  const items = await screen.findAllByRole('menuitem', { name: new RegExp(`^${t('transactions.filtersBar.amount')}`) })
  await user.click(items.find((item) => item.hasAttribute('data-state') === (layout === 'desktop'))!)
  const min = await screen.findByLabelText(t('transactions.filtersBar.amountMinLabel'))
  const range = within(min.closest<HTMLElement>('[role="menu"]')!)
  return {
    min,
    max: range.getByLabelText(t('transactions.filtersBar.amountMaxLabel')),
    apply: range.getByRole('button', { name: t('transactions.filtersBar.apply') }),
  }
}

// By keyboard: without layout, jsdom reads a pointer moving into the submenu as
// leaving it, and the submenu closes.
async function type(user: User, field: HTMLElement, text: string) {
  field.focus()
  await user.keyboard(text)
}

async function renderPage(query = '') {
  const { user } = renderWithProviders(<TransactionsPage />, {
    route: `/transactions${query}`, path: '/transactions',
  })
  await waitFor(() => expect(api.transactions.list).toHaveBeenCalled())
  return user
}

const lastRange = () => {
  const { min_amount, max_amount } = api.transactions.list.mock.lastCall![0]
  return [min_amount, max_amount]
}

describe('transactions amount filter', () => {
  it.each([
    ['pt-BR', '12,50', '1.234,56'],
    ['en-US', '12.50', '1,234.56'],
    ['fr-FR', '12,50', '1\u202f234,56'],
  ])('reads the range typed under %s', async (locale, min, max) => {
    display.locale = locale
    const user = await renderPage()
    const range = await openRange(user)

    await type(user, range.min, min)
    await type(user, range.max, max)
    await type(user, range.apply, '{Enter}')

    await waitFor(() => expect(lastRange()).toEqual([12.5, 1234.56]))
  })

  it('reads the range typed in the phone menu', async () => {
    const user = await renderPage()
    const range = await openRange(user, 'phone')

    await type(user, range.min, '12,50')
    await type(user, range.apply, '{Enter}')

    await waitFor(() => expect(lastRange()).toEqual([12.5, undefined]))
  })

  it('opens with the applied range written in the format', async () => {
    const user = await renderPage('?min_amount=1234.56')
    const range = await openRange(user)

    expect(range.min).toHaveValue('1234,56')
    expect(range.max).toHaveValue('')
  })

  it('does not round an applied bound with more decimals', async () => {
    const user = await renderPage('?min_amount=12.505')
    const range = await openRange(user)

    expect(range.min).toHaveValue('12,505')
    expect(range.apply).toBeDisabled()
  })

  it('leaves the Enter that confirms an IME composition alone', async () => {
    const user = await renderPage()
    const range = await openRange(user)
    await type(user, range.min, '12')
    const calls = api.transactions.list.mock.calls.length

    fireEvent.keyDown(range.min, { key: 'Enter', isComposing: true })
    expect(api.transactions.list).toHaveBeenCalledTimes(calls)

    fireEvent.keyDown(range.min, { key: 'Enter' })
    await waitFor(() => expect(lastRange()).toEqual([12, undefined]))
  })

  it('waits for the number format before writing the range', () => {
    const range = () => <TransactionsAmountRange min="1234.56" max="" onApply={vi.fn()} onReset={vi.fn()} />
    display.locale = 'en-US'
    display.settled = false
    const { rerender } = renderWithProviders(range())
    expect(screen.queryAllByRole('textbox')).toHaveLength(0)

    display.locale = 'pt-BR'
    display.settled = true
    rerender(range())
    expect(screen.getByLabelText(t('transactions.filtersBar.amountMinLabel'))).toHaveValue('1234,56')
  })

  it('swaps an inverted range by value', async () => {
    const user = await renderPage()
    const range = await openRange(user)

    await type(user, range.min, '1.000')
    await type(user, range.max, '9,5{Enter}')

    await waitFor(() => expect(lastRange()).toEqual([9.5, 1000]))
  })

  it.each(['1,2,3', '12,505', '-5', 'abc'])('refuses "%s" and keeps the list as it is', async (text) => {
    const user = await renderPage()
    const range = await openRange(user)
    const calls = api.transactions.list.mock.calls.length

    await type(user, range.min, `${text}{Enter}`)

    expect(range.min).toHaveAccessibleDescription(t('common.invalidAmount', { example: '1234,56' }))
    expect(range.max).not.toHaveAttribute('aria-invalid')
    expect(range.apply).toBeDisabled()
    expect(api.transactions.list).toHaveBeenCalledTimes(calls)
  })

  it('refuses "1.234" while the number format is only a guess', async () => {
    display.failed = true
    const user = await renderPage()
    const range = await openRange(user)

    await type(user, range.min, '1.234')

    expect(range.min).toHaveAttribute('aria-invalid', 'true')
    expect(range.apply).toBeDisabled()
  })
})
