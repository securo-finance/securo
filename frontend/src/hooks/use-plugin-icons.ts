import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'

import { localPluginsQuery, pluginCatalogQuery } from '@/lib/plugin-catalog-query'

const NO_ICONS: ReadonlyMap<string, string> = new Map()

/**
 * Installed plugins' icons, by plugin id, as the catalog and the server's folders list them.
 *
 * Only they know a plugin's icon, so this reads them, sharing the
 * Plugins page's queries. Pass `enabled` only when a plugin avatar is on screen:
 * the catalog is a request to the plugin index. A plugin missing from the
 * catalog, or a catalog that can't be reached, leaves its generated badge.
 */
export function usePluginIcons(enabled: boolean): ReadonlyMap<string, string> {
  const { data } = useQuery({ ...pluginCatalogQuery, enabled })
  const { data: local } = useQuery({
    ...localPluginsQuery,
    enabled,
    // An icon isn't worth reading every folder again each time a page opens.
    staleTime: 5 * 60 * 1000,
  })
  return useMemo(() => {
    const entries = [...(local?.plugins ?? []), ...(data ?? [])]
    return entries.length
      ? new Map(entries.flatMap((entry) => (entry.icon_url ? [[entry.id, entry.icon_url] as const] : [])))
      : NO_ICONS
  }, [data, local])
}
