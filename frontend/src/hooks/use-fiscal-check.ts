import { useMutation } from '@tanstack/react-query'

import { fiscalDocuments } from '@/lib/api'
import type { FiscalEnvironment } from '@/types'

/** The connection test, kept by the page: saving a certificate runs it too. */
export function useFiscalCheck(issuer: string) {
  return useMutation({
    mutationFn: (environment: FiscalEnvironment) => fiscalDocuments.check(issuer, environment),
  })
}
