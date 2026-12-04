import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Brain, Check, Edit2, Lock, Plus, Trash2, Users, X } from 'lucide-react'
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

function Entry({ entry, editable, onChanged }: { entry: AgentMemoryEntry; editable: boolean; onChanged: () => void }) {
  const { t } = useTranslation()
  const [draft, setDraft] = useState<string | null>(null)
  const save = useMutation({
    mutationFn: (content: string) => agents.memory.edit(entry.id, content),
    onSuccess: () => { setDraft(null); onChanged() },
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
  agentId, scope, entries, editable, max, onChanged,
}: {
  agentId: string; scope: MemoryScope; entries: AgentMemoryEntry[]; editable: boolean; max: number; onChanged: () => void
}) {
  const { t } = useTranslation()
  const [text, setText] = useState('')
  const add = useMutation({
    mutationFn: () => agents.memory.add(agentId, scope, text.trim()),
    onSuccess: () => { setText(''); onChanged() },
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
        <span className="shrink-0 text-xs text-muted-foreground">{t('agents.memory.usage', { count: entries.length, max })}</span>
      </div>
      {entries.length === 0 ? (
        <p className="rounded-lg border border-dashed px-3 py-3 text-xs text-muted-foreground">{t(`agents.memory.${scope}.empty`)}</p>
      ) : (
        <ul className="divide-y divide-border rounded-lg border border-border bg-card">
          {entries.map((e) => <Entry key={e.id} entry={e} editable={editable} onChanged={onChanged} />)}
        </ul>
      )}
      {editable && (
        <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); if (text.trim()) add.mutate() }}>
          <Input
            value={text} maxLength={300} className="h-8 text-sm"
            placeholder={t(`agents.memory.${scope}.placeholder`)} aria-label={t(`agents.memory.${scope}.placeholder`)}
            onChange={(e) => setText(e.target.value)}
          />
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
  const { data, isLoading } = useQuery({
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
      {isLoading || !data ? (
        <div className="text-sm text-muted-foreground">{t('agents.loading')}</div>
      ) : (
        <div className={data.enabled ? 'space-y-5' : 'space-y-5 opacity-60'}>
          {!data.enabled && <p className="text-xs text-muted-foreground">{t('agents.memory.offHint')}</p>}
          <Group agentId={agentId} scope="person" entries={data.mine} editable max={data.max_entries} onChanged={refresh} />
          <Group agentId={agentId} scope="agent" entries={data.general} editable={data.can_edit_general}
            max={data.max_entries} onChanged={refresh} />
        </div>
      )}
    </div>
  )
}
