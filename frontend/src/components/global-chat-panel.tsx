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
 *
 * Window mode: on a wide screen the panel can pop out into a floating
 * window, dragged by its header, that leaves the page usable behind it;
 * the mode and the window's spot are remembered. Phones keep the panel.
 */
import { agentLabel } from '@/lib/agent-label'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent, PointerEvent, RefObject } from 'react'
import { Dialog as DialogPrimitive } from 'radix-ui'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowLeft, BookOpen, GripVertical, History, Loader2, PanelRight, PictureInPicture2, Plus, Settings, X } from 'lucide-react'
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
import { useMediaQuery } from '@/hooks/use-media-query'
import {
  RESIZE_EDGES,
  clampToViewport,
  defaultWindowPosition,
  floatingWindowSize,
  readChatWindow,
  resizeWindow,
  writeChatWindow,
  type ChatWindowState,
  type Point,
  type Rect,
  type ResizeEdge,
  type Size,
} from '@/lib/floating-chat-window'
import { getEffectivePageChatContext } from '@/lib/page-chat-context'
import { formatRelative } from '@/lib/relative-time'
import { cn } from '@/lib/utils'

interface Props {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** A message to send to the active agent as soon as the panel is ready. */
  initialMessage?: string | null
  onInitialMessageSent?: () => void
  /** Open on this conversation (a run picked from the agent button). The
   *  nonce makes picking the same one again count. */
  focus?: { agentId: string | null; conversationId: string; nonce: number } | null
  /** Open in place, with no slide: something already brought it there (the
   *  first-run conversation becoming the panel). */
  instant?: boolean
  /** What to focus on close: there is no Radix trigger to go back to. Read once, then cleared. */
  returnFocusRef?: RefObject<HTMLElement | null>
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

// Below Tailwind's `md` the panel already takes the whole screen; a window
// there would only be in the way.
const CAN_FLOAT_QUERY = '(min-width: 768px)'
const KEYBOARD_STEP = 24

function viewportSize(): Size {
  return { width: window.innerWidth, height: window.innerHeight }
}

/** Mode, spot, size, dragging and resizing of the floating window. */
function useChatWindow(open: boolean) {
  const canFloat = useMediaQuery(CAN_FLOAT_QUERY)
  const [state, setState] = useState<ChatWindowState>(() => readChatWindow())
  const floating = canFloat && state.mode === 'floating'

  const [viewport, setViewport] = useState<Size>(viewportSize)
  useEffect(() => {
    if (!floating) return
    const onResize = () => setViewport(viewportSize())
    // The screen may have changed while the window was off (docked, or too
    // narrow to float): measure it now, not only on the next resize.
    onResize()
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [floating])

  const savedSize = floatingWindowSize(viewport, state.size)
  // Clamped on every render, so a smaller window never strands it off screen.
  const saved = clampToViewport(state.position ?? defaultWindowPosition(savedSize, viewport), savedSize, viewport)
  const [dragPosition, setDragPosition] = useState<Point | null>(null)
  // The window while an edge or corner is being dragged; saved on release.
  const [liveRect, setLiveRect] = useState<Rect | null>(null)
  const size: Size = liveRect ?? savedSize
  const position: Point = liveRect ?? dragPosition ?? saved
  const grab = useRef<Point | null>(null)
  const resizing = useRef<{ edge: ResizeEdge; start: Rect; pointer: Point } | null>(null)

  // This hook outlives the chat: closing it mid-drag (Esc) takes the header
  // away before the release arrives, so the drag ends here, unsaved.
  useEffect(() => {
    if (open) return
    grab.current = null
    resizing.current = null
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setDragPosition(null)
    setLiveRect(null)
  }, [open])

  // Updates build on the latest state: key presses can land before a render.
  function save(change: (prev: ChatWindowState) => ChatWindowState) {
    setState((prev) => {
      const next = change(prev)
      writeChatWindow(next)
      return next
    })
  }

  function setMode(mode: ChatWindowState['mode']) {
    // The screen may have changed size while the window was docked.
    setViewport(viewportSize())
    save((prev) => ({ ...prev, mode }))
  }

  function moveTo(point: Point) {
    save((prev) => ({ ...prev, position: clampToViewport(point, size, viewport) }))
  }

  function moveBy(dx: number, dy: number) {
    save((prev) => {
      const from = clampToViewport(prev.position ?? defaultWindowPosition(size, viewport), size, viewport)
      return { ...prev, position: clampToViewport({ x: from.x + dx, y: from.y + dy }, size, viewport) }
    })
  }

  const dragHandlers = {
    onPointerDown(e: PointerEvent<HTMLElement>) {
      if (!floating || e.button !== 0) return
      // React bubbles events from portals (the agent list) through the
      // component tree: only a press on the header itself starts a drag.
      if (!e.currentTarget.contains(e.target as Node)) return
      // The header's own controls keep their clicks; the grip is the one
      // control that drags.
      const target = e.target as HTMLElement
      if (!target.closest('[data-drag-handle]') && target.closest('button, a, input, textarea, [role="combobox"]')) return
      grab.current = { x: e.clientX - position.x, y: e.clientY - position.y }
      e.currentTarget.setPointerCapture?.(e.pointerId)
      e.preventDefault()
    },
    onPointerMove(e: PointerEvent<HTMLElement>) {
      if (!grab.current) return
      setDragPosition(clampToViewport({ x: e.clientX - grab.current.x, y: e.clientY - grab.current.y }, size, viewport))
    },
    onPointerUp(e: PointerEvent<HTMLElement>) {
      if (!grab.current) return
      grab.current = null
      e.currentTarget.releasePointerCapture?.(e.pointerId)
      if (dragPosition) moveTo(dragPosition)
      setDragPosition(null)
    },
    // A drag the browser takes away (a cancelled touch, capture lost) ends
    // where it started: nothing is saved, and the saved spot shows again.
    onPointerCancel() {
      grab.current = null
      setDragPosition(null)
    },
    onLostPointerCapture() {
      grab.current = null
      setDragPosition(null)
    },
  }

  function saveRect(rect: Rect) {
    save((prev) => ({
      ...prev,
      size: { width: rect.width, height: rect.height },
      position: { x: rect.x, y: rect.y },
    }))
  }

  /** Back to the preferred size, kept where it is as far as the screen allows. */
  function resetSize() {
    save((prev) => {
      const next = floatingWindowSize(viewport)
      const from = prev.position ?? defaultWindowPosition(next, viewport)
      return { ...prev, size: undefined, position: clampToViewport(from, next, viewport) }
    })
  }

  /** Pointer handlers for one edge or corner of the window's frame. */
  function resizeHandlers(edge: ResizeEdge) {
    return {
      onPointerDown(e: PointerEvent<HTMLElement>) {
        if (!floating || e.button !== 0) return
        resizing.current = { edge, start: { ...position, ...size }, pointer: { x: e.clientX, y: e.clientY } }
        e.currentTarget.setPointerCapture?.(e.pointerId)
        e.preventDefault()
        e.stopPropagation()
      },
      onPointerMove(e: PointerEvent<HTMLElement>) {
        const r = resizing.current
        if (!r) return
        setLiveRect(resizeWindow(r.start, r.edge, e.clientX - r.pointer.x, e.clientY - r.pointer.y, viewport))
      },
      onPointerUp(e: PointerEvent<HTMLElement>) {
        if (!resizing.current) return
        resizing.current = null
        e.currentTarget.releasePointerCapture?.(e.pointerId)
        if (liveRect) saveRect(liveRect)
        setLiveRect(null)
      },
      // As with a drag: a resize the browser takes away is not saved.
      onPointerCancel() {
        resizing.current = null
        setLiveRect(null)
      },
      onLostPointerCapture() {
        resizing.current = null
        setLiveRect(null)
      },
      onDoubleClick: resetSize,
    }
  }

  /** Arrow keys on the grip move the window; with Shift they resize it from
   *  its bottom-right corner, for whoever can't drag. */
  function onGripKeyDown(e: KeyboardEvent<HTMLButtonElement>) {
    const step = {
      ArrowLeft: { x: -KEYBOARD_STEP, y: 0 },
      ArrowRight: { x: KEYBOARD_STEP, y: 0 },
      ArrowUp: { x: 0, y: -KEYBOARD_STEP },
      ArrowDown: { x: 0, y: KEYBOARD_STEP },
    }[e.key]
    if (!step) return
    e.preventDefault()
    if (e.shiftKey) saveRect(resizeWindow({ ...position, ...size }, 'se', step.x, step.y, viewport))
    else moveBy(step.x, step.y)
  }

  return {
    canFloat,
    floating,
    size,
    position,
    dragging: dragPosition !== null,
    resizing: liveRect !== null,
    setMode,
    dragHandlers,
    resizeHandlers,
    onGripKeyDown,
  }
}

export function GlobalChatPanel({ open, onOpenChange, initialMessage, onInitialMessageSent, focus, instant, returnFocusRef }: Props) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const chatWindow = useChatWindow(open)
  const { floating } = chatWindow
  const navigate = useNavigate()
  // A page the assistant opens (ADR 0073): a floating window stays beside
  // it; the side panel, which covers the page, steps aside (the
  // conversation is kept, and the agent button brings it back).
  const openPage = useCallback(
    (url: string) => {
      navigate(url)
      if (!floating) onOpenChange(false)
    },
    [navigate, floating, onOpenChange],
  )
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

  // A run picked from the agent button: its agent and its conversation.
  const [focusSource, setFocusSource] = useState<number | null>(null)
  if (focus && focus.nonce !== focusSource) {
    setFocusSource(focus.nonce)
    const agentId = focus.agentId || persisted.agentId || activeAgent?.id
    if (agentId) {
      const next = {
        ...persisted,
        agentId,
        conversationByAgent: { ...(persisted.conversationByAgent || {}), [agentId]: focus.conversationId },
      }
      writeState(next)
      setPersisted(next)
      setView('chat')
    }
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
    // A floating window is not modal: the page behind it stays usable, so
    // clicks outside neither close it nor are blocked by it.
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange} modal={!floating}>
      <DialogPrimitive.Portal>
        {!floating && (
          <DialogPrimitive.Overlay
            className={cn(
              // Match the command palette (⌘K) overlay: light background-
              // tinted veil + small blur. Distinct from the heavier
              // bg-black/30 we had before, which felt like a modal cut.
              'fixed inset-0 z-50 backdrop-blur-[3px] bg-background/40',
              !instant && 'data-[state=open]:animate-in',
              'data-[state=closed]:animate-out',
              'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
            )}
          />
        )}
        <DialogPrimitive.Content
          aria-describedby={undefined}
          onCloseAutoFocus={() => {
            // Also fires when the window mode remounts the content of an open chat.
            if (open) return
            returnFocusRef?.current?.focus()
            if (returnFocusRef) returnFocusRef.current = null
          }}
          data-chat-mode={floating ? 'floating' : 'panel'}
          onInteractOutside={floating ? (e) => e.preventDefault() : undefined}
          style={
            floating
              ? {
                  left: chatWindow.position.x,
                  top: chatWindow.position.y,
                  width: chatWindow.size.width,
                  height: chatWindow.size.height,
                }
              : undefined
          }
          className={cn(
            'fixed z-50 bg-background flex flex-col outline-none',
            !instant && 'data-[state=open]:animate-in',
            'data-[state=closed]:animate-out duration-200',
            floating
              ? cn(
                  // `duration-200` is for the open/close animation; with no
                  // transition property set it would also ease every move and
                  // resize, and the window would trail the pointer.
                  'rounded-xl border shadow-2xl overflow-hidden transition-none',
                  'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
                  'data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95',
                  (chatWindow.dragging || chatWindow.resizing) && 'select-none',
                )
              : cn(
                  'end-0 top-0 h-full w-full sm:w-[440px] md:w-[560px] border-s shadow-xl',
                  'data-[state=closed]:slide-out-to-right data-[state=open]:slide-in-from-right',
                  'rtl:data-[state=closed]:slide-out-to-left rtl:data-[state=open]:slide-in-from-left',
                ),
          )}
        >
          <DialogPrimitive.Title className="sr-only">
            {t('agents.globalChat.title')}
          </DialogPrimitive.Title>

          <header
            {...chatWindow.dragHandlers}
            className={cn(
              'flex items-center justify-between gap-2 px-3 py-2 border-b shrink-0',
              floating && (chatWindow.dragging ? 'cursor-grabbing' : 'cursor-grab'),
            )}
          >
            <div className="@container flex items-center gap-1 min-w-0 flex-1">
              {floating && (
                <Button
                  size="sm"
                  variant="ghost"
                  data-drag-handle
                  className="-ms-1 px-1 cursor-grab text-muted-foreground"
                  onKeyDown={chatWindow.onGripKeyDown}
                  aria-label={t('agents.globalChat.move')}
                  aria-description={t('agents.globalChat.moveHint')}
                  title={t('agents.globalChat.moveHint')}
                >
                  <GripVertical className="h-4 w-4" />
                </Button>
              )}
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
                      // Shrinks with a narrow window: the name truncates
                      // instead of running under the header's buttons.
                      'min-w-0 max-w-full px-2 -ms-1 hover:bg-muted text-sm font-medium',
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
                        <span className="inline-flex min-w-0 items-center gap-2">
                          <span
                            className="inline-block h-2 w-2 rounded-full shrink-0"
                            style={{ backgroundColor: a.color }}
                            aria-hidden
                          />
                          <span className="min-w-[3rem] truncate">{a.name}</span>
                          {a.is_default && (
                            // In a narrow window (the header's left side is
                            // the container) the badge goes before the name
                            // does; the agent list, outside it, always shows it.
                            <span className="shrink-0 @max-[13rem]:hidden text-[10px] uppercase tracking-wider px-1.5 py-0.5 rounded bg-amber-200/70 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">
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
                    {activeAgent ? agentLabel(activeAgent, t) : t('agents.globalChat.title')}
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
              {chatWindow.canFloat &&
                (floating ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => chatWindow.setMode('panel')}
                    aria-label={t('agents.globalChat.dock')}
                    title={t('agents.globalChat.dock')}
                  >
                    <PanelRight className="h-4 w-4 rtl:-scale-x-100" />
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => chatWindow.setMode('floating')}
                    aria-label={t('agents.globalChat.float')}
                    title={t('agents.globalChat.float')}
                  >
                    <PictureInPicture2 className="h-4 w-4" />
                  </Button>
                ))}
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
                onOpenPage={openPage}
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
        {floating && open && (
          <ResizeFrame
            rect={{ ...chatWindow.position, ...chatWindow.size }}
            handlers={chatWindow.resizeHandlers}
            label={t('agents.globalChat.resize')}
          />
        )}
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

// Cursor and box of each handle in the frame around the window. Edges sit in
// the ring just outside it, so they never cover the chat's scrollbar; corners
// reach a little in, where a corner is expected to be.
const RESIZE_HANDLE: Record<ResizeEdge, string> = {
  n: 'top-0 left-4 right-4 h-2 cursor-ns-resize',
  s: 'bottom-0 left-4 right-4 h-2 cursor-ns-resize',
  e: 'right-0 top-4 bottom-4 w-2 cursor-ew-resize',
  w: 'left-0 top-4 bottom-4 w-2 cursor-ew-resize',
  nw: 'top-0 left-0 size-4 cursor-nwse-resize',
  se: 'bottom-0 right-0 size-4 cursor-nwse-resize',
  ne: 'top-0 right-0 size-4 cursor-nesw-resize',
  sw: 'bottom-0 left-0 size-4 cursor-nesw-resize',
}

/** Size of the ring the handles live in, outside the window's border. */
const FRAME_OUTSET = 6

/**
 * Invisible handles on every edge and corner of the floating window: drag to
 * resize, double-click to go back to the preferred size. The frame itself lets
 * clicks through; only the handles take them.
 */
function ResizeFrame({ rect, handlers, label }: {
  rect: Rect
  handlers: (edge: ResizeEdge) => Record<string, unknown>
  label: string
}) {
  return (
    <div
      aria-hidden
      data-testid="chat-resize-frame"
      className="fixed z-50 pointer-events-none"
      style={{
        left: rect.x - FRAME_OUTSET,
        top: rect.y - FRAME_OUTSET,
        width: rect.width + 2 * FRAME_OUTSET,
        height: rect.height + 2 * FRAME_OUTSET,
      }}
    >
      {RESIZE_EDGES.map((edge) => (
        <div
          key={edge}
          data-resize-edge={edge}
          title={label}
          className={cn('absolute pointer-events-auto touch-none', RESIZE_HANDLE[edge])}
          {...handlers(edge)}
        />
      ))}
    </div>
  )
}
