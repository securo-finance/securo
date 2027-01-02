import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router-dom'
import { AlertCircle, CalendarClock, CheckCircle2, Edit2, History, Loader2, MessageSquare, MinusCircle, Play, Plus, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { Markdown } from '@/components/agents/markdown'
import { useWorkspace } from '@/contexts/workspace-context'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { agents } from '@/lib/api'
import type { AgentRoutine, RoutinePayload, RoutineRunSummary, RoutineSchedule } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { WEEKDAYS, describeSchedule, weekdayName } from '@/lib/routine-schedule'
import { cn } from '@/lib/utils'

const ROUTINES_KEY = 'agent-routines'

/** A moment as the workspace's clock shows it: the schedule is read in that
 *  timezone, so its times are shown in it too. */
function when(iso: string | null, lang: string, timeZone?: string): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  try {
    return new Intl.DateTimeFormat(lang, { dateStyle: 'medium', timeStyle: 'short', timeZone }).format(d)
  } catch {
    return new Intl.DateTimeFormat(lang, { dateStyle: 'medium', timeStyle: 'short' }).format(d)
  }
}

/**
 * An agent's routines (ADR 0070): work it does on its own, on a schedule,
 * reporting to whoever set each one up. Each report opens here; "Ask about
 * this" continues it as an ordinary conversation.
 */
export function RoutinesSection({ agentId, onAsk }: { agentId: string; onAsk: (conversationId: string) => void }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const tz = useEffectiveTimezone()
  const qc = useQueryClient()
  const { canWrite } = useWorkspace()
  const [params, setParams] = useSearchParams()
  const key = [ROUTINES_KEY, agentId]
  const { data: routines, isLoading, isError, refetch } = useQuery({
    queryKey: key,
    queryFn: () => agents.routines.list(agentId),
    // While a run goes, keep its state current.
    refetchInterval: (q) => (q.state.data?.some((r) => r.last_run && ['queued', 'running'].includes(r.last_run.status)) ? 4000 : false),
  })
  const [editing, setEditing] = useState<AgentRoutine | 'new' | null>(null)
  const [removing, setRemoving] = useState<AgentRoutine | null>(null)
  const [history, setHistory] = useState<string | null>(null)
  // A report opened from the list, or from a notification (?run=).
  const [opened, setReport] = useState<string | null>(null)
  const report = opened ?? params.get('run')
  const closeReport = () => {
    setReport(null)
    if (params.get('run')) {
      params.delete('run')
      setParams(params, { replace: true })
    }
  }

  // The whole family: the list and any open history follow a change.
  const refresh = () => qc.invalidateQueries({ queryKey: [ROUTINES_KEY] })
  const failed = (fallback: string) => (err: unknown) => toast.error(extractApiError(err, fallback))
  const toggle = useMutation({
    mutationFn: (r: AgentRoutine) => agents.routines.update(r.id, { active: !r.active }),
    onSuccess: refresh,
    onError: failed(t('agents.routines.saveFailed')),
  })
  const runNow = useMutation({
    mutationFn: (r: AgentRoutine) => agents.routines.runNow(r.id),
    onSuccess: () => {
      toast.success(t('agents.routines.started'))
      refresh()
    },
    onError: failed(t('agents.routines.runFailed')),
  })
  const remove = useMutation({
    mutationFn: (r: AgentRoutine) => agents.routines.remove(r.id),
    onSuccess: () => {
      setRemoving(null)
      refresh()
    },
    onError: failed(t('agents.routines.saveFailed')),
  })

  return (
    <div className="space-y-4" data-testid="routines">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="max-w-2xl">
          <h3 className="text-sm font-semibold">{t('agents.routines.title')}</h3>
          <p className="text-xs text-muted-foreground">{t('agents.routines.subtitle')}</p>
        </div>
        {canWrite && (
          <Button size="sm" className="h-8 gap-1.5" onClick={() => setEditing('new')}>
            <Plus size={13} /> {t('agents.routines.add')}
          </Button>
        )}
      </div>

      {isLoading ? (
        <div className="text-sm text-muted-foreground">{t('agents.loading')}</div>
      ) : isError && !routines ? (
        <div className="flex items-center gap-3 rounded-lg border border-dashed p-4 text-sm text-muted-foreground">
          <AlertCircle className="h-4 w-4 shrink-0" />
          <span className="flex-1">{t('agents.routines.loadFailed')}</span>
          <Button size="sm" variant="outline" onClick={() => refetch()}>{t('agents.routines.retry')}</Button>
        </div>
      ) : (routines ?? []).length === 0 ? (
        <div className="rounded-lg border border-dashed p-6 text-center text-sm text-muted-foreground">
          <CalendarClock className="mx-auto mb-2 h-6 w-6" />
          {t('agents.routines.empty')}
        </div>
      ) : (
        <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
          {routines!.map((r) => (
            <li key={r.id} className="px-4 py-3" data-testid={`routine-${r.id}`}>
              <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
                <div className="min-w-[14rem] flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium" id={`routine-label-${r.id}`}>{r.name}</span>
                    {!r.active && (
                      <Badge variant="outline" className="text-[10px] uppercase tracking-wide">
                        {r.paused_reason ? t(`agents.routines.paused.${r.paused_reason}`, { defaultValue: t('agents.routines.off') }) : t('agents.routines.off')}
                      </Badge>
                    )}
                  </div>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    {describeSchedule(r.schedule, t, lang)}
                    {r.active && r.next_run_at && <> · {t('agents.routines.next', { when: when(r.next_run_at, lang, tz) })}</>}
                  </p>
                  <LastRun run={r.last_run} lang={lang} tz={tz} onOpen={(id) => setReport(id)} />
                  {history === r.id && <RunHistory routineId={r.id} lang={lang} tz={tz} onOpen={(id) => setReport(id)} />}
                </div>
                <div className="-ms-2 flex shrink-0 items-center gap-1 sm:ms-0">
                  <Button
                    size="sm" variant="ghost" className="h-8 gap-1.5 px-2 text-xs"
                    aria-label={t('agents.routines.history')} aria-expanded={history === r.id}
                    onClick={() => setHistory(history === r.id ? null : r.id)}
                  >
                    <History className="h-3.5 w-3.5" /> <span className="hidden sm:inline">{t('agents.routines.history')}</span>
                  </Button>
                  {r.can_manage && (
                    <>
                      <Button
                        size="sm" variant="ghost" className="h-8 gap-1.5 px-2 text-xs"
                        aria-label={t('agents.routines.runNow')}
                        disabled={runNow.isPending || r.last_run?.status === 'running' || r.last_run?.status === 'queued'}
                        onClick={() => runNow.mutate(r)}
                      >
                        <Play className="h-3.5 w-3.5" /> <span className="hidden sm:inline">{t('agents.routines.runNow')}</span>
                      </Button>
                      <Button size="sm" variant="ghost" className="h-8 w-8 p-0" aria-label={t('agents.routines.edit')} onClick={() => setEditing(r)}>
                        <Edit2 className="h-3.5 w-3.5" />
                      </Button>
                      <Button
                        size="sm" variant="ghost" className="h-8 w-8 p-0 text-muted-foreground hover:text-destructive"
                        aria-label={t('agents.routines.remove')} onClick={() => setRemoving(r)}
                      >
                        <Trash2 className="h-4 w-4" />
                      </Button>
                      <Switch checked={r.active} onCheckedChange={() => toggle.mutate(r)} aria-labelledby={`routine-label-${r.id}`} />
                    </>
                  )}
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}

      {editing && (
        <RoutineDialog
          agentId={agentId}
          routine={editing === 'new' ? null : editing}
          onClose={() => setEditing(null)}
          onSaved={refresh}
        />
      )}
      {report && <ReportDialog runId={report} lang={lang} tz={tz} onClose={closeReport} onAsk={(conv) => { closeReport(); onAsk(conv) }} />}
      <Dialog open={!!removing} onOpenChange={(o) => !o && setRemoving(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>{t('agents.routines.removeTitle', { name: removing?.name })}</DialogTitle>
            <DialogDescription>{t('agents.routines.removeHint')}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setRemoving(null)}>{t('common.cancel')}</Button>
            <Button variant="destructive" disabled={remove.isPending} onClick={() => removing && remove.mutate(removing)}>
              {t('agents.routines.remove')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

function RunStatus({ run }: { run: RoutineRunSummary }) {
  const { t } = useTranslation()
  switch (run.status) {
    case 'queued':
    case 'running':
      return <span className="inline-flex items-center gap-1 text-primary"><Loader2 className="h-3 w-3 animate-spin" />{t('agents.routines.status.running')}</span>
    case 'reported':
      return <span className="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400"><CheckCircle2 className="h-3 w-3" />{t('agents.routines.status.reported')}</span>
    case 'silent':
      return <span className="inline-flex items-center gap-1"><MinusCircle className="h-3 w-3" />{t('agents.routines.status.silent')}</span>
    case 'failed':
      return <span className="inline-flex items-center gap-1 text-destructive"><AlertCircle className="h-3 w-3" />{t('agents.routines.status.failed')}</span>
  }
}

/** Why a run failed, in the person's language; the detail (for support) on hover. */
function FailReason({ run }: { run: RoutineRunSummary }) {
  const { t } = useTranslation()
  return (
    <span className="text-destructive" title={run.error ?? undefined}>
      {t(`agents.routines.reason.${run.reason ?? 'agent_error'}`, { defaultValue: t('agents.routines.reason.agent_error') })}
    </span>
  )
}

function LastRun({ run, lang, tz, onOpen }: { run: RoutineRunSummary | null; lang: string; tz?: string; onOpen: (id: string) => void }) {
  const { t } = useTranslation()
  if (!run) return <p className="mt-1 text-xs text-muted-foreground">{t('agents.routines.neverRan')}</p>
  return (
    <p className="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground" data-testid="routine-last-run">
      <RunStatus run={run} />
      <span>{when(run.finished_at ?? run.created_at, lang, tz)}</span>
      {run.status === 'reported' && (
        <button type="button" className="underline underline-offset-2 hover:text-foreground" onClick={() => onOpen(run.id)}>
          {run.report_title || t('agents.routines.openReport')}
        </button>
      )}
      {run.status === 'failed' && <FailReason run={run} />}
    </p>
  )
}

function RunHistory({ routineId, lang, tz, onOpen }: { routineId: string; lang: string; tz?: string; onOpen: (id: string) => void }) {
  const { t } = useTranslation()
  const { data } = useQuery({
    queryKey: [ROUTINES_KEY, 'runs', routineId],
    queryFn: () => agents.routines.runs(routineId),
    // A run still going: keep checking until it ends.
    refetchInterval: (q) => (q.state.data?.some((r) => r.status === 'queued' || r.status === 'running') ? 4000 : false),
  })
  if (!data) return null
  if (data.length === 0) return <p className="mt-2 text-xs text-muted-foreground">{t('agents.routines.neverRan')}</p>
  return (
    <ul className="mt-2 space-y-1 border-s-2 border-border ps-3" data-testid="routine-history">
      {data.map((run) => (
        <li key={run.id} className="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
          <RunStatus run={run} />
          <span>{when(run.finished_at ?? run.created_at, lang, tz)}</span>
          {run.status === 'reported' && (
            <button type="button" className="underline underline-offset-2 hover:text-foreground" onClick={() => onOpen(run.id)}>
              {run.report_title || t('agents.routines.openReport')}
            </button>
          )}
          {run.status === 'failed' && <FailReason run={run} />}
        </li>
      ))}
    </ul>
  )
}

function ReportDialog({ runId, lang, tz, onClose, onAsk }: { runId: string; lang: string; tz?: string; onClose: () => void; onAsk: (conversationId: string) => void }) {
  const { t } = useTranslation()
  const { data: run, isLoading, isError } = useQuery({ queryKey: [ROUTINES_KEY, 'run', runId], queryFn: () => agents.routines.run(runId) })
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-2xl" data-testid="routine-report">
        <DialogHeader>
          <DialogTitle>{run?.report_title || t('agents.routines.report')}</DialogTitle>
          <DialogDescription>{run ? when(run.finished_at ?? run.created_at, lang, tz) : ''}</DialogDescription>
        </DialogHeader>
        <div className="max-h-[60vh] overflow-y-auto text-sm">
          {isLoading ? (
            <p className="text-muted-foreground">{t('agents.loading')}</p>
          ) : isError || !run ? (
            <p className="text-muted-foreground">{t('agents.routines.reportMissing')}</p>
          ) : run.report ? (
            <Markdown>{run.report}</Markdown>
          ) : (
            <p className="text-muted-foreground">{t(`agents.routines.status.${run.status}`)}</p>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{t('common.close')}</Button>
          {run?.conversation_id && (
            <Button className="gap-1.5" onClick={() => onAsk(run.conversation_id!)}>
              <MessageSquare className="h-4 w-4" /> {t('agents.routines.ask')}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

const DEFAULTS: Record<RoutineSchedule['frequency'], RoutineSchedule> = {
  hourly: { frequency: 'hourly', every: 6 },
  daily: { frequency: 'daily', time: '08:00' },
  weekly: { frequency: 'weekly', weekdays: [0], time: '08:00' },
  monthly: { frequency: 'monthly', day: 1, time: '09:00' },
  once: { frequency: 'once', at: '' },
}

function RoutineDialog({
  agentId, routine, onClose, onSaved,
}: { agentId: string; routine: AgentRoutine | null; onClose: () => void; onSaved: () => void }) {
  const { t, i18n } = useTranslation()
  const tz = useEffectiveTimezone()
  const [name, setName] = useState(routine?.name ?? '')
  const [instructions, setInstructions] = useState(routine?.instructions ?? '')
  const [schedule, setSchedule] = useState<RoutineSchedule>(routine?.schedule ?? DEFAULTS.daily)
  const [notify, setNotify] = useState<'new' | 'always'>(routine?.notify ?? 'new')
  const save = useMutation({
    mutationFn: () => {
      const payload: RoutinePayload = { name: name.trim(), instructions: instructions.trim(), schedule, notify }
      return routine ? agents.routines.update(routine.id, payload) : agents.routines.create(agentId, payload)
    },
    onSuccess: () => {
      onSaved()
      onClose()
      toast.success(t('agents.routines.saved'))
    },
    onError: (err) => toast.error(extractApiError(err, t('agents.routines.saveFailed'))),
  })
  const complete =
    name.trim() && instructions.trim() &&
    (schedule.frequency !== 'weekly' || schedule.weekdays.length > 0) &&
    (schedule.frequency !== 'once' || schedule.at)

  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{routine ? t('agents.routines.editTitle') : t('agents.routines.addTitle')}</DialogTitle>
          <DialogDescription>{t('agents.routines.formHint')}</DialogDescription>
        </DialogHeader>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); if (complete) save.mutate() }}>
          <div className="space-y-1.5">
            <Label htmlFor="routine-name">{t('agents.routines.fields.name')}</Label>
            <Input id="routine-name" value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="routine-instructions">{t('agents.routines.fields.instructions')}</Label>
            <textarea
              id="routine-instructions" rows={5} maxLength={4000}
              value={instructions} onChange={(e) => setInstructions(e.target.value)}
              placeholder={t('agents.routines.fields.instructionsPlaceholder')}
              className="w-full rounded-md border bg-card px-3 py-2 text-sm"
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label>{t('agents.routines.fields.frequency')}</Label>
              <Select value={schedule.frequency} onValueChange={(v) => setSchedule(DEFAULTS[v as RoutineSchedule['frequency']])}>
                <SelectTrigger aria-label={t('agents.routines.fields.frequency')}><SelectValue /></SelectTrigger>
                <SelectContent>
                  {(Object.keys(DEFAULTS) as RoutineSchedule['frequency'][]).map((f) => (
                    <SelectItem key={f} value={f}>{t(`agents.routines.frequency.${f}`)}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <ScheduleFields schedule={schedule} onChange={setSchedule} />
          </div>
          {schedule.frequency === 'weekly' && (
            <div className="flex flex-wrap gap-1.5" role="group" aria-label={t('agents.routines.fields.weekdays')}>
              {WEEKDAYS.map((d) => {
                const on = schedule.weekdays.includes(d)
                return (
                  <button
                    key={d} type="button" aria-pressed={on}
                    onClick={() => setSchedule({ ...schedule, weekdays: on ? schedule.weekdays.filter((x) => x !== d) : [...schedule.weekdays, d].sort() })}
                    className={cn('rounded-full border px-2.5 py-1 text-xs', on ? 'border-primary bg-primary text-primary-foreground' : 'border-border text-muted-foreground')}
                  >
                    {weekdayName(d, i18n.language)}
                  </button>
                )
              })}
            </div>
          )}
          <div className="space-y-1.5">
            <Label>{t('agents.routines.fields.notify')}</Label>
            <Select value={notify} onValueChange={(v) => setNotify(v as 'new' | 'always')}>
              <SelectTrigger aria-label={t('agents.routines.fields.notify')}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="new">{t('agents.routines.notify.new')}</SelectItem>
                <SelectItem value="always">{t('agents.routines.notify.always')}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <p className="text-[11px] text-muted-foreground">{t('agents.routines.timezoneHint', { tz: tz ?? 'UTC' })}</p>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
            <Button type="submit" disabled={!complete || save.isPending}>{t('agents.routines.save')}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function ScheduleFields({ schedule, onChange }: { schedule: RoutineSchedule; onChange: (s: RoutineSchedule) => void }) {
  const { t } = useTranslation()
  switch (schedule.frequency) {
    case 'hourly':
      return (
        <div className="space-y-1.5">
          <Label htmlFor="routine-every">{t('agents.routines.fields.every')}</Label>
          <Input
            id="routine-every" type="number" min={1} max={24} value={schedule.every}
            onChange={(e) => onChange({ ...schedule, every: Math.min(24, Math.max(1, Number(e.target.value) || 1)) })}
          />
        </div>
      )
    case 'once':
      return (
        <div className="space-y-1.5">
          <Label htmlFor="routine-at">{t('agents.routines.fields.at')}</Label>
          <Input id="routine-at" type="datetime-local" value={schedule.at} onChange={(e) => onChange({ ...schedule, at: e.target.value })} />
        </div>
      )
    case 'monthly':
      return (
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1.5">
            <Label htmlFor="routine-day">{t('agents.routines.fields.day')}</Label>
            <Input
              id="routine-day" type="number" min={1} max={31} value={schedule.day}
              onChange={(e) => onChange({ ...schedule, day: Math.min(31, Math.max(1, Number(e.target.value) || 1)) })}
            />
          </div>
          <TimeField schedule={schedule} onChange={onChange} />
        </div>
      )
    default:
      return <TimeField schedule={schedule} onChange={onChange} />
  }
}

function TimeField({ schedule, onChange }: { schedule: Extract<RoutineSchedule, { time: string }>; onChange: (s: RoutineSchedule) => void }) {
  const { t } = useTranslation()
  return (
    <div className="space-y-1.5">
      <Label htmlFor="routine-time">{t('agents.routines.fields.time')}</Label>
      <Input id="routine-time" type="time" value={schedule.time} onChange={(e) => onChange({ ...schedule, time: e.target.value || schedule.time })} />
    </div>
  )
}
