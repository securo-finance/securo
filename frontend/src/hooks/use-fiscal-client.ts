import { useQuery } from '@tanstack/react-query'

import { fiscalDocuments } from '@/lib/api'

/**
 * What a client's record says and still needs for a document. Among the
 * payees' queries, so saving the record asks again.
 */
export function useFiscalClient(payeeId: string, documentType: string | null, enabled: boolean) {
  return useQuery({
    queryKey: ['payees', 'fiscal-client', payeeId, documentType],
    queryFn: () => fiscalDocuments.client(payeeId, documentType),
    enabled: enabled && !!payeeId,
    retry: false,
  })
}
