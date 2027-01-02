import { screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ReconciliationRules } from '@/components/reconciliation-rules'
import { renderWithProviders, t } from '@/test/utils'
import type { ReconciliationNode, ReconciliationRule } from '@/types'

const api = vi.hoisted(() => ({
  reconciliation: { rules: vi.fn(), updateRule: vi.fn() },
  accounts: { list: vi.fn() },
  payees: { list: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

const rule = (id: string, name: string, enabled = true): ReconciliationRule => ({
  id, node: 'transfers', name, origin: 'custom', customised: false, enabled,
  outcome: 'suggest', trigger: 'money_arrives', when: {}, position: 0,
})
const nodes = (rules: ReconciliationRule[]): ReconciliationNode[] =>
  [{ node: 'transfers', active: true, rules, discarded: [] }]

beforeEach(() => {
  vi.clearAllMocks()
  api.accounts.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.reconciliation.rules.mockResolvedValue(nodes([rule('a', 'Rule A'), rule('b', 'Rule B')]))
})

describe('ReconciliationRules switch', () => {
  it('shows each rule as a named switch with a styled hint', async () => {
    const { user } = renderWithProviders(<ReconciliationRules canWrite />)
    await screen.findByText('Rule A')
    const [first] = screen.getAllByRole('switch', { name: t('rules.turnOff') })

    expect(first).toHaveAttribute('aria-checked', 'true')
    await user.hover(first)

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('rules.activeHint'))
  })

  it('blocks only the rule being saved and puts it back when the save fails', async () => {
    let fail: (e: unknown) => void = () => {}
    api.reconciliation.updateRule.mockImplementation((_node: string, id: string) =>
      id === 'a' ? new Promise((_resolve, reject) => { fail = reject }) : Promise.resolve(rule('b', 'Rule B', false)))
    const { user } = renderWithProviders(<ReconciliationRules canWrite />)
    await screen.findByText('Rule A')
    const [a, b] = screen.getAllByRole('switch')

    await user.click(a)
    expect(a).toHaveAttribute('aria-checked', 'false')
    await user.click(a)
    await user.click(b)
    await waitFor(() => expect(api.reconciliation.updateRule).toHaveBeenCalledWith('transfers', 'b', { enabled: false }))
    expect(api.reconciliation.updateRule).toHaveBeenCalledTimes(2)

    fail(new Error('boom'))
    await waitFor(() => expect(a).toHaveAttribute('aria-checked', 'true'))
  })

  it('keeps a rule with the same id in another set usable while one saves', async () => {
    api.reconciliation.rules.mockResolvedValue([
      { node: 'transfers', active: true, rules: [rule('custom_x', 'Rule in transfers')], discarded: [] },
      { node: 'duplicates', active: true, rules: [{ ...rule('custom_x', 'Rule in duplicates'), node: 'duplicates' }], discarded: [] },
    ])
    api.reconciliation.updateRule.mockReturnValue(new Promise(() => {}))
    const { user } = renderWithProviders(<ReconciliationRules canWrite />)
    await screen.findByText('Rule in duplicates')
    const [first, second] = screen.getAllByRole('switch')

    await user.click(first)

    expect(first).toHaveAttribute('aria-checked', 'false')
    expect(second).toHaveAttribute('aria-checked', 'true')
    expect(first).toHaveAccessibleName(t('rules.turnOn'))
    expect(second).toHaveAccessibleName(t('rules.turnOff'))
    expect(screen.getAllByText(t('rules.inactive'))).toHaveLength(1)
    await user.click(second)
    expect(api.reconciliation.updateRule).toHaveBeenCalledTimes(2)
  })
})
