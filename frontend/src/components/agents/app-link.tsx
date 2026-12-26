import type { ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import { isAppLink, useOpenPageHandler } from '@/lib/agent-navigation'

/** A link in a chat message: in place inside Securo, in a new tab elsewhere. */
export function ChatLink({ href, children }: { href?: string; children?: ReactNode }) {
  return isAppLink(href) ? <AppLink href={href}>{children}</AppLink> : (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="text-primary underline underline-offset-2 hover:opacity-80"
    >
      {children}
    </a>
  )
}

/** A link inside Securo opens in place, as the chat around it opens pages
 *  (ADR 0073), not in a new tab. */
export function AppLink({ href, children }: { href: string; children?: ReactNode }) {
  const navigate = useNavigate()
  const handler = useOpenPageHandler()
  return (
    <a
      href={href}
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return
        e.preventDefault()
        if (handler) handler(href)
        else navigate(href)
      }}
      className="text-primary underline underline-offset-2 hover:opacity-80"
    >
      {children}
    </a>
  )
}
