import { useQuery } from '@tanstack/react-query'

import { fxRates } from '@/lib/api'
import type { Asset } from '@/types'
import { useFeatureFlags } from '@/hooks/use-feature-flags'

/** A held value that needs a rate to reach the user's currency. */
export function needsConversion(asset: Asset, userCurrency: string): boolean {
  return asset.current_value != null && asset.current_value !== 0 && asset.currency !== userCurrency
}

/** Only asks the server when some asset actually needs converting. */
export function useExchangeRatesNeedSetup(assets: Asset[] | undefined, userCurrency: string): boolean {
  // The public demo has no rate provider on purpose: its rates come with the
  // seeded data, and a visitor has nothing to set up.
  const { demoMode } = useFeatureFlags()
  const hasForeignCurrencyAssets = assets?.some((asset) => needsConversion(asset, userCurrency)) ?? false
  const { data } = useQuery({
    queryKey: ['fx-rates', 'status'],
    queryFn: fxRates.status,
    enabled: hasForeignCurrencyAssets && !demoMode,
    staleTime: 0,
  })
  return !demoMode && hasForeignCurrencyAssets && data?.configured === false
}
