import type { ReactElement } from 'react'
import { screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { RuleDialog, type RuleDialogInitialData } from '@/components/rule-dialog'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { assets as assetsApi, rules as rulesApi } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset, RulePreviewItem } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))

const display = vi.hoisted(() => ({ locale: 'en-US', settled: true }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDateLocale: () => 'en-US',
}))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    assets: { ...actual.assets, list: vi.fn() },
    rules: { ...actual.rules, preview: vi.fn() },
  }
})

const bbas3 = {
  id: 'bbas3', name: 'Banco do Brasil', ticker: 'BBAS3.SA', currency: 'BRL', type: 'stock', isin: null,
  is_archived: false,
} as unknown as Asset

const INVALID = (example: string) => t('common.invalidAmount', { example })
const RATE = `${t('rules.linkTaxRate')} (%)`
const JCP = { field: 'description', op: 'contains', value: 'JUROS S/ CAPITAL' } as const

function open(initialData: RuleDialogInitialData, { assets = true } = {}) {
  const onSave = vi.fn()
  const ui: ReactElement = (
    <WorkspaceContext.Provider
      value={{ canWrite: true, hasModule: (id: string) => assets || id !== 'assets' } as never}
    >
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={[]}
        onSave={onSave}
        loading={false}
        initialData={{ name: 'Interest on equity', ...initialData }}
      />
    </WorkspaceContext.Provider>
  )
  return { onSave, ...renderWithProviders(ui) }
}

async function chooseLinkAction(user: ReturnType<typeof renderWithProviders>['user']) {
  await user.selectOptions(screen.getByDisplayValue(t('rules.setCategory')), 'link_to_asset')
}

beforeEach(() => {
  vi.clearAllMocks()
  display.locale = 'en-US'
  display.settled = true
  vi.mocked(assetsApi.list).mockResolvedValue([bbas3])
})

describe('RuleDialog "Link to holding" action (#2457)', () => {
  it('saves the holding, the type and the tax rate', async () => {
    const { user, onSave } = open({ conditions: [JCP] })
    await chooseLinkAction(user)

    const save = screen.getByRole('button', { name: t('common.save') })
    expect(save).toBeDisabled()
    await user.click(screen.getByRole('combobox', { name: t('assetIncome.holding') }))
    await user.click(await screen.findByRole('option', { name: /BBAS3/ }))
    await user.click(screen.getByRole('combobox', { name: t('assetIncome.type') }))
    await user.click(screen.getByRole('option', { name: t('assetIncome.types.interest_on_equity') }))
    await user.type(screen.getByRole('textbox', { name: RATE }), '15')
    await user.click(save)

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      actions: [{
        op: 'link_to_asset',
        value: { asset_id: 'bbas3', income_type: 'interest_on_equity', cash_basis: 'net', withholding_rate: 15 },
      }],
    }))
  })

  it('saves that the credit is before tax', async () => {
    const { user, onSave } = open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend' } }],
    })

    const gross = screen.getByRole('switch', { name: t('assetIncome.grossBasis') })
    expect(gross).not.toBeChecked()
    await user.click(gross)
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      actions: [{
        op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend', cash_basis: 'gross' },
      }],
    }))
  })

  it('takes a typed 0 as no tax', async () => {
    const { user, onSave } = open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend' } }],
    })

    await user.type(screen.getByRole('textbox', { name: RATE }), '0')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      actions: [expect.objectContaining({ value: expect.objectContaining({ withholding_rate: null }) })],
    }))
  })

  it('reads the rate in the display number format, and says how when it cannot', async () => {
    display.locale = 'pt-BR'
    const { user, onSave } = open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend' } }],
    })
    const rate = screen.getByRole('textbox', { name: RATE })
    const save = screen.getByRole('button', { name: t('common.save') })

    await user.type(rate, '15.2222')
    expect(screen.getByRole('alert')).toHaveTextContent(INVALID('1234,56'))
    expect(save).toBeDisabled()

    await user.clear(rate)
    await user.type(rate, '15,2222')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    await user.click(save)
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      actions: [expect.objectContaining({ value: expect.objectContaining({ withholding_rate: 15.2222 }) })],
    }))
  })

  it('keeps refusing a rate that lost its meaning when the number format changed', async () => {
    display.locale = 'fr-FR'
    const { user } = open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend' } }],
    })
    const rate = screen.getByRole('textbox', { name: RATE })
    // A misplaced group in fr-FR, which en-US would read as 12.
    await user.type(rate, '1 2')
    expect(screen.getByRole('alert')).toBeInTheDocument()

    display.locale = 'en-US'
    // Any change re-renders the dialog, which then sees the new format.
    await user.click(screen.getByRole('switch', { name: t('assetIncome.grossBasis') }))
    expect(rate).toHaveValue('1 2')
    expect(screen.getByRole('alert')).toBeInTheDocument()

    await user.clear(rate)
    await user.type(rate, '12')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled()
  })

  it('locks the rate until the number format has loaded', () => {
    display.settled = false
    open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend' } }],
    })

    expect(screen.getByRole('textbox', { name: RATE })).toBeDisabled()
  })

  it('refuses a rate of 100% or more', async () => {
    const { user } = open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'dividend' } }],
    })
    const save = screen.getByRole('button', { name: t('common.save') })
    expect(save).toBeEnabled()

    await user.type(screen.getByRole('textbox', { name: RATE }), '100')

    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(save).toBeDisabled()
  })

  it('opens a saved rule with its rate as a percent', async () => {
    open({
      conditions: [JCP],
      actions: [{
        op: 'link_to_asset',
        value: { asset_id: 'bbas3', income_type: 'interest_on_equity', withholding_rate: 17.5 },
      }],
    })

    expect(screen.getByRole('textbox', { name: RATE })).toHaveValue('17.5')
  })

  it('keeps the focus on the action picker', async () => {
    const { user } = open({ conditions: [JCP] })
    const picker = screen.getByDisplayValue(t('rules.setCategory'))
    picker.focus()
    await user.selectOptions(picker, 'link_to_asset')

    expect(screen.getByDisplayValue(t('assetIncome.linkAction'))).toHaveFocus()
  })

  it('is not offered without the assets module', () => {
    open({ conditions: [JCP] }, { assets: false })

    expect(screen.queryByRole('option', { name: t('assetIncome.linkAction') })).not.toBeInTheDocument()
  })

  it('says in the preview which credits it would link, and why not the others', async () => {
    const row = (id: string, over: Partial<RulePreviewItem>): RulePreviewItem => ({
      id, date: '2026-10-10', description: `JUROS ${id}`, amount: 85, currency: 'BRL', type: 'credit',
      current_category_id: null, current_category_name: null, new_category_id: null, new_category_name: null,
      will_change: false, ...over,
    })
    vi.mocked(rulesApi.preview).mockResolvedValue({
      matched: 3, will_change: 1, will_link: 1, will_apply: true, offset: 0,
      sample: [
        row('a', {
          will_change: true,
          link: {
            asset_id: 'bbas3', asset_name: 'Banco do Brasil', ticker: 'BBAS3.SA', asset_type: 'stock', isin: null,
            income_type: 'interest_on_equity', currency: 'BRL', gross: 100, tax_withheld: 15,
          },
        }),
        row('b', { link_skip: 'holding_not_found' }),
        row('c', { link_skip: 'already_linked' }),
      ],
    })
    const { user } = open({
      conditions: [JCP],
      actions: [{ op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'interest_on_equity' } }],
    })

    await user.click(screen.getByRole('button', { name: new RegExp(t('rules.preview')) }))

    expect(await screen.findByText(t('rules.previewLinked', { linked: 1 }), { exact: false })).toBeInTheDocument()
    const table = screen.getByRole('table')
    expect(within(table).getByText(/BBAS3/)).toBeInTheDocument()
    expect(within(table).getByText(t('rules.previewLinkSkip.holding_not_found'))).toBeInTheDocument()
    expect(within(table).getByText(t('rules.previewLinkSkip.already_linked'))).toBeInTheDocument()
    expect(vi.mocked(rulesApi.preview).mock.calls[0][0].actions).toEqual([
      { op: 'link_to_asset', value: { asset_id: 'bbas3', income_type: 'interest_on_equity' } },
    ])
  })
})
