import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { ArrowLeft, Check, CheckCircle2, Edit2, MessageSquare, Mic, Plug, Plus, ScanText, Star, Trash2, XCircle } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { PageHeader } from '@/components/page-header'
import { agents, documentAi } from '@/lib/api'
import type { LlmConnection } from '@/lib/api'
import { ConnectionFormDialog } from '@/components/agents/connection-form-dialog'
import { McpExternalPanel } from '@/components/agents/mcp-external-panel'
import { McpServersSection } from '@/components/agents/mcp-servers-section'
import { VoiceProviderDialog } from '@/components/agents/voice-provider-dialog'
import { useWorkspace } from '@/contexts/workspace-context'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { providerCapabilities, type ProviderCapability } from '@/lib/provider-capabilities'

export default function AgentConnectionsPage() {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const { canWrite, canManage } = useWorkspace()
  const [editing, setEditing] = useState<LlmConnection | null>(null)
  const [createOpen, setCreateOpen] = useState(false)
  const [testResults, setTestResults] = useState<Record<string, { ok: boolean; detail: string }>>({})

  const { data: list, isLoading } = useQuery({
    queryKey: ['agent-connections'],
    queryFn: () => agents.connections.list(),
  })

  const removeMut = useMutation({
    mutationFn: (id: string) => agents.connections.remove(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-connections'] })
      toast.success(t('agents.connections.deleted'))
    },
  })

  // Document reading uses one of these connections per workspace; an owner
  // picks it here or in the workspace settings (the same setting).
  const { data: documentSettings } = useQuery({
    queryKey: ['document-ai', 'settings'],
    queryFn: () => documentAi.getSettings(),
    enabled: canManage,
  })
  const readingConnectionId = documentSettings?.connection_id ?? null
  const readingMut = useMutation({
    mutationFn: (connection: LlmConnection | null) => documentAi.updateSettings({
      connection_id: connection?.id ?? null,
      // A model picked for another connection may not exist on this one.
      model: null,
      vision: documentSettings?.vision ?? 'auto',
    }),
    onSuccess: (_data, connection) => {
      qc.invalidateQueries({ queryKey: ['document-ai'] })
      toast.success(connection
        ? t('documentAi.agents.turnedOn', { name: connection.name })
        : t('documentAi.agents.turnedOff'))
    },
    onError: () => toast.error(t('documentAi.settings.saveError')),
  })

  // Voice input works the same way: one provider per workspace, picked here
  // or in the workspace settings (ADR 0066).
  const { voiceInputEnabled } = useFeatureFlags()
  const { data: voiceSettings } = useQuery({
    queryKey: ['voice-input', 'settings'],
    queryFn: () => agents.voiceInput.getSettings(),
    enabled: canManage && voiceInputEnabled,
  })
  const voiceConnectionId = voiceSettings?.connection_id ?? null
  // Picking a provider asks for its transcription model first (the dialog);
  // stopping needs no model.
  const [voicePick, setVoicePick] = useState<LlmConnection | null>(null)
  const voiceMut = useMutation({
    mutationFn: ({ connection, model }: { connection: LlmConnection | null; model: string | null }) =>
      agents.voiceInput.updateSettings({ connection_id: connection?.id ?? null, model }),
    onSuccess: (_data, { connection }) => {
      setVoicePick(null)
      qc.invalidateQueries({ queryKey: ['voice-input'] })
      toast.success(connection
        ? t('agents.voice.providers.turnedOn', { name: connection.name })
        : t('agents.voice.providers.turnedOff'))
    },
    onError: () => toast.error(t('agents.voice.settings.saveError')),
  })

  // Which agents talk through each provider: their own pick, or the default
  // provider when they have none.
  const { data: agentList = [] } = useQuery({ queryKey: ['agents'], queryFn: () => agents.list() })
  const agentsOf = (c: LlmConnection) =>
    agentList.filter((a) => a.connection_id === c.id || (!a.connection_id && c.is_default))
  // The model each feature runs on this provider: one provider can serve a
  // chat model, a reading model and a transcription model at once.
  const modelsInUse = (c: LlmConnection): Record<ProviderCapability, string[]> => ({
    chat: [...new Set(agentsOf(c).map((a) => a.model || c.default_model).filter((m): m is string => !!m))],
    documents: readingConnectionId === c.id
      ? [documentSettings?.model || c.default_model].filter((m): m is string => !!m)
      : [],
    voice: voiceConnectionId === c.id ? [voiceSettings?.model || 'whisper-1'] : [],
  })

  const testMut = useMutation({
    mutationFn: (id: string) => agents.connections.test(id),
    onSuccess: (res, id) => {
      setTestResults((r) => ({ ...r, [id]: { ok: res.ok, detail: res.detail } }))
    },
  })

  return (
    <div>
      <Link
        to="/agents"
        className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground mb-2 transition-colors"
      >
        <ArrowLeft className="h-3.5 w-3.5" /> {t('agents.title')}
      </Link>

      <PageHeader
        section={t('agents.title')}
        title={t('agents.connections.title')}
        action={
          canWrite ? (
            <Button size="sm" className="gap-1.5 h-8" onClick={() => setCreateOpen(true)}>
              <Plus size={13} /> {t('agents.connections.add')}
            </Button>
          ) : undefined
        }
      />

      <p className="text-sm text-muted-foreground mb-6 max-w-2xl">{t('agents.connections.subtitle')}</p>

      {isLoading ? (
        <div className="bg-card rounded-xl border border-border shadow-sm p-6 text-sm text-muted-foreground">
          {t('agents.loading')}
        </div>
      ) : (list?.length ?? 0) === 0 ? (
        <div className="bg-card rounded-xl border border-border shadow-sm p-10 text-center">
          <div className="h-12 w-12 mx-auto rounded-full bg-muted flex items-center justify-center mb-3">
            <Plug className="h-6 w-6 text-muted-foreground" />
          </div>
          <h2 className="text-base font-semibold">{t('agents.connections.empty.title')}</h2>
          <p className="text-sm text-muted-foreground mt-1 max-w-md mx-auto">
            {t('agents.connections.empty.subtitle')}
          </p>
          {canWrite && (
            <Button size="sm" className="gap-1.5 h-8 mt-4" onClick={() => setCreateOpen(true)}>
              <Plus size={13} /> {t('agents.connections.add')}
            </Button>
          )}
        </div>
      ) : (
        <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
          <div className="divide-y divide-border">
            {list?.map((c) => {
              const tested = testResults[c.id]
              return (
                <div
                  key={c.id}
                  // Wraps on narrow screens: the actions drop below the details
                  // instead of squeezing the name down to a letter.
                  className="flex flex-wrap items-start gap-3 px-4 sm:px-5 py-4 hover:bg-muted/50 transition-colors"
                >
                  <div className="h-10 w-10 rounded-md bg-muted flex items-center justify-center shrink-0">
                    <Plug className="h-5 w-5 text-muted-foreground" />
                  </div>
                  <div className="flex-1 min-w-[12rem]">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-sm font-semibold truncate">{c.name}</span>
                      <Badge variant="secondary" className="text-[10px] uppercase tracking-wider px-1.5 py-0">
                        {c.kind}
                      </Badge>
                      {c.is_default && (
                        <Badge className="text-[10px] uppercase tracking-wider px-1.5 py-0 bg-amber-100 hover:bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-200 inline-flex items-center gap-1">
                          <Star className="h-3 w-3" /> {t('agents.connections.default')}
                        </Badge>
                      )}
                    </div>
                    <div className="text-xs text-muted-foreground mt-0.5 truncate">
                      {c.base_url || t('agents.connections.providerDefaultEndpoint')} ·{' '}
                      {c.default_model || t('agents.connections.noDefaultModel')}
                    </div>
                    <CapabilityChips
                      capabilities={providerCapabilities(c.kind)}
                      inUse={{
                        chat: agentsOf(c).length > 0,
                        documents: readingConnectionId === c.id,
                        voice: voiceConnectionId === c.id,
                      }}
                      models={modelsInUse(c)}
                      agents={agentsOf(c).length}
                    />
                    {tested && (
                      <div
                        className={`mt-2 inline-flex items-center gap-1.5 text-xs ${
                          tested.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'
                        }`}
                      >
                        {tested.ok ? <CheckCircle2 className="h-3.5 w-3.5" /> : <XCircle className="h-3.5 w-3.5" />}
                        {tested.detail}
                      </div>
                    )}
                  </div>
                  {canWrite && (
                    <div className="ml-auto flex items-center gap-1 shrink-0">
                      {canManage && (
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-8 text-xs gap-1"
                          disabled={readingMut.isPending}
                          onClick={() => readingMut.mutate(readingConnectionId === c.id ? null : c)}
                          title={readingConnectionId === c.id ? t('documentAi.agents.stop') : t('documentAi.agents.use')}
                          aria-label={readingConnectionId === c.id ? t('documentAi.agents.stop') : t('documentAi.agents.use')}
                        >
                          <ScanText className="h-3.5 w-3.5" />
                          {/* Icon only on narrow screens, so the row keeps its actions on one line. */}
                          <span className="hidden md:inline">
                            {readingConnectionId === c.id ? t('documentAi.agents.stop') : t('documentAi.agents.use')}
                          </span>
                        </Button>
                      )}
                      {canManage && voiceInputEnabled && providerCapabilities(c.kind).includes('voice') && (
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-8 text-xs gap-1"
                          disabled={voiceMut.isPending}
                          onClick={() => (voiceConnectionId === c.id
                            ? voiceMut.mutate({ connection: null, model: null })
                            : setVoicePick(c))}
                          title={voiceConnectionId === c.id ? t('agents.voice.providers.stop') : t('agents.voice.providers.use')}
                          aria-label={voiceConnectionId === c.id ? t('agents.voice.providers.stop') : t('agents.voice.providers.use')}
                        >
                          <Mic className="h-3.5 w-3.5" />
                          <span className="hidden md:inline">
                            {voiceConnectionId === c.id ? t('agents.voice.providers.stop') : t('agents.voice.providers.use')}
                          </span>
                        </Button>
                      )}
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-8 text-xs"
                        onClick={() => testMut.mutate(c.id)}
                        disabled={testMut.isPending}
                      >
                        {t('agents.connections.test')}
                      </Button>
                      <button
                        type="button"
                        onClick={() => setEditing(c)}
                        className="p-1.5 rounded-md text-muted-foreground hover:text-primary hover:bg-primary/5 transition-colors"
                        title={t('common.edit')}
                      >
                        <Edit2 className="h-4 w-4" />
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          if (confirm(t('agents.connections.deleteConfirm', { name: c.name }))) {
                            removeMut.mutate(c.id)
                          }
                        }}
                        className="p-1.5 rounded-md text-muted-foreground hover:text-rose-500 hover:bg-rose-50 dark:hover:bg-rose-950/30 transition-colors"
                        title={t('common.delete')}
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      )}

      <McpServersSection />

      <McpExternalPanel />

      <VoiceProviderDialog
        provider={voicePick}
        // Only the provider that owns the saved model starts from it.
        currentModel={voicePick && voicePick.id === voiceConnectionId ? (voiceSettings?.model ?? null) : null}
        pending={voiceMut.isPending}
        onConfirm={(model) => voicePick && voiceMut.mutate({ connection: voicePick, model })}
        onClose={() => setVoicePick(null)}
      />
      <ConnectionFormDialog open={createOpen} onOpenChange={setCreateOpen} />
      <ConnectionFormDialog
        open={!!editing}
        onOpenChange={(o) => !o && setEditing(null)}
        connection={editing}
      />
    </div>
  )
}

const CAPABILITY_ICONS: Record<ProviderCapability, typeof MessageSquare> = {
  chat: MessageSquare,
  documents: ScanText,
  voice: Mic,
}

/**
 * What a provider can do, from its kind, and which of those this workspace
 * uses it for. One key serves every capability; each feature picks its model.
 */
function CapabilityChips({ capabilities, inUse, models, agents: agentTotal }: {
  capabilities: ProviderCapability[]
  inUse: Record<ProviderCapability, boolean>
  models: Record<ProviderCapability, string[]>
  agents: number
}) {
  const { t } = useTranslation()
  return (
    <div className="mt-2 flex flex-wrap items-center gap-1.5" data-testid="provider-capabilities">
      {capabilities.map((cap) => {
        const Icon = CAPABILITY_ICONS[cap]
        const active = inUse[cap]
        const used = models[cap]
        const hint = [
          cap === 'chat' && agentTotal > 0 ? t('agents.connections.capabilities.agentsUsing', { count: agentTotal }) : null,
          active ? t('agents.connections.capabilities.inUse') : null,
          used.length > 0 ? used.join(', ') : null,
        ].filter(Boolean).join(' · ')
        return (
          <span
            key={cap}
            className={`inline-flex max-w-full items-center gap-1 whitespace-nowrap rounded-md border px-1.5 py-0.5 text-[11px] ${
              active
                ? 'border-primary/30 bg-primary/10 text-primary'
                : 'border-border text-muted-foreground'
            }`}
            title={hint || undefined}
          >
            <Icon className="h-3 w-3 shrink-0" />
            {t(`agents.connections.capabilities.${cap}`)}
            {active && <Check className="h-3 w-3 shrink-0" />}
            {used.length > 0 && (
              // Which model this feature runs here, so it is clear each one
              // picks its own: a chat model, a reading model, a transcription model.
              <span className="min-w-0 truncate font-mono text-[10px] opacity-80 max-w-[14rem]">
                {used.join(', ')}
              </span>
            )}
          </span>
        )
      })}
    </div>
  )
}
