import { useQuery } from '@tanstack/react-query'

import { fiscalDocuments } from '@/lib/api'
import type { FiscalConfig } from '@/types'

export const fiscalOptionKey = (issuer: string, field: string, value: string) => [
  'fiscal-option',
  issuer,
  field,
  value,
]

/**
 * What a saved code is called. The code itself until the name is known.
 */
export function useFiscalOptionLabel(
  issuer: string,
  field: string,
  value: string,
  config: FiscalConfig,
): string {
  const { data } = useQuery({
    queryKey: fiscalOptionKey(issuer, field, value),
    queryFn: async () => {
      const found = await fiscalDocuments.options(issuer, { field, query: value, config })
      return found.find((option) => option.value === value)?.label ?? value
    },
    enabled: !!value,
    staleTime: Infinity,
  })
  return data ?? value
}
