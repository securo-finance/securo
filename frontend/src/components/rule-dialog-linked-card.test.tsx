import { screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { RuleDialog } from '@/components/rule-dialog'
import { accounts as accountsApi } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'
import type { AccountCard, Rule, RuleConditionNode } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, accounts: { ...actual.accounts, linkedCards: vi.fn() } }
})

const accounts = [
  { id: 'acc-1', name: 'Nubank' },
  { id: 'acc-2', name: 'Itaú' },
  { id: 'acc-3', name: 'Checking' },
]

const cards: AccountCard[] = [
  { id: 'card-main', account_id: 'acc-1', masked_number: '4242', label: null },
  { id: 'card-extra', account_id: 'acc-1', masked_number: '1881', label: 'Ana' },
  { id: 'card-itau', account_id: 'acc-2', masked_number: '4242', label: null },
]

const linkedCard = (value: string): RuleConditionNode => ({ field: 'linked_card_id', op: 'equals', value })

function renderDialog(conditions: RuleConditionNode[]) {
  const onSave = vi.fn<(data: Partial<Rule>) => void>()
  const { user } = renderWithProviders(
    <RuleDialog
      open
      onClose={vi.fn()}
      rule={null}
      categories={[]}
      categoryGroups={[]}
      accounts={accounts}
      payees={[]}
      onSave={onSave}
      loading={false}
      initialData={{ name: 'Ana', conditions, actions: [{ op: 'append_notes', value: '#ana' }] }}
    />,
  )
  return { user, onSave }
}

const cardPicker = () => screen.findByRole('combobox', { name: t('rules.fieldLinkedCard') })

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(accountsApi.linkedCards).mockResolvedValue(cards)
})

describe('RuleDialog linked card condition (#2696)', () => {
  it('offers the cards under their accounts and saves the picked one', async () => {
    const { user, onSave } = renderDialog([{ field: 'description', op: 'contains', value: '' }])
    const dialog = await screen.findByRole('dialog')
    expect(accountsApi.linkedCards).not.toHaveBeenCalled()

    const [fieldSelect, opSelect] = Array.from(dialog.querySelectorAll('select'))
    await user.selectOptions(fieldSelect, 'linked_card_id')
    expect(Array.from(opSelect.options).map((o) => o.value)).toEqual(['equals', 'not_equals'])

    await waitFor(async () => expect(await cardPicker()).toBeEnabled())
    await user.click(await cardPicker())
    const groups = await screen.findAllByRole('group')
    expect(groups.map((g) => [
      g.querySelector('[data-slot="select-label"]')?.textContent,
      within(g).getAllByRole('option').map((o) => o.textContent),
    ])).toEqual([
      ['Itaú', ['Ending 4242']],
      ['Nubank', ['Ending 4242', 'Ana · Ending 1881']],
    ])
    await user.click(screen.getByRole('option', { name: 'Ana · Ending 1881' }))
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(onSave.mock.calls[0][0]).toMatchObject({ conditions: [linkedCard('card-extra')] })
  })

  it('shows the saved card of a rule being edited', async () => {
    const { user, onSave } = renderDialog([linkedCard('card-extra')])

    await waitFor(async () => expect(await cardPicker()).toHaveTextContent('Ana · Ending 1881'))
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1))
    expect(onSave.mock.calls[0][0]).toMatchObject({ conditions: [linkedCard('card-extra')] })
  })

  it('says so when the workspace has no cards yet', async () => {
    vi.mocked(accountsApi.linkedCards).mockResolvedValue([])
    renderDialog([linkedCard('')])

    expect(await screen.findByText(t('accounts.noLinkedCards'))).toBeInTheDocument()
  })

  it('offers a retry when the cards fail to load', async () => {
    vi.mocked(accountsApi.linkedCards).mockRejectedValueOnce(new Error('offline'))
    const { user } = renderDialog([linkedCard('card-extra')])

    await user.click(await screen.findByRole('button', { name: t('common.retry') }))
    await waitFor(async () => expect(await cardPicker()).toHaveTextContent('Ana · Ending 1881'))
    expect(screen.queryByText(t('common.error'))).not.toBeInTheDocument()
  })
})
