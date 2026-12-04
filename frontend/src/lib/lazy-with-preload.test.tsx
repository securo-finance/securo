/**
 * A preloaded page must render without suspending: React holds the reveal of
 * a Suspense boundary for up to 300 ms after its fallback showed, and on a
 * signed-in reload that pause delayed every request the shell makes.
 */
import { act, lazy, Suspense } from 'react'
import { render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { lazyWithPreload } from './lazy-with-preload'

function Page() {
  return <div>page</div>
}

function renderInSuspense(Component: React.ComponentType) {
  const fallbackRenders = vi.fn()
  function Fallback() {
    fallbackRenders()
    return <div>loading</div>
  }
  render(
    <Suspense fallback={<Fallback />}>
      <Component />
    </Suspense>,
  )
  return fallbackRenders
}

it('renders a preloaded page on the first render, without a fallback', async () => {
  const PreloadedPage = lazyWithPreload(async () => ({ default: Page }))
  await PreloadedPage.preload()

  const fallbackRenders = renderInSuspense(PreloadedPage)

  expect(screen.getByText('page')).toBeInTheDocument()
  expect(fallbackRenders).not.toHaveBeenCalled()
})

it('shows the plain lazy fallback even after its import was fetched by hand', async () => {
  // What the app did before: the code is in hand, the page still suspends.
  const load = async () => ({ default: Page })
  await load()
  const PlainLazyPage = lazy(load)

  const fallbackRenders = renderInSuspense(PlainLazyPage)

  expect(fallbackRenders).toHaveBeenCalled()
  expect(await screen.findByText('page')).toBeInTheDocument()
})

it('fetches the code once whether preloaded, rendered or both', async () => {
  const load = vi.fn(async () => ({ default: Page }))
  const PreloadedPage = lazyWithPreload(load)

  const preloading = PreloadedPage.preload()
  renderInSuspense(PreloadedPage)
  await act(async () => { await preloading })

  expect(screen.getByText('page')).toBeInTheDocument()
  expect(load).toHaveBeenCalledTimes(1)
})

it('loads on render when never preloaded', async () => {
  const PreloadedPage = lazyWithPreload(async () => ({ default: Page }))

  const fallbackRenders = renderInSuspense(PreloadedPage)

  expect(fallbackRenders).toHaveBeenCalled()
  expect(await screen.findByText('page')).toBeInTheDocument()
})

it('tries the import again after a failed preload', async () => {
  const load = vi
    .fn<() => Promise<{ default: typeof Page }>>()
    .mockRejectedValueOnce(new Error('chunk missing'))
    .mockResolvedValue({ default: Page })
  const PreloadedPage = lazyWithPreload(load)

  await expect(PreloadedPage.preload()).rejects.toThrow('chunk missing')
  renderInSuspense(PreloadedPage)

  expect(await screen.findByText('page')).toBeInTheDocument()
  expect(load).toHaveBeenCalledTimes(2)
})
