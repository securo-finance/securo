import type { Workspace } from '@/types'

/**
 * Whether a workspace keeps its books in Brazil, for content that only makes
 * sense there (the export steps of Brazilian banks).
 *
 * Read from the workspace's own settings, never from the interface language:
 * a Brazilian can use the app in English, and a Portuguese speaker in Lisbon
 * banks elsewhere. The country it files in (`tax_jurisdiction`) decides when
 * set; a workspace that never set one goes by its currency, BRL.
 */
export function isBrazilianWorkspace(
  workspace: Pick<Workspace, 'tax_jurisdiction' | 'default_currency'> | null | undefined,
): boolean {
  if (!workspace) return false
  const jurisdiction = workspace.tax_jurisdiction?.trim()
  if (jurisdiction) return jurisdiction.toUpperCase() === 'BR'
  return (workspace.default_currency ?? '').trim().toUpperCase() === 'BRL'
}
