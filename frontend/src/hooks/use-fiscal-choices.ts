import { useContext } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { WorkspaceContext } from '@/contexts/workspace-context'
import { useFiscalIssuers } from '@/hooks/use-fiscal-issuers'
import { fiscalDocuments } from '@/lib/api'
import type { FiscalChoices } from '@/types'

const choicesKey = (workspaceId?: string) => ['fiscal-choices', workspaceId]
/** What shows differently once any of it changes. */
const TOUCHED = ['fiscal-setup', 'fiscal-need', 'invoices', 'invoice-facets']

/**
 * Whether this workspace issues fiscal documents. Everything about them shows
 * only when `enabled`; `available` is that it could turn them on.
 */
export function useFiscalChoices() {
  const issuers = useFiscalIssuers()
  const workspaceId = useContext(WorkspaceContext)?.current?.id
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: choicesKey(workspaceId),
    queryFn: () => fiscalDocuments.choices(workspaceId),
    enabled: issuers.available,
  })
  return {
    issuers: issuers.issuers,
    available: issuers.available,
    choices: query.data,
    enabled: issuers.available && !!query.data?.enabled,
    isLoading: issuers.isLoading || (issuers.available && query.isPending),
    /** Couldn't tell, which is not the same as turned off. */
    isError: issuers.isError || (query.isError && !query.data),
    refetch: () => (issuers.isError ? issuers.refetch() : query.refetch()),
    /** `savedIn` is where it was changed, which may no longer be the one shown. */
    keep: (saved: FiscalChoices, savedIn = workspaceId) => {
      queryClient.setQueryData(choicesKey(savedIn), saved)
      for (const key of TOUCHED) void queryClient.invalidateQueries({ queryKey: [key] })
    },
  }
}
