import { Bot, Code2, Database, LayoutPanelTop, type LucideIcon } from 'lucide-react'

import type { PluginType } from '@/lib/plugin-catalog'

export const TYPE_ICON: Record<PluginType, LucideIcon> = {
  data: Database,
  interface: LayoutPanelTop,
  code: Code2,
  agents: Bot,
}

/** A link to the plugin's own repository, written as GitHub writes it: `#12`, or `v1.0.0...v1.1.0` for a comparison. */
export function repositoryLinkLabel(href: string, repository: string): string | null {
  if (!href.toLowerCase().startsWith(`${repository.toLowerCase()}/`)) return null
  const path = href.slice(repository.length + 1)
  const number = /^(?:pull|issues)\/(\d+)$/.exec(path)
  return number ? `#${number[1]}` : (/^compare\/([^/?#]+)$/.exec(path)?.[1] ?? null)
}

/** "3 days ago" in the UI language. */
export function relativeDate(iso: string, lang: string): string {
  const days = Math.round((Date.parse(iso) - Date.now()) / 86_400_000)
  const format = new Intl.RelativeTimeFormat(lang, { numeric: 'auto' })
  if (Math.abs(days) < 30) return format.format(days, 'day')
  if (Math.abs(days) < 365) return format.format(Math.round(days / 30), 'month')
  return format.format(Math.round(days / 365), 'year')
}

export function languageName(locale: string, lang: string): string {
  try {
    const name = new Intl.DisplayNames([lang], { type: 'language' }).of(locale) ?? locale
    // Some languages write language names in lowercase; as a label it starts a sentence.
    return name.charAt(0).toLocaleUpperCase(lang) + name.slice(1)
  } catch {
    return locale
  }
}

export function compactNumber(value: number, lang: string): string {
  return new Intl.NumberFormat(lang, { notation: 'compact', maximumFractionDigits: 1 }).format(value)
}

/** The route of a plugin's page: `/plugins/owner/name`. */
export function pluginPath(id: string): string {
  return `/plugins/${id}`
}

/** "transactions:write" as "Read and change transactions", in the UI language. */
export function scopeLabel(scope: string, t: (key: string, options?: Record<string, unknown>) => string): string {
  const [resource, level] = scope.split(':')
  const what = t(`plugins.code.resource.${resource}`, { defaultValue: resource })
  return t(level === 'write' ? 'plugins.code.write' : 'plugins.code.read', { what })
}

/** "15 minutes", "1 hour", "7 days": a schedule's interval in the UI language. */
export function intervalLabel(minutes: number, lang: string): string {
  const [value, unit] =
    minutes % 1440 === 0 ? [minutes / 1440, 'day'] : minutes % 60 === 0 ? [minutes / 60, 'hour'] : [minutes, 'minute']
  try {
    return new Intl.NumberFormat(lang, { style: 'unit', unit, unitDisplay: 'long' }).format(value)
  } catch {
    return `${value} ${unit}`
  }
}
