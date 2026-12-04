import { createContext, useContext } from 'react'

/** A `show_page` result: a Securo page the assistant opens or offers (ADR 0072). */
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
    && typeof (data as { url?: unknown }).url === 'string' && (data as { url: string }).url.startsWith('/')
}

/** A link inside Securo (not another site, not a protocol-relative URL). */
export function isAppLink(href: string | undefined): href is string {
  return Boolean(href) && href!.startsWith('/') && !href!.startsWith('//')
}

/** How the chat around a message opens a page: the side panel steps aside,
 *  the full agent page hands its conversation to the side panel. Unset: a
 *  plain navigation. */
export const OpenPageContext = createContext<((url: string) => void) | null>(null)

export function useOpenPageHandler(): ((url: string) => void) | null {
  return useContext(OpenPageContext)
}
