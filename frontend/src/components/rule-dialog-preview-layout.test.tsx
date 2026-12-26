import { screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { RuleDialog } from '@/components/rule-dialog'
import { rules as rulesApi } from '@/lib/api'
import { renderWithProviders, t } from '@/test/utils'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    rules: { ...actual.rules, preview: vi.fn() },
  }
})

const row = (i: number) => ({
  id: `t-${i}`,
  date: '2026-12-02',
  description: `SUPERMERCADO PAO DE ACUCAR LOJA ${i} AV PAULISTA SAO PAULO`,
  amount: 1234.56,
  currency: 'USD',
  type: 'debit' as const,
  current_category_id: null,
  current_category_name: 'Groceries and household supplies',
  new_category_id: null,
  new_category_name: null,
  will_change: false,
  will_share: false,
})

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(rulesApi.preview).mockResolvedValue({
    matched: 5,
    will_change: 0,
    will_share: 0,
    will_apply: true,
    offset: 0,
    sample: [1, 2, 3, 4, 5].map(row),
  })
})

// jsdom has no layout, so this pins the three classes that keep the dialog
// inside a phone screen while the preview is open (task: dialog 586px wide on
// a 390px screen). A wide table must scroll in its own box, not widen the form.
describe('RuleDialog preview on a narrow screen', () => {
  it('keeps the dialog at the screen width and scrolls the table inside its box', async () => {
    const { user } = renderWithProviders(
      <RuleDialog
        open
        onClose={vi.fn()}
        rule={null}
        categories={[]}
        categoryGroups={[]}
        accounts={[]}
        payees={[]}
        onSave={vi.fn()}
        loading={false}
        initialData={{
          name: 'Market',
          conditions: [{ field: 'description', op: 'contains', value: 'SUPERMERCADO' }],
        }}
      />,
    )

    await user.click(screen.getByRole('button', { name: new RegExp(t('rules.preview')) }))
    const table = await screen.findByRole('table')

    const dialog = screen.getByRole('dialog')
    const unprefixedMaxWidths = dialog.className
      .split(/\s+/)
      .filter((cls) => cls.startsWith('max-w-'))
    // Only the base width (screen less 2rem) applies below `sm:`.
    expect(unprefixedMaxWidths).toEqual(['max-w-[calc(100%-2rem)]'])
    expect(dialog.className).toContain('sm:max-w-5xl')

    // The form is a grid item of the dialog: without min-w-0 its column grows
    // to the table's width.
    expect(dialog.querySelector('form')).toHaveClass('min-w-0')
    expect(table.parentElement).toHaveClass('overflow-x-auto')
  })
})
