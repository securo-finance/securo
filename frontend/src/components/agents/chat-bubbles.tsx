import type { ReactNode } from 'react'
import { ShellLogo } from '@/components/shell-logo'
import { useTranslation } from 'react-i18next'
import { chatTimeLabel } from '@/lib/chat-time'
import { cn } from '@/lib/utils'

/** The assistant's mark beside its messages, as in the first-run conversation. */
export function AssistantAvatar() {
  return (
    <span className="mb-0.5 flex size-7 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
      <ShellLogo size={14} />
    </span>
  )
}

/**
 * One assistant message: a soft bubble with its corner toward the avatar.
 * Consecutive messages of one reply show the avatar once, beside the last.
 */
export function AssistantBubble({ children, avatar = true, className }: {
  children: ReactNode
  avatar?: boolean
  className?: string
}) {
  return (
    <div className="flex items-end gap-2">
      {avatar ? <AssistantAvatar /> : <span className="w-7 shrink-0" aria-hidden />}
      <div
        className={cn(
          'min-w-0 max-w-[85%] overflow-x-auto rounded-2xl rounded-bl-md bg-muted px-4 py-2.5',
          className,
        )}
      >
        {children}
      </div>
    </div>
  )
}

/** What sits under an assistant bubble (cards, tool lines), lined up with it. */
export function AssistantAside({ children }: { children: ReactNode }) {
  return <div className="ms-9 min-w-0 space-y-2">{children}</div>
}

/** One message of the person's, on the other side, in the primary color. */
export function UserBubble({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <div className="flex justify-end">
      <div
        className={cn(
          'max-w-[85%] space-y-1.5 rounded-2xl rounded-br-md bg-primary px-4 py-2.5 text-primary-foreground',
          className,
        )}
      >
        {children}
      </div>
    </div>
  )
}

/** When the messages below it were sent, centered between them, in the
 *  interface's language (its "Yesterday" is a word, not a number format). */
export function ChatTime({ at }: { at: string }) {
  const { i18n } = useTranslation()
  const locale = i18n.resolvedLanguage ?? i18n.language
  const when = new Date(at)
  if (Number.isNaN(when.getTime())) return null
  return (
    <div className="flex justify-center pt-1">
      <time dateTime={at} className="text-[11px] font-medium text-muted-foreground/80">
        {chatTimeLabel(when, new Date(), locale)}
      </time>
    </div>
  )
}
