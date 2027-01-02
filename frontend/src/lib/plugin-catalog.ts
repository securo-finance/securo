import type { PluginCatalogEntry } from '@/types'

export type PluginType = 'data' | 'interface' | 'code' | 'agents'
export type PluginSort = 'popular' | 'trending' | 'updated' | 'newest' | 'name'
export type PluginStatus = 'installed' | 'updates' | 'local'
export type WorkspaceType = 'personal' | 'business'

export const WORKSPACE_TYPES: WorkspaceType[] = ['personal', 'business']

/** The one workspace type a plugin is limited to, or null when it's for both. */
export function onlyFor(entry: PluginCatalogEntry): WorkspaceType | null {
  const types = WORKSPACE_TYPES.filter((type) => entry.workspaces.includes(type))
  return types.length === 1 ? types[0] : null
}

/** What each contribution kind makes a plugin: data, interface, code, or tools for the agents. */
export const KIND_TYPE: Record<string, PluginType> = {
  category_groups: 'data',
  categories: 'data',
  rules: 'data',
  csv_presets: 'data',
  fiscal_jurisdictions: 'data',
  invoice_labels: 'data',
  widgets: 'interface',
  reports: 'interface',
  dashboard_layouts: 'interface',
  themes: 'interface',
  connectors: 'code',
  integrations: 'code',
  parsers: 'code',
  price_providers: 'code',
  agent_tools: 'code',
  mcp_servers: 'agents',
}

export const PLUGIN_TYPES: PluginType[] = ['data', 'interface', 'code', 'agents']

export interface PluginFilters {
  query: string
  type: PluginType | null
  kind: string | null
  locale: string | null
  status: PluginStatus | null
  workspace: WorkspaceType | null
}

export const NO_FILTERS: PluginFilters = { query: '', type: null, kind: null, locale: null, status: null, workspace: null }

/** A plugin in the list, and whether a folder on the server has a copy of it. */
export interface PluginListing extends PluginCatalogEntry {
  has_local?: boolean
}

/**
 * The catalog with the server's own folders in it, one row per plugin. A
 * folder's copy takes the place of the public one, except where the workspace
 * runs the public version: that row is what its updates are about.
 */
export function withLocal(catalog: PluginCatalogEntry[], local: PluginCatalogEntry[]): PluginListing[] {
  if (!local.length) return catalog
  const folders = new Map(local.map((entry) => [entry.id, entry]))
  const listed = catalog.map((entry): PluginListing => {
    const folder = folders.get(entry.id)
    if (!folder) return entry
    folders.delete(entry.id)
    // The folder's word on what is installed: it's read afresh, while the catalog's may be an older answer.
    const { installed_version, installed_source, enabled } = folder
    const shown = installed_source === 'catalog' ? entry : folder
    return { ...shown, installed_version, installed_source, enabled, has_local: !folder.folder_missing }
  })
  const own = [...folders.values()].map((entry): PluginListing => ({ ...entry, has_local: !entry.folder_missing }))
  return [...own, ...listed]
}

export function hasFilters(filters: PluginFilters): boolean {
  return Boolean(filters.query.trim() || filters.type || filters.kind || filters.locale || filters.status || filters.workspace)
}

/** The contribution kinds a plugin actually brings. */
export function contributedKinds(entry: PluginCatalogEntry): string[] {
  return Object.entries(entry.contributes)
    .filter(([, count]) => count > 0)
    .map(([kind]) => kind)
}

export function pluginTypes(entry: PluginCatalogEntry): PluginType[] {
  const types = new Set(contributedKinds(entry).map((kind) => KIND_TYPE[kind]).filter(Boolean))
  return PLUGIN_TYPES.filter((type) => types.has(type))
}

/** Languages the plugin speaks: those it declares and those its name is in. */
export function pluginLocales(entry: PluginCatalogEntry): string[] {
  return [...new Set([...entry.locales, ...Object.keys(entry.name)])]
}

/** Growth this week relative to the plugin's size before it, so small plugins can trend. */
export function trendScore(entry: PluginCatalogEntry): number {
  return entry.stars_7d / (entry.stars - entry.stars_7d + 10)
}

function fold(text: string): string {
  return text.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase()
}

function matches(entry: PluginCatalogEntry, query: string): boolean {
  const words = fold(query).split(/\s+/).filter(Boolean)
  if (!words.length) return true
  const haystack = fold(
    [
      ...Object.values(entry.name),
      ...Object.values(entry.description),
      entry.id,
      entry.owner,
      ...entry.topics,
    ].join(' '),
  )
  return words.every((word) => haystack.includes(word))
}

export function filterPlugins(entries: PluginListing[], filters: PluginFilters): PluginListing[] {
  return entries.filter(
    (entry) =>
      matches(entry, filters.query) &&
      (!filters.type || pluginTypes(entry).includes(filters.type)) &&
      (!filters.kind || contributedKinds(entry).includes(filters.kind)) &&
      (!filters.locale || pluginLocales(entry).includes(filters.locale)) &&
      (filters.status !== 'installed' || entry.installed_version !== null) &&
      (filters.status !== 'updates' || entry.update_available) &&
      (filters.status !== 'local' || entry.has_local === true || entry.source === 'local') &&
      (!filters.workspace || entry.workspaces.includes(filters.workspace)),
  )
}

function time(value: string | null): number {
  return value ? Date.parse(value) : 0
}

export function sortPlugins(entries: PluginListing[], sort: PluginSort, nameOf: (e: PluginCatalogEntry) => string): PluginListing[] {
  const byName = (a: PluginCatalogEntry, b: PluginCatalogEntry) => nameOf(a).localeCompare(nameOf(b))
  const compare: Record<PluginSort, (a: PluginCatalogEntry, b: PluginCatalogEntry) => number> = {
    popular: (a, b) => b.stars - a.stars || byName(a, b),
    trending: (a, b) => trendScore(b) - trendScore(a) || b.stars - a.stars || byName(a, b),
    updated: (a, b) => time(b.updated_at) - time(a.updated_at) || byName(a, b),
    newest: (a, b) => time(b.added_at) - time(a.added_at) || byName(a, b),
    name: byName,
  }
  return [...entries].sort(compare[sort])
}

/** Plugins that gained stars this week, fastest-growing first. */
export function trendingPlugins(entries: PluginListing[], limit: number): PluginListing[] {
  return entries
    .filter((entry) => entry.stars_7d > 0 && !entry.revoked)
    .sort((a, b) => trendScore(b) - trendScore(a))
    .slice(0, limit)
}

/** Plugins that joined the catalog in the last `days` days, newest first. */
export function newPlugins(entries: PluginListing[], limit: number, days = 30, now = Date.now()): PluginListing[] {
  const since = now - days * 24 * 60 * 60 * 1000
  return entries
    .filter((entry) => time(entry.added_at) >= since && !entry.revoked)
    .sort((a, b) => time(b.added_at) - time(a.added_at))
    .slice(0, limit)
}
