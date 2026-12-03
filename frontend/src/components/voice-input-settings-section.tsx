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

const SELECT_CLASS = 'w-full rounded-md border border-border bg-card px-3 py-2 text-sm focus:outline-none focus-visible:ring-[2px] focus-visible:ring-ring/30'

// Providers with an OpenAI-shaped /audio/transcriptions endpoint. Ollama and
// Anthropic have none, so their connections are not offered.
const TRANSCRIBING_KINDS = new Set(['openai', 'openai_compatible'])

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
  const { data: settings, isSuccess: settingsLoaded } = useQuery({
    queryKey: ['voice-input', 'settings'],
    queryFn: () => agents.voiceInput.getSettings(),
  })
  const { data: status } = useQuery({ queryKey: ['voice-input', 'status'], queryFn: () => agents.voiceInput.status() })
  const { data: allConnections = [] } = useQuery({ queryKey: ['agent-connections'], queryFn: () => agents.connections.list() })
  const connections = allConnections.filter((c) => TRANSCRIBING_KINDS.has(c.kind))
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

  return (
    <section className="space-y-4 rounded-xl border bg-card p-6" data-testid="voice-input-settings">
      <div className="flex items-center gap-2">
        <Mic className="h-4 w-4 text-muted-foreground" />
        <h2 className="text-base font-semibold">{t('agents.voice.settings.title')}</h2>
      </div>
      <p className="text-sm text-muted-foreground">{t('agents.voice.settings.description')}</p>

      {status?.enabled && (
        <div className="rounded-lg border border-border bg-muted/40 px-3 py-2 text-xs text-foreground">
          {t('agents.voice.settings.current', { connection: status.connection_name ?? '', model: status.model ?? '' })}
        </div>
      )}

      {connections.length === 0 ? (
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
              onChange={(e) => setForm({ ...form, connection_id: e.target.value })}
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
              placeholder="whisper-1"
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
          <Button size="sm" disabled={save.isPending || !settingsLoaded} onClick={() => save.mutate()}>
            {t('common.save')}
          </Button>
        </div>
      )}
    </section>
  )
}
