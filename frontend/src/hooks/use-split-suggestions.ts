import { useQuery } from '@tanstack/react-query'
import { assets } from '@/lib/api'
import type { AssetSplitSuggestion } from '@/types'

// Under ['assets'], so every refetch or invalidation of the holdings covers it.
export const SPLIT_SUGGESTIONS_KEY = ['assets', 'split-suggestions'] as const

/** The pending split suggestions of the workspace. */
export function useSplitSuggestions(): AssetSplitSuggestion[] {
  const { data } = useQuery({
    queryKey: SPLIT_SUGGESTIONS_KEY,
    queryFn: () => assets.splitSuggestions(),
  })
  return Array.isArray(data) ? data : []
}
