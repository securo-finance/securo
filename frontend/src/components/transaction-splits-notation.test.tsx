import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { TransactionSplitsSection } from '@/components/transaction-splits-section'
import { renderWithProviders, t } from '@/test/utils'
import type { TransactionSplitsInput } from '@/types'

const api = vi.hoisted(() => ({
  locale: 'pt-BR',
  list: vi.fn(),
  get: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  groups: { list: api.list, get: api.get, create: vi.fn(), members: { create: vi.fn() } },
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => api.locale,
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
  useDateLocale: () => 'en-US',
}))

const member = (id: string, name: string, is_self = false) => ({ id, name, is_self })
const trip = {
  id: 'g1', name: 'Trip', is_owner: true,
  members: [member('m-me', 'Me', true), member('m-ana', 'Ana'), member('m-bia', 'Bia')],
}

beforeEach(() => {
  vi.clearAllMocks()
  api.locale = 'pt-BR'
  api.list.mockResolvedValue([trip])
  api.get.mockResolvedValue(trip)
})

function renderSection(amount: number, value: TransactionSplitsInput | null = null, settle = false) {
  const onChange = vi.fn()
  const onValidityChange = vi.fn()
  const onSettle = vi.fn()
  const rendered = renderWithProviders(
    <TransactionSplitsSection
      amount={amount}
      currency="BRL"
      value={value}
      onChange={onChange}
      onValidityChange={onValidityChange}
      onSettle={settle ? onSettle : undefined}
    />,
  )
  return { ...rendered, onChange, onValidityChange, onSettle }
}

async function pick(user: ReturnType<typeof renderSection>['user'], mode: string) {
  await user.click(screen.getByRole('checkbox', { name: t('splitGroups.splitTransaction') }))
  await screen.findByRole('checkbox', { name: 'Ana' })
  await user.selectOptions(screen.getByDisplayValue(t('splitGroups.shareEqual')), mode)
  await user.click(screen.getByRole('checkbox', { name: 'Ana' }))
  await user.click(screen.getByRole('checkbox', { name: 'Bia' }))
}

const last = (fn: ReturnType<typeof vi.fn>) => fn.mock.calls[fn.mock.calls.length - 1][0]

describe('split shares in the workspace number format', () => {
  it.each([
    ['pt-BR', '1.000,50', '500'],
    ['en-US', '1,000.50', '500'],
    ['fr-FR', '1 000,50', '500'],
  ])('reads exact shares typed in %s', async (locale, first, second) => {
    api.locale = locale
    const { user, onChange, onValidityChange } = renderSection(-1500.5)
    await pick(user, 'exact')

    await user.type(screen.getByRole('textbox', { name: 'Ana' }), first)
    await user.type(screen.getByRole('textbox', { name: 'Bia' }), second)

    await waitFor(() => expect(last(onValidityChange)).toBe(true))
    expect(last(onChange)).toEqual({
      share_type: 'exact',
      splits: [
        { group_member_id: 'm-ana', share_amount: 1000.5 },
        { group_member_id: 'm-bia', share_amount: 500 },
      ],
    })
  })

  it.each([
    ['pt-BR', '33,5', '66,5'],
    ['en-US', '33.5', '66.5'],
    ['fr-FR', '33,5', '66,5'],
  ])('reads percent shares typed in %s', async (locale, first, second) => {
    api.locale = locale
    const { user, onChange, onValidityChange } = renderSection(-200)
    await pick(user, 'percent')

    await user.type(screen.getByRole('textbox', { name: 'Ana' }), first)
    await user.type(screen.getByRole('textbox', { name: 'Bia' }), second)

    await waitFor(() => expect(last(onValidityChange)).toBe(true))
    expect(last(onChange)).toEqual({
      share_type: 'percent',
      splits: [
        { group_member_id: 'm-ana', share_pct: 33.5 },
        { group_member_id: 'm-bia', share_pct: 66.5 },
      ],
    })
  })

  it('holds the split when a share cannot be read, instead of counting it as zero', async () => {
    const { user, onValidityChange } = renderSection(-100)
    await pick(user, 'percent')

    // "100" and a share that reads as nothing would add up to 100.
    await user.type(screen.getByRole('textbox', { name: 'Ana' }), '100')
    await user.type(screen.getByRole('textbox', { name: 'Bia' }), '1,2,3')

    await waitFor(() => expect(last(onValidityChange)).toBe(false))
    expect(screen.getByRole('textbox', { name: 'Bia' })).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('textbox', { name: 'Bia' })).toHaveAccessibleDescription(
      t('common.invalidAmount', { example: '1234,56' }),
    )
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
  })

  // 33,335 and 66,665 add up to 100, but stored in cents they come to 100,01
  // and the server refuses the split.
  it('refuses an exact share with a third decimal', async () => {
    const { user, onValidityChange } = renderSection(-100)
    await pick(user, 'exact')

    await user.type(screen.getByRole('textbox', { name: 'Ana' }), '33,335')
    await user.type(screen.getByRole('textbox', { name: 'Bia' }), '66,665')

    await waitFor(() => expect(last(onValidityChange)).toBe(false))
    expect(screen.getByRole('textbox', { name: 'Ana' })).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('textbox', { name: 'Bia' })).toHaveAttribute('aria-invalid', 'true')
  })

  it('reopens saved shares written in the workspace format', async () => {
    renderSection(-100, {
      share_type: 'exact',
      splits: [
        { group_member_id: 'm-ana', share_amount: 60.5 },
        { group_member_id: 'm-bia', share_amount: 39.5 },
      ],
    })

    expect(await screen.findByRole('textbox', { name: 'Ana' })).toHaveValue('60,50')
    expect(screen.getByRole('textbox', { name: 'Bia' })).toHaveValue('39,50')
  })

  it('reads a payback amount typed in pt-BR, the rest going to the payer left blank', async () => {
    const { user, onSettle } = renderSection(100, null, true)
    await pick(user, 'settlement')

    await user.type(screen.getByRole('textbox', { name: 'Ana' }), '40,25')

    await waitFor(() =>
      expect(last(onSettle)).toEqual({
        group_id: 'g1',
        to_member_id: 'm-me',
        payers: [
          { member_id: 'm-ana', amount: 40.25 },
          { member_id: 'm-bia', amount: 59.75 },
        ],
      }),
    )
    expect(screen.getByRole('textbox', { name: 'Bia' })).toHaveAttribute('placeholder', '59,75')
  })
})
