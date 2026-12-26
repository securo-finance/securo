import { isProposalData, isProposalToolName } from '@/lib/agent-proposals'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ShellLogo } from '@/components/shell-logo'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Loader2, Send, AlertCircle, Paperclip, Square } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { agents } from '@/lib/api'
import type { Agent, AgentMessage } from '@/lib/api'
import { chatErrorText, followRun, streamChat, type AgentStreamEvent } from '@/lib/agents-stream'
import { MY_QUOTAS_KEY, useQuotaNotice } from '@/hooks/use-quota'
import { ACTIVE_RUNS_KEY, UNREAD_ANSWERS_KEY } from '@/hooks/use-active-runs'
import { Markdown } from '@/components/agents/markdown'
import { AssistantAside, AssistantBubble, ChatTime, UserBubble } from '@/components/agents/chat-bubbles'
import { showsChatTime } from '@/lib/chat-time'
import { agentLabel } from '@/lib/agent-label'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { AgentActivityStatus, ToolCallsGroup, type ToolCallView } from '@/components/agents/tool-activity'
import { ProposalCard } from '@/components/agents/proposal-card'
import { MemoryReceipt } from '@/components/agents/memory-receipt'
import { isMemoryResult } from '@/lib/agent-memory'
import { NavigateCard } from '@/components/agents/navigate-card'
import { OpenPageContext, isNavigateResult } from '@/lib/agent-navigation'
import { useNavigate } from 'react-router-dom'
import { extractApiError } from '@/lib/api-errors'
import { VoiceInputButton } from '@/components/agents/voice-input-button'
import { isVoiceRecordingSupported, type VoiceRecorderState } from '@/hooks/use-voice-recorder'
import { AttachmentChips } from '@/components/agents/attachment-chips'
import { AttachmentPreviews } from '@/components/agents/attachment-previews'
import { appendText, appendTool, coalesceRounds, settleTool, type Round } from '@/lib/agent-rounds'
import { randomUUID } from '@/lib/random-id'
import {
  CHAT_ATTACHMENT_ACCEPT,
  addAttachments,
  encodeAttachments,
  type AttachmentProblem,
  type ChatAttachmentFile,
  type ChatAttachmentMeta,
} from '@/lib/chat-attachments'

interface Props {
  agent: Agent
  conversationId: string | null
  onConversationCreated: (id: string) => void
  // Bumped by the parent on every sidebar interaction (new + select an
  // already-active conversation). Lets the chat input refocus even when
  // conversationId itself doesn't change.
  focusSignal?: number
  // Optional snapshot of the current page (route, label, filters,
  // selection). Forwarded as `page_context` on every streamChat call so
  // the agent can reason about "this row" / "the filters above".
  // Re-read on each send so we always pick up the latest state.
  getPageContext?: () => Record<string, unknown> | null
  // Called when conversationId no longer exists (deleted elsewhere, e.g.
  // from the Agents page), so the parent can drop it instead of sending
  // every new message into a 404.
  onConversationMissing?: (id: string) => void
  // A message to send as soon as the panel is ready (typed in a dashboard
  // widget). Sent once; the parent clears it through `onInitialMessageSent`.
  initialMessage?: string | null
  onInitialMessageSent?: () => void
  // How a page the assistant opens is shown (ADR 0073): the host knows
  // whether it covers the page. Unset: a plain navigation.
  onOpenPage?: (url: string) => void
}

/**
 * Sizes the message box to its content, from the 40px of the buttons beside
 * it up to 200px. The box is border-box, so the borders go on top of
 * scrollHeight; without them the content is 2px taller than the box and a
 * scrollbar shows on a single line.
 */
function autoGrow(el: HTMLTextAreaElement) {
  el.style.height = 'auto'
  const borders = el.offsetHeight - el.clientHeight
  el.style.height = `${Math.min(Math.max(el.scrollHeight + borders, 40), 200)}px`
}

/**
 * The history while an answer is arriving: up to the question it answers.
 * The run saves its rounds as it goes, and the draft replays them from the
 * run's start (ADR 0068), so showing both would print each round twice.
 */
function upToLastQuestion(history: AgentMessage[]): AgentMessage[] {
  for (let i = history.length - 1; i >= 0; i--) {
    if (history[i].role === 'user') return history.slice(0, i + 1)
  }
  return history
}

function isAbort(err: unknown): boolean {
  return (err as { name?: string } | null)?.name === 'AbortError'
}

function isNotFound(err: unknown): boolean {
  return (err as { response?: { status?: number } } | null)?.response?.status === 404
}

interface PendingUserMessage {
  id: string
  text: string
  attachments?: ChatAttachmentMeta[]
  // How many user messages the history held when this one was sent: once it
  // holds more, the stored copy is in and the optimistic bubble steps aside.
  userMessagesBefore: number
}

/** What one followed run gathered: its error, its conversation, and whether
 *  this panel stopped listening before it ended. */
interface TurnState {
  error: string | null
  convId: string | null
  aborted: boolean
  // The run, the last event seen of it and whether it ended: a stream that
  // drops before the end is followed again from that event.
  runId?: string | null
  lastEventId?: string
  ended?: boolean
  // A run picked up when its conversation opened is read from its start:
  // the pages it had already opened (saved in the conversation by then) come
  // again and are only shown; a page asked after that still opens.
  pagesAlreadyOpened?: number
  pagesSeen?: number
}

const RECONNECT_ATTEMPTS = 3

interface DraftReply {
  id: string
  rounds: Round[]
  error?: string
  pending?: boolean
  // True while answer text is arriving; false while the model thinks or a
  // tool runs, which is when the status line shows instead.
  writing?: boolean
}

/** A proposal with its result is an action card; anything else is a tool call. */
function isProposalCall(name: string, data: unknown): boolean {
  return isProposalToolName(name) && Boolean(data) && isProposalData(data)
}

export function ChatPanel({ agent, conversationId, onConversationCreated, focusSignal, getPageContext, onConversationMissing, initialMessage, onInitialMessageSent, onOpenPage }: Props) {
  const routerNavigate = useNavigate()
  const openPage = useCallback(
    (url: string) => (onOpenPage ? onOpenPage(url) : routerNavigate(url)),
    [onOpenPage, routerNavigate],
  )
  // A reply's stream handler was made when it started; the chat may have
  // floated or docked since, and the page opens the way it is now.
  const openPageNow = useRef(openPage)
  useEffect(() => {
    openPageNow.current = openPage
  }, [openPage])
  const { t } = useTranslation()
  const qc = useQueryClient()
  const { message: quotaMessage } = useQuotaNotice()
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  // Read synchronously by effects that must not start a second stream.
  const streamingRef = useRef(false)
  // The run the answer comes from, for Stop; and the stream we listen to,
  // dropped when the panel closes while the run goes on.
  const [runId, setRunId] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  // The turn this panel is listening to, so a switch to another
  // conversation can let go of it.
  const turnRef = useRef<TurnState | null>(null)
  // The most recent turn started, kept after it ends: a slower, older turn
  // finishing later can tell it is no longer the newest.
  const newestTurnRef = useRef<TurnState | null>(null)
  const [draft, setDraft] = useState<DraftReply | null>(null) // assistant turn currently being streamed
  const [pendingUser, setPendingUser] = useState<PendingUserMessage | null>(null) // user msg shown immediately
  // Last error from a chat round, kept after streaming ends so the user
  // can actually see what went wrong. Cleared when they send a new message.
  const [lastError, setLastError] = useState<string | null>(null)
  const [recorderState, setVoiceState] = useState<VoiceRecorderState>('idle')
  // The microphone shows only when the workspace has a connection picked for
  // voice input (workspace settings) and the browser can record.
  const { data: voiceStatus } = useQuery({
    queryKey: ['voice-input', 'status'],
    queryFn: () => agents.voiceInput.status(),
    staleTime: 1000 * 60,
  })
  const voiceInput = !!voiceStatus?.enabled && isVoiceRecordingSupported()
  // Turned off mid-recording (the owner changed the setting), the recorder
  // goes away without reporting back: its last state must not keep Send
  // blocked, so it only counts while the microphone is there.
  const voiceState: VoiceRecorderState = voiceInput ? recorderState : 'idle'
  // Files to send with the next message (ADR 0067).
  const [attachments, setAttachments] = useState<ChatAttachmentFile[]>([])
  const fileInputRef = useRef<HTMLInputElement>(null)
  const attachProblem = (problem: AttachmentProblem) =>
    setLastError(t(`agents.attachments.errors.${problem}`))
  // Previews of this session's files, made in the browser from the file
  // itself (blob URLs), never uploaded for it. Freed with the panel.
  const previews = useRef(new Map<string, string>())
  useEffect(() => {
    const urls = previews.current
    return () => {
      urls.forEach((url) => URL.revokeObjectURL(url))
      urls.clear()
    }
  }, [])
  // Keyed by each file's own id, so two files that share a name and a size
  // never share a preview, and removing one never takes another's away.
  const previewOf = useCallback((item: ChatAttachmentMeta) => (item.id ? previews.current.get(item.id) : undefined), [])
  const attach = (files: File[]) => {
    if (files.length === 0) return
    const { next, problem } = addAttachments(attachments, files)
    if (problem) attachProblem(problem)
    else {
      setLastError(null)
      for (const a of next) {
        if (!previews.current.has(a.id)) previews.current.set(a.id, URL.createObjectURL(a.file))
      }
      setAttachments(next)
    }
  }
  const detach = (index: number) => {
    const removed = attachments[index]
    setAttachments(attachments.filter((_, j) => j !== index))
    // Not sent, so nothing else shows it: free it now.
    const url = previews.current.get(removed.id)
    if (url) {
      URL.revokeObjectURL(url)
      previews.current.delete(removed.id)
    }
  }
  const scrollRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  // Whether the user is "pinned" to the bottom of the scroll area. We
  // only auto-scroll while pinned — if the user scrolls up to read,
  // streaming deltas no longer yank them back down.
  const isAtBottomRef = useRef(true)

  const { data: history, error: historyError } = useQuery({
    queryKey: ['agent-conv-messages', conversationId],
    queryFn: () => (conversationId ? agents.conversations.messages(conversationId) : Promise.resolve([])),
    enabled: !!conversationId,
    staleTime: 1000 * 5,
    // A deleted conversation stays deleted; retrying only delays the reset.
    retry: (count, err) => !isNotFound(err) && count < 1,
  })

  useEffect(() => {
    if (conversationId && isNotFound(historyError)) onConversationMissing?.(conversationId)
  }, [conversationId, historyError, onConversationMissing])

  // Snap to bottom when the conversation switches (it should look fresh)
  // and move keyboard focus to the input — covers both "+" (null) and
  // selecting an existing conversation. focusSignal also triggers focus
  // when the user clicks "+" while already on a null conversation.
  useEffect(() => {
    if (scrollRef.current) {
      isAtBottomRef.current = true
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
    inputRef.current?.focus()
  }, [conversationId, focusSignal])

  // Clear any stale optimistic draft when the conversation prop changes
  // for a reason OTHER than the in-flight stream getting its id assigned
  // (i.e. user picked a different thread from history, or hit "+"). We
  // detect "stream is mid-flight" via the `streaming` flag — during that
  // window the conversationId may legitimately go from null → real, and
  // we don't want to wipe the loading bubble. Once the stream finishes,
  // the existing finally{} clears the draft anyway.
  useEffect(() => {
    if (!streaming) {
      setDraft(null)
      setPendingUser(null)
      setLastError(null)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId])

  // Reset the textarea's inline height when the input is cleared (after
  // send, on conversation change, etc.) — onChange's auto-grow leaves
  // an explicit `style.height` behind that won't shrink on its own.
  useEffect(() => {
    if (input === '' && inputRef.current) {
      inputRef.current.style.height = ''
    }
  }, [input])

  // While streaming or new content arrives, only follow if pinned.
  useEffect(() => {
    if (!scrollRef.current) return
    if (isAtBottomRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
  }, [history, draft, pendingUser])

  const handleScroll = () => {
    const el = scrollRef.current
    if (!el) return
    // 80px tolerance — close enough to count as "at the bottom".
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    isAtBottomRef.current = distance < 80
  }

  // A transcript lands in the message box, after whatever was already typed,
  // for the person to read and fix before sending: speech recognition gets
  // amounts and payee names wrong often enough that sending blind would hurt.
  const appendTranscript = (text: string) => {
    setLastError(null)
    setInput((prev) => (prev.trim() ? `${prev.replace(/\s+$/, '')} ${text}` : text))
    requestAnimationFrame(() => {
      const el = inputRef.current
      if (!el) return
      autoGrow(el)
      el.focus()
      el.setSelectionRange(el.value.length, el.value.length)
    })
  }

  const send = async (text?: string) => {
    const trimmed = (text ?? input).trim()
    // Files go with what is typed here, not with a message sent from elsewhere.
    const files = text === undefined ? attachments : []
    if ((!trimmed && files.length === 0) || streaming) return
    // A clip still recording or being transcribed would land in the box
    // after this message went out.
    if (text === undefined && voiceState !== 'idle') return
    if (text === undefined) {
      setInput('')
      setAttachments([])
    }
    setLastError(null)
    setStreaming(true)
    streamingRef.current = true
    // User just took an action — they want to see the response.
    isAtBottomRef.current = true
    // `turn.convId` tracks the active conversation id locally: the React
    // state for it updates asynchronously, so a closure over
    // `conversationId` still sees the value at the start of send() and
    // would invalidate the wrong query key on a brand-new conversation.
    // Remember whether this round started a fresh conversation, so we
    // can ask the backend to generate a real title from the LLM after
    // streaming completes successfully.
    const startedFresh = !conversationId
    const localId = randomUUID()
    setPendingUser({
      id: 'pending-user-' + localId, text: trimmed,
      attachments: files.map((a) => ({ id: a.id, name: a.file.name, kind: a.kind, size: a.file.size })),
      userMessagesBefore: (history ?? []).filter((m) => m.role === 'user').length,
    })
    const draftId = 'draft-' + localId
    setDraft({ id: draftId, rounds: [], pending: true })
    const turn: TurnState = { error: null, convId: conversationId, aborted: false }
    turnRef.current = turn
    newestTurnRef.current = turn
    const controller = new AbortController()
    abortRef.current = controller
    try {
      await streamChat({
        agentId: agent.id,
        content: trimmed,
        conversationId,
        pageContext: getPageContext?.() ?? null,
        attachments: files.length > 0 ? await encodeAttachments(files) : undefined,
        signal: controller.signal,
        onEvent: (ev: AgentStreamEvent, eventId?: string) => {
          if (eventId) turn.lastEventId = eventId
          if (ev.kind === 'conversation') {
            turn.convId = ev.conversation_id
            if (!conversationId) onConversationCreated(ev.conversation_id)
            return
          }
          applyEvent(ev, draftId, turn)
        },
      })
    } catch (err) {
      // A read that broke after the run started is a dropped connection:
      // the run goes on, so it is followed again below.
      if (!turn.runId || isAbort(err)) noteFailure(err, turn)
    }
    try {
      if (!turn.aborted) await resumeIfDropped(draftId, turn, controller.signal)
    } finally {
      await finishTurn(turn, startedFresh)
    }
  }

  /** A stream that ended without the run's end (a dropped connection, a
   *  proxy timeout) is followed again from the last event seen. */
  const resumeIfDropped = async (draftId: string, turn: TurnState, signal: AbortSignal) => {
    for (let attempt = 0; attempt < RECONNECT_ATTEMPTS && !turn.ended && turn.runId && !signal.aborted; attempt++) {
      await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)))
      try {
        await followRun({
          runId: turn.runId,
          after: turn.lastEventId,
          signal,
          onEvent: (ev, eventId) => {
            if (eventId) turn.lastEventId = eventId
            applyEvent(ev, draftId, turn)
          },
        })
      } catch (err) {
        if (isAbort(err)) {
          turn.aborted = true
          return
        }
        // A failed attempt counts against the limit; the next one tries again.
      }
    }
    // Still not at the end: say so, the answer keeps going on the server.
    if (turn.runId && !turn.ended && !signal.aborted && !turn.error) {
      turn.error = t('agents.chat.connectionLost')
    }
  }

  /** One event of a run, mirrored into the draft reply. */
  const applyEvent = (ev: AgentStreamEvent, draftId: string, turn: TurnState) => {
    if (ev.kind === 'run') {
      turn.runId = ev.run_id
      setRunId(ev.run_id)
      // The agent button shows it at work right away.
      void qc.invalidateQueries({ queryKey: ACTIVE_RUNS_KEY })
    } else if (ev.kind === 'text_delta') {
      setDraft((d) => (d ? { ...d, rounds: appendText(d.rounds, ev.text, draftId), writing: true } : d))
    } else if (ev.kind === 'tool_call') {
      setDraft((d) => (d ? { ...d, writing: false, rounds: appendTool(d.rounds, ev.tool_name, ev.tool_args, draftId) } : d))
    } else if (ev.kind === 'tool_result') {
      setDraft((d) => (d ? { ...d, rounds: settleTool(d.rounds, ev.tool_name, ev.tool_result) } : d))
      // Asked to see a page: it opens as the answer arrives, once (a reply
      // read again later shows the card, it doesn't move anyone).
      const page = ev.tool_result?.data
      if (isNavigateResult(ev.tool_name, page)) {
        turn.pagesSeen = (turn.pagesSeen ?? 0) + 1
        if (page.open && turn.pagesSeen > (turn.pagesAlreadyOpened ?? 0)) openPageNow.current(page.url)
      }
    } else if (ev.kind === 'error') {
      turn.error = ev.quota ? quotaMessage(ev.quota) : chatErrorText(ev)
      setDraft((d) => (d ? { ...d, error: turn.error || undefined } : d))
    } else if (ev.kind === 'done') {
      turn.ended = true
      setDraft((d) => (d ? { ...d, pending: false } : d))
    }
  }

  const noteFailure = (err: unknown, turn: TurnState) => {
    // The panel closed and stopped listening: the run goes on without us.
    if (isAbort(err)) {
      turn.aborted = true
      return
    }
    turn.error = String(err)
    setDraft((d) => (d ? { ...d, error: String(err) } : d))
  }

  const finishTurn = async (turn: TurnState, startedFresh: boolean) => {
    // A turn this panel already let go of (another conversation took over)
    // touches nothing: the state belongs to whatever replaced it.
    if (turnRef.current !== turn) return
    turnRef.current = null
    abortRef.current = null
    streamingRef.current = false
    if (turn.aborted) return
    setStreaming(false)
    setRunId(null)
    // Pull the persisted turn for the conversation we actually wrote
    // to. refetchQueries waits for the data to come back; only THEN do
    // we clear the optimistic draft so the user never sees a blank gap.
    if (turn.convId) {
      try {
        await qc.refetchQueries({ queryKey: ['agent-conv-messages', turn.convId] })
      } catch {
        // ignore: we still want to clear the draft below
      }
    }
    qc.invalidateQueries({ queryKey: ['agent-conversations'] })
    // A turn may have spent one of the month's assistant messages.
    qc.invalidateQueries({ queryKey: MY_QUOTAS_KEY })
    // A new question sent while the history was coming back owns the
    // pending bubble and draft now: leave them, and this turn's error, alone.
    if (newestTurnRef.current === turn) {
      setPendingUser(null)
      setDraft(null)
      if (turn.error) setLastError(turn.error)
    }
    // After the very first round of a brand-new conversation, ask the
    // backend to summarize the exchange into a short title via the
    // LLM. Fire-and-forget: the conversations list will refetch when
    // it lands.
    if (!turn.error && startedFresh && turn.convId) {
      agents.conversations
        .generateTitle(turn.convId)
        .then(() => qc.invalidateQueries({ queryKey: ['agent-conversations'] }))
        .catch(() => {})
    }
  }

  // Opening another conversation while an answer is being followed lets go
  // of it (the run goes on): the panel is free for the new one, which may
  // have a run of its own to follow.
  useEffect(() => {
    const turn = turnRef.current
    if (!turn || turn.convId === conversationId) return
    turn.aborted = true
    turnRef.current = null
    abortRef.current?.abort()
    abortRef.current = null
    streamingRef.current = false
    setStreaming(false)
    setRunId(null)
    setDraft(null)
    setPendingUser(null)
  }, [conversationId])

  // A chat that opens on a conversation whose answer is still being written
  // (the panel was closed, or another browser asked) follows it to the end.
  useEffect(() => {
    if (!conversationId || streamingRef.current) return
    let cancelled = false
    const controller = new AbortController()
    agents.runs.active(conversationId).then(async ({ run_id }) => {
      if (cancelled || !run_id || streamingRef.current) return
      // The pages this reply opened before: its replay brings them first.
      // Counted after the last question, where this reply's rounds are saved.
      let opened = 0
      try {
        const saved = await qc.fetchQuery({
          queryKey: ['agent-conv-messages', conversationId],
          queryFn: () => agents.conversations.messages(conversationId),
          staleTime: 0,
        })
        const lastQuestion = saved.map((m) => m.role).lastIndexOf('user')
        opened = saved.slice(lastQuestion + 1)
          .filter((m) => m.role === 'tool' && isNavigateResult(m.tool_result?.name ?? '', m.tool_result?.data)).length
      } catch {
        // Unknown: better a page opened again than one never opened.
      }
      if (cancelled || streamingRef.current) return
      streamingRef.current = true
      abortRef.current = controller
      setStreaming(true)
      setRunId(run_id)
      const draftId = 'draft-follow-' + run_id
      setDraft({ id: draftId, rounds: [], pending: true })
      const turn: TurnState = { error: null, convId: conversationId, aborted: false, runId: run_id, pagesAlreadyOpened: opened }
      turnRef.current = turn
      newestTurnRef.current = turn
      try {
        await followRun({
          runId: run_id,
          signal: controller.signal,
          onEvent: (ev, eventId) => {
            if (eventId) turn.lastEventId = eventId
            applyEvent(ev, draftId, turn)
          },
        })
      } catch (err) {
        if (isAbort(err)) noteFailure(err, turn)
      }
      try {
        if (!turn.aborted) await resumeIfDropped(draftId, turn, controller.signal)
      } finally {
        await finishTurn(turn, false)
      }
    }).catch(() => {})
    return () => {
      cancelled = true
      controller.abort()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId, agent.id])

  // What the person sees is read (ADR 0068): once a conversation's answer is
  // on screen, finished, in a visible tab, its answers stop counting as
  // unread on the agent button. Marked once per latest message.
  const lastSeen = useRef<string | null>(null)
  useEffect(() => {
    if (!conversationId || streaming || !history?.length) return
    const latest = history[history.length - 1]?.id
    if (!latest || latest === lastSeen.current) return
    const mark = () => {
      // Once per message: a tab coming back does not send it again, unless
      // the last attempt failed.
      if (document.visibilityState !== 'visible' || lastSeen.current === latest) return
      const previous = lastSeen.current
      lastSeen.current = latest
      agents.conversations
        .markRead(conversationId, latest)
        .then(() => qc.invalidateQueries({ queryKey: UNREAD_ANSWERS_KEY }))
        // Not recorded: try again on the next chance (focus, new history).
        .catch(() => {
          if (lastSeen.current === latest) lastSeen.current = previous
        })
    }
    mark()
    document.addEventListener('visibilitychange', mark)
    return () => document.removeEventListener('visibilitychange', mark)
  }, [conversationId, streaming, history, qc])

  // Closing the panel stops listening, not the agent (ADR 0068).
  useEffect(() => () => abortRef.current?.abort(), [])

  const stop = () => {
    if (!runId) return
    // A refused or failed stop is said, and the answer keeps being followed
    // so Stop can be tried again.
    agents.runs.cancel(runId).catch((err) => setLastError(extractApiError(err, t('agents.chat.stopFailed'))))
  }

  // A message typed elsewhere (the assistant widget) goes out once the panel is up.
  const initialSent = useRef(false)
  useEffect(() => {
    // The parent clears it once taken; the next one is a new message.
    if (!initialMessage) {
      initialSent.current = false
      return
    }
    if (initialSent.current) return
    initialSent.current = true
    onInitialMessageSent?.()
    void send(initialMessage)
    // send closes over this render's state, which is what the first message needs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialMessage])

  // While an answer arrives the draft shows its rounds, so the history stops
  // at the question it answers. Not while that question is still only the
  // optimistic bubble: then the history's last answer is an earlier one.
  const userCount = (history ?? []).filter((m) => m.role === 'user').length
  const trimForDraft = !!draft && (!pendingUser || userCount > pendingUser.userMessagesBefore)

  return (
    <OpenPageContext.Provider value={openPage}>
    <AttachmentPreviews.Provider value={previewOf}>
    {/* min-h-0 is required so the inner flex-1 messages area can scroll
        instead of pushing the input footer past the bottom of the viewport. */}
    <div className="flex flex-col h-full min-h-0">
      <div ref={scrollRef} onScroll={handleScroll} className="flex-1 min-h-0 overflow-y-auto px-4 py-3 space-y-3">
        {/* Empty state for a fresh conversation: brand mark + a few
            randomized suggestion chips so the user has something to
            click instead of staring at a blank panel. Hidden once any
            history / pending bubble / draft exists. */}
        {(history ?? []).length === 0 && !pendingUser && !draft && (
          <ChatEmptyState
            agent={agent}
            onPick={(text) => {
              setInput(text)
              // Defer focus so the textarea picks up the new value
              // before we drop the caret into it.
              requestAnimationFrame(() => inputRef.current?.focus())
            }}
          />
        )}
        <HistoryView agent={agent} history={trimForDraft ? upToLastQuestion(history ?? []) : (history ?? [])} />
        {/* `pendingUser` is the optimistic bubble shown the instant the
            user hits send. As soon as the SSE `conversation` event fires
            for a brand-new chat, the parent updates conversationId and
            the history query refetches — at which point the persisted
            user message lands in `history` while the optimistic bubble
            is still mounted, briefly duplicating the message. Suppress
            the optimistic bubble once history holds more user messages
            than when it was sent (matching on the text would catch an
            earlier message with the same words, or none at all). */}
        {pendingUser &&
          (history ?? []).filter((m) => m.role === 'user').length <= pendingUser.userMessagesBefore && (
          <UserBubble className="animate-in fade-in slide-in-from-bottom-1 duration-200">
            {pendingUser.attachments && pendingUser.attachments.length > 0 && (
              <AttachmentChips items={pendingUser.attachments} tone="onPrimary" />
            )}
            {pendingUser.text && <div className="whitespace-pre-wrap text-sm">{pendingUser.text}</div>}
          </UserBubble>
        )}
        {draft && (
          <div className="space-y-2">
            <AssistantRounds
              agent={agent}
              rounds={draft.rounds}
              cursor={!!draft.pending && !!draft.writing}
              // The draft has no persisted ids yet: an in-flight key keeps the
              // localStorage "applied" marker apart per call.
              proposalId={(tool) => `draft-${tool.key}`}
            />
            {draft.pending && !draft.writing && !draft.error && (
              <AssistantBubble className="flex items-center gap-2 py-2">
                <span className="flex gap-1" aria-hidden>
                  {[0, 150, 300].map((delay) => (
                    <span
                      key={delay}
                      className="size-1.5 animate-bounce rounded-full bg-muted-foreground/60 motion-reduce:animate-none"
                      style={{ animationDelay: `${delay}ms` }}
                    />
                  ))}
                </span>
                <AgentActivityStatus
                  spinner={false}
                  tool={draft.rounds.flatMap((r) => r.tools).find((tool) => !tool.result)?.name ?? null}
                />
              </AssistantBubble>
            )}
            {draft.error && (
              <div className="rounded-lg px-3 py-2 bg-rose-50 dark:bg-rose-950/30 text-rose-700 dark:text-rose-200 text-sm flex items-center gap-2">
                <AlertCircle className="h-4 w-4" />
                {draft.error}
              </div>
            )}
          </div>
        )}
        {lastError && (!draft || streaming) && (
          <div className="rounded-lg px-3 py-2 bg-rose-50 dark:bg-rose-950/30 text-rose-700 dark:text-rose-200 text-sm flex items-start gap-2">
            <AlertCircle className="h-4 w-4 mt-0.5 shrink-0" />
            <div className="min-w-0 flex-1 break-words">{lastError}</div>
            <button
              type="button"
              onClick={() => setLastError(null)}
              className="text-xs uppercase tracking-wider text-rose-600/70 hover:text-rose-700 dark:text-rose-400/70 dark:hover:text-rose-200"
            >
              ✕
            </button>
          </div>
        )}
      </div>
      {/* Two rows: the message across the whole width, the actions below it,
          so each new button does not take room from what is being typed. */}
      <div className="shrink-0 border-t p-3 bg-background">
        <div
          className="rounded-xl border bg-card focus-within:border-ring focus-within:ring-[2px] focus-within:ring-ring/30 transition-shadow"
          onDragOver={(e) => {
            if (e.dataTransfer.types.includes('Files')) e.preventDefault()
          }}
          onDrop={(e) => {
            if (e.dataTransfer.files.length === 0) return
            e.preventDefault()
            attach(Array.from(e.dataTransfer.files))
          }}
        >
          {attachments.length > 0 && (
            <div className="px-3 pt-2.5">
              <AttachmentChips
                items={attachments.map((a) => ({ id: a.id, name: a.file.name, kind: a.kind, size: a.file.size }))}
                onRemove={detach}
              />
            </div>
          )}
          <textarea
            ref={inputRef}
            value={input}
            onChange={(e) => {
              setInput(e.target.value)
              autoGrow(e.target)
            }}
            onPaste={(e) => {
              const files = Array.from(e.clipboardData.files)
              if (files.length === 0) return
              e.preventDefault()
              attach(files)
            }}
            rows={2}
            placeholder={
              voiceState === 'recording'
                ? t('agents.voice.listening')
                : voiceState === 'transcribing'
                  ? t('agents.voice.transcribing')
                  : t('agents.chat.placeholder', { name: agentLabel(agent, t) })
            }
            className="block w-full max-h-[200px] resize-none bg-transparent px-3 pt-2.5 pb-1 text-sm leading-5 outline-none overflow-y-auto"
            onKeyDown={(e) => {
              // Enter sends; Shift+Enter inserts a newline. IME composition
              // (e.g. accented chars on Mac, CJK input) must not be hijacked.
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                send()
              }
            }}
          />
          <div className="flex items-center gap-1 px-2 pb-2">
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              onClick={() => fileInputRef.current?.click()}
              disabled={streaming}
              aria-label={t('agents.attachments.attach')}
              title={t('agents.attachments.attach')}
            >
              <Paperclip className="h-4 w-4" />
            </Button>
            <input
              ref={fileInputRef}
              type="file"
              accept={CHAT_ATTACHMENT_ACCEPT}
              multiple
              hidden
              data-testid="chat-attachment-input"
              onChange={(e) => {
                attach(Array.from(e.target.files ?? []))
                // Picking the same file again after removing it still fires.
                e.target.value = ''
              }}
            />
            {voiceInput && (
              <VoiceInputButton
                onText={appendTranscript}
                onError={setLastError}
                onStateChange={setVoiceState}
              />
            )}
            <div className="flex-1" />
            {streaming && runId ? (
              // While the agent answers, Send becomes Stop: the run goes on
              // by itself otherwise, even with the panel closed.
              <Button
                size="icon-sm"
                variant="outline"
                onClick={stop}
                aria-label={t('agents.chat.stop')}
                title={t('agents.chat.stop')}
              >
                <Square className="h-3.5 w-3.5 fill-current" />
              </Button>
            ) : (
              <Button
                size="icon-sm"
                onClick={() => void send()}
                disabled={streaming || (!input.trim() && attachments.length === 0) || voiceState !== 'idle'}
                aria-label={t('agents.chat.send')}
                title={t('agents.chat.send')}
              >
                {streaming ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
    </AttachmentPreviews.Provider>
    </OpenPageContext.Provider>
  )
}

/**
 * Persisted history. Pairs each assistant tool_call with its matching
 * `tool` message (looked up by tool_call_id) so the call and its result
 * render together in a single expandable chip — same UX as the live
 * streaming draft.
 */
function HistoryView({ agent, history }: { agent: Agent; history: AgentMessage[] }) {
  const resultsById = useMemo(() => {
    const map: Record<string, AgentMessage> = {}
    for (const m of history) {
      if (m.role === 'tool') {
        const id = m.tool_result?.tool_call_id
        if (id) map[id] = m
      }
    }
    return map
  }, [history])

  // The backend saves one assistant message per model round, so a reply that
  // ran tools twice is several messages. Each renders as its own round, the
  // way the live draft showed them: a message, its tools, the next message.
  const turns = useMemo(() => groupTurns(history), [history])

  return (
    <>
      {turns.map((turn, index) => {
        // The time above a turn when it opens the chat, follows a pause or
        // starts another day.
        const sentAt = turn.kind === 'user' ? turn.message.created_at : turn.messages[0].created_at
        const before = index > 0 ? turns[index - 1] : null
        const previousAt = before
          ? before.kind === 'user' ? before.message.created_at : before.messages[before.messages.length - 1].created_at
          : null
        const time = showsChatTime(previousAt ? new Date(previousAt) : null, new Date(sentAt)) ? (
          <ChatTime at={sentAt} />
        ) : null
        if (turn.kind === 'user') {
          const m = turn.message
          return (
            <div key={m.id} className="space-y-3">
              {time}
              <UserBubble>
                {m.attachments && m.attachments.length > 0 && (
                  <AttachmentChips items={m.attachments} tone="onPrimary" />
                )}
                {m.content && <div className="whitespace-pre-wrap text-sm">{m.content}</div>}
              </UserBubble>
            </div>
          )
        }
        // Each persisted assistant message is one round: its text, then the
        // tools it called with their results.
        const rounds: Round[] = turn.messages.map((m) => ({
          key: m.id,
          text: m.content?.trim() ?? '',
          tools: (m.tool_calls ?? []).map((tc) => {
            const tres = resultsById[tc.id]
            return {
              key: tc.id,
              name: tc.name,
              args: tc.arguments,
              result: tres
                ? { ok: tres.tool_result?.ok ?? false, data: tres.tool_result?.data, text: tres.content }
                : null,
            }
          }),
        }))
        return (
          <div key={turn.messages[0].id} className="space-y-2">
            {time}
            {/* The persisted tool_call_id is stable across reloads, so it
                keys the "applied" marker in localStorage. */}
            <AssistantRounds
              agent={agent}
              rounds={rounds}
              proposalId={(tool) => tool.key}
              timesBefore={timesWithin(turn.messages)}
            />
          </div>
        )
      })}
    </>
  )
}

/** A reply, round by round: each round's text as its own message, then the
 *  tools that round called (proposals as action cards, the rest as one line). */
function AssistantRounds({ agent, rounds, cursor = false, proposalId, timesBefore }: {
  agent: Agent
  rounds: Round[]
  cursor?: boolean
  proposalId: (tool: Round['tools'][number]) => string
  /** The time to show above a round, by its key, when a reply spans a pause
   *  or midnight (the turn's own first time is shown above it). */
  timesBefore?: Record<string, string>
}) {
  const { t } = useTranslation()
  // A managed instance is for people, not for who builds agents: what a
  // tool was called with stays out of sight there.
  const { managedInstance } = useFeatureFlags()
  const shown = coalesceRounds(rounds)
  // The avatar goes beside the reply's last message, its name above the first.
  const lastText = shown.reduce((at, round, i) => (round.text ? i : at), -1)
  const firstText = shown.findIndex((round) => round.text)
  return (
    <>
      {shown.map((round, r) => {
        const isLast = r === shown.length - 1
        // Proposals, pages to open and memory notes show as cards; any other
        // tool as a line, folded away.
        const isCard = (tool: Round['tools'][number]) =>
          isProposalCall(tool.name, tool.result?.data) ||
          isNavigateResult(tool.name, tool.result?.data) ||
          isMemoryResult(tool.name, tool.result?.data)
        const cards = round.tools.filter(isCard)
        const calls = round.tools.flatMap((tool): ToolCallView[] =>
          isCard(tool) ? [] : [{ key: tool.key, name: tool.name, args: tool.args, result: tool.result }],
        )
        return (
          <div key={round.key} className="space-y-2">
            {timesBefore?.[round.key] && <ChatTime at={timesBefore[round.key]} />}
            {round.text && r === firstText && (
              <div className="ms-9 text-[11px] font-medium text-muted-foreground">{agentLabel(agent, t)}</div>
            )}
            {round.text && (
              <AssistantBubble avatar={r === lastText}>
                <Markdown>{round.text + (cursor && isLast ? ' ▍' : '')}</Markdown>
              </AssistantBubble>
            )}
            {(cards.length > 0 || (calls.length > 0 && !managedInstance)) && (
              <AssistantAside>
                {cards.map((tool) =>
                  isProposalCall(tool.name, tool.result?.data) ? (
                    <ProposalCard
                      key={tool.key}
                      toolCallId={proposalId(tool)}
                      data={tool.result!.data as Record<string, unknown>}
                      showRaw={!managedInstance}
                    />
                  ) : isNavigateResult(tool.name, tool.result?.data) ? (
                    <NavigateCard key={tool.key} data={tool.result!.data} />
                  ) : isMemoryResult(tool.name, tool.result?.data) ? (
                    <MemoryReceipt key={tool.key} agentId={agent.id} changes={tool.result!.data.changes} full={tool.result!.data.full} />
                  ) : null,
                )}
                {!managedInstance && <ToolCallsGroup calls={calls} />}
              </AssistantAside>
            )}
          </div>
        )
      })}
    </>
  )
}

/** Within one reply: the time above each message shown on its own that comes
 *  after a pause or on another day than the one shown before it. A round
 *  with tools and no text folds into the one before it (`coalesceRounds`),
 *  so it is not compared against: the next message is compared with what is
 *  actually on screen above it. */
function timesWithin(messages: AgentMessage[]): Record<string, string> {
  const times: Record<string, string> = {}
  let shownAt: string | null = null
  messages.forEach((m, i) => {
    const shownOnItsOwn = i === 0 || Boolean(m.content?.trim())
    if (!shownOnItsOwn) return
    if (shownAt && showsChatTime(new Date(shownAt), new Date(m.created_at))) times[m.id] = m.created_at
    shownAt = m.created_at
  })
  return times
}

type Turn =
  | { kind: 'user'; message: AgentMessage }
  | { kind: 'assistant'; messages: AgentMessage[] }

/** Messages as the person sees them: each user message, then one reply made
 *  of every assistant message up to the next user message. Tool messages
 *  render under the call they answer, so they don't break a reply. */
function groupTurns(history: AgentMessage[]): Turn[] {
  const turns: Turn[] = []
  for (const m of history) {
    if (m.role === 'user') {
      turns.push({ kind: 'user', message: m })
    } else if (m.role === 'assistant') {
      const last = turns[turns.length - 1]
      if (last?.kind === 'assistant') last.messages.push(m)
      else turns.push({ kind: 'assistant', messages: [m] })
    }
  }
  return turns
}


/** Shown in a fresh conversation (no history, no draft). Centers the
 *  Securo mark + agent name and surfaces ~6 randomized example prompts
 *  pulled from i18n. Picking one fills the textarea and focuses it
 *  (cheaper than auto-sending — gives the user a chance to tweak). */
function ChatEmptyState({ agent, onPick }: { agent: Agent; onPick: (text: string) => void }) {
  const { t } = useTranslation()

  // Resolve the LLM connector tied to this agent so the empty state
  // can show "Connected via X" — useful trust signal: the user knows
  // which provider/key/model is going to handle the next message.
  // Falls back gracefully when the agent has no connection_id (uses
  // raw provider/model fields or instance default). A managed instance's
  // assistant runs on the operator's model, which is never shown (ADR 0064),
  // and its connection routes are closed, so it skips both.
  const { data: connections } = useQuery({
    queryKey: ['agent-connections'],
    queryFn: () => agents.connections.list(),
    staleTime: 1000 * 60,
    enabled: !agent.is_managed,
  })
  const connectorLabel = useMemo<string | null>(() => {
    if (agent.is_managed) return null
    if (agent.connection_id) {
      const conn = connections?.find((c) => c.id === agent.connection_id)
      if (conn) {
        const model = agent.model || conn.default_model
        return model ? `${conn.name} · ${model}` : conn.name
      }
    }
    if (agent.provider) {
      return agent.model ? `${agent.provider} · ${agent.model}` : agent.provider
    }
    return null
  }, [agent.is_managed, agent.connection_id, agent.provider, agent.model, connections])

  // Pull the localized prompt pool. Each locale ships ~10 short tips.
  const allPrompts = useMemo<string[]>(() => {
    const raw = t('agents.emptyState.suggestions', { returnObjects: true })
    return Array.isArray(raw) ? (raw as string[]) : []
  }, [t])

  // Each agent gets its own slice of the pool, taken by rotating the list
  // from an offset derived from its id. Deriving instead of shuffling keeps
  // the render pure, so the chips stay put instead of swapping themselves
  // out on an unrelated re-render.
  const picks = useMemo(() => {
    if (allPrompts.length === 0) return []
    let hash = 0
    for (let i = 0; i < agent.id.length; i++) {
      hash = (hash * 31 + agent.id.charCodeAt(i)) | 0
    }
    const start = Math.abs(hash) % allPrompts.length
    return Array.from({ length: Math.min(3, allPrompts.length) }, (_, i) =>
      allPrompts[(start + i) % allPrompts.length],
    )
  }, [allPrompts, agent.id])

  return (
    <div className="flex flex-col items-center justify-center text-center gap-5 py-12 min-h-[65vh]">
      {/* Brand mark — uses the primary indigo so it reads as Securo, not
          as the agent's accent color. Transparent background. */}
      <ShellLogo size={56} className="text-primary opacity-90" />
      <div className="space-y-1 px-6">
        <div className="text-base font-semibold">{agentLabel(agent, t)}</div>
        {agent.description && (
          <p className="text-xs text-muted-foreground line-clamp-2">{agent.description}</p>
        )}
        {connectorLabel && (
          <div className="text-[11px] text-muted-foreground/80 mt-1.5">
            {t('agents.emptyState.connectedVia', 'via')} <span className="font-mono">{connectorLabel}</span>
          </div>
        )}
      </div>
      {picks.length > 0 && (
        <div className="w-full px-3 mt-1">
          <div className="text-[11px] uppercase tracking-wider text-muted-foreground/80 mb-2 text-center">
            {t('agents.emptyState.tryAsking', 'Try asking')}
          </div>
          <div className="flex flex-col gap-1.5">
            {picks.map((p) => (
              <button
                key={p}
                type="button"
                onClick={() => onPick(p)}
                className="text-start text-sm px-3 py-2 rounded-md border border-border bg-background/40 hover:bg-muted transition-colors"
              >
                {p}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}
