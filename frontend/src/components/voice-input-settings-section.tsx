import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Mic } from 'lucide-react'
import { agents } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { providerCapabilities } from '@/lib/provider-capabilities'

const SELECT_CLASS = 'w-full rounded-md border border-border bg-card px-3 py-2 text-sm focus:outline-none focus-visible:ring-[2px] focus-visible:ring-ring/30'


type Settings = { connection_id: string | null; model: string | null }
type Form = { connection_id: string; model: string }

function formFrom(settings: Settings | undefined): Form {
  return { connection_id: settings?.connection_id ?? '', model: settings?.model ?? '' }
}

/**
 * Which of the owner's agents LLM connections transcribes the chat's voice
 * input in this workspace (ADR 0066). No connection: no microphone in the chat.
 */
export function VoiceInputSettingsSection() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const {
    data: settings,
    isSuccess: settingsLoaded,
    isError: settingsFailed,
    refetch: retrySettings,
  } = useQuery({
    queryKey: ['voice-input', 'settings'],
    queryFn: () => agents.voiceInput.getSettings(),
  })
  const { data: status } = useQuery({ queryKey: ['voice-input', 'status'], queryFn: () => agents.voiceInput.status() })
  const {
    data: allConnections = [],
    isSuccess: connectionsLoaded,
    isError: connectionsFailed,
    refetch: retryConnections,
  } = useQuery({ queryKey: ['agent-connections'], queryFn: () => agents.connections.list() })
  const connections = allConnections.filter((c) => providerCapabilities(c.kind).includes('voice'))
  const [form, setForm] = useState<Form>(formFrom(undefined))
  const [loadedFrom, setLoadedFrom] = useState<Settings | undefined>(undefined)
  if (settings && settings !== loadedFrom) {
    setLoadedFrom(settings)
    setForm(formFrom(settings))
  }

  const save = useMutation({
    mutationFn: () => agents.voiceInput.updateSettings({
      connection_id: form.connection_id || null,
      model: form.model.trim() || null,
    }),
    onSuccess: () => {
      toast.success(t('agents.voice.settings.saved'))
      queryClient.invalidateQueries({ queryKey: ['voice-input'] })
    },
    onError: (err) => toast.error(extractApiError(err, t('agents.voice.settings.saveError'))),
  })

  // `whisper-1` is only a safe guess on OpenAI itself: a self-hosted server
  // names its models its own way, so it needs one spelled out.
  const selected = connections.find((c) => c.id === form.connection_id)
  const needsModel = selected?.kind === 'openai_compatible' && !form.model.trim()

  return (
    <section className="space-y-4 rounded-xl border bg-card p-6" data-testid="voice-input-settings">
      <div className="flex items-center gap-2">
        <Mic className="h-4 w-4 text-muted-foreground" />
        <h2 className="text-base font-semibold">{t('agents.voice.settings.title')}</h2>
      </div>
      <p className="text-sm text-muted-foreground">{t('agents.voice.settings.description')}</p>

      {settingsFailed && (
        // Not an "Off": the saved choice could not be read, and saving the
        // blank form would turn voice input off.
        <div className="flex items-center justify-between gap-3 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs text-destructive">
          <span>{t('agents.voice.settings.loadError')}</span>
          <Button size="sm" variant="outline" onClick={() => void retrySettings()}>
            {t('common.retry')}
          </Button>
        </div>
      )}

      {status?.enabled && (
        <div className="rounded-lg border border-border bg-muted/40 px-3 py-2 text-xs text-foreground">
          {t('agents.voice.settings.current', { connection: status.connection_name ?? '', model: status.model ?? '' })}
        </div>
      )}

      {connectionsFailed && !connectionsLoaded ? (
        // A list that failed to load is not an empty list: say so, not
        // "add a provider", and offer to read it again.
        <div className="flex items-center justify-between gap-3 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs text-destructive">
          <span>{t('agents.voice.settings.providersLoadError')}</span>
          <Button size="sm" variant="outline" onClick={() => void retryConnections()}>
            {t('common.retry')}
          </Button>
        </div>
      ) : !connectionsLoaded ? null : connections.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {t('agents.voice.settings.noConnections')}{' '}
          <Link to="/agents/connections" className="text-primary hover:underline">{t('agents.voice.settings.manageConnections')}</Link>
        </p>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <Label htmlFor="voice-input-connection">{t('agents.voice.settings.connection')}</Label>
            <select
              id="voice-input-connection"
              className={SELECT_CLASS}
              value={form.connection_id}
              // A model named for one provider may not exist on another: a new
              // provider starts from an empty model, which the owner names.
              onChange={(e) => setForm({ connection_id: e.target.value, model: e.target.value === settings?.connection_id ? (settings?.model ?? '') : '' })}
            >
              <option value="">{t('agents.voice.settings.off')}</option>
              {connections.map((c) => (
                <option key={c.id} value={c.id}>{c.name} ({c.kind})</option>
              ))}
            </select>
            <Link to="/agents/connections" className="text-xs text-primary hover:underline">
              {t('agents.voice.settings.manageConnections')}
            </Link>
          </div>
          <div className="space-y-1">
            <Label htmlFor="voice-input-model">{t('agents.voice.settings.model')}</Label>
            <Input
              id="voice-input-model"
              value={form.model}
              disabled={!form.connection_id}
              placeholder={selected?.kind === 'openai_compatible' ? 'Systran/faster-whisper-small' : 'whisper-1'}
              aria-invalid={needsModel || undefined}
              maxLength={120}
              onChange={(e) => setForm({ ...form, model: e.target.value })}
            />
            <p className="text-xs text-muted-foreground">{t('agents.voice.settings.modelHint')}</p>
          </div>
        </div>
      )}
      <p className="text-xs text-muted-foreground">{t('agents.voice.settings.privacy')}</p>

      {connections.length > 0 && (
        <div className="flex justify-end">
          {/* Until the saved choice is read, the form holds blanks: saving them would turn voice input off. */}
          <Button size="sm" disabled={save.isPending || !settingsLoaded || needsModel} onClick={() => save.mutate()}>
            {t('common.save')}
          </Button>
        </div>
      )}
    </section>
  )
}
