import { screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { UpdateAvailableBanner } from '@/components/update-available-banner'
import { renderWithProviders, t } from '@/test/utils'

const flags = vi.hoisted(() => ({ managedInstance: false }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ isKnown: true, isError: false, managedInstance: flags.managedInstance }),
}))
vi.mock('@/lib/build-info', () => ({ APP_VERSION: '1.0.0' }))

const fetchMock = vi.fn()

beforeEach(() => {
  localStorage.clear()
  fetchMock.mockResolvedValue({
    ok: true,
    json: async () => ({ tag_name: 'v9.0.0', html_url: 'https://example.com/release' }),
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
  fetchMock.mockReset()
  flags.managedInstance = false
})

it('tells a self-hoster that a newer release is out', async () => {
  renderWithProviders(<UpdateAvailableBanner onOpen={vi.fn()} />)

  expect(await screen.findByText(t('app.updateAvailable'))).toBeInTheDocument()
  expect(fetchMock).toHaveBeenCalled()
})

it('neither shows the banner nor asks for releases on a hosted instance', async () => {
  flags.managedInstance = true
  const { container } = renderWithProviders(<UpdateAvailableBanner onOpen={vi.fn()} />)

  // A query that is on fetches on mount, before the effects settle.
  await waitFor(() => expect(container).toBeEmptyDOMElement())

  expect(fetchMock).not.toHaveBeenCalled()
  expect(screen.queryByText(t('app.updateAvailable'))).not.toBeInTheDocument()
})
