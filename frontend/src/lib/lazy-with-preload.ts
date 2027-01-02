import { lazy, type ComponentType, type LazyExoticComponent } from 'react'

type Module<T> = { default: T }

// Route pages take no props.
type Page = ComponentType<object>

export type PreloadableComponent<T extends Page> = LazyExoticComponent<T> & {
  /** Starts fetching the code; the first render after it lands does not suspend. */
  preload: () => Promise<Module<T>>
}

/**
 * `React.lazy` with a `preload()` that really saves the wait.
 *
 * Preloading `import()` by hand fetches the code, but `lazy` still calls its
 * own loader on the first render and gets a promise that settles a tick
 * later, so the page suspends anyway. React then holds the reveal of that
 * Suspense boundary for up to 300 ms after its fallback showed, and the
 * network sits idle in between. Once the module is in hand, this loader
 * returns it through a thenable that calls back at once, which `lazy` reads
 * as resolved and renders on the spot.
 */
export function lazyWithPreload<T extends Page>(
  load: () => Promise<Module<T>>,
): PreloadableComponent<T> {
  let loaded: Module<T> | undefined
  let pending: Promise<Module<T>> | undefined

  const preload = () => {
    pending ??= load().then(
      (module) => {
        loaded = module
        return module
      },
      (error: unknown) => {
        // Let the next render try again (a stale chunk after a deploy is
        // handled where the import fails).
        pending = undefined
        throw error
      },
    )
    return pending
  }

  const Component = lazy(() => {
    if (loaded) {
      const module = loaded
      const resolved: PromiseLike<Module<T>> = {
        then: (onFulfilled) => {
          const value = onFulfilled ? onFulfilled(module) : module
          return Promise.resolve(value) as never
        },
      }
      return resolved as Promise<Module<T>>
    }
    return preload()
  })

  return Object.assign(Component, { preload })
}
