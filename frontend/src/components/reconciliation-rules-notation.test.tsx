/**
 * The numbers of a matching rule are typed in the workspace number format
 * (#2518). The request keeps plain dot numbers.
 */
import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ReconciliationRules } from '@/components/reconciliation-rules'
import { renderWithProviders, t } from '@/test/utils'
import type { ReconciliationConditions, ReconciliationRule } from '@/types'

const api = vi.hoisted(() => ({
  reconciliation: { rules: vi.fn(), updateRule: vi.fn() },
  accounts: { list: vi.fn() },
  payees: { list: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
const display = vi.hoisted(() => ({ locale: 'pt-BR', settled: true, failed: false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDisplayLocaleFailed: () => display.failed,
}))

const NODE = 'reconciliation.match_invoice'

const rule = (when: ReconciliationConditions): ReconciliationRule => ({
  id: 'a', node: NODE, name: 'Rule A', origin: 'custom', customised: false, enabled: true,
  outcome: 'suggest', trigger: 'money_arrives', when, position: 0,
})

async function openRule(when: ReconciliationConditions) {
  api.reconciliation.rules.mockResolvedValue([{ node: NODE, active: true, rules: [rule(when)], discarded: [] }])
  const { user } = renderWithProviders(<ReconciliationRules canWrite />)
  await user.click(await screen.findByText('Rule A'))
  const dialog = within(await screen.findByRole('dialog'))
  return {
    user,
    dialog,
    min: () => dialog.getByPlaceholderText(t('reconciliation.field.noMinimum')),
    max: () => dialog.getByPlaceholderText(t('reconciliation.field.noMaximum')),
    tolerance: () => dialog.getByRole('textbox', { name: t('reconciliation.amount.tolerance') }),
    fee: () => dialog.getByRole('textbox', { name: new RegExp(t('reconciliation.amount.setFee')) }),
    similarity: () => dialog.getByRole('textbox', { name: t('reconciliation.field.similarity') }),
    save: () => dialog.getByRole('button', { name: t('common.save') }),
  }
}

const savedWhen = () => api.reconciliation.updateRule.mock.calls[0][2].when as ReconciliationConditions

beforeEach(() => {
  vi.clearAllMocks()
  Object.assign(display, { locale: 'pt-BR', settled: true, failed: false })
  api.accounts.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.reconciliation.updateRule.mockResolvedValue({})
})

describe('matching rule number format', () => {
  it.each([
    ['pt-BR', '1.250,50', '2.000', '2,5', '0,85'],
    ['en-US', '1,250.50', '2,000', '2.5', '0.85'],
    ['fr-FR', '1 250,50', '2 000', '2,5', '0,85'],
  ])('reads what is typed under %s', async (locale, min, max, percent, similarity) => {
    display.locale = locale
    const form = await openRule({ amount: { match: 'tolerance', percent: '2' } })

    await form.user.type(form.min(), min)
    await form.user.type(form.max(), max)
    await form.user.clear(form.tolerance())
    await form.user.type(form.tolerance(), percent)
    await form.user.type(form.similarity(), similarity)
    await form.user.click(form.save())

    await waitFor(() => expect(api.reconciliation.updateRule).toHaveBeenCalledTimes(1))
    expect(savedWhen()).toMatchObject({
      amount: { match: 'tolerance', percent: '2.5', min: '1250.5', max: '2000' },
      description_similarity: { min: '0.85' },
    })
  })

  it('opens saved numbers in the format and sends them back untouched', async () => {
    const when: ReconciliationConditions = {
      amount: { match: 'set', max_invoices: 4, percent: '1.50', min: '10.125', max: '2000.00' },
      description_similarity: { min: '0.000000000000000000001' },
    }
    const form = await openRule(when)

    expect(form.min()).toHaveValue('10,125')
    expect(form.max()).toHaveValue('2000,00')
    expect(form.fee()).toHaveValue('1,50')
    expect(form.similarity()).toHaveValue('0,000000000000000000001')
    await form.user.click(form.save())

    await waitFor(() => expect(api.reconciliation.updateRule).toHaveBeenCalledTimes(1))
    expect(savedWhen()).toEqual(when)
  })

  it.each(['min', 'max', 'tolerance', 'similarity'] as const)(
    'refuses a %s that does not read as a number',
    async (field) => {
      const form = await openRule({ amount: { match: 'tolerance', percent: '2' } })

      await form.user.clear(form[field]())
      await form.user.type(form[field](), '1,2,3')

      expect(form[field]()).toHaveAttribute('aria-invalid', 'true')
      expect(form.dialog.getByRole('alert')).toBeInTheDocument()
      expect(form.save()).toBeDisabled()

      await form.user.clear(form[field]())
      await form.user.type(form[field](), '1')
      expect(form.dialog.queryByRole('alert')).not.toBeInTheDocument()
      expect(form.save()).toBeEnabled()
    },
  )

  it.each(['1,255', '9999999999999,991'])('refuses %s as a limit for its third decimal', async (text) => {
    const form = await openRule({ amount: { match: 'exact' } })

    await form.user.type(form.min(), text)

    expect(form.min()).toHaveAttribute('aria-invalid', 'true')
    expect(form.save()).toBeDisabled()
  })

  it('refuses a limit above the largest amount that can be stored', async () => {
    const form = await openRule({ amount: { match: 'exact' } })

    await form.user.type(form.max(), '99999999999999,99')

    expect(form.max()).toHaveAttribute('aria-invalid', 'true')
    expect(form.save()).toBeDisabled()
  })

  it('goes back to the default when a cleared tolerance is switched to a fee', async () => {
    const form = await openRule({ amount: { match: 'tolerance', percent: '2' } })

    await form.user.clear(form.tolerance())
    await form.user.selectOptions(form.dialog.getByDisplayValue(t('reconciliation.amount.tolerance')), 'set')
    expect(form.fee()).toHaveValue('0')
    await form.user.click(form.save())

    await waitFor(() => expect(api.reconciliation.updateRule).toHaveBeenCalledTimes(1))
    expect(savedWhen().amount).toMatchObject({ match: 'set', percent: '0' })
  })

  it('clears a limit and the similarity', async () => {
    const form = await openRule({
      amount: { match: 'exact', min: '10.50' },
      description_similarity: { min: '0.70' },
    })

    await form.user.clear(form.min())
    await form.user.clear(form.similarity())
    await form.user.click(form.save())

    await waitFor(() => expect(api.reconciliation.updateRule).toHaveBeenCalledTimes(1))
    expect(savedWhen().amount?.min).toBeUndefined()
    expect(savedWhen().description_similarity).toBeUndefined()
  })

  it('drops an unreadable tolerance when another way to compare is picked', async () => {
    const form = await openRule({ amount: { match: 'tolerance', percent: '2' } })

    await form.user.clear(form.tolerance())
    await form.user.type(form.tolerance(), 'abc')
    expect(form.save()).toBeDisabled()
    await form.user.selectOptions(form.dialog.getByDisplayValue(t('reconciliation.amount.tolerance')), 'exact')

    expect(form.save()).toBeEnabled()
  })

  it('forgets typed numbers when the dialog is cancelled', async () => {
    const form = await openRule({ amount: { match: 'exact', min: '10.50' } })

    await form.user.clear(form.min())
    await form.user.type(form.min(), '99')
    await form.user.click(form.dialog.getByRole('button', { name: t('common.cancel') }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await form.user.click(screen.getByText('Rule A'))

    const reopened = within(await screen.findByRole('dialog'))
    expect(reopened.getByPlaceholderText(t('reconciliation.field.noMinimum'))).toHaveValue('10,50')
  })

  it('waits for the number format before opening the form', async () => {
    display.settled = false
    api.reconciliation.rules.mockResolvedValue([{ node: NODE, active: true, rules: [rule({})], discarded: [] }])
    const { user, rerender } = renderWithProviders(<ReconciliationRules canWrite />)

    await user.click(await screen.findByText('Rule A'))

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

    display.settled = true
    rerender(<ReconciliationRules canWrite />)

    expect(await screen.findByRole('dialog')).toBeInTheDocument()
  })
})
