import { useEffect, useRef, useState } from 'react'
import { useParams, useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { ArrowLeft, Edit2, Trash2, Plus, MessageSquare } from 'lucide-react'
import { ConversationRow } from '@/components/agents/conversation-row'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { agents } from '@/lib/api'
import { AgentFormDialog } from '@/components/agents/agent-form-dialog'
import { ChatPanel } from '@/components/agents/chat-panel'
import { KnowledgeSection } from '@/components/agents/knowledge-section'
import { MemorySection } from '@/components/agents/memory-section'
import { ToolsSection } from '@/components/agents/tools-section'
import { RoutinesSection } from '@/components/agents/routines-section'
import { useWorkspace } from '@/contexts/workspace-context'

export default function AgentDetailPage() {
  const { t } = useTranslation()
  const { id = '' } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const { canWrite } = useWorkspace()
  const [editOpen, setEditOpen] = useState(false)
  const [conversationPickerOpen, setConversationPickerOpen] = useState(false)
  const pickedFromConversationPopover = useRef(false)
  const [conversationId, setConversationId] = useState<string | null>(null)
  // The conversation a page opens from, read when it opens: a reply that
  // started a new conversation opens its page after the id came in, and a
  // handler made before that would still hold none.
  const openingConversation = useRef<string | null>(null)
  useEffect(() => {
    openingConversation.current = conversationId
  }, [conversationId])
  // The tab lives in the URL, so a link (a routine's report notification
  // opens ?tab=routines&run=...) selects it even with the page already open.
  const [searchParams, setSearchParams] = useSearchParams()
  const tab = searchParams.get('tab') ?? 'chat'
  const setTab = (next: string) => setSearchParams(next === 'chat' ? {} : { tab: next }, { replace: true })
  // Increments on every sidebar click so the chat input refocuses even
  // when the conversation id didn't actually change (e.g. clicking "+"
  // while already on a null conversation).
  const [focusSignal, setFocusSignal] = useState(0)
  const pickConversation = (id: string | null) => {
    pickedFromConversationPopover.current = conversationPickerOpen
    setConversationId(id)
    setConversationPickerOpen(false)
    setFocusSignal((n) => n + 1)
  }

  const { data: info } = useQuery({ queryKey: ['agents-info'], queryFn: () => agents.info() })
  const { data: agent, isLoading } = useQuery({
    queryKey: ['agent', id],
    queryFn: () => agents.get(id),
    enabled: !!id,
  })
  const { data: conversations } = useQuery({
    queryKey: ['agent-conversations', id],
    queryFn: () => agents.conversations.list(id),
    enabled: !!id,
  })
  const { data: connections } = useQuery({
    queryKey: ['agent-connections'],
    queryFn: () => agents.connections.list(),
  })
  const linkedConnection = agent?.connection_id
    ? connections?.find((c) => c.id === agent.connection_id)
    : undefined
  const providerLabel =
    linkedConnection?.name ||
    (linkedConnection ? linkedConnection.kind : null) ||
    agent?.provider ||
    t('agents.instanceDefault')
  const modelLabel = agent?.model || linkedConnection?.default_model || '—'

  const removeMut = useMutation({
    mutationFn: () => agents.remove(id),
    onSuccess: () => {
      toast.success(t('agents.detail.deleted'))
      qc.invalidateQueries({ queryKey: ['agents'] })
      navigate('/agents')
    },
  })

  if (isLoading) return <div className="p-6 text-sm text-muted-foreground">{t('agents.loading')}</div>
  if (!agent) return <div className="p-6 text-sm text-muted-foreground">{t('agents.detail.notFound')}</div>

  const conversationRows = (conversations ?? []).map((conversation) => (
    <ConversationRow
      key={conversation.id}
      conv={conversation}
      agentId={id}
      active={conversationId === conversation.id}
      onPick={() => pickConversation(conversation.id)}
      onDeleted={() => {
        if (conversationId === conversation.id) pickConversation(null)
      }}
    />
  ))

  return (
    <div className="flex h-[max(28rem,calc(100dvh-9rem))] flex-col lg:h-[max(30rem,calc(100dvh-7rem))]">
      <div className="grid shrink-0 grid-cols-[auto_auto_minmax(0,1fr)] items-center gap-2 border-b py-3 sm:flex sm:gap-3 sm:px-4">
        <Button size="icon" variant="ghost" onClick={() => navigate('/agents')} title={t('common.back')} aria-label={t('common.back')}>
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <div
          className="h-9 w-9 rounded-md flex items-center justify-center text-white shrink-0"
          style={{ backgroundColor: agent.color }}
        >
          <span className="font-semibold">{agent.name[0]}</span>
        </div>
        <div className="min-w-0 flex-1">
          <h1 className="break-words font-semibold">{agent.name}</h1>
          <div className="text-xs text-muted-foreground truncate">
            {providerLabel} · {modelLabel} · temp {agent.temperature}
          </div>
        </div>
        {canWrite && (
          <div className="col-span-3 flex flex-wrap items-center justify-end gap-2 sm:shrink-0">
            <Button size="sm" variant="outline" onClick={() => setEditOpen(true)} aria-label={t('agents.detail.edit')}>
              <Edit2 className="h-3.5 w-3.5 me-1.5" /> {t('agents.detail.edit')}
            </Button>
            <Button
              size="sm"
              variant="outline"
              aria-label={t('agents.detail.delete')}
              onClick={() => {
                if (confirm(t('agents.detail.deleteConfirm'))) {
                  removeMut.mutate()
                }
              }}
            >
              <Trash2 className="h-3.5 w-3.5 me-1.5" /> {t('agents.detail.delete')}
            </Button>
          </div>
        )}
      </div>

      <Tabs value={tab} onValueChange={setTab} className="flex-1 flex flex-col min-h-0">
        <div className="shrink-0 overflow-x-auto overflow-y-hidden pt-3 [scrollbar-width:none] sm:px-4">
          <TabsList className="w-max">
            <TabsTrigger value="chat" className="px-1.5 text-xs sm:px-3 sm:text-sm">{t('agents.detail.tabs.chat')}</TabsTrigger>
            <TabsTrigger value="knowledge" className="px-1.5 text-xs sm:px-3 sm:text-sm">{t('agents.detail.tabs.knowledge')}</TabsTrigger>
            <TabsTrigger value="tools" className="px-1.5 text-xs sm:px-3 sm:text-sm">{t('agents.detail.tabs.tools')}</TabsTrigger>
            <TabsTrigger value="routines" className="px-1.5 text-xs sm:px-3 sm:text-sm">{t('agents.detail.tabs.routines')}</TabsTrigger>
          </TabsList>
        </div>

        <TabsContent value="chat" className="mt-3 flex min-h-0 flex-1 flex-col md:flex-row">
          <div className="shrink-0 pb-2 md:hidden">
            <Popover open={conversationPickerOpen} onOpenChange={setConversationPickerOpen}>
              <PopoverTrigger asChild>
                <Button variant="outline" size="sm">
                  <MessageSquare className="size-4" />
                  {t('agents.detail.conversations')}
                </Button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                className="w-72 max-w-[calc(100vw-2rem)] p-1"
                onCloseAutoFocus={(event) => {
                  if (pickedFromConversationPopover.current) event.preventDefault()
                  pickedFromConversationPopover.current = false
                }}
              >
                <Button variant="ghost" size="sm" className="w-full justify-start" onClick={() => pickConversation(null)}>
                  <Plus className="size-4" />
                  {t('agents.detail.newConversation')}
                </Button>
                <div className="max-h-48 overflow-y-auto">
                  {conversationRows}
                </div>
              </PopoverContent>
            </Popover>
          </div>
          <aside className="hidden md:flex md:w-64 border-e flex-col min-h-0">
            <div className="px-3 pt-2 pb-1 flex items-center justify-between shrink-0">
              <span className="text-xs uppercase tracking-wider text-muted-foreground">{t('agents.detail.conversations')}</span>
              <Button size="icon" variant="ghost" onClick={() => pickConversation(null)} title={t('agents.detail.newConversation')}>
                <Plus className="h-4 w-4" />
              </Button>
            </div>
            <div className="flex-1 min-h-0 overflow-y-auto">
              {/* Placeholder row for an unsaved new conversation — appears
                  when conversationId is null so the user can see what
                  they're working on. Replaced by the real entry once the
                  first message is sent. */}
              {conversationId === null && (
                <button
                  onClick={() => pickConversation(null)}
                  className="w-full text-start px-3 py-2 text-sm bg-muted flex items-center gap-2 truncate text-muted-foreground italic"
                >
                  <MessageSquare className="h-3.5 w-3.5 shrink-0" />
                  <span className="truncate">{t('agents.detail.newConversation')}</span>
                </button>
              )}
              {conversationRows}
            </div>
          </aside>
          <div className="min-h-0 min-w-0 flex-1">
            <ChatPanel
              agent={agent}
              conversationId={conversationId}
              focusSignal={focusSignal}
              onConversationCreated={(cid) => {
                openingConversation.current = cid
                setConversationId(cid)
                qc.invalidateQueries({ queryKey: ['agent-conversations', id] })
              }}
              // Leaving this page for one the assistant opens (ADR 0073): the
              // conversation goes on in the side panel, behind the agent button.
              onOpenPage={(url) => {
                const handed = openingConversation.current
                navigate(url, { state: handed ? { assistantFocus: { agentId: id, conversationId: handed } } : undefined })
              }}
            />
          </div>
        </TabsContent>

        <TabsContent value="knowledge" className="flex-1 overflow-y-auto px-4 py-3">
          <div className="space-y-8">
            <MemorySection agentId={id} canEditAgent={canWrite} />
            <KnowledgeSection agentId={id} />
          </div>
        </TabsContent>

        <TabsContent value="tools" className="flex-1 overflow-y-auto px-4 py-3">
          <ToolsSection agentId={id} />
        </TabsContent>

        <TabsContent value="routines" className="flex-1 overflow-y-auto px-4 py-3">
          <RoutinesSection
            agentId={id}
            onAsk={(conversation) => {
              // "Ask about this": the report's conversation, in the chat.
              setConversationId(conversation)
              setTab('chat')
            }}
          />
        </TabsContent>
      </Tabs>

      <AgentFormDialog open={editOpen} onOpenChange={setEditOpen} agent={agent} providers={info?.providers ?? []} />
    </div>
  )
}
