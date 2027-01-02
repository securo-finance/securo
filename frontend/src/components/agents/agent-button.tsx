import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Bot, Loader2, MessageSquareText, PenLine, Wrench } from 'lucide-react'
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover'
import { agentStatus, toolLabel } from '@/hooks/use-active-runs'
import type { AgentRunNow, AgentUnreadAnswer } from '@/lib/api'
import { formatRelative } from '@/lib/relative-time'
import { cn } from '@/lib/utils'

interface Props {
  runs: AgentRunNow[]
  /** Answers finished that the person has not seen yet. */
  unread: AgentUnreadAnswer[]
  onOpen: () => void
  onOpenRun: (run: AgentRunNow) => void
  onOpenUnread: (item: AgentUnreadAnswer) => void
  /** `pill`: the top bar's labelled button. `icon`: the header's, from `md` to `lg`. `menu`: an
   *  item of the phone's menu, with what is going on listed under it, as touch has no hover. */
  variant: 'pill' | 'icon' | 'menu'
  title: string
  className?: string
}

// A short delay before closing, so the pointer can travel from the button to
// the card without it vanishing on the way.
const CLOSE_DELAY_MS = 150

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [active])
  return now
}

function elapsed(startedAt: number, now: number): string {
  const seconds = Math.max(0, Math.round(now / 1000 - startedAt))
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  return `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`
}

/**
 * The agent button. While an answer is being worked on (ADR 0068) it moves,
 * and hovering it shows what each run is doing: so it is plain that work is
 * going on even with the chat closed. A click opens the chat, or the run's
 * conversation from the card.
 */
export function AgentButton({ runs, unread, onOpen, onOpenRun, onOpenUnread, variant, title, className }: Props) {
  const { t } = useTranslation()
  const working = runs.length > 0
  const hasNews = unread.length > 0
  const worthShowing = working || hasNews
  const [open, setOpen] = useState(false)
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const menu = variant === 'menu'
  const now = useNow((open || menu) && working)

  const show = () => {
    if (closeTimer.current) clearTimeout(closeTimer.current)
    if (worthShowing) setOpen(true)
  }
  const hide = () => {
    if (closeTimer.current) clearTimeout(closeTimer.current)
    closeTimer.current = setTimeout(() => setOpen(false), CLOSE_DELAY_MS)
  }
  useEffect(() => () => {
    if (closeTimer.current) clearTimeout(closeTimer.current)
  }, [])
  // Nothing left to show: the card goes with the last run and answer.
  const shown = open && worthShowing

  const activityText = (activity: string) => {
    if (activity === 'writing') return t('agents.working.writing')
    if (activity.startsWith('tool:')) return t('agents.working.tool', { tool: toolLabel(activity.slice(5)) })
    return t('agents.working.thinking')
  }
  const ActivityIcon = ({ activity }: { activity: string }) => {
    if (activity === 'writing') return <PenLine className="h-3.5 w-3.5 shrink-0" />
    if (activity.startsWith('tool:')) return <Wrench className="h-3.5 w-3.5 shrink-0" />
    return <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
  }

  const label = [title, ...agentStatus(t, runs.length, unread.length)].join(' · ')

  const button = (
        <button
          type="button"
          onClick={onOpen}
          onPointerEnter={menu ? undefined : show}
          onPointerLeave={menu ? undefined : hide}
          onFocus={menu ? undefined : show}
          onBlur={menu ? undefined : hide}
          title={menu || worthShowing ? undefined : title}
          aria-label={label}
          data-working={working || undefined}
          className={cn('relative', variant === 'icon' && 'inline-flex items-center justify-center align-middle', className)}
        >
          <span className="relative flex">
            <Bot size={menu ? 17 : variant === 'pill' ? 16 : 18} className={cn(working && 'text-primary')} />
            {working && (
              // A ring turning around the robot while the agent works.
              <span
                className="pointer-events-none absolute -inset-[5px] rounded-full border-2 border-primary/20 border-t-primary motion-safe:animate-spin"
                data-testid="agent-working-ring"
                aria-hidden
              />
            )}
            {!working && hasNews && variant === 'icon' && (
              <span
                className="absolute -end-2 -top-2 flex h-4 min-w-4 items-center justify-center rounded-full bg-primary px-1 text-[9px] font-semibold leading-none tabular-nums text-primary-foreground"
                data-testid="agent-unread-count"
                aria-hidden
              >
                {unread.length > 9 ? '9+' : unread.length}
              </span>
            )}
          </span>
          {variant !== 'icon' && (
            <span className={cn('inline-flex items-center gap-1.5', menu && 'min-w-0 flex-1 justify-between')}>
              {title}
              {hasNews && (
                // Answers not seen yet: the count, like the notifications bell.
                <span
                  className="rounded-full bg-primary px-1.5 text-[10px] font-semibold leading-4 tabular-nums text-primary-foreground"
                  data-testid="agent-unread-count"
                  aria-hidden
                >
                  {unread.length > 9 ? '9+' : unread.length}
                </span>
              )}
            </span>
          )}
        </button>
  )

  const details = (
    <>
        {working && (
          <>
            <div className="flex items-center gap-2 border-b border-border px-4 py-3">
              <span className="h-3.5 w-3.5 shrink-0 rounded-full border-2 border-primary/20 border-t-primary motion-safe:animate-spin" aria-hidden />
              <h2 className="text-sm font-semibold">{t('agents.working.title', { count: runs.length })}</h2>
            </div>
            <ul className="max-h-64 overflow-y-auto py-1" data-testid="agent-runs-list">
              {runs.map((run) => (
                <li key={run.run_id}>
                  <button
                    type="button"
                    onClick={() => {
                      setOpen(false)
                      onOpenRun(run)
                    }}
                    className="flex w-full flex-col gap-1 px-4 py-2.5 text-start transition-colors hover:bg-muted/60 focus-visible:bg-muted/60 focus-visible:outline-none"
                  >
                    <span className="line-clamp-2 text-sm text-foreground">{run.label || t('agents.working.untitled')}</span>
                    <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                      <ActivityIcon activity={run.activity} />
                      <span className="min-w-0 truncate">{activityText(run.activity)}</span>
                      <span className="ms-auto shrink-0 tabular-nums">{elapsed(run.started_at, now)}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </>
        )}
        {hasNews && (
          <>
            <div className={cn('flex items-center gap-2 border-b border-border px-4 py-3', working && 'border-t')}>
              <MessageSquareText className="h-3.5 w-3.5 text-primary" />
              <h2 className="text-sm font-semibold">{t('agents.unread.title', { count: unread.length })}</h2>
            </div>
            <ul className="max-h-64 overflow-y-auto py-1" data-testid="agent-unread-list">
              {unread.map((item) => (
                <li key={item.conversation_id}>
                  <button
                    type="button"
                    onClick={() => {
                      setOpen(false)
                      onOpenUnread(item)
                    }}
                    className="flex w-full items-center gap-2 px-4 py-2.5 text-start transition-colors hover:bg-muted/60 focus-visible:bg-muted/60 focus-visible:outline-none"
                  >
                    <span className="h-2 w-2 shrink-0 rounded-full bg-primary" aria-hidden />
                    <span className="min-w-0 flex-1 truncate text-sm text-foreground">{item.title || t('agents.working.untitled')}</span>
                    <span className="shrink-0 text-xs text-muted-foreground">{formatRelative(item.answered_at)}</span>
                  </button>
                </li>
              ))}
            </ul>
          </>
        )}
    </>
  )

  if (menu) {
    return (
      <>
        {button}
        {worthShowing && <div className="mt-1 overflow-hidden rounded-lg border border-border">{details}</div>}
      </>
    )
  }

  return (
    <Popover open={shown} onOpenChange={(o) => !o && setOpen(false)}>
      <PopoverAnchor asChild>{button}</PopoverAnchor>
      <PopoverContent
        align="end"
        sideOffset={10}
        collisionPadding={12}
        onPointerEnter={show}
        onPointerLeave={hide}
        onOpenAutoFocus={(e) => e.preventDefault()}
        className="w-80 max-w-[calc(100vw-1.5rem)] overflow-hidden p-0"
      >
        {details}
        <p className="border-t border-border px-4 py-2 text-[11px] text-muted-foreground">
          {t('agents.working.hint')}
        </p>
      </PopoverContent>
    </Popover>
  )
}
