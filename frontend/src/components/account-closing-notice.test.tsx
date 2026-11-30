import { useState, type ReactNode } from 'react'
import { act, fireEvent, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { AuthContext } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { WorkspaceProvider } from '@/contexts/workspace-provider'
import { renderWithProviders } from '@/test/utils'
import type { User, Workspace } from '@/types'

import { AccountClosingNotice } from './account-closing-notice'

const workspacesApi = vi.hoisted(() => ({ list: vi.fn() }))
const authApi = vi.hoisted(() => ({ me: vi.fn() }))
vi.mock('@/lib/api', () => ({ workspaces: workspacesApi, auth: authApi, WORKSPACE_STORAGE_KEY: 'workspace_id' }))

const owned = {
  id: 'ws-1',
  name: 'Personal',
  kind: 'personal',
  role: 'owner',
  status: 'active',
  enabled_modules: ['transactions'],
} as Workspace

/** Keeps the user in state, so `updateUser` reaches everything that reads it. */
function TestAuth({ initial, children }: { initial: User; children: ReactNode }) {
  const [user, setUser] = useState<User | null>(initial)
  const value = {
    user,
    token: user ? 'jwt' : null,
    isLoading: false,
    sessionUnreachable: false,
    retrySession: () => {},
    login: async () => ({ requires_2fa: false }),
    verify2fa: async () => {},
    loginWithToken: () => {},
    register: async () => {},
    updateUser: setUser,
    logout: () => setUser(null),
  }
  return (
    <AuthContext.Provider value={value}>
      <button onClick={() => setUser(null)}>sign out</button>
      <button onClick={() => setUser(account('u2', null))}>sign in as u2</button>
      {children}
    </AuthContext.Provider>
  )
}

function Shell() {
  const { canWrite } = useWorkspace()
  return (
    <>
      <span>{canWrite ? 'writable' : 'read only'}</span>
      <AccountClosingNotice />
    </>
  )
}

function account(id: string, closingOn: string | null) {
  return { id, email: `${id}@example.com`, closing_on: closingOn } as unknown as User
}

async function renderShell(user: User) {
  renderWithProviders(
    <TestAuth initial={user}>
      <WorkspaceProvider>
        <Shell />
      </WorkspaceProvider>
    </TestAuth>,
  )
  await act(async () => {})
}

async function comeBackToTab() {
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  workspacesApi.list.mockResolvedValue([owned])
  vi.useFakeTimers({ shouldAdvanceTime: true })
})

afterEach(() => {
  vi.useRealTimers()
})

it('shows the closing day and turns an owned workspace read only', async () => {
  await renderShell(account('u1', '2026-12-31'))

  const notice = await screen.findByRole('status')
  expect(notice.textContent).toContain('Your account closes on')
  // The day as written, not shifted by the time zone.
  expect(notice.textContent).toMatch(/31\D12\D2026|12\D31\D2026/)
  expect(screen.getByText('read only')).toBeTruthy()
})

it('reads the account again when the tab comes back, so a day set meanwhile shows', async () => {
  authApi.me.mockResolvedValue(account('u1', '2026-12-31'))
  await renderShell(account('u1', null))
  expect(await screen.findByText('writable')).toBeTruthy()

  // Too soon after the page loaded: nothing is asked.
  await comeBackToTab()
  expect(authApi.me).not.toHaveBeenCalled()

  vi.advanceTimersByTime(61_000)
  await comeBackToTab()
  expect(authApi.me).toHaveBeenCalledTimes(1)

  const notice = await screen.findByRole('status')
  expect(notice.textContent).toMatch(/31\D12\D2026|12\D31\D2026/)
  expect(await screen.findByText('read only')).toBeTruthy()
})

it('drops a reply that comes back after another account signed in', async () => {
  let answer: (user: User) => void = () => {}
  authApi.me.mockReturnValue(new Promise<User>((resolve) => (answer = resolve)))
  await renderShell(account('u1', null))

  vi.advanceTimersByTime(61_000)
  await comeBackToTab()
  expect(authApi.me).toHaveBeenCalledTimes(1)

  // Signed out and in as someone else while the first account was still being read.
  await act(async () => {
    fireEvent.click(screen.getByText('sign out'))
  })
  await act(async () => {
    fireEvent.click(screen.getByText('sign in as u2'))
  })
  await act(async () => {
    answer(account('u1', '2026-12-31'))
  })

  expect(await screen.findByText('writable')).toBeTruthy()
  expect(screen.queryByRole('status')).toBeNull()
})

it('keeps the latest read when an older one comes back after it', async () => {
  const answers: Array<(user: User) => void> = []
  authApi.me.mockImplementation(() => new Promise<User>((resolve) => answers.push(resolve)))
  await renderShell(account('u1', '2026-12-31'))
  expect(await screen.findByText('read only')).toBeTruthy()

  // The first read is still pending when the person comes back again later.
  vi.advanceTimersByTime(61_000)
  await comeBackToTab()
  vi.advanceTimersByTime(61_000)
  await comeBackToTab()
  expect(authApi.me).toHaveBeenCalledTimes(2)

  // Meanwhile the operator undid the day: the newer read says so and lands first.
  await act(async () => {
    answers[1](account('u1', null))
  })
  expect(await screen.findByText('writable')).toBeTruthy()
  await act(async () => {
    answers[0](account('u1', '2026-12-31'))
  })

  expect(screen.getByText('writable')).toBeTruthy()
  expect(screen.queryByRole('status')).toBeNull()
})

it('shows nothing and keeps writes for an account with no closing day', async () => {
  await renderShell(account('u1', null))

  expect(await screen.findByText('writable')).toBeTruthy()
  expect(screen.queryByRole('status')).toBeNull()
})
