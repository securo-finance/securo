import { act, screen } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

import { useWorkspace } from '@/contexts/workspace-context'
import { WorkspaceProvider } from '@/contexts/workspace-provider'
import { renderWithProviders } from '@/test/utils'
import type { Workspace } from '@/types'

import { AccountClosingNotice } from './account-closing-notice'

const workspacesApi = vi.hoisted(() => ({ list: vi.fn() }))
vi.mock('@/lib/api', () => ({ workspaces: workspacesApi, WORKSPACE_STORAGE_KEY: 'workspace_id' }))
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

async function renderShell(closingOn: string | null) {
  useAuth.mockReturnValue({ user: { id: 'u1', closing_on: closingOn }, token: 'jwt', isLoading: false })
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

it('shows nothing and keeps writes for an account with no closing day', async () => {
  await renderShell(null)

  expect(await screen.findByText('writable')).toBeTruthy()
  expect(screen.queryByRole('status')).toBeNull()
})
