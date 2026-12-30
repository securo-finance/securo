import { useEffect, useRef } from 'react'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'

import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { fiscalDocuments } from '@/lib/api'
import { nextCheck, SOON } from '@/lib/fiscal-issue'

export const fiscalDocumentsKey = (invoiceId: string) => ['fiscal-documents', invoiceId]
export const fiscalNeedKey = (invoiceId: string) => ['fiscal-need', invoiceId]

/**
 * What an invoice generates and the fiscal documents it has, looked at again by
 * themselves while one is on its way, and who issues them. Reading only: any
 * role may use it. The documents it has show even once the workspace stops
 * issuing.
 */
export function useFiscalInvoice(invoiceId: string) {
  const queryClient = useQueryClient()
  const { issuers, available, enabled } = useFiscalChoices()
  const setups = useQueries({
    queries: issuers.map((each) => ({
      queryKey: ['fiscal-setup', each.key],
      queryFn: () => fiscalDocuments.setup(each.key),
    })),
  })
  const asked = useQuery({
    queryKey: fiscalNeedKey(invoiceId),
    queryFn: () => fiscalDocuments.need(invoiceId),
    enabled: enabled && !!invoiceId,
    staleTime: 0,
    refetchInterval: ({ state }) => (state.data?.automatic?.status === 'queued' ? SOON : false),
  })
  const need = enabled ? asked.data : undefined
  const query = useQuery({
    queryKey: fiscalDocumentsKey(invoiceId),
    queryFn: () => fiscalDocuments.ofInvoice(invoiceId),
    enabled: available && !!invoiceId,
    // It changes on the server, with nobody touching this page.
    staleTime: 0,
    refetchInterval: ({ state }) => nextCheck(state.data ?? []),
  })
  const documents = query.data ?? []

  // What was going to be issued by itself went on: the document is there now.
  const queued = need?.automatic?.status === 'queued'
  const wasQueued = useRef(false)
  useEffect(() => {
    if (wasQueued.current && !queued) {
      void queryClient.invalidateQueries({ queryKey: fiscalDocumentsKey(invoiceId) })
    }
    wasQueued.current = queued
  }, [queued, invoiceId, queryClient])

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

  // Issued or cancelled, it may change what is left to receive, and how the lists
  // show the invoice: what the client withholds is taken off with it.
  const standing = documents.map((each) => `${each.id}:${each.status}`).sort().join()
  const stood = useRef<string | null>(null)
  useEffect(() => {
    if (!loaded) return
    if (stood.current !== null && stood.current !== standing) {
      for (const key of [
        ['invoice', invoiceId],
        ['invoice-document', invoiceId],
        ['invoices'],
        ['invoice-summary'],
        ['invoice-facets'],
        ['invoice-schedule-invoices'],
      ]) {
        void queryClient.invalidateQueries({ queryKey: key })
      }
    }
    stood.current = standing
  }, [standing, loaded, invoiceId, queryClient])

  // Of those that issue what this invoice generates, the one in use.
  const fits = issuers.flatMap((each, index) =>
    !need?.document_type || each.document_type === need.document_type ? [index] : [],
  )
  const active = fits.find((index) => setups[index]?.data?.is_active) ?? fits[0] ?? -1
  // One that couldn't load matters only while it may be the one in use.
  const settled = setups[active]?.data?.is_active || fits.every((index) => setups[index]?.data)
  const failed = fits.filter((index) => setups[index]?.isError && !setups[index]?.data)
  return {
    /** The workspace issues them. */
    enabled,
    issuers,
    need,
    documents,
    /** When they were last looked at, even in vain: it moves on when nothing changed. */
    checkedAt: Math.max(query.dataUpdatedAt, query.errorUpdatedAt),
    /** Known, so an action over them can be offered. */
    ready: loaded && !!need && setups.every((each) => !each.isPending) && settled,
    /** Who issues couldn't be told, so nothing can be issued until it is. */
    settingsFailed: enabled && !settled && failed.length > 0,
    retrySettings: () => failed.forEach((index) => void setups[index].refetch()),
    issuer: issuers[active],
    setup: setups[active]?.data,
    environment: setups[active]?.data?.environment ?? 'test',
  }
}
