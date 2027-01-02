import { fireEvent, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { goals as goalsApi } from '@/lib/api'
import type { ModuleId } from '@/lib/modules'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'
import type { Goal } from '@/types'
import { PocketAllocator } from './pocket-allocator'
import { pocketAllocationsAreValid } from '@/lib/pocket-allocation-utils'

const env = vi.hoisted(() => ({
  currencyDisplay: 'EUR',
  privacyMode: false,
  localeSettled: true,
  localeFailed: false,
  numberFormat: undefined as 'auto' | 'comma_dot' | 'dot_comma' | 'space_comma' | undefined,
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { language: 'en', currency_display: env.currencyDisplay } } }),
}))

vi.mock('@/hooks/use-display-locale', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/use-display-locale')>()
  const { resolveDisplayLocale } = await import('@/lib/format')
  return {
    ...actual,
    useDisplayLocale: () => resolveDisplayLocale(env.numberFormat, env.currencyDisplay, 'en-US'),
    useDisplayLocaleSettled: () => env.localeSettled,
    useDisplayLocaleFailed: () => env.localeFailed,
  }
})

vi.mock('@/hooks/use-timezone', () => ({
  useEffectiveTimezone: () => 'Europe/Berlin',
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({
    privacyMode: env.privacyMode,
    togglePrivacyMode: vi.fn(),
    mask: (value: string) => (env.privacyMode ? '•••••' : value),
    MASK: '•••••',
  }),
}))

beforeEach(() => {
  env.currencyDisplay = 'EUR'
  env.privacyMode = false
  env.localeSettled = true
  env.localeFailed = false
  env.numberFormat = undefined
})

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

const pocket = {
  id: 'monitor', user_id: 'user', name: 'Monitor', target_amount: 500,
  current_amount: 40, currency: 'EUR', target_amount_primary: null,
  current_amount_primary: null, target_date: null, tracking_type: 'pocket',
  account_id: 'account', asset_id: null, asset_group_id: null, status: 'active',
  icon: null, color: null, position: 0, metadata_json: null, created_at: '',
  updated_at: '', percentage: 8, monthly_contribution: null, on_track: null,
  account_name: 'Savings', asset_name: null, asset_group_name: null,
} satisfies Goal

describe('pocketAllocationsAreValid', () => {
  it('accepts an empty assignment even when a converted amount is not known', () => {
    expect(pocketAllocationsAreValid([], Number.NaN)).toBe(true)
  })

  it('rejects assignments that exceed the transaction', () => {
    expect(pocketAllocationsAreValid([
      { goal_id: 'a', amount: 60 },
      { goal_id: 'b', amount: 50 },
    ], 100)).toBe(false)
  })

  it('rejects assignments with more than two decimal places', () => {
    expect(pocketAllocationsAreValid([
      { goal_id: 'a', amount: 1.001 },
    ], 10)).toBe(false)
  })
})

it('applies a split from the compact pocket dialog', async () => {
  const queryClient = createTestQueryClient()
  const base = {
    user_id: 'user', target_amount: 500, current_amount: 100, currency: 'EUR',
    target_amount_primary: null, current_amount_primary: null, target_date: null,
    tracking_type: 'pocket', account_id: 'account', asset_id: null,
    asset_group_id: null, status: 'active', icon: null, color: null, position: 0,
    metadata_json: null, created_at: '', updated_at: '', percentage: 20,
    monthly_contribution: null, on_track: null, account_name: 'Savings',
    asset_name: null, asset_group_name: null,
  } satisfies Partial<Goal>
  queryClient.setQueryData(['goals', 'pocket-allocator'], [
    { ...base, id: 'monitor', name: 'Monitor' },
    { ...base, id: 'desk', name: 'Desk' },
  ] as Goal[])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '125' } })
  expect(onChange).not.toHaveBeenCalled()

  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenLastCalledWith([{ goal_id: 'monitor', amount: 125 }])
})

it('blocks over-allocation and discards an unconfirmed draft', async () => {
  const queryClient = createTestQueryClient()
  const goal = {
    id: 'monitor', user_id: 'user', name: 'Monitor', target_amount: 500,
    current_amount: 100, currency: 'EUR', target_amount_primary: null,
    current_amount_primary: null, target_date: null, tracking_type: 'pocket',
    account_id: 'account', asset_id: null, asset_group_id: null, status: 'active',
    icon: null, color: null, position: 0, metadata_json: null, created_at: '',
    updated_at: '', percentage: 20, monthly_contribution: null, on_track: null,
    account_name: 'Savings', asset_name: null, asset_group_name: null,
  } satisfies Goal
  queryClient.setQueryData(['goals', 'pocket-allocator'], [goal])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '225' } })

  expect(screen.getByText('Pocket allocations exceed the transaction amount.')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()

  await user.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(onChange).not.toHaveBeenCalled()
  expect(screen.queryByRole('dialog', { name: 'Pocket allocation' })).not.toBeInTheDocument()
})

it.each([
  { name: 'new debit', value: [], originalAmount: null, maximum: 40, invalid: true },
  { name: 'duplicated debit', value: [{ goal_id: 'monitor', amount: 50 }], originalAmount: null, maximum: 40, invalid: true },
  { name: 'existing debit', value: [{ goal_id: 'monitor', amount: 50 }], originalAmount: -50, maximum: 90, invalid: false },
  { name: 'credit changed to debit', value: [], originalAmount: 50, maximum: 0, invalid: true },
])('uses only the persisted effect when validating a $name', async ({ value, originalAmount, maximum, invalid }) => {
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [pocket])
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="debit"
      transactionAmount={100}
      transactionStatus="posted"
      value={value}
      originalAllocations={originalAmount == null ? [] : [{ goal_id: 'monitor', amount: originalAmount }]}
      onChange={vi.fn()}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: value.length ? 'Edit pockets' : 'Choose pockets' }))
  const input = screen.getByLabelText('Allocation for Monitor')
  fireEvent.change(input, { target: { value: String(maximum) } })
  expect(screen.queryByText('An allocation exceeds the amount available in that pocket.')).not.toBeInTheDocument()
  if (maximum > 0) {
    expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
  }

  fireEvent.change(input, { target: { value: '50' } })
  if (invalid) {
    expect(screen.getByText('An allocation exceeds the amount available in that pocket.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
  } else {
    expect(screen.queryByText('An allocation exceeds the amount available in that pocket.')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
  }
})

it.each([
  { name: 'fully assigned', current: 0, assigned: 100, typed: '100', maximum: 100 },
  { name: 'partly assigned', current: 40, assigned: 60, typed: '90', maximum: 100 },
])('caps a $name withdrawal at the pocket plus what it already carries', async ({ current, assigned, typed, maximum }) => {
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{ ...pocket, current_amount: current }])
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account" transactionType="debit" transactionAmount={100}
      transactionStatus="posted" value={[{ goal_id: 'monitor', amount: assigned }]}
      originalAllocations={[{ goal_id: 'monitor', amount: -assigned }]}
      onChange={vi.fn()}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: typed } })
  expect(screen.queryByText('An allocation exceeds the amount available in that pocket.')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: String(maximum + 1) } })
  expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
})

it('keeps a fully spent pocket available after clearing an edit draft', async () => {
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{ ...pocket, current_amount: 0 }])
  const props = {
    accountId: 'account', transactionType: 'debit' as const,
    transactionAmount: 50, transactionStatus: 'posted' as const,
    originalAllocations: [{ goal_id: 'monitor', amount: -50 }], onChange: vi.fn(),
  }
  const { rerender, user } = renderWithProviders(
    <PocketAllocator {...props} value={[{ goal_id: 'monitor', amount: 50 }]} />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '' } })
  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(props.onChange).toHaveBeenCalledWith([])
  rerender(<PocketAllocator {...props} value={[]} />)

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '50' } })
  expect(screen.queryByText('An allocation exceeds the amount available in that pocket.')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
})

it('counts remaining calendar days in the workspace timezone across a DST change', async () => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-10-24T22:30:00Z'))
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{ ...pocket, target_date: '2026-10-26' }])
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account" transactionType="credit" transactionAmount={100}
      transactionStatus="posted" value={[]} onChange={vi.fn()}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  expect(screen.getByText(t('goals.daysRemaining', { count: 1 }))).toBeInTheDocument()
})

it('applies cent splits whose floating-point sum would exceed the transaction', async () => {
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [
    pocket, { ...pocket, id: 'desk', name: 'Desk' },
  ])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account" transactionType="credit" transactionAmount={0.3}
      transactionStatus="posted" value={[]} onChange={onChange}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '0.1' } })
  fireEvent.change(screen.getByLabelText('Allocation for Desk'), { target: { value: '0.2' } })
  await user.click(screen.getByRole('button', { name: 'Apply' }))

  expect(onChange).toHaveBeenCalledWith([
    { goal_id: 'monitor', amount: 0.1 }, { goal_id: 'desk', amount: 0.2 },
  ])
})

it.each(['ignored', 'pending'] as const)('allows clearing allocations on an %s transaction', async state => {
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [pocket])
  const onChange = vi.fn()
  const props = {
    accountId: 'account', transactionType: 'credit' as const, transactionAmount: 50,
    transactionStatus: state === 'pending' ? 'pending' as const : 'posted' as const,
    isIgnored: state === 'ignored', onChange,
  }
  const { rerender, user } = renderWithProviders(
    <PocketAllocator {...props} value={[{ goal_id: 'monitor', amount: 20 }]} />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '' } })
  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenCalledWith([])

  rerender(<PocketAllocator {...props} value={[]} />)
  expect(screen.getByRole('button', { name: 'Choose pockets' })).toBeDisabled()
})

it('filters pockets without losing draft allocations', async () => {
  const queryClient = createTestQueryClient()
  const base = {
    user_id: 'user', target_amount: 500, current_amount: 100, currency: 'EUR',
    target_amount_primary: null, current_amount_primary: null, target_date: null,
    tracking_type: 'pocket', account_id: 'account', asset_id: null,
    asset_group_id: null, status: 'active', icon: null, color: null, position: 0,
    metadata_json: null, created_at: '', updated_at: '', percentage: 20,
    monthly_contribution: null, on_track: null, account_name: 'Savings',
    asset_name: null, asset_group_name: null,
  } satisfies Partial<Goal>
  queryClient.setQueryData(['goals', 'pocket-allocator'], [
    { ...base, id: 'monitor', name: 'Monitor' },
    { ...base, id: 'holiday', name: 'Holiday' },
  ] as Goal[])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '75' } })
  await user.type(screen.getByRole('searchbox', { name: 'Search pockets...' }), 'holiday')

  expect(screen.queryByLabelText('Allocation for Monitor')).not.toBeInTheDocument()
  expect(screen.getByLabelText('Allocation for Holiday')).toBeInTheDocument()

  await user.clear(screen.getByRole('searchbox', { name: 'Search pockets...' }))
  expect(screen.getByLabelText('Allocation for Monitor')).toHaveValue('75')
})

it('does not fetch goals or render when the goals module is disabled', () => {
  const listGoals = vi.spyOn(goalsApi, 'list').mockResolvedValue([pocket])
  const workspace = { canWrite: true, hasModule: (id: ModuleId) => id !== 'goals' }

  renderWithProviders(
    <WorkspaceContext.Provider
      value={workspace as unknown as React.ContextType<typeof WorkspaceContext>}
    >
      <PocketAllocator
        accountId="account"
        transactionType="credit"
        transactionAmount={100}
        transactionStatus="posted"
        value={[]}
        onChange={vi.fn()}
      />
    </WorkspaceContext.Provider>,
  )

  expect(listGoals).not.toHaveBeenCalled()
  expect(screen.queryByText(t('goals.transactionAllocation'))).not.toBeInTheDocument()
})

it.each([
  { currency: 'USD', invalidInput: '1.001', validInput: '1.25', expected: 1.25 },
  { currency: 'EUR', invalidInput: '1,001', validInput: '1,25', expected: 1.25 },
])('rejects sub-cent precision "$invalidInput" ($currency) before Apply and accepts "$validInput"', async ({
  currency,
  invalidInput,
  validInput,
  expected,
}) => {
  env.currencyDisplay = currency
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{ ...pocket, currency }])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={10}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  const input = screen.getByLabelText('Allocation for Monitor')
  fireEvent.change(input, { target: { value: invalidInput } })

  expect(input).toHaveAttribute('aria-invalid', 'true')
  expect(screen.getByRole('alert')).toHaveTextContent(t('goals.allocationMaxDecimals'))
  expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
  expect(onChange).not.toHaveBeenCalled()

  fireEvent.change(input, { target: { value: validInput } })
  expect(screen.queryByText(t('goals.allocationMaxDecimals'))).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()

  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenCalledWith([{ goal_id: 'monitor', amount: expected }])
})

it('masks totals, pocket details, and saved assignment inputs in privacy mode until explicitly revealed', async () => {
  env.privacyMode = true
  env.currencyDisplay = 'USD'
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{
    ...pocket,
    currency: 'USD',
    monthly_contribution: 25,
  }])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      value={[{ goal_id: 'monitor', amount: 50 }]}
      originalAllocations={[{ goal_id: 'monitor', amount: 50 }]}
      onChange={onChange}
    />,
    { queryClient },
  )

  // Inline summary hides allocated and remaining amounts.
  expect(screen.getByText(/Allocated:/)).toHaveTextContent('•••••')
  expect(screen.getByText(/Remaining:/)).toHaveTextContent('•••••')
  expect(document.body).not.toHaveTextContent('50.00')
  expect(document.body).not.toHaveTextContent('150.00')

  // Opening the dialog keeps saved amounts and pocket details hidden behind read-only masked inputs.
  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  const input = screen.getByLabelText('Allocation for Monitor')
  expect(input).toHaveValue('•••••')
  expect(input).toHaveAttribute('readonly')
  expect(screen.getByText(t('goals.privacyHiddenHint'))).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
  expect(document.body).not.toHaveTextContent('8%')
  expect(document.body).not.toHaveTextContent('$40.00')
  expect(document.body).not.toHaveTextContent('$500.00')
  expect(document.body).not.toHaveTextContent('$25.00')

  // Show/Hide button flips its own label and does not set aria-pressed.
  const showButton = screen.getByRole('button', { name: t('privacy.show') })
  expect(showButton).not.toHaveAttribute('aria-pressed')

  // Explicitly revealing makes saved values and pocket row details visible and editable.
  await user.click(showButton)
  const hideButton = screen.getByRole('button', { name: t('privacy.hide') })
  expect(hideButton).not.toHaveAttribute('aria-pressed')
  expect(screen.getByLabelText('Allocation for Monitor')).toHaveValue('50')
  expect(screen.getByLabelText('Allocation for Monitor')).not.toHaveAttribute('readonly')
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
  expect(document.body).toHaveTextContent('8%')
  expect(document.body).toHaveTextContent('$40.00')
  expect(document.body).toHaveTextContent('$500.00')
  expect(document.body).toHaveTextContent('$25.00')

  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '75' } })
  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenCalledWith([{ goal_id: 'monitor', amount: 75 }])

  // Reopening resets reveal state back to hidden.
  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  expect(screen.getByLabelText('Allocation for Monitor')).toHaveValue('•••••')
  expect(screen.getByLabelText('Allocation for Monitor')).toHaveAttribute('readonly')
})

it('keeps typed amounts editable on a new transaction in privacy mode while masking stored pocket details until revealed', async () => {
  env.privacyMode = true
  env.currencyDisplay = 'USD'
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{
    ...pocket,
    currency: 'USD',
    monthly_contribution: 25,
  }])
  const onChange = vi.fn()
  const { rerender, user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  expect(screen.getByText(/Allocated:/)).toHaveTextContent('$0.00')
  expect(screen.getByText(/Remaining:/)).toHaveTextContent('$200.00')

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  // Draft totals and inputs stay visible and editable, but stored pocket balances/targets/monthly
  // contributions and the progress bar fill stay masked until explicitly revealed.
  const showButton = screen.getByRole('button', { name: t('privacy.show') })
  expect(showButton).toBeInTheDocument()
  expect(document.body).not.toHaveTextContent('8%')
  expect(document.body).not.toHaveTextContent('$40.00')
  expect(document.body).not.toHaveTextContent('$500.00')
  expect(document.body).not.toHaveTextContent('$25.00')
  const progressBar = screen.getByRole('dialog').querySelector('.bg-primary') as HTMLElement
  expect(progressBar).toHaveStyle({ width: '0%' })

  const draftInput = screen.getByLabelText('Allocation for Monitor')
  expect(draftInput).not.toHaveAttribute('readonly')
  fireEvent.change(draftInput, { target: { value: '60' } })
  expect(screen.getAllByText('$60.00').length).toBeGreaterThan(0)
  expect(screen.getAllByText('$140.00').length).toBeGreaterThan(0)

  // Explicitly revealing displays the stored pocket details and progress bar width.
  await user.click(showButton)
  expect(document.body).toHaveTextContent('8%')
  expect(document.body).toHaveTextContent('$40.00')
  expect(document.body).toHaveTextContent('$500.00')
  expect(document.body).toHaveTextContent('$25.00')
  expect(progressBar).toHaveStyle({ width: '8%' })

  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenCalledWith([{ goal_id: 'monitor', amount: 60 }])

  // Reopening an unsaved draft keeps typed amounts visible and editable and re-masks stored pocket details.
  rerender(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      value={[{ goal_id: 'monitor', amount: 60 }]}
      onChange={onChange}
    />,
  )
  expect(screen.getByText(/Allocated:/)).toHaveTextContent('$60.00')
  expect(screen.getByText(/Remaining:/)).toHaveTextContent('$140.00')
  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  const input = screen.getByLabelText('Allocation for Monitor')
  expect(input).toHaveValue('60')
  expect(input).not.toHaveAttribute('readonly')
  expect(document.body).not.toHaveTextContent('$40.00')
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
})

it('gates draft entry until the display number format settles', async () => {
  env.currencyDisplay = 'USD'
  env.localeSettled = false
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{ ...pocket, currency: 'USD' }])
  const onChange = vi.fn()
  const { rerender, user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={2000}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  expect(screen.getByRole('button', { name: 'Choose pockets' })).toBeDisabled()

  env.numberFormat = 'dot_comma'
  env.localeSettled = true
  rerender(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={2000}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
  )

  const trigger = screen.getByRole('button', { name: 'Choose pockets' })
  expect(trigger).toBeEnabled()
  await user.click(trigger)
  fireEvent.change(screen.getByLabelText('Allocation for Monitor'), { target: { value: '1.000' } })
  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenCalledWith([{ goal_id: 'monitor', amount: 1000 }])
})

it('rejects ambiguous 3-digit separator inputs when the number-format request fails', async () => {
  env.currencyDisplay = 'USD'
  env.localeSettled = true
  env.localeFailed = true
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{ ...pocket, currency: 'USD' }])
  const onChange = vi.fn()
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={2000}
      transactionStatus="posted"
      value={[]}
      onChange={onChange}
    />,
    { queryClient },
  )

  await user.click(screen.getByRole('button', { name: 'Choose pockets' }))
  const input = screen.getByLabelText('Allocation for Monitor')
  fireEvent.change(input, { target: { value: '1.000' } })
  expect(input).toHaveAttribute('aria-invalid', 'true')
  expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
  expect(onChange).not.toHaveBeenCalled()

  // Unambiguous integer input still works when the format request failed.
  fireEvent.change(input, { target: { value: '125' } })
  expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
  await user.click(screen.getByRole('button', { name: 'Apply' }))
  expect(onChange).toHaveBeenCalledWith([{ goal_id: 'monitor', amount: 125 }])
})

it('respects hideAmounts=false when the parent dialog already revealed privacy amounts', async () => {
  env.privacyMode = true
  env.currencyDisplay = 'USD'
  const queryClient = createTestQueryClient()
  queryClient.setQueryData(['goals', 'pocket-allocator'], [{
    ...pocket,
    currency: 'USD',
    monthly_contribution: 25,
  }])
  const { user } = renderWithProviders(
    <PocketAllocator
      accountId="account"
      transactionType="credit"
      transactionAmount={200}
      transactionStatus="posted"
      hideAmounts={false}
      value={[{ goal_id: 'monitor', amount: 50 }]}
      originalAllocations={[{ goal_id: 'monitor', amount: 50 }]}
      onChange={vi.fn()}
    />,
    { queryClient },
  )

  expect(screen.getByText(/Allocated:/)).toHaveTextContent('$50.00')
  expect(screen.getByText(/Remaining:/)).toHaveTextContent('$150.00')

  await user.click(screen.getByRole('button', { name: 'Edit pockets' }))
  expect(screen.queryByRole('button', { name: t('privacy.show') })).not.toBeInTheDocument()
  const input = screen.getByLabelText('Allocation for Monitor')
  expect(input).toHaveValue('50')
  expect(input).not.toHaveAttribute('readonly')
  expect(document.body).toHaveTextContent('8%')
  expect(document.body).toHaveTextContent('$40.00')
  expect(document.body).toHaveTextContent('$25.00')
})
