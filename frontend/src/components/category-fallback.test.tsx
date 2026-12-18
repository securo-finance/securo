import { fireEvent, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { CategoryFallbackRow } from '@/components/category-fallback-row'
import { CategorySuggestionsQueue } from '@/components/category-suggestions-queue'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  info: { get: vi.fn() },
  categoryFallback: {
    get: vi.fn(),
    update: vi.fn(),
    runNow: vi.fn(),
    suggestions: vi.fn(),
    accept: vi.fn(),
    reject: vi.fn(),
    decide: vi.fn(),
    similar: vi.fn(),
  },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
  rules: { create: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

const settings = {
  agent_id: null,
  mode: 'suggest',
  agents: [{ id: 'a1', name: 'Categorizer', model: 'local-model' }],
  agent_name: null,
  agent_is_mine: true,
  waiting: 4,
  older: 4,
  pending: 0,
  last_run_at: null,
}

const suggestion = {
  transaction_id: 't1',
  description: 'STARBUCKS STORE 1123',
  payee: null,
  date: '2026-12-04',
  amount: '6.85',
  type: 'debit' as const,
  currency: 'USD',
  category_id: 'c1',
  category_name: 'Food & Dining',
  confidence: 92,
}

beforeEach(() => {
  vi.clearAllMocks()
  api.info.get.mockResolvedValue({ features: { agents: true, category_fallback: true, category_fallback_settings: true } })
  api.categoryFallback.get.mockResolvedValue(settings)
  api.categoryFallback.update.mockImplementation(async (body) => ({ ...settings, ...body, agent_name: 'Categorizer' }))
  api.categoryFallback.suggestions.mockResolvedValue([suggestion])
  api.categoryFallback.accept.mockResolvedValue({ changed: 1, rule_hints: [] })
  api.categoryFallback.decide.mockResolvedValue({ changed: 1, rule_hints: [] })
  api.categoryFallback.similar.mockResolvedValue({ transactions: [], total: 0 })
  api.categories.list.mockResolvedValue([
    { id: 'c1', name: 'Food & Dining', icon: 'utensils', color: '#f00', group_id: null, is_hidden: false },
  ])
  api.categoryGroups.list.mockResolvedValue([])
  api.categoryFallback.reject.mockResolvedValue({ rejected: 1 })
})

describe('CategoryFallbackRow', () => {
  it('leaves transactions uncategorized until an agent is picked', async () => {
    renderWithProviders(<CategoryFallbackRow canWrite />)
    expect(await screen.findByText(t('categoryFallback.title'))).toBeInTheDocument()
    expect(screen.queryByLabelText(t('categoryFallback.agent'))).not.toBeInTheDocument()

    fireEvent.click(screen.getByText(t('categoryFallback.askAgent')))
    await waitFor(() => expect(api.categoryFallback.update).toHaveBeenCalled())
    expect(api.categoryFallback.update.mock.calls[0][0]).toEqual({ agent_id: 'a1', mode: 'suggest' })
    expect(await screen.findByLabelText(t('categoryFallback.agent'))).toBeInTheDocument()
    expect(screen.getByText(t('categoryFallback.runNow', { count: 4 }))).toBeInTheDocument()
  })

  it('only describes the choice to someone who cannot change it', async () => {
    api.categoryFallback.get.mockResolvedValue({ ...settings, agent_id: 'a2', agent_name: 'Theirs', agent_is_mine: false })
    renderWithProviders(<CategoryFallbackRow canWrite={false} />)
    expect(await screen.findByText(t('categoryFallback.readOnlyAgent', { name: 'Theirs' }))).toBeInTheDocument()
    expect(screen.queryByText(t('categoryFallback.leaveUncategorized'))).not.toBeInTheDocument()
  })
})

const similarOne = {
  transaction_id: 't2', description: 'STARBUCKS STORE 1187', payee: null, date: '2026-11-20',
  amount: '5.10', type: 'debit' as const, currency: 'USD', suggested_category_id: null,
}

describe('CategorySuggestionsQueue', () => {
  it('lists what waits and accepts one', async () => {
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    expect(await screen.findByText('STARBUCKS STORE 1123')).toBeInTheDocument()
    // The agent's category opens in the picker, ready to keep or change.
    expect(await screen.findByText('Food & Dining')).toBeInTheDocument()
    // Once accepted, nothing waits: the row has to leave the list.
    api.categoryFallback.suggestions.mockResolvedValue([])
    fireEvent.click(screen.getByRole('button', { name: t('categoryFallback.accept') }))
    await waitFor(() => expect(api.categoryFallback.decide).toHaveBeenCalled())
    expect(api.categoryFallback.similar).toHaveBeenCalledWith('t1')
    expect(api.categoryFallback.decide.mock.calls[0][0]).toEqual([{ transaction_id: 't1', category_id: 'c1' }])
    await waitFor(() => expect(screen.queryByText('STARBUCKS STORE 1123')).not.toBeInTheDocument())
  })

  it('shows a debit as negative in red and a credit as positive in green', async () => {
    api.categoryFallback.suggestions.mockResolvedValue([
      suggestion,
      { ...suggestion, transaction_id: 't3', description: 'PAYROLL ACME', amount: '1200.00', type: 'credit' as const },
    ])
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    const debit = await screen.findByText('\u2212$6.85')
    expect(debit).toHaveClass('text-rose-500')
    const credit = await screen.findByText('+$1,200.00')
    expect(credit).toHaveClass('text-emerald-600')
  })

  it('keeps the description and both buttons on a phone screen', async () => {
    // jsdom has no layout, so this pins the classes that make the row fit
    // at 320-390px: the description wraps to two lines instead of one
    // cut-off line, the amount gets a line of its own, and the picker and
    // buttons share the next one, the picker taking what the buttons leave.
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    const description = await screen.findByText('STARBUCKS STORE 1123')
    expect(description).toHaveClass('line-clamp-2', 'sm:line-clamp-1')
    expect(description).not.toHaveClass('truncate')
    const reject = screen.getByRole('button', { name: t('categoryFallback.reject') })
    const actions = reject.closest('div.flex') as HTMLElement
    expect(actions).toHaveClass('w-full', 'flex-wrap', 'sm:w-auto', 'sm:flex-nowrap', 'sm:shrink-0')
    expect(actions).not.toHaveClass('shrink-0')
    expect(reject).toHaveClass('shrink-0')
    // A long amount sits on its own line on a phone instead of eating the
    // picker's width, and joins the row again from sm up.
    const amount = actions.firstElementChild as HTMLElement
    expect(amount).toHaveClass('basis-full', 'sm:basis-auto')
    // The picker gives way on a phone and keeps its fixed width from sm up.
    const picker = document.querySelector('[aria-labelledby^="category-for-"]') as HTMLElement
    expect(picker).toHaveClass('min-w-0', 'flex-1', 'sm:w-48', 'sm:flex-none')
    expect(picker).not.toHaveClass('w-48')
  })

  it('keeps the category list usable when the picker shrinks', async () => {
    // The list follows the trigger's width, which can be narrow on a
    // phone, so it carries a floor of its own.
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    await screen.findByText('STARBUCKS STORE 1123')
    fireEvent.click(document.querySelector('[aria-labelledby^="category-for-"]') as HTMLElement)
    const list = await waitFor(() => {
      const el = document.querySelector('[data-slot="popover-content"]')
      expect(el).not.toBeNull()
      return el as HTMLElement
    })
    expect(list).toHaveClass('min-w-56', 'w-[var(--radix-popover-trigger-width)]')
  })

  it('offers to file the similar ones along with it', async () => {
    api.categoryFallback.similar.mockResolvedValue({ transactions: [similarOne], total: 1 })
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.accept') }))
    expect(await screen.findByText('STARBUCKS STORE 1187')).toBeInTheDocument()
    expect(api.categoryFallback.decide).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: t('categoryFallback.applyToAll', { count: 2 }) }))
    await waitFor(() => expect(api.categoryFallback.decide).toHaveBeenCalled())
    expect(api.categoryFallback.decide.mock.calls[0][0]).toEqual([
      { transaction_id: 't1', category_id: 'c1' },
      { transaction_id: 't2', category_id: 'c1' },
    ])
  })

  it('files only this one when asked', async () => {
    api.categoryFallback.similar.mockResolvedValue({ transactions: [similarOne], total: 1 })
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.accept') }))
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.onlyThisOne') }))
    await waitFor(() => expect(api.categoryFallback.decide).toHaveBeenCalled())
    expect(api.categoryFallback.decide.mock.calls[0][0]).toEqual([{ transaction_id: 't1', category_id: 'c1' }])
  })

  it('files nothing when the lookup for similar ones fails', async () => {
    api.categoryFallback.similar.mockRejectedValue(new Error('network'))
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.accept') }))
    await waitFor(() => expect(api.categoryFallback.similar).toHaveBeenCalled())
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(api.categoryFallback.decide).not.toHaveBeenCalled()
  })

  it('locks the row while the lookup runs', async () => {
    let finish: (value: unknown) => void = () => {}
    api.categoryFallback.similar.mockReturnValue(new Promise((resolve) => { finish = resolve }))
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.accept') }))
    await waitFor(() => expect(screen.getByRole('button', { name: t('categoryFallback.reject') })).toBeDisabled())
    expect(screen.getByRole('button', { name: /Food & Dining/ })).toBeDisabled()
    finish({ transactions: [], total: 0 })
    await waitFor(() => expect(api.categoryFallback.decide).toHaveBeenCalled())
    expect(api.categoryFallback.reject).not.toHaveBeenCalled()
  })

  it('files the similar ones past the first page', async () => {
    api.categoryFallback.similar
      .mockResolvedValueOnce({ transactions: [similarOne], total: 2 })
      .mockResolvedValueOnce({ transactions: [{ ...similarOne, transaction_id: 't3' }], total: 1 })
      .mockResolvedValue({ transactions: [], total: 0 })
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.accept') }))
    let finishSecond: (value: unknown) => void = () => {}
    api.categoryFallback.decide
      .mockResolvedValueOnce({ changed: 2, rule_hints: [] })
      .mockReturnValueOnce(new Promise((resolve) => { finishSecond = resolve }))
    const applyAll = await screen.findByRole('button', { name: t('categoryFallback.applyToAll', { count: 3 }) })
    fireEvent.click(applyAll)
    await waitFor(() => expect(api.categoryFallback.decide).toHaveBeenCalledTimes(2))
    expect(api.categoryFallback.decide.mock.calls[1][0]).toEqual([{ transaction_id: 't3', category_id: 'c1' }])
    // Still filing until the second page answers: the row stays, the button waits.
    expect(applyAll).toBeDisabled()
    expect(screen.getByText('STARBUCKS STORE 1123')).toBeInTheDocument()
    api.categoryFallback.suggestions.mockResolvedValue([])
    finishSecond({ changed: 1, rule_hints: [] })
    await waitFor(() => expect(screen.queryByText('STARBUCKS STORE 1123')).not.toBeInTheDocument())
  })

  it('shows what was filed when a later page fails', async () => {
    api.categoryFallback.similar
      .mockResolvedValueOnce({ transactions: [similarOne], total: 2 })
      .mockRejectedValue(new Error('network'))
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    fireEvent.click(await screen.findByRole('button', { name: t('categoryFallback.accept') }))
    const applyAll = await screen.findByRole('button', { name: t('categoryFallback.applyToAll', { count: 3 }) })
    api.categoryFallback.suggestions.mockResolvedValue([])
    fireEvent.click(applyAll)
    // The first page was filed: the list refreshes and the row leaves.
    await waitFor(() => expect(screen.queryByText('STARBUCKS STORE 1123')).not.toBeInTheDocument())
    expect(api.categoryFallback.decide).toHaveBeenCalledTimes(1)
  })

  it('shows a viewer the suggestion without a picker', async () => {
    renderWithProviders(<CategorySuggestionsQueue canWrite={false} />)
    expect(await screen.findByText('Food & Dining')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('categoryFallback.accept') })).not.toBeInTheDocument()
    expect(api.categories.list).not.toHaveBeenCalled()
  })

  it('shows nothing when nothing waits', async () => {
    api.categoryFallback.suggestions.mockResolvedValue([])
    const { container } = renderWithProviders(<CategorySuggestionsQueue canWrite />)
    await waitFor(() => expect(api.categoryFallback.suggestions).toHaveBeenCalled())
    expect(container.querySelector('[data-testid="category-suggestions-queue"]')).toBeNull()
  })

  it('asks for nothing when the feature is off', async () => {
    api.info.get.mockResolvedValue({ features: { agents: true, category_fallback: false } })
    renderWithProviders(<CategorySuggestionsQueue canWrite />)
    await waitFor(() => expect(api.info.get).toHaveBeenCalled())
    expect(api.categoryFallback.suggestions).not.toHaveBeenCalled()
  })
})

describe('CategoryFallbackRow choices', () => {
  it('keeps the picked agent when "Ask an agent" is clicked again', async () => {
    api.categoryFallback.get.mockResolvedValue({
      ...settings,
      agent_id: 'a2',
      agent_name: 'Second',
      agents: [...settings.agents, { id: 'a2', name: 'Second', model: null }],
    })
    renderWithProviders(<CategoryFallbackRow canWrite />)
    fireEvent.click(await screen.findByText(t('categoryFallback.askAgent')))
    // Give a write every chance to start before saying it never did.
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(api.categoryFallback.update).not.toHaveBeenCalled()
    expect(screen.getByLabelText(t('categoryFallback.agent'))).toHaveValue('a2')
  })

  it('shows the mode of another member\'s agent without offering to change it', async () => {
    api.categoryFallback.get.mockResolvedValue({ ...settings, agent_id: 'a9', agent_name: 'Theirs', agent_is_mine: false, mode: 'apply' })
    renderWithProviders(<CategoryFallbackRow canWrite />)
    expect(await screen.findByText(t('categoryFallback.modeApply'))).toBeInTheDocument()
    expect(screen.queryByText(t('categoryFallback.modeSuggest'))).not.toBeInTheDocument()
  })
})
