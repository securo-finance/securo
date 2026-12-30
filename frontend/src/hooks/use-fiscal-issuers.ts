import { useQuery, useQueryClient } from '@tanstack/react-query'

import { fiscalDocuments } from '@/lib/api'
import { useFeatureFlags } from '@/hooks/use-feature-flags'

/**
 * Who can issue this workspace's fiscal documents. Empty wherever the feature
 * doesn't apply: turned off on the server, or no issuer for the workspace's
 * country. A screen shows its entry only when `available`.
 */
export function useFiscalIssuers() {
  const flags = useFeatureFlags()
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['fiscal-issuers'],
    queryFn: () => fiscalDocuments.issuers(),
    enabled: flags.fiscalDocumentsEnabled,
    staleTime: 5 * 60 * 1000,
  })
  const issuers = query.data ?? []
  return {
    issuers,
    available: issuers.length > 0,
    isLoading: flags.isLoading || (flags.fiscalDocumentsEnabled && query.isPending),
    /** Couldn't tell, which is not the same as not available. */
    isError: flags.isError || (query.isError && !query.data),
    /** Whichever of the two failed. */
    refetch: () =>
      flags.isError ? queryClient.refetchQueries({ queryKey: ['app-info'] }) : query.refetch(),
  }
}
