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
    vi.clearAllMocks()
    clearPluginOAuthState()
  })

  it('completes a hosted sign-in callback with no code using sessionStorage state and query params', async () => {
    rememberPluginOAuthState('state-hosted-1')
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
      { route: '/plugins/oauth/callback?status=success&link_session_id=ls-1' },
    )

    await waitFor(() =>
      expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
        null,
        'state-hosted-1',
        { status: 'success', link_session_id: 'ls-1' },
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
      { route: '/plugins/oauth/callback?status=success' },
    )

    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).not.toHaveBeenCalled()
  })

  it('submits only once under React StrictMode without losing sessionStorage state', async () => {
    rememberPluginOAuthState('state-strict-1')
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
      { route: '/plugins/oauth/callback?state=&=ignored&status=success&link_session_id=ls-strict' },
    )

    await waitFor(() => expect(screen.getByText('plugin-detail')).toBeInTheDocument())
    expect(api.plugins.oauthCallback).toHaveBeenCalledTimes(1)
    expect(api.plugins.oauthCallback).toHaveBeenCalledWith(
      null,
      'state-strict-1',
      { status: 'success', link_session_id: 'ls-strict' },
    )
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('preserves sessionStorage state on 409 busy error and allows retrying', async () => {
    rememberPluginOAuthState('state-busy-1')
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
      { route: '/plugins/oauth/callback?status=success&link_session_id=ls-busy' },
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
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('clears sessionStorage and returns to plugins on non-retryable 422 error', async () => {
    rememberPluginOAuthState('state-expired-1')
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
      { route: '/plugins/oauth/callback?status=success' },
    )

    await waitFor(() => expect(screen.getByText('plugins-list')).toBeInTheDocument())
    expect(peekPluginOAuthState()).toBeNull()
  })

  it('resubmits cleanly if unmounted on the 409 retry screen and remounted later', async () => {
    rememberPluginOAuthState('state-busy-remount')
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

    const route = '/plugins/oauth/callback?status=success&link_session_id=ls-remount'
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
})
