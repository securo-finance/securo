import { act, screen } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

import { useWorkspace } from '@/contexts/workspace-context'
import { WorkspaceProvider } from '@/contexts/workspace-provider'
import { renderWithProviders } from '@/test/utils'
import type { Workspace } from '@/types'

import { AccountClosingNotice } from './account-closing-notice'

const workspacesApi = vi.hoisted(() => ({ list: vi.fn() }))
const authApi = vi.hoisted(() => ({ me: vi.fn() }))
vi.mock('@/lib/api', () => ({ workspaces: workspacesApi, auth: authApi, WORKSPACE_STORAGE_KEY: 'workspace_id' }))
const useAuth = vi.hoisted(() => vi.fn())
vi.mock('@/contexts/auth-context', () => ({ useAuth }))

const owned = {
  id: 'ws-1',
  name: 'Personal',
  kind: 'personal',
  role: 'owner',
  status: 'active',
  enabled_modules: ['transactions'],
} as Workspace

function Shell() {
  const { canWrite } = useWorkspace()
  return (
    <>
      <span>{canWrite ? 'writable' : 'read only'}</span>
      <AccountClosingNotice />
    </>
  )
}

const updateUser = vi.fn()

async function renderShell(closingOn: string | null) {
  useAuth.mockReturnValue({
    user: { id: 'u1', closing_on: closingOn },
    token: 'jwt',
    isLoading: false,
    updateUser,
  })
  renderWithProviders(
    <WorkspaceProvider>
      <Shell />
    </WorkspaceProvider>,
  )
  await act(async () => {})
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  workspacesApi.list.mockResolvedValue([owned])
})

it('shows the closing day and turns an owned workspace read only', async () => {
  await renderShell('2026-12-31')

  const notice = await screen.findByRole('status')
  expect(notice.textContent).toContain('Your account closes on')
  // The day as written, not shifted by the time zone.
  expect(notice.textContent).toMatch(/31\D12\D2026|12\D31\D2026/)
  expect(screen.getByText('read only')).toBeTruthy()
})

it('reads the account again when the tab comes back, so a day set meanwhile shows', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  try {
    authApi.me.mockResolvedValue({ id: 'u1', closing_on: '2026-12-31' })
    await renderShell(null)

    // Too soon after the page loaded: nothing is asked.
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(authApi.me).not.toHaveBeenCalled()

    vi.advanceTimersByTime(61_000)
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect(authApi.me).toHaveBeenCalledTimes(1)
    expect(updateUser).toHaveBeenCalledWith({ id: 'u1', closing_on: '2026-12-31' })
  } finally {
    vi.useRealTimers()
  }
})

it('shows nothing and keeps writes for an account with no closing day', async () => {
  await renderShell(null)

  expect(await screen.findByText('writable')).toBeTruthy()
  expect(screen.queryByRole('status')).toBeNull()
})
