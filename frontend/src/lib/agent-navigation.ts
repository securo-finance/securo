import { createContext, useContext } from 'react'

/** A `show_page` result: a Securo page the assistant opens or offers (ADR 0073). */
export interface NavigateResult {
  kind: 'navigate'
  page: string
  title: string
  url: string
  filters: Record<string, string>
  label: string
  /** The person asked to go there: opened as the answer arrives. */
  open: boolean
}

export function isNavigateResult(name: string, data: unknown): data is NavigateResult {
  return name === 'show_page' && Boolean(data) && (data as { kind?: string }).kind === 'navigate'
    && typeof (data as { url?: unknown }).url === 'string' && isAppLink((data as { url: string }).url)
}

// Only whether the link leaves the origin matters. Two of them, so a link
// naming one of these hosts (`//a.securo.invalid`) still leaves the other.
const PROBE_ORIGINS = ['https://a.securo.invalid', 'https://b.securo.invalid']

/** A link inside Securo: a path that the browser also resolves to this
 *  site. Not another site, a protocol-relative URL, or a path the browser
 *  reads as one (`/\evil.example`, `/<tab>/evil.example`). */
export function isAppLink(href: string | undefined): href is string {
  if (!href || !href.startsWith('/')) return false
  try {
    return PROBE_ORIGINS.every((origin) => new URL(href, origin).origin === origin)
  } catch {
    return false
  }
}

/** How the chat around a message opens a page: the side panel steps aside,
 *  the full agent page hands its conversation to the side panel. Unset: a
 *  plain navigation. */
export const OpenPageContext = createContext<((url: string) => void) | null>(null)

export function useOpenPageHandler(): ((url: string) => void) | null {
  return useContext(OpenPageContext)
}
