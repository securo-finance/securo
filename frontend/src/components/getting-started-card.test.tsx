import { beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { GettingStartedCard } from '@/components/getting-started-card'
import { AssistantContext } from '@/contexts/assistant-context'
import { renderWithProviders } from '@/test/utils'
import type { GettingStartedProgress, User } from '@/types'

const api = vi.hoisted(() => ({
  auth: { updateMe: vi.fn() },
  connections: { getProviders: vi.fn() },
  dashboard: { gettingStarted: vi.fn() },
  onboarding: { get: vi.fn(), discovery: vi.fn() },
}))
vi.mock('@/lib/api', () => api)

const ACCOUNT: User = {
  id: 'u-1',
  email: 'ana@example.com',
  is_active: true,
  is_superuser: false,
  is_verified: true,
  is_2fa_enabled: false,
  preferences: { language: 'en', getting_started: 'active' },
}
const auth = vi.hoisted(() => ({ user: null as User | null, updateUser: vi.fn() }))
vi.mock('@/contexts/auth-context', async () => {
  const { useSyncExternalStore } = await import('react')
  const listeners = new Set<() => void>()
  const subscribe = (fn: () => void) => { listeners.add(fn); return () => listeners.delete(fn) }
  // Saving the user re-renders, like the real context, so a dismissal can be seen.
  const updateUser = (next: User) => { auth.updateUser(next); auth.user = next; listeners.forEach((fn) => fn()) }
  return { useAuth: () => ({ user: useSyncExternalStore(subscribe, () => auth.user), updateUser }) }
})
const ws = vi.hoisted(() => ({ canWrite: true, canManage: true, hasModule: () => true }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ws }))

const NONE: GettingStartedProgress = {
  accounts: false,
  transactions: false,
  bank_connection: false,
  budget: false,
  goal: false,
  shared: false,
}

beforeEach(() => {
  vi.clearAllMocks()
  auth.user = ACCOUNT
  ws.canWrite = true
  ws.canManage = true
  api.dashboard.gettingStarted.mockResolvedValue(NONE)
  api.connections.getProviders.mockResolvedValue([])
  api.onboarding.get.mockResolvedValue({ answers: null })
  api.onboarding.discovery.mockResolvedValue({ intent: null, state: 'no_data', finding: null })
  api.auth.updateMe.mockImplementation(async (body: Partial<User>) => ({ ...ACCOUNT, ...body }))
})

describe('GettingStartedCard', () => {
  it('lists the steps with links and the progress', async () => {
    api.dashboard.gettingStarted.mockResolvedValue({ ...NONE, accounts: true })
    renderWithProviders(<GettingStartedCard />)

    expect(await screen.findByText("Welcome! Let's set up your Securo")).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Bring in your transactions/ })).toHaveAttribute('href', '/import')
    // Five steps without a configured bank provider; one is done.
    expect(screen.getAllByText('1 of 5')).not.toHaveLength(0)
    expect(screen.queryByText('Connect your bank')).not.toBeInTheDocument()
  })

  it('offers bank sync as optional when a provider is configured', async () => {
    api.connections.getProviders.mockResolvedValue([{ name: 'p', display_name: 'P', description: '', flow_type: 'oauth', configured: true }])
    renderWithProviders(<GettingStartedCard />)

    expect(await screen.findByText('Connect your bank')).toBeInTheDocument()
    expect(screen.getAllByText('Optional')).toHaveLength(2)
  })

  it('starts on the bank, required, for who chose to connect it in the welcome', async () => {
    api.connections.getProviders.mockResolvedValue([{ name: 'p', display_name: 'P', description: '', flow_type: 'oauth', configured: true }])
    api.onboarding.get.mockResolvedValue({ answers: { audience: 'personal', intents: [], numbers: 'accounts' } })
    renderWithProviders(<GettingStartedCard />)

    const next = await screen.findByRole('link', { current: 'step' })
    expect(next).toHaveTextContent('Connect your bank')
    expect(next).toHaveAttribute('href', '/accounts')
    expect(screen.queryByText('Add your accounts')).not.toBeInTheDocument()
    // Only inviting someone stays optional.
    expect(screen.getAllByText('Optional')).toHaveLength(1)
  })

  it('shows nothing for an account that did not go through the welcome', async () => {
    auth.user = { ...ACCOUNT, preferences: { language: 'en' } }
    const { container } = renderWithProviders(<GettingStartedCard />)

    await new Promise((r) => setTimeout(r, 0))
    expect(container).toBeEmptyDOMElement()
    expect(api.dashboard.gettingStarted).not.toHaveBeenCalled()
  })

  it('shows nothing to someone who cannot write in the workspace', async () => {
    ws.canWrite = false
    const { container } = renderWithProviders(<GettingStartedCard />)

    await new Promise((r) => setTimeout(r, 0))
    expect(container).toBeEmptyDOMElement()
  })

  it('hides itself for good from the close button', async () => {
    const { user } = renderWithProviders(<GettingStartedCard />)

    await user.click(await screen.findByRole('button', { name: 'Hide first steps' }))

    await waitFor(() => expect(screen.queryByText("Welcome! Let's set up your Securo")).not.toBeInTheDocument())

    await waitFor(() =>
      expect(api.auth.updateMe).toHaveBeenCalledWith({
        preferences: { language: 'en', getting_started: 'hidden' },
      }),
    )
    expect(auth.updateUser).toHaveBeenCalledWith(
      expect.objectContaining({ preferences: expect.objectContaining({ getting_started: 'hidden' }) }),
    )
  })

  it('celebrates once every required step is done, leaving the optional ones', async () => {
    api.dashboard.gettingStarted.mockResolvedValue({ ...NONE, accounts: true, transactions: true, budget: true, goal: true })
    const { user } = renderWithProviders(<GettingStartedCard />)

    expect(await screen.findByText("You're set up")).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByText("You're set up")).not.toBeInTheDocument())
    await waitFor(() =>
      expect(api.auth.updateMe).toHaveBeenCalledWith({
        preferences: { language: 'en', getting_started: 'done' },
      }),
    )
  })

  it('shows the first finding of their own once there is data', async () => {
    // The finding is December's: say so from December, whenever this runs.
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-15T12:00:00'))
    onTestFinished(() => { vi.useRealTimers() })
    api.dashboard.gettingStarted.mockResolvedValue({ ...NONE, accounts: true, transactions: true })
    api.onboarding.get.mockResolvedValue({ answers: { intents: ['spending'] } })
    api.onboarding.discovery.mockResolvedValue({
      intent: 'spending',
      state: 'with_data',
      finding: { kind: 'top_category', month: '2026-12', category: 'Delivery', amount: 420, share: 40, next_category: 'Groceries', ratio: 2.1, currency: 'USD' },
    })
    renderWithProviders(<GettingStartedCard />)

    expect(await screen.findByText('Delivery took $420.00 this month, 2.1x what went to Groceries.')).toBeInTheDocument()
    // Spending brings the budget forward, right after the data steps.
    const titles = screen.getAllByRole('link').map((a) => a.textContent ?? '')
    expect(titles[2]).toContain('Set a budget')
  })

  it('names the month when the finding is from last month', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-05T12:00:00'))
    try {
      api.dashboard.gettingStarted.mockResolvedValue({ ...NONE, accounts: true, transactions: true })
      api.onboarding.discovery.mockResolvedValue({
        intent: 'spending',
        state: 'with_data',
        finding: { kind: 'top_category', month: '2026-11', category: 'Groceries', amount: 420, share: 40, currency: 'USD' },
      })
      renderWithProviders(<GettingStartedCard />)

      expect(await screen.findByText('Groceries took $420.00 in November.')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('welcomes by name and points at the step to do now', async () => {
    auth.user = { ...ACCOUNT, preferences: { ...ACCOUNT.preferences, display_name: 'Ana Souza' } }
    api.dashboard.gettingStarted.mockResolvedValue({ ...NONE, accounts: true })
    renderWithProviders(<GettingStartedCard />)

    expect(await screen.findByText("Welcome, Ana! Let's set up your Securo")).toBeInTheDocument()
    const next = screen.getByRole('link', { current: 'step' })
    // Accounts are done: the transactions come next, with a clear way in.
    expect(next).toHaveTextContent('Bring in your transactions')
    expect(next).toHaveTextContent('Next step')
    expect(next).toHaveTextContent('Start')
    expect(next).toHaveAttribute('href', '/import')
  })

  it('offers the assistant when there is one', async () => {
    const open = vi.fn()
    const { user } = renderWithProviders(
      <AssistantContext.Provider value={{ available: true, ask: vi.fn(), open }}>
        <GettingStartedCard />
      </AssistantContext.Provider>,
    )

    await user.click(await screen.findByRole('button', { name: 'Ask the assistant' }))
    expect(open).toHaveBeenCalled()
  })

  it('does not offer an assistant that is not there', async () => {
    renderWithProviders(<GettingStartedCard />)

    await screen.findByText("Welcome! Let's set up your Securo")
    expect(screen.queryByRole('button', { name: 'Ask the assistant' })).not.toBeInTheDocument()
  })

  it('asks a couple to invite the partner', async () => {
    api.onboarding.get.mockResolvedValue({ answers: { audience: 'couple', intents: ['household'] } })
    api.dashboard.gettingStarted.mockResolvedValue({ ...NONE, accounts: true, transactions: true })
    renderWithProviders(<GettingStartedCard />)

    const next = await screen.findByRole('link', { current: 'step' })
    expect(next).toHaveTextContent('Invite your partner')
    expect(next).toHaveTextContent("You'll both see the same numbers, each with your own login.")
    expect(next).toHaveAttribute('href', '/workspace/settings')
  })
})
