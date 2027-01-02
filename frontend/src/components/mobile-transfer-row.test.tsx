import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, within } from '@testing-library/react'
import type { ComponentProps } from 'react'

import { MobileTransferRow } from '@/components/mobile-transfer-row'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, Transaction } from '@/types'

vi.mock('@/lib/api', () => ({ timezones: { list: async () => ({ timezones: ['UTC'], default: 'UTC' }) } }))

function leg(overrides: Partial<Transaction>): Transaction {
  return {
    id: 'tx', user_id: 'u-1', account_id: 'acc', category_id: null, category: null,
    external_id: null, original_description: null, description: 'TRANSFER', amount: 40,
    currency: 'USD', date: '2026-10-08', type: 'debit', source: 'sync', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null, transfer_pair_id: 'pair',
    amount_primary: null, fx_rate_used: null, fx_fallback: false, installment_number: null,
    total_installments: null, installment_total_amount: null, installment_purchase_date: null,
    installment_series_id: null, bill_id: null, effective_bill_date: null,
    reporting_date_override: null, splits: [], is_ignored: false,
    ...overrides,
  } as Transaction
}

const out = leg({ id: 'out', description: 'SENT BY BANK' })
const into = leg({ id: 'in', description: 'RECEIVED BY BANK', type: 'credit' })

const account = (name: string) => ({ id: name, name, display_name: null, type: 'checking', masked_number: null }) as Account

function renderRow(props: Partial<ComponentProps<typeof MobileTransferRow>> = {}) {
  const onClick = vi.fn()
  const onSelect = vi.fn()
  renderWithProviders(
    <MobileTransferRow
      tx={out}
      leg={into}
      account={account('Blue Bank')}
      legAccount={account('Green Bank')}
      groupNameById={new Map([['g-1', 'Trip']])}
      selected={false}
      selectable
      canWrite
      highlighted={false}
      locale="en-US"
      userCurrency="USD"
      onClick={onClick}
      onSelect={onSelect}
      showUnread
      {...props}
    />,
  )
  return { onClick, onSelect, card: screen.getByRole('group', { name: t('transactions.transferTitle') }) }
}

const sideButton = (name: string) => screen.getByRole('button', { name: new RegExp(`account: ?${name}`) })
const side = (name: string) => sideButton(name).parentElement!.parentElement!

describe('MobileTransferRow', () => {
  beforeEach(() => {
    vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  })

  it('shows the outgoing side over the incoming one, each opening its own transaction', () => {
    const { onClick, card } = renderRow()

    expect(card.textContent).toMatch(/Blue Bank.*SENT BY BANK.*\u2212\$40.*Green Bank.*RECEIVED BY BANK.*\+/s)
    expect(card).not.toHaveTextContent('Arrived')

    fireEvent.click(sideButton('Green Bank'))
    fireEvent.click(sideButton('Blue Bank'))
    expect(onClick.mock.calls.map(([tx]) => tx.id)).toEqual(['in', 'out'])
  })

  it.each([
    ['2026-10-12', 'Arrived on Oct 12'],
    ['2027-01-02', 'Arrived on Jan 2, 2027'],
  ])('says under the incoming side when the money arrived on %s', (date, text) => {
    renderRow({ leg: { ...into, date } })

    expect(within(side('Green Bank')).getByText(text)).toBeInTheDocument()
  })

  // The money left on the 10th and arrived on `arrival`; the list may have moved the card.
  it.each([
    ['2026-10-15', '2026-10-10', 'Arrived on Oct 10'],
    ['2026-10-15', '2026-10-15', null],
  ])('compares the arrival with the day the card sits on, moved to %s (arrived %s)', (cardDay, arrival, text) => {
    const { card } = renderRow({
      tx: { ...out, date: '2026-10-10', reporting_date_override: cardDay },
      leg: { ...into, date: arrival },
    })

    expect(within(card).queryByText(/^Arrived/)?.textContent ?? null).toBe(text)
  })

  it('tells a screen reader which side sends and which receives', () => {
    renderRow()

    expect(sideButton('Blue Bank')).toHaveAccessibleName(/^From account: ?Blue Bank/)
    expect(sideButton('Green Bank')).toHaveAccessibleName(/^To account: ?Green Bank/)
  })

  it('marks the side that is left out of reports', () => {
    renderRow({ leg: { ...into, exclude_from_pnl: true } })

    const name = t('transactions.excludedFromReports')
    expect(within(side('Green Bank')).getByRole('img', { name })).toBeInTheDocument()
    expect(within(side('Blue Bank')).queryByRole('img', { name })).not.toBeInTheDocument()
  })

  it('shows each side in its own currency, with the conversion under the foreign one', () => {
    renderRow({ leg: { ...into, currency: 'EUR', amount: 35, amount_primary: 40, fx_rate_used: 1.14 } })

    expect(side('Green Bank')).toHaveTextContent('+$40.00')
    expect(side('Green Bank')).toHaveTextContent('€35.00')
    expect(side('Blue Bank')).not.toHaveTextContent('€')
  })

  it('keeps the tags and the new dot on the side they belong to', () => {
    renderRow({ leg: { ...into, is_read: false, group_id: 'g-1' } })

    expect(within(side('Green Bank')).getByRole('img', { name: 'New' })).toBeInTheDocument()
    expect(within(side('Green Bank')).getByText('Trip')).toBeInTheDocument()
    expect(within(side('Blue Bank')).queryByRole('img', { name: 'New' })).not.toBeInTheDocument()
    expect(within(side('Blue Bank')).queryByTestId('transaction-badges')).not.toBeInTheDocument()
  })

  it('selects the pair from either side while a selection is under way', () => {
    const { onSelect, onClick } = renderRow({ selecting: true })

    fireEvent.click(sideButton('Green Bank'))

    expect(onSelect).toHaveBeenCalledWith('out', false)
    expect(onClick).not.toHaveBeenCalled()
  })

  it('names a side from the other leg while the accounts are not in', () => {
    renderRow({
      account: undefined,
      tx: out,
      leg: { ...into, transfer_counterpart: { account_id: 'a', account_name: 'Blue Bank' } },
    })

    expect(sideButton('Blue Bank')).toHaveTextContent('SENT BY BANK')
  })

  it('offers no button to someone who can only read', () => {
    renderRow({ canWrite: false, selectable: false })

    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })
})
