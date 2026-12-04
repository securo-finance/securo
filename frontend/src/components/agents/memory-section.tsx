import { useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { AlertCircle, Bot, Brain, Check, Edit2, Layers, Lock, Plus, Trash2, Users, X } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { agents } from '@/lib/api'
import type { AgentMemoryEntry, MemoryScope } from '@/lib/api'

export const MEMORY_KEY = 'agent-memory'

function errorText(err: unknown, fallback: string): string {
  return (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail || fallback
}

function Entry({ agentId, entry, editable, onChanged }: { agentId: string; entry: AgentMemoryEntry; editable: boolean; onChanged: () => void }) {
  const { t } = useTranslation()
  const [draft, setDraft] = useState<string | null>(null)
  const save = useMutation({
    mutationFn: (content: string) => agents.memory.edit(entry.id, { content }),
    onSuccess: () => { setDraft(null); onChanged() },
    onError: (err) => toast.error(errorText(err, t('agents.memory.saveFailed'))),
  })
  const move = useMutation({
    mutationFn: () => agents.memory.edit(entry.id, { agent_only: !entry.agent_only, agent_id: agentId }),
    onSuccess: onChanged,
    onError: (err) => toast.error(errorText(err, t('agents.memory.saveFailed'))),
  })
  const forget = useMutation({
    mutationFn: () => agents.memory.remove(entry.id),
    onSuccess: onChanged,
    onError: (err) => toast.error(errorText(err, t('agents.memory.saveFailed'))),
  })
  if (draft !== null) {
    return (
      <li className="flex items-center gap-2 px-3 py-2">
        <Input
          autoFocus value={draft} maxLength={300} className="h-8 text-sm"
          aria-label={t('agents.memory.editLabel')}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && draft.trim()) save.mutate(draft.trim())
            if (e.key === 'Escape') setDraft(null)
          }}
        />
        <Button size="icon" variant="ghost" className="h-8 w-8" aria-label={t('common.save')}
          disabled={!draft.trim() || save.isPending} onClick={() => save.mutate(draft.trim())}>
          <Check className="h-4 w-4" />
        </Button>
        <Button size="icon" variant="ghost" className="h-8 w-8" aria-label={t('common.cancel')} onClick={() => setDraft(null)}>
          <X className="h-4 w-4" />
        </Button>
      </li>
    )
  }
  return (
    <li className="group flex items-start gap-2 px-3 py-2 text-sm">
      <span className="min-w-0 flex-1 break-words">{entry.content}</span>
      <button
        type="button" disabled={!editable || move.isPending}
        title={t(entry.agent_only ? 'agents.memory.moveToAll' : 'agents.memory.moveToThis')}
        onClick={() => move.mutate()}
        className="inline-flex shrink-0 items-center gap-1 rounded border border-border px-1.5 py-px text-[10px] uppercase tracking-wide text-muted-foreground enabled:hover:bg-muted disabled:cursor-default"
      >
        {entry.agent_only ? <Bot className="h-3 w-3" /> : <Layers className="h-3 w-3" />}
        {t(entry.agent_only ? 'agents.memory.thisAgent' : 'agents.memory.allAgents')}
      </button>
      {editable && (
        <span className="flex shrink-0 items-center gap-0.5 opacity-100 sm:opacity-0 sm:group-hover:opacity-100 sm:focus-within:opacity-100">
          <Button size="icon" variant="ghost" className="h-7 w-7" aria-label={t('agents.memory.edit')} onClick={() => setDraft(entry.content)}>
            <Edit2 className="h-3.5 w-3.5" />
          </Button>
          <Button size="icon" variant="ghost" className="h-7 w-7 text-muted-foreground hover:text-destructive"
            aria-label={t('agents.memory.forget')} disabled={forget.isPending} onClick={() => forget.mutate()}>
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        </span>
      )}
    </li>
  )
}

function Group({
  agentId, scope, entries, used, editable, max, onChanged,
}: {
  agentId: string; scope: MemoryScope; entries: AgentMemoryEntry[]; used: number; editable: boolean; max: number
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const [text, setTextState] = useState('')
  const [agentOnly, setAgentOnlyState] = useState(false)
  // The draft as it is now, read when a save that started earlier ends.
  const draft = useRef({ text: '', agentOnly: false })
  const setText = (value: string) => { draft.current.text = value; setTextState(value) }
  const setAgentOnly = (value: boolean) => { draft.current.agentOnly = value; setAgentOnlyState(value) }
  const add = useMutation({
    mutationFn: (sent: { content: string; agentOnly: boolean }) => agents.memory.add(agentId, scope, sent.content, sent.agentOnly),
    onSuccess: (_entry, sent) => {
      // Clear what was sent, not a draft started meanwhile (its text and its choice of agents stay).
      if (draft.current.text.trim() === sent.content) {
        setText('')
        setAgentOnly(false)
      }
      onChanged()
    },
    onError: (err) => toast.error(errorText(err, t('agents.memory.saveFailed'))),
  })
  const Icon = scope === 'person' ? Lock : Users
  return (
    <section className="space-y-2" data-testid={`memory-${scope}`}>
      <div className="flex items-baseline justify-between gap-3">
        <div>
          <h4 className="flex items-center gap-1.5 text-sm font-medium">
            <Icon className="h-3.5 w-3.5 text-muted-foreground" />
            {t(`agents.memory.${scope}.title`)}
          </h4>
          <p className="text-xs text-muted-foreground">{t(`agents.memory.${scope}.hint`)}</p>
        </div>
        <span className="shrink-0 text-xs text-muted-foreground">{used > entries.length
            ? t('agents.memory.usageOthers', { count: used, max, others: used - entries.length })
            : t('agents.memory.usage', { count: used, max })}</span>
      </div>
      {entries.length === 0 ? (
        <p className="rounded-lg border border-dashed px-3 py-3 text-xs text-muted-foreground">{t(`agents.memory.${scope}.empty`)}</p>
      ) : (
        <ul className="divide-y divide-border rounded-lg border border-border bg-card">
          {entries.map((e) => <Entry key={e.id} agentId={agentId} entry={e} editable={editable} onChanged={onChanged} />)}
        </ul>
      )}
      {editable && (
        <form className="flex flex-wrap items-center gap-2 sm:flex-nowrap" onSubmit={(e) => { e.preventDefault(); if (text.trim()) add.mutate({ content: text.trim(), agentOnly }) }}>
          <Input
            value={text} maxLength={300} className="h-8 min-w-0 flex-1 text-sm"
            placeholder={t(`agents.memory.${scope}.placeholder`)} aria-label={t(`agents.memory.${scope}.placeholder`)}
            onChange={(e) => setText(e.target.value)}
          />
          <label className="flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
            <input type="checkbox" checked={agentOnly} onChange={(e) => setAgentOnly(e.target.checked)} />
            {t('agents.memory.onlyThisAgent')}
          </label>
          <Button type="submit" size="sm" variant="outline" className="h-8 gap-1.5" disabled={!text.trim() || add.isPending}>
            <Plus className="h-3.5 w-3.5" /> {t('agents.memory.add')}
          </Button>
        </form>
      )}
    </section>
  )
}

/** What the agent remembers: about you (yours alone) and in general (everyone's). */
export function MemorySection({ agentId, canEditAgent }: { agentId: string; canEditAgent: boolean }) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: [MEMORY_KEY, agentId],
    queryFn: () => agents.memory.list(agentId),
  })
  const refresh = () => qc.invalidateQueries({ queryKey: [MEMORY_KEY, agentId] })
  const toggle = useMutation({
    mutationFn: (enabled: boolean) => agents.update(agentId, { memory_enabled: enabled }),
    onSuccess: () => {
      refresh()
      qc.invalidateQueries({ queryKey: ['agent', agentId] })
    },
    onError: (err) => toast.error(errorText(err, t('agents.memory.saveFailed'))),
  })

  return (
    <div className="space-y-4" data-testid="memory">
      <div className="flex items-start justify-between gap-3">
        <div className="max-w-2xl">
          <h3 className="flex items-center gap-1.5 text-sm font-semibold">
            <Brain className="h-4 w-4" /> {t('agents.memory.title')}
          </h3>
          <p className="text-xs text-muted-foreground">{t('agents.memory.subtitle')}</p>
        </div>
        {data && (
          <div className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
            <span id={`memory-toggle-${agentId}`} className="sr-only">{t('agents.memory.toggle')}</span>
            <span aria-hidden="true">{t(data.enabled ? 'agents.memory.on' : 'agents.memory.off')}</span>
            <Switch
              checked={data.enabled} disabled={!canEditAgent || toggle.isPending}
              aria-labelledby={`memory-toggle-${agentId}`}
              onCheckedChange={(v) => toggle.mutate(v)}
            />
          </div>
        )}
      </div>
      {isError && !data ? (
        <div className="flex items-center gap-3 rounded-lg border border-dashed p-4 text-sm text-muted-foreground">
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span className="flex-1">{t('agents.memory.loadFailed')}</span>
          <Button size="sm" variant="outline" onClick={() => refetch()}>{t('agents.memory.retry')}</Button>
        </div>
      ) : isLoading || !data ? (
        <div className="text-sm text-muted-foreground">{t('agents.loading')}</div>
      ) : (
        <div className={data.enabled ? 'space-y-5' : 'space-y-5 opacity-60'}>
          {!data.enabled && <p className="text-xs text-muted-foreground">{t('agents.memory.offHint')}</p>}
          <Group agentId={agentId} scope="person" entries={data.mine} used={data.mine_used} editable
            max={data.max_entries} onChanged={refresh} />
          <Group agentId={agentId} scope="general" entries={data.general} used={data.general_used}
            editable={data.can_edit_general} max={data.max_entries} onChanged={refresh} />
        </div>
      )}
    </div>
  )
}
