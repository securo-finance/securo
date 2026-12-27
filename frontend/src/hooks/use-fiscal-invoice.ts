import { useEffect, useRef } from 'react'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'

import { useFiscalIssuers } from '@/hooks/use-fiscal-issuers'
import { fiscalDocuments } from '@/lib/api'
import { nextCheck } from '@/lib/fiscal-issue'

export const fiscalDocumentsKey = (invoiceId: string) => ['fiscal-documents', invoiceId]

/**
 * The fiscal documents of an invoice, looked at again by themselves while one
 * is on its way, and who issues them. Reading only: any role may use it.
 */
export function useFiscalInvoice(invoiceId: string) {
  const queryClient = useQueryClient()
  const { issuers, available } = useFiscalIssuers()
  const setups = useQueries({
    queries: issuers.map((each) => ({
      queryKey: ['fiscal-setup', each.key],
      queryFn: () => fiscalDocuments.setup(each.key),
    })),
  })
  const query = useQuery({
    queryKey: fiscalDocumentsKey(invoiceId),
    queryFn: () => fiscalDocuments.ofInvoice(invoiceId),
    enabled: available && !!invoiceId,
    // It changes on the server, with nobody touching this page.
    staleTime: 0,
    refetchInterval: ({ state }) => nextCheck(state.data ?? []),
  })
  const documents = query.data ?? []

  // The PDF and the XML land among the invoice's attachments.
  const files = documents.reduce((count, each) => count + each.files.length, 0)
  const seen = useRef<number | null>(null)
  const loaded = !!query.data
  useEffect(() => {
    if (!loaded) return
    if (seen.current !== null && seen.current !== files) {
      void queryClient.invalidateQueries({ queryKey: ['invoice-attachments', invoiceId] })
    }
    seen.current = files
  }, [files, loaded, invoiceId, queryClient])

  const active = Math.max(setups.findIndex((each) => each.data?.is_active), 0)
  return {
    available,
    documents,
    /** When they were last looked at, even in vain: it moves on when nothing changed. */
    checkedAt: Math.max(query.dataUpdatedAt, query.errorUpdatedAt),
    /** Known, so an action over them can be offered. */
    ready: loaded && setups.every((each) => !each.isPending),
    issuer: issuers[active],
    setup: setups[active]?.data,
    environment: setups[active]?.data?.environment ?? 'test',
  }
}
