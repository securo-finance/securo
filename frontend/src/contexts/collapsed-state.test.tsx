import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useCollapsedState } from '@/contexts/collapsed-state'

const scope = vi.hoisted(() => ({ userId: 'user-1', workspaceId: 'ws-1' }))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: scope.userId } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ current: { id: scope.workspaceId } }),
}))
const key = 'securo.collapsed.wallets.user-1.ws-1'
const hour = 60 * 60 * 1000
beforeEach(() => {
  localStorage.clear()
  scope.userId = 'user-1'
  scope.workspaceId = 'ws-1'
  vi.spyOn(Date, 'now').mockReturnValue(10 * hour)
})
afterEach(() => vi.restoreAllMocks())

it.each(['wallets', 'categoryGroups'] as const)(
  'restores %s and remembers expanding all',
  (section) => {
    const first = renderHook(() => useCollapsedState(section))
    expect([...first.result.current[0]]).toEqual([])
    act(() => first.result.current[1]((previous) => new Set([...previous, 'one', 'two'])))
    first.unmount()
    const second = renderHook(() => useCollapsedState(section))
    expect([...second.result.current[0]]).toEqual(['one', 'two'])
    act(() => second.result.current[1](new Set()))
    second.unmount()
    expect([...renderHook(() => useCollapsedState(section)).result.current[0]]).toEqual([])
  },
)

it.each(['userId', 'workspaceId'] as const)(
  'isolates %s and restores when switching back',
  (field) => {
    const hook = renderHook(() => useCollapsedState('wallets'))
    act(() => hook.result.current[1](new Set(['one'])))
    const original = scope[field]
    scope[field] = 'other'
    hook.rerender()
    expect(hook.result.current[0].size).toBe(0)
    act(() => hook.result.current[1](new Set(['two'])))
    scope[field] = original
    hook.rerender()
    expect([...hook.result.current[0]]).toEqual(['one'])
  },
)

it('keeps wallets and category groups separate', () => {
  const hook = renderHook(() => useCollapsedState('wallets'))
  act(() => hook.result.current[1](new Set(['one'])))
  expect(renderHook(() => useCollapsedState('categoryGroups')).result.current[0].size).toBe(0)
})

it('expires one hour after the last modification, not after reading', () => {
  const first = renderHook(() => useCollapsedState('wallets'))
  act(() => first.result.current[1](new Set(['one'])))
  first.unmount()
  vi.mocked(Date.now).mockReturnValue(11 * hour - 1)
  const second = renderHook(() => useCollapsedState('wallets'))
  expect(second.result.current[0].has('one')).toBe(true)
  second.unmount()
  vi.mocked(Date.now).mockReturnValue(11 * hour)
  expect(renderHook(() => useCollapsedState('wallets')).result.current[0].size).toBe(0)
})

it('extends the timeout when the selection changes', () => {
  const first = renderHook(() => useCollapsedState('wallets'))
  act(() => first.result.current[1](new Set(['one'])))
  vi.mocked(Date.now).mockReturnValue(10.5 * hour)
  act(() => first.result.current[1](new Set(['two'])))
  first.unmount()
  vi.mocked(Date.now).mockReturnValue(11 * hour)
  expect([...renderHook(() => useCollapsedState('wallets')).result.current[0]]).toEqual(['two'])
})

it.each([
  'invalid',
  'null',
  '{}',
  '{"ids":[1],"updatedAt":36000000}',
  '{"ids":[],"updatedAt":"bad"}',
])('ignores malformed saved state %s', (saved) => {
  localStorage.setItem(key, saved)
  expect(renderHook(() => useCollapsedState('wallets')).result.current[0].size).toBe(0)
})

it('still toggles when storage reads and writes fail', () => {
  vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
    throw new Error('disabled')
  })
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
    throw new Error('disabled')
  })
  const hook = renderHook(() => useCollapsedState('wallets'))
  act(() => hook.result.current[1](new Set(['one'])))
  expect(hook.result.current[0].has('one')).toBe(true)
})
