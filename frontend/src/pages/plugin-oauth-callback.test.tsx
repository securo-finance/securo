import { StrictMode } from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import axios from 'axios'
import i18n from '@/lib/i18n'
import { renderWithProviders, t } from '@/test/utils'
import { clearPluginOAuthState, peekPluginOAuthState, rememberPluginOAuthState } from '@/lib/plugin-oauth'
import PluginOAuthCallbackPage from './plugin-oauth-callback'

const api = vi.hoisted(() => ({
  plugins: {
    oauthCallback: vi.fn(),
  },
}))

const toast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
}))

vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast }))

describe('PluginOAuthCallbackPage', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    clearPluginOAuthState()
  })

  it('completes a hosted sign-in callback with no code using pre-bound callback_match state and query params', async () => {
    rememberPluginOAuthState('state-hosted-1', { param: 'oauth_state_id', value: 'osid-1' })
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c1',
      plugin_id: 'your-name/plaid',
      integration: 'plaid',
      name: 'Plaid',
      status: 'pending',
    })

    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-1' },
    )

    await waitFor(() =>
      expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
        null,
        'state-hosted-1',
        { status: 'success', oauth_state_id: 'osid-1' },
      ),
    )
    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('completes a traditional OAuth callback with code and state in the URL', async () => {
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c2',
      plugin_id: 'acme/ledger',
      integration: 'signin',
      name: 'Ledger',
      status: 'pending',
    })

    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?code=auth-code-9&state=state-url-2&scope=read' },
    )

    await waitFor(() =>
      expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
        'auth-code-9',
        'state-url-2',
        { scope: 'read' },
      ),
    )
    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
  })

  it('fails cleanly when state is missing from both URL and sessionStorage', async () => {
    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&link_session_id=ls-expired' },
    )

    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
  })

  it('submits only once under React StrictMode without losing sessionStorage state', async () => {
    rememberPluginOAuthState('state-strict-1', { param: 'oauth_state_id', value: 'osid-strict' })
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-strict',
      plugin_id: 'your-name/plaid',
      integration: 'plaid',
      name: 'Plaid',
      status: 'pending',
    })

    renderWithProviders(
      <StrictMode>
        <Routes>
          <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
          <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
        </Routes>
      </StrictMode>,
      { route: '/plugins/oauth/callback?state=&=ignored&status=success&oauth_state_id=osid-strict' },
    )

    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)
    expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
      null,
      'state-strict-1',
      { status: 'success', oauth_state_id: 'osid-strict' },
    )
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('preserves sessionStorage state on 409 busy error and allows retrying', async () => {
    rememberPluginOAuthState('state-busy-1', { param: 'oauth_state_id', value: 'osid-busy' })
    const busyError = new axios.AxiosError('Conflict', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: {} as never,
      data: { detail: 'this connection is syncing right now; try again in a moment' },
    })
    api.plugins.oauthCallback
      .mockRejectedValueOnce(busyError)
      .mockResolvedValueOnce({
        id: 'c-busy',
        plugin_id: 'your-name/plaid',
        integration: 'plaid',
        name: 'Plaid',
        status: 'pending',
      })

    const { user } = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-busy' },
    )

    const retryButton = await screen.findByRole('button', { name: t('common.retry') })
    expect(peekPluginOAuthState()).toBe('state-busy-1')
    expect(screen.queryByText('plugins-list')).not.toBeInTheDocument()

    // Effect dep updates while the retry prompt is displayed (e.g. a lazy locale finishing load)
    // must not fire a surprise background retry before the user clicks Retry.
    await act(async () => {
      await i18n.changeLanguage('pt-BR')
      await i18n.changeLanguage('en')
    })
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)

    await user.click(retryButton)
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(2)
    expect(api.plugins.oauthCallback).toHaveBeenNthCalledWith(
      1,
      null,
      'state-busy-1',
      { status: 'success', oauth_state_id: 'osid-busy' },
    )
    expect(api.plugins.oauthCallback).toHaveBeenNthCalledWith(
      2,
      null,
      'state-busy-1',
      { status: 'success', oauth_state_id: 'osid-busy' },
    )
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('clears sessionStorage and returns to plugins on non-retryable 422 error', async () => {
    rememberPluginOAuthState('state-expired-1', { param: 'oauth_state_id', value: 'osid-expired' })
    const expiredError = new axios.AxiosError('Unprocessable', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 422,
      statusText: 'Unprocessable Content',
      headers: {},
      config: {} as never,
      data: { detail: "this sign-in link expired or wasn't started here; try again" },
    })
    api.plugins.oauthCallback.mockRejectedValueOnce(expiredError)

    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-expired' },
    )

    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('resubmits cleanly if unmounted on the 409 retry screen and remounted later', async () => {
    rememberPluginOAuthState('state-busy-remount', { param: 'oauth_state_id', value: 'osid-remount' })
    const busyError = new axios.AxiosError('Conflict', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: {} as never,
      data: { detail: 'this connection is syncing right now; try again in a moment' },
    })
    api.plugins.oauthCallback
      .mockRejectedValueOnce(busyError)
      .mockResolvedValueOnce({
        id: 'c-remount',
        plugin_id: 'your-name/plaid',
        integration: 'plaid',
        name: 'Plaid',
        status: 'pending',
      })

    const route = '/plugins/oauth/callback?status=success&oauth_state_id=osid-remount'
    const first = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route },
    )

    await screen.findByRole('button', { name: t('common.retry') })
    expect(peekPluginOAuthState()).toBe('state-busy-remount')
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)

    // Leaving via in-app navigation and coming back (remount) must not stay stuck spinning.
    first.unmount()

    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route },
    )

    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(2)
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('does not offer Retry on a lost response (no HTTP status) because server state may be spent', async () => {
    rememberPluginOAuthState('state-network-lost', { param: 'oauth_state_id', value: 'osid-net' })
    const networkErr = new axios.AxiosError('Network Error', 'ERR_NETWORK')
    api.plugins.oauthCallback.mockRejectedValueOnce(networkErr)

    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-net' },
    )

    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(screen.queryByRole('button', { name: t('common.retry') })).not.toBeInTheDocument()
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('delivers an in-flight 409 Retry outcome to a remounted page without sending a duplicate request', async () => {
    rememberPluginOAuthState('state-inflight-remount', { param: 'oauth_state_id', value: 'osid-inflight' })
    let rejectFirst!: (reason?: unknown) => void
    const firstPromise = new Promise<never>((_resolve, reject) => {
      rejectFirst = reject
    })
    api.plugins.oauthCallback
      .mockReturnValueOnce(firstPromise)
      .mockResolvedValueOnce({
        id: 'c-inflight',
        plugin_id: 'your-name/plaid',
        integration: 'plaid',
        name: 'Plaid',
        status: 'pending',
      })

    const route = '/plugins/oauth/callback?status=success&oauth_state_id=osid-inflight'
    const first = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route },
    )

    await waitFor(() => expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1))
    // User leaves while the first request is still in flight, then returns before it settles.
    first.unmount()

    const { user } = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route },
    )

    // Still only one request sent while attached to the in-flight promise.
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)

    const busyError = new axios.AxiosError('Conflict', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: {} as never,
      data: { detail: 'this connection is syncing right now; try again in a moment' },
    })
    await act(async () => {
      rejectFirst(busyError)
    })

    const retryButton = await screen.findByRole('button', { name: t('common.retry') })
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)
    expect(peekPluginOAuthState()).toBe('state-inflight-remount')

    await user.click(retryButton)
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(2)
    expect(api.plugins.oauthCallback).toHaveBeenNthCalledWith(
      2,
      null,
      'state-inflight-remount',
      { status: 'success', oauth_state_id: 'osid-inflight' },
    )
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('does not clear a newer hosted sign-in state when an older callback fails or errors', async () => {
    rememberPluginOAuthState('state-newer-B')
    const expiredError = new axios.AxiosError('Unprocessable', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 422,
      statusText: 'Unprocessable Content',
      headers: {},
      config: {} as never,
      data: { detail: "this sign-in link expired or wasn't started here; try again" },
    })
    api.plugins.oauthCallback.mockRejectedValueOnce(expiredError)

    const expiredVisit = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?code=old&state=state-older-A' },
    )

    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBe('state-newer-B')
    expiredVisit.unmount()

    // Provider error on older URL state also leaves state-newer-B untouched.
    const errorVisit = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?error=access_denied&state=state-older-A' },
    )

    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBe('state-newer-B')
    errorVisit.unmount()

    // Cancelling a 409 retry prompt for state A also leaves state-newer-B untouched.
    const busyError = new axios.AxiosError('Conflict', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: {} as never,
      data: { detail: 'busy' },
    })
    api.plugins.oauthCallback.mockRejectedValueOnce(busyError)
    const { user } = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?code=old&state=state-older-A' },
    )
    const cancelButton = await screen.findByRole('button', { name: t('common.cancel') })
    await user.click(cancelButton)
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBe('state-newer-B')
  })

  it('preserves saved state when a provider error has no URL state', async () => {
    rememberPluginOAuthState('state-attempt-B', { param: 'oauth_state_id', value: 'osid-B' })
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-b',
      plugin_id: 'your-name/plaid',
      integration: 'plaid',
      name: 'Plaid',
      status: 'pending',
    })

    // Visiting a stateless provider error (e.g. revisited from attempt A) must
    // not wipe attempt B's saved state.
    const errVisit = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?error=access_denied' },
    )

    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-attempt-B')
    errVisit.unmount()

    // Attempt B's later pre-bound codeless success callback still completes cleanly.
    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-B' },
    )

    await waitFor(() =>
      expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
        null,
        'state-attempt-B',
        { status: 'success', oauth_state_id: 'osid-B' },
      ),
    )
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('does not submit or consume attempt B state when revisiting codeless callback A after a 409', async () => {
    rememberPluginOAuthState('state-attempt-A', { param: 'oauth_state_id', value: 'osid-A' })
    const busyError = new axios.AxiosError('Conflict', 'ERR_BAD_REQUEST', undefined, undefined, {
      status: 409,
      statusText: 'Conflict',
      headers: {},
      config: {} as never,
      data: { detail: 'this connection is syncing right now; try again in a moment' },
    })
    api.plugins.oauthCallback.mockRejectedValueOnce(busyError).mockResolvedValueOnce({
      id: 'c-b',
      plugin_id: 'your-name/plaid',
      integration: 'plaid',
      name: 'Plaid',
      status: 'pending',
    })

    // 1. Attempt A lands on its pre-bound callback and hits 409.
    const visitA = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-A' },
    )
    await screen.findByRole('button', { name: t('common.retry') })
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)
    expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
      null,
      'state-attempt-A',
      { status: 'success', oauth_state_id: 'osid-A' },
    )
    visitA.unmount()

    // 2. User leaves and starts attempt B, saving B's state and matcher in sessionStorage.
    rememberPluginOAuthState('state-attempt-B', { param: 'oauth_state_id', value: 'osid-B' })

    // 3. User returns to callback A: A must not submit or clear attempt B's state.
    const revisitA = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-A' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)
    expect(peekPluginOAuthState()).toBe('state-attempt-B')
    revisitA.unmount()

    // 4. Attempt B's own pre-bound callback completes cleanly with state-attempt-B.
    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-B' },
    )
    await waitFor(() => expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(2))
    expect(api.plugins.oauthCallback).toHaveBeenNthCalledWith(
      2,
      null,
      'state-attempt-B',
      { status: 'success', oauth_state_id: 'osid-B' },
    )
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('does not let an earlier unseen attempt with a unique link_session_id steal attempt B state', async () => {
    // Attempt A started (never reached callback), then Attempt B started in the same tab.
    rememberPluginOAuthState('state-unseen-A', { param: 'oauth_state_id', value: 'osid-unseen-A' })
    rememberPluginOAuthState('state-active-B', { param: 'oauth_state_id', value: 'osid-active-B' })

    // Attempt A's delayed first arrival carrying an unassociated link_session_id must NOT claim B.
    const delayedUnassociated = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&link_session_id=ls-unseen-A' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-active-B')
    delayedUnassociated.unmount()

    // Attempt A's delayed first arrival carrying its own old pre-bound matcher must NOT claim B.
    const delayedOldBound = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-unseen-A' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-active-B')
    delayedOldBound.unmount()

    // Attempt B's own pre-bound return still succeeds.
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-active-b',
      plugin_id: 'your-name/plaid',
      integration: 'plaid',
      name: 'Plaid',
      status: 'pending',
    })
    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&oauth_state_id=osid-active-B' },
    )
    await waitFor(() =>
      expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
        null,
        'state-active-B',
        { status: 'success', oauth_state_id: 'osid-active-B' },
      ),
    )
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('does not bind a bare codeless callback or generic reusable session_id to pending state', async () => {
    rememberPluginOAuthState('state-attempt-B')

    // Bare codeless return with neither `state` nor a recognized per-attempt ID.
    const bare = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-attempt-B')
    bare.unmount()

    // Generic `session_id` is not guaranteed unique per attempt, so it must not
    // bind codeless state or block a later explicit-state attempt sharing the same session_id.
    const genericSession = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&session_id=reusable-sess-1' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-attempt-B')
    genericSession.unmount()

    // Explicit `state` attempts sharing the same `session_id` both complete cleanly.
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-sess',
      plugin_id: 'acme/hosted',
      integration: 'hosted',
      name: 'Hosted',
      status: 'pending',
    })
    for (const s of ['state-explicit-1', 'state-explicit-2']) {
      const visit = renderWithProviders(
        <Routes>
          <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
          <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
        </Routes>,
        { route: `/plugins/oauth/callback?state=${s}&session_id=reusable-sess-1` },
      )
      await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
      visit.unmount()
    }
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(2)
  })

  it('keeps saved state alive across remount while post-success query invalidation is in flight', async () => {
    rememberPluginOAuthState('state-slow-invalidate', { param: 'oauth_state_id', value: 'osid-slow' })
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-slow',
      plugin_id: 'your-name/plaid',
      integration: 'plaid',
      name: 'Plaid',
      status: 'pending',
    })

    let finishInvalidation!: () => void
    const invalidationGate = new Promise<void>((resolve) => {
      finishInvalidation = resolve
    })
    const route = '/plugins/oauth/callback?status=success&oauth_state_id=osid-slow'
    const first = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route },
    )
    const invalidateSpy = vi
      .spyOn(first.queryClient, 'invalidateQueries')
      .mockImplementationOnce(() => invalidationGate)

    await waitFor(() => expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(invalidateSpy).toHaveBeenCalled())
    // Saved state must still be present while invalidation is pending.
    expect(peekPluginOAuthState()).toBe('state-slow-invalidate')
    first.unmount()

    // Remounting while invalidation is still pending attaches to the shared outcome.
    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route },
    )
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)

    await act(async () => {
      finishInvalidation()
      await invalidationGate
    })

    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('excludes empty code from forwarded params even alongside 32 extra query parameters', async () => {
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-empty-code',
      plugin_id: 'acme/hosted',
      integration: 'hosted',
      name: 'Hosted',
      status: 'pending',
    })
    const extras = Array.from({ length: 32 }, (_, idx) => `p${idx}=v${idx}`).join('&')

    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: `/plugins/oauth/callback?code=&state=state-empty-code&${extras}` },
    )

    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)
    const [calledCode, calledState, calledParams] = api.plugins.oauthCallback.mock.calls[0]
    expect(calledCode).toBeNull()
    expect(calledState).toBe('state-empty-code')
    expect(calledParams).not.toHaveProperty('code')
    expect(calledParams).not.toHaveProperty('state')
    expect(Object.keys(calledParams)).toHaveLength(32)
  })

  it('preserves exact matcher values and rejects duplicate matcher keys before posting', async () => {
    // 1. Exact value preservation: `A` and `A%20` never collapse onto each other.
    rememberPluginOAuthState('state-exact-1', { param: 'id', value: 'A' })
    rememberPluginOAuthState('state-exact-2', { param: 'id', value: 'A ' })

    const delayedTrimmed = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&id=A' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-exact-2')
    delayedTrimmed.unmount()

    // 2. Trailing space on return does not match an unpadded pre-bound matcher.
    clearPluginOAuthState()
    rememberPluginOAuthState('state-dup', { param: 'id', value: 'current' })
    const paddedReturn = renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins" element={<div>plugins-list</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&id=current%20' },
    )
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
    expect(peekPluginOAuthState()).toBe('state-dup')
    paddedReturn.unmount()

    // 3. Duplicate matcher keys (`id=current&id=other` and `id=other&id=current`) are rejected.
    for (const dupRoute of [
      '/plugins/oauth/callback?id=current&id=other',
      '/plugins/oauth/callback?id=other&id=current',
    ]) {
      const dupVisit = renderWithProviders(
        <Routes>
          <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
          <Route path="/plugins" element={<div>plugins-list</div>} />
        </Routes>,
        { route: dupRoute },
      )
      await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
      expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
      expect(peekPluginOAuthState()).toBe('state-dup')
      dupVisit.unmount()
    }

    // 4. Clean single occurrence still matches and forwards the identical value.
    api.plugins.oauthCallback.mockResolvedValue({
      id: 'c-exact',
      plugin_id: 'acme/hosted',
      integration: 'hosted',
      name: 'Hosted',
      status: 'pending',
    })
    renderWithProviders(
      <Routes>
        <Route path="/plugins/oauth/callback" element={<PluginOAuthCallbackPage />} />
        <Route path="/plugins/:owner/:name" element={<div>plugin-detail</div>} />
      </Routes>,
      { route: '/plugins/oauth/callback?status=success&id=current' },
    )
    await waitFor(() =>
      expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
        null,
        'state-dup',
        { status: 'success', id: 'current' },
      ),
    )
    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })
})
