import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import { useState, type ContextType } from 'react'
import { IncomeExpenseStatement, StatementControls } from '@/components/reports/IncomeExpenseStatement'
import {
  STATEMENT_SETTINGS_KEY,
  loadStatementSettings,
  saveStatementSettings,
  sortStatementRows,
  statementChange,
  type StatementSettings,
} from '@/lib/category-statement'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { renderWithProviders, t } from '@/test/utils'
import type { CategoryStatementResponse, CategoryStatementRow } from '@/types'

const api = vi.hoisted(() => ({
  reports: { categoryStatement: vi.fn() },
}))

vi.mock('@/lib/api', () => ({ reports: api.reports }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

vi.mock('@/hooks/use-timezone', () => ({
  useEffectiveTimezone: () => undefined,
  useTimezones: () => ({ isPending: false }),
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

const privacy = vi.hoisted(() => ({ on: false }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => (privacy.on ? '••••' : value), privacyMode: privacy.on, MASK: '••••' }),
}))

vi.mock('@/components/transaction-drill-down', () => ({
  TransactionDrillDown: ({ filter }: { filter: unknown }) =>
    filter ? <pre data-testid="drill-down">{JSON.stringify(filter)}</pre> : null,
}))

// The reports page owns the month and settings; mirror that wiring here.
function Statement({ accountIds }: { accountIds?: string[] }) {
  const [month, setMonth] = useState('2026-09')
  const [settings, setSettings] = useState(loadStatementSettings)
  const update = (next: StatementSettings) => {
    setSettings(next)
    saveStatementSettings(next)
  }
  return (
    <>
      <StatementControls month={month} onMonthChange={setMonth} settings={settings} onSettingsChange={update} />
      <IncomeExpenseStatement accountIds={accountIds} month={month} settings={settings} />
    </>
  )
}

function row(overrides: Partial<CategoryStatementRow>): CategoryStatementRow {
  return {
    key: 'k',
    kind: 'category',
    label: 'Label',
    icon: 'circle-help',
    color: '#000000',
    category_ids: [],
    txn_type: null,
    values: [],
    children: [],
    ...overrides,
  }
}

const food = row({ key: 'food', label: 'Groceries', category_ids: ['food'], values: [-300, -200, -100, -100] })
const dining = row({ key: 'dining', label: 'Dining', category_ids: ['dining'], values: [-50, -100, 0, 0] })

const statement: CategoryStatementResponse = {
  currency: 'USD',
  months: ['2026-09', '2026-08', '2026-07', '2026-06'],
  income: {
    totals: [1000, 2000, 2000, 2000],
    rows: [row({ key: 'salary', label: 'Salary', category_ids: ['salary'], values: [1000, 2000, 2000, 2000] })],
  },
  expenses: {
    totals: [-350, -300, -100, -100],
    rows: [
      row({
        key: 'living', kind: 'group', label: 'Living', category_ids: ['food', 'dining'],
        values: [-350, -300, -100, -100], children: [food, dining],
      }),
    ],
  },
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 8, 12, 12))
  vi.clearAllMocks()
  localStorage.clear()
  api.reports.categoryStatement.mockResolvedValue(statement)
})

afterEach(() => vi.useRealTimers())

describe('statementChange', () => {
  it('treats less spending as good and less income as bad', () => {
    expect(statementChange(-8419.76, -12798.78, 'expenses')).toEqual({
      percent: expect.closeTo(-34.2, 1),
      good: true,
    })
    expect(statementChange(8742.96, 26063.49, 'income')).toEqual({
      percent: expect.closeTo(-66.5, 1),
      good: false,
    })
  })

  it('has nothing to compare against an empty or missing month', () => {
    expect(statementChange(-100, 0, 'expenses')).toBeNull()
    expect(statementChange(-100, undefined, 'expenses')).toBeNull()
  })
})

describe('sortStatementRows', () => {
  it('sorts rows and their children by the selected month magnitude', () => {
    const rows = [
      row({ key: 'a', values: [-10] }),
      row({ key: 'b', values: [-30], children: [row({ key: 'b1', values: [-5] }), row({ key: 'b2', values: [-25] })] }),
      row({ key: 'c', values: [20] }),
    ]
    expect(sortStatementRows(rows, 'default')).toBe(rows)
    expect(sortStatementRows(rows, 'asc').map((r) => r.key)).toEqual(['a', 'c', 'b'])
    const desc = sortStatementRows(rows, 'desc')
    expect(desc.map((r) => r.key)).toEqual(['b', 'c', 'a'])
    expect(desc[0].children.map((r) => r.key)).toEqual(['b2', 'b1'])
  })
})

describe('IncomeExpenseStatement', () => {
  it('requests one month beyond the visible columns and renders the totals', async () => {
    renderWithProviders(<Statement accountIds={['acc-1']} />)

    await waitFor(() =>
      expect(api.reports.categoryStatement).toHaveBeenCalledWith('2026-09', 4, ['acc-1']),
    )
    expect(await screen.findByText(t('reports.statementExpenseTotal'))).toBeInTheDocument()
    // One header per section; June is only fetched for July's change.
    expect(screen.getAllByRole('columnheader', { name: 'September 2026' })).toHaveLength(2)
    expect(screen.queryByRole('columnheader', { name: 'June 2026' })).not.toBeInTheDocument()
    // Oldest month on the left, the selected one on the right.
    const incomeHeader = screen.getAllByRole('row')[0]
    expect(within(incomeHeader).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      t('reports.income'), 'July 2026', 'August 2026', 'September 2026',
    ])
    expect(screen.getByText('Living')).toBeInTheDocument()
    // Net result: 1000 - 350.
    expect(screen.getByText('$650.00')).toBeInTheDocument()
  })

  it('expands a group into its categories', async () => {
    const { user } = renderWithProviders(<Statement />)
    await screen.findByText('Living')
    expect(screen.queryByText('Groceries')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('reports.statementToggleGroup', { name: 'Living' }) }))

    expect(screen.getByText('Groceries')).toBeInTheDocument()
    expect(screen.getByText('Dining')).toBeInTheDocument()
  })

  it('opens the realized transactions of a group for the clicked month', async () => {
    const { user } = renderWithProviders(<Statement />)
    const living = (await screen.findByText('Living')).closest('tr')!

    // The selected month is the rightmost column.
    await user.click(within(living).getAllByRole('button', { name: t('reports.statementViewTransactions') }).at(-1)!)

    // Like the cell, the list stops at today and counts only the user's share.
    const filter = JSON.parse(screen.getByTestId('drill-down').textContent!)
    expect(filter).toMatchObject({
      category_ids: ['food', 'dining'],
      from: '2026-09-01',
      to: '2026-09-12',
      realizedOnly: true,
      ownShare: true,
    })

    // A past month runs to its last day.
    await user.click(within(living).getAllByRole('button', { name: t('reports.statementViewTransactions') }).at(-2)!)
    expect(JSON.parse(screen.getByTestId('drill-down').textContent!)).toMatchObject({
      from: '2026-08-01',
      to: '2026-08-31',
    })
  })

  it('closes the drill-down when the financial month rule changes', async () => {
    function RuleChange() {
      const [day, setDay] = useState(21)
      const workspace = { current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: day } }
      return (
        <WorkspaceContext.Provider value={workspace as unknown as ContextType<typeof WorkspaceContext>}>
          <button type="button" onClick={() => setDay(25)}>change rule</button>
          <Statement />
        </WorkspaceContext.Provider>
      )
    }
    const { user } = renderWithProviders(<RuleChange />)
    const living = (await screen.findByText('Living')).closest('tr')!
    await user.click(within(living).getAllByRole('button', { name: t('reports.statementViewTransactions') }).at(-1)!)
    expect(screen.getByTestId('drill-down')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'change rule' }))

    expect(screen.queryByTestId('drill-down')).not.toBeInTheDocument()
  })

  it('drops the figures of the old rule while those of the new one are read', async () => {
    function RuleChange() {
      const [day, setDay] = useState(21)
      const workspace = { current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: day } }
      return (
        <WorkspaceContext.Provider value={workspace as unknown as ContextType<typeof WorkspaceContext>}>
          <button type="button" onClick={() => setDay(25)}>change rule</button>
          <Statement />
        </WorkspaceContext.Provider>
      )
    }
    const { user } = renderWithProviders(<RuleChange />)
    await screen.findByText('Living')
    api.reports.categoryStatement.mockReturnValue(new Promise(() => {}))

    await user.click(screen.getByRole('button', { name: 'change rule' }))

    expect(screen.queryByText('Living')).not.toBeInTheDocument()
  })

  it('lists shares from other workspaces under uncategorized expenses', async () => {
    api.reports.categoryStatement.mockResolvedValue({
      ...statement,
      expenses: {
        totals: [-50, 0, 0, 0],
        rows: [row({ key: 'uncategorized', kind: 'uncategorized', label: null, txn_type: 'debit', values: [-50, 0, 0, 0] })],
      },
    })
    const { user } = renderWithProviders(<Statement />)
    const uncategorized = (await screen.findByText(t('reports.statementUncategorizedExpense'))).closest('tr')!

    await user.click(within(uncategorized).getByRole('button', { name: t('reports.statementViewTransactions') }))

    // The cell counts the user's share of another workspace's expense,
    // whose category lives there, so the list has to ask for it too.
    expect(JSON.parse(screen.getByTestId('drill-down').textContent!)).toMatchObject({
      uncategorized: true,
      sharedAsUncategorized: true,
      type: 'debit',
      ownShare: true,
    })
  })

  it('counts full amounts in the drill-down when the statement is scoped to accounts', async () => {
    const { user } = renderWithProviders(<Statement accountIds={['acct-1']} />)
    const living = (await screen.findByText('Living')).closest('tr')!

    await user.click(within(living).getAllByRole('button', { name: t('reports.statementViewTransactions') }).at(-1)!)

    expect(JSON.parse(screen.getByTestId('drill-down').textContent!)).toMatchObject({
      account_ids: ['acct-1'],
      ownShare: false,
    })
  })

  it('remembers the chosen number of columns', async () => {
    const { user } = renderWithProviders(<Statement />)
    await screen.findByText('Living')

    await user.click(screen.getByRole('button', { name: t('reports.statementSettings') }))
    await user.click(screen.getByRole('button', { name: '5' }))

    await waitFor(() =>
      expect(api.reports.categoryStatement).toHaveBeenLastCalledWith('2026-09', 6, undefined),
    )
    expect(JSON.parse(localStorage.getItem(STATEMENT_SETTINGS_KEY)!)).toMatchObject({ columns: 5 })
  })

  it('can show the selected month alone', async () => {
    const { user } = renderWithProviders(<Statement />)
    await screen.findByText('Living')

    await user.click(screen.getByRole('button', { name: t('reports.statementSettings') }))
    await user.click(screen.getByRole('button', { name: '1' }))

    await waitFor(() =>
      expect(api.reports.categoryStatement).toHaveBeenLastCalledWith('2026-09', 2, undefined),
    )
    await waitFor(() =>
      expect(screen.queryByRole('columnheader', { name: 'August 2026' })).not.toBeInTheDocument(),
    )
  })

  it('masks the percentage change in privacy mode', async () => {
    privacy.on = true
    try {
      renderWithProviders(<Statement />)
      await screen.findByText('Living')
      expect(screen.queryByText('-50%')).not.toBeInTheDocument()
    } finally {
      privacy.on = false
    }
  })

  it('hides the percentage change when turned off', async () => {
    const { user } = renderWithProviders(<Statement />)
    await screen.findByText('Living')
    expect(screen.getAllByText('-50%').length).toBeGreaterThan(0)

    await user.click(screen.getByRole('button', { name: t('reports.statementSettings') }))
    await user.click(screen.getByRole('switch'))

    expect(screen.queryByText('-50%')).not.toBeInTheDocument()
  })

  it('caps an extreme change without forming an arrow ligature', async () => {
    api.reports.categoryStatement.mockResolvedValue({
      ...statement,
      income: {
        totals: [100, 2000, 2000, 2000],
        rows: [row({ key: 'salary', label: 'Salary', category_ids: ['salary'], values: [100, 2000, 2000, 2000] })],
      },
      expenses: {
        totals: [-2100, -1999, -1900, -1900],
        rows: [
          row({ key: 'spike', label: 'Spike', category_ids: ['spike'], values: [-2000, -1, -100, -100] }),
          row({ key: 'other', label: 'Other', category_ids: ['other'], values: [-100, -1998, -1800, -1800] }),
        ],
      },
    })
    renderWithProviders(<Statement />)
    await screen.findByText('Spike')

    // The net row swings from +1 to -2000, a -200100% change, capped at -999%.
    // "<-999%" renders as an arrow with the default font's contextual
    // alternates, so the cap uses a spaced U+2212 minus instead.
    expect(screen.getByText('< \u2212999%')).toBeInTheDocument()
    expect(screen.queryByText('<-999%')).not.toBeInTheDocument()
    // The positive cap keeps its plain ">999%" form.
    expect(screen.getByText('>999%')).toBeInTheDocument()
  })
})
