import { useQuery } from '@tanstack/react-query'
import { info } from '@/lib/api'

/**
 * Reads /api/info once per session. Optional modules (agents, etc.) check
 * the returned flags so their nav items / routes stay hidden when the
 * server has the feature disabled.
 */
export function useFeatureFlags() {
  const { data, isLoading, isError } = useQuery({
    queryKey: ['app-info'],
    queryFn: () => info.get(),
    staleTime: 1000 * 60 * 60,
  })
  return {
    isLoading,
    /** The flags couldn't be read: every feature reads as off, though it may not be. */
    isError: isError && data === undefined,
    /** The flags were read: off means off. */
    isKnown: data !== undefined,
    agentsEnabled: !!data?.features?.agents,
    demoMode: !!data?.features?.demo,
    // On unless the server says otherwise, matching the backend default.
    benchmarksEnabled: data?.features?.performance_benchmarks !== false,
    pluginsEnabled: !!data?.features?.plugins,
    documentAiEnabled: !!data?.features?.document_ai,
    // Build identity of the backend answering — null until /api/info lands.
    version: data?.version ?? null,
    revision: data?.revision ?? null,
    /** Voice input can be turned on per workspace, in its settings (ADR 0066). */
    voiceInputEnabled: !!data?.features?.voice_input,
    /** An agent can categorize what the rules leave uncategorized (ADR 0076). */
    categoryFallbackEnabled: !!data?.features?.category_fallback,
    /** People pick the agent on the rules page (never on a managed instance). */
    categoryFallbackConfigurable: !!data?.features?.category_fallback_settings,
    /** Fiscal documents can be issued from invoices (ADR 0109). */
    fiscalDocumentsEnabled: !!data?.features?.fiscal_documents,
    /** A hosted instance (ADR 0045): the shell hides what only a self-hoster acts on. */
    managedInstance: !!data?.features?.managed,
    /** The operator's page for the account holder's subscription; null when there is none. */
    accountManagementUrl: data?.account_management_url || null,
  }
}
