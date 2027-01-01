import { plugins as pluginsApi } from '@/lib/api'

/**
 * The catalog query, shared by the Plugins page and the plugin avatars outside
 * it (ADR 0026).
 *
 * Both observers write their options onto the same cache entry and the last
 * one to render wins, so the options live here: a `retry` that differed
 * between them would silently change the other's behaviour.
 */
export const pluginCatalogQuery = {
  queryKey: ['plugins', 'catalog'],
  // Read only when fetching, so a screen that never asks doesn't touch the API.
  queryFn: () => pluginsApi.catalog(),
  staleTime: 5 * 60 * 1000,
  retry: 1,
} as const

/**
 * The plugins in folders on the server. Read afresh each time a page asks, and
 * when its window gets the focus back: someone may have just edited one.
 */
export const localPluginsQuery = {
  queryKey: ['plugins', 'local'],
  queryFn: () => pluginsApi.local(),
  staleTime: 0,
  retry: 1,
} as const
