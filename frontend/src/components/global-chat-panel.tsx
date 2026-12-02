/**
 * Global slide-over chat — available from every page (⌘J / Ctrl+J).
 *
 * Header surfaces:
 *   - Agent selector (all non-archived agents; default agent pre-selected)
 *   - Conversation history toggle (resume any prior thread)
 *   - New-conversation +
 *   - Close ×
 *
 * On a managed instance there is no selector and no link to the builder:
 * the panel talks to the workspace's one assistant and shows its
 * knowledge base in place of the settings link (ADR 0064).
 *
 * Conversation persistence: the active conversationId is kept in
 * localStorage keyed by agent. Re-opening the panel resumes the same
 * thread instead of starting fresh — the explicit "+" button is the
 * only way to start a new one, unless the stored conversation was deleted
 * elsewhere, in which case it is forgotten and the next message starts one.
 *
 * Page context: each send forwards a `page_context` snapshot built
 * from the active page's registration (or a synthesized fallback).
 */
import { useMemo, useState } from 'react'
import { Dialog as DialogPrimitive } from 'radix-ui'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { ArrowLeft, BookOpen, History, Loader2, Plus, Settings, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { agents } from '@/lib/api'
import type { Agent, AgentConversation } from '@/lib/api'
import { ChatPanel } from '@/components/agents/chat-panel'
import { KnowledgeSection } from '@/components/agents/knowledge-section'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { getEffectivePageChatContext } from '@/lib/page-chat-context'
import { formatRelative } from '@/lib/relative-time'
import { cn } from '@/lib/utils'

interface Props {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** A message to send to the active agent as soon as the panel is ready. */
  initialMessage?: string | null
  onInitialMessageSent?: () => void
}

const STORAGE_KEY = 'securo.global-chat'

interface PersistedState {
  agentId?: string
  // One conversation pinned per agent so switching agents doesn't lose
  // either thread. Keyed by agent id.
  conversationByAgent?: Record<string, string>
}

function readState(): PersistedState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    return raw ? (JSON.parse(raw) as PersistedState) : {}
  } catch {
    return {}
  }
}

function writeState(s: PersistedState) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(s))
  } catch {
    // localStorage can be disabled (private mode, quota); silent fallback.
  }
}

export function GlobalChatPanel({ open, onOpenChange, initialMessage, onInitialMessageSent }: Props) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  // On a managed instance the workspace has one assistant, created by the
  // default lookup; there is no list to pick from and no builder (ADR 0064).
  const { managedInstance } = useFeatureFlags()
  const [view, setView] = useState<'chat' | 'history' | 'knowledge'>('chat')
  // Bumped on every "new conversation" click + agent switch so the
  // textarea refocuses even when conversationId itself doesn't change.
  const [focusBump, setFocusBump] = useState(0)

  // Persisted preferences (agent + per-agent active conversation).
  const [persisted, setPersisted] = useState<PersistedState>(() => readState())

  const { data: agentsList, isLoading: loadingAgents } = useQuery({
    queryKey: ['agents'],
    queryFn: () => agents.list(false),
    enabled: open && !managedInstance,
    staleTime: 1000 * 30,
  })
  // A saved choice counts only while that agent still exists; otherwise the
  // default is looked up, as when nothing was saved.
  const savedAgentExists = Boolean(persisted.agentId && agentsList?.some((a) => a.id === persisted.agentId))
  const { data: defaultAgent, isFetched: defaultChecked } = useQuery({
    queryKey: ['agents-default'],
    queryFn: () => agents.getDefault(),
    enabled: open && (managedInstance || !savedAgentExists),
    retry: false,
    staleTime: 1000 * 60,
  })
  // A message from elsewhere waits until we know which agent gets it: the
  // saved choice, or the default once that lookup is done (failed counts as done).
  const agentSettled = savedAgentExists || defaultChecked

  // Resolve which agent is active. Order: persisted choice → default →
  // first in the list. The picked id always points at an agent that
  // still exists; falls back gracefully when the persisted one was
  // archived/deleted.
  const activeAgent: Agent | undefined = useMemo(() => {
    if (managedInstance) return defaultAgent
    if (!agentsList || agentsList.length === 0) return undefined
    if (persisted.agentId) {
      const hit = agentsList.find((a) => a.id === persisted.agentId)
      if (hit) return hit
    }
    if (defaultAgent && agentsList.find((a) => a.id === defaultAgent.id)) {
      return agentsList.find((a) => a.id === defaultAgent.id)
    }
    return agentsList[0]
  }, [managedInstance, agentsList, persisted.agentId, defaultAgent])
  const loading = managedInstance ? open && !defaultChecked : loadingAgents
  const noAgent = managedInstance ? defaultChecked && !defaultAgent : Boolean(agentsList && agentsList.length === 0)

  const conversationId = activeAgent ? persisted.conversationByAgent?.[activeAgent.id] ?? null : null

  function setConversationForActive(cid: string | null) {
    if (!activeAgent) return
    setPersisted((prev) => {
      const next = { ...prev, conversationByAgent: { ...(prev.conversationByAgent || {}) } }
      if (cid === null) delete next.conversationByAgent![activeAgent.id]
      else next.conversationByAgent![activeAgent.id] = cid
      writeState(next)
      return next
    })
  }

  function selectAgent(id: string) {
    setPersisted((prev) => {
      const next = { ...prev, agentId: id }
      writeState(next)
      return next
    })
    setView('chat')
    setFocusBump((n) => n + 1)
  }

  function startNewConversation() {
    setConversationForActive(null)
    setView('chat')
    setFocusBump((n) => n + 1)
  }

  // When the panel opens, default the inner view to chat (history view
  // is opt-in). Conversation itself is NOT reset — the user explicitly
  // clicks + to start a new one.
  const [panelSource, setPanelSource] = useState<{ open: typeof open } | null>(null)
  if (!panelSource || panelSource.open !== open) {
    setPanelSource({ open })
    if (open) {
      setView('chat')
      setFocusBump((n) => n + 1)
    }
  }

  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay
          className={cn(
            // Match the command palette (⌘K) overlay: light background-
            // tinted veil + small blur. Distinct from the heavier
            // bg-black/30 we had before, which felt like a modal cut.
            'fixed inset-0 z-50 backdrop-blur-[3px] bg-background/40',
            'data-[state=open]:animate-in data-[state=closed]:animate-out',
            'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
          )}
        />
        <DialogPrimitive.Content
          aria-describedby={undefined}
          className={cn(
            'fixed end-0 top-0 z-50 h-full w-full sm:w-[440px] md:w-[480px] bg-background border-s shadow-xl',
            'flex flex-col outline-none',
            'data-[state=open]:animate-in data-[state=closed]:animate-out',
            'data-[state=closed]:slide-out-to-right data-[state=open]:slide-in-from-right',
            'rtl:data-[state=closed]:slide-out-to-left rtl:data-[state=open]:slide-in-from-left',
            'duration-200',
          )}
        >
          <DialogPrimitive.Title className="sr-only">
            {t('agents.globalChat.title')}
          </DialogPrimitive.Title>

          <header className="flex items-center justify-between gap-2 px-3 py-2 border-b shrink-0">
            <div className="flex items-center gap-1 min-w-0 flex-1">
              {view !== 'chat' ? (
                <>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="-ms-1 px-1.5"
                    onClick={() => setView('chat')}
                    aria-label={t('agents.globalChat.backToChat')}
                  >
                    <ArrowLeft className="h-4 w-4" />
                  </Button>
                  <span className="text-sm font-medium truncate">
                    {view === 'history'
                      ? t('agents.globalChat.history', 'Recent conversations')
                      : t('agents.globalChat.knowledge')}
                  </span>
                </>
              ) : !managedInstance && agentsList && agentsList.length > 1 ? (
                // Styled Radix Select — matches the rest of the app and
                // gets a proper popover with active-state styling. The
                // trigger sheds borders to fit the slim header bar.
                <Select value={activeAgent?.id ?? ''} onValueChange={selectAgent}>
                  <SelectTrigger
                    aria-label={t('agents.globalChat.selectAgent', 'Select agent')}
                    className={cn(
                      'h-8 gap-1.5 border-0 bg-transparent shadow-none focus-visible:ring-0',
                      'px-2 -ms-1 hover:bg-muted text-sm font-medium',
                      'data-[size=default]:h-8',
                    )}
                  >
                    {/* The SelectValue renders the matching SelectItem's
                        children, so the dot + name + badge live inside
                        each item. We don't add a separate dot here or
                        it'd appear twice. */}
                    <SelectValue placeholder={t('agents.globalChat.selectAgent', 'Select agent')} />
                  </SelectTrigger>
                  <SelectContent align="start" className="max-h-[60vh]">
                    {agentsList.map((a) => (
                      <SelectItem key={a.id} value={a.id}>
                        <span className="inline-flex items-center gap-2">
                          <span
                            className="inline-block h-2 w-2 rounded-full shrink-0"
                            style={{ backgroundColor: a.color }}
                            aria-hidden
                          />
                          <span>{a.name}</span>
                          {a.is_default && (
                            <span className="text-[10px] uppercase tracking-wider px-1.5 py-0.5 rounded bg-amber-200/70 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
                              {t('agents.defaultBadge', 'Default')}
                            </span>
                          )}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <div className="inline-flex items-center gap-2 px-2 -ms-1">
                  <span
                    className="inline-block h-2 w-2 rounded-full shrink-0"
                    style={{ backgroundColor: activeAgent?.color ?? 'transparent' }}
                    aria-hidden
                  />
                  <span className="text-sm font-medium truncate">
                    {activeAgent?.is_managed
                      ? t('nav.assistant')
                      : activeAgent?.name ?? t('agents.globalChat.title')}
                  </span>
                  {activeAgent?.is_default && !activeAgent.is_managed && (
                    <span className="text-[10px] uppercase tracking-wider px-1.5 py-0.5 rounded bg-amber-200/70 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200 shrink-0">
                      {t('agents.defaultBadge', 'Default')}
                    </span>
                  )}
                </div>
              )}
            </div>
            <div className="flex items-center gap-1">
              {view === 'chat' && activeAgent && (
                <>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      setView('history')
                      qc.invalidateQueries({ queryKey: ['global-chat-conversations', activeAgent.id] })
                    }}
                    aria-label={t('agents.globalChat.history', 'Recent conversations')}
                    title={t('agents.globalChat.history', 'Recent conversations')}
                  >
                    <History className="h-4 w-4" />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={startNewConversation}
                    aria-label={t('agents.newConversation', 'New conversation')}
                    title={t('agents.newConversation', 'New conversation')}
                  >
                    <Plus className="h-4 w-4" />
                  </Button>
                </>
              )}
              {managedInstance ? (
                // No builder on a managed instance: the assistant's only
                // setting is its knowledge base, shown inside the panel.
                view === 'chat' && activeAgent && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setView('knowledge')}
                    aria-label={t('agents.globalChat.knowledge')}
                    title={t('agents.globalChat.knowledge')}
                  >
                    <BookOpen className="h-4 w-4" />
                  </Button>
                )
              ) : (
                // Settings — jumps to /agents (the management page).
                // Closing the panel after navigation so the user lands
                // on a clean view of the agents config.
                <Button
                  asChild
                  size="sm"
                  variant="ghost"
                  aria-label={t('agents.globalChat.openSettings', 'Agent settings')}
                  title={t('agents.globalChat.openSettings', 'Agent settings')}
                >
                  <Link to="/agents" onClick={() => onOpenChange(false)}>
                    <Settings className="h-4 w-4" />
                  </Link>
                </Button>
              )}
              <DialogPrimitive.Close asChild>
                <Button size="sm" variant="ghost" aria-label={t('common.close')}>
                  <X className="h-4 w-4" />
                </Button>
              </DialogPrimitive.Close>
            </div>
          </header>

          <div className="flex-1 min-h-0 flex flex-col">
            {loading && (
              <div className="flex-1 flex items-center justify-center text-muted-foreground gap-2">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span className="text-sm">{t('common.loading', 'Loading…')}</span>
              </div>
            )}
            {!loading && noAgent && (
              <div className="flex-1 flex flex-col items-center justify-center text-center px-6 gap-2 text-sm text-muted-foreground">
                {managedInstance ? (
                  <span>{t('agents.globalChat.managedUnavailable')}</span>
                ) : (
                  <>
                    <span>
                      {t(
                        'agents.globalChat.empty',
                        'No agent available. Create one in the Agents page to enable the global chat.',
                      )}
                    </span>
                    <a href="/agents" className="underline text-foreground">
                      {t('agents.globalChat.openAgents', 'Go to Agents')}
                    </a>
                  </>
                )}
              </div>
            )}
            {activeAgent && view === 'chat' && (
              <ChatPanel
                // Key on agent only. Including conversationId here would
                // remount the panel mid-stream when the SSE assigns a
                // brand-new conversation an id (null → real), wiping the
                // streaming state and hiding the loading bubble for the
                // first message of a fresh chat.
                key={activeAgent.id}
                agent={activeAgent}
                conversationId={conversationId}
                onConversationCreated={(id) => setConversationForActive(id)}
                // The stored conversation was deleted (e.g. from the Agents
                // page): forget it so the next message starts a new one.
                onConversationMissing={(id) => {
                  if (id === conversationId) setConversationForActive(null)
                }}
                focusSignal={focusBump}
                getPageContext={() => getEffectivePageChatContext()}
                initialMessage={agentSettled ? initialMessage : null}
                onInitialMessageSent={onInitialMessageSent}
              />
            )}
            {activeAgent && view === 'history' && (
              <ConversationsList
                agentId={activeAgent.id}
                activeConversationId={conversationId}
                onPick={(id) => {
                  setConversationForActive(id)
                  setView('chat')
                  setFocusBump((n) => n + 1)
                }}
              />
            )}
            {activeAgent && view === 'knowledge' && (
              <div className="flex-1 overflow-y-auto p-4">
                <KnowledgeSection agentId={activeAgent.id} />
              </div>
            )}
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  )
}

interface ConvListProps {
  agentId: string
  activeConversationId: string | null
  onPick: (id: string) => void
}

function ConversationsList({ agentId, activeConversationId, onPick }: ConvListProps) {
  const { t } = useTranslation()
  const { data, isLoading } = useQuery({
    queryKey: ['global-chat-conversations', agentId],
    queryFn: () => agents.conversations.list(agentId, 50),
    staleTime: 1000 * 10,
  })

  if (isLoading) {
    return (
      <div className="flex-1 flex items-center justify-center text-muted-foreground gap-2">
        <Loader2 className="h-4 w-4 animate-spin" />
        <span className="text-sm">{t('common.loading', 'Loading…')}</span>
      </div>
    )
  }
  if (!data || data.length === 0) {
    return (
      <div className="flex-1 flex items-center justify-center text-sm text-muted-foreground px-6 text-center">
        {t('agents.globalChat.noConversations', 'No conversations yet.')}
      </div>
    )
  }
  return (
    <div className="flex-1 overflow-y-auto divide-y">
      {data.map((c) => (
        <ConversationRow
          key={c.id}
          conv={c}
          isActive={c.id === activeConversationId}
          onClick={() => onPick(c.id)}
        />
      ))}
    </div>
  )
}

function ConversationRow({
  conv,
  isActive,
  onClick,
}: {
  conv: AgentConversation
  isActive: boolean
  onClick: () => void
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'w-full text-start px-3 py-2.5 hover:bg-muted transition-colors flex flex-col gap-0.5',
        isActive && 'bg-muted',
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-sm font-medium truncate">
          {conv.title || 'Untitled'}
        </span>
        <span className="text-[11px] text-muted-foreground shrink-0 tabular-nums">
          {formatRelative(conv.updated_at)}
        </span>
      </div>
    </button>
  )
}
