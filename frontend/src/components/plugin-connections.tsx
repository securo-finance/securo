import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import axios from 'axios'
import { Copy, FileUp, KeyRound, LogIn, Play, Plus, RefreshCw, Trash2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { invalidateSyncedRecords } from '@/lib/invalidate-queries'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Hint } from '@/components/ui/tooltip'
import { useWorkspace } from '@/contexts/workspace-context'
import { useQuotaNotice } from '@/hooks/use-quota'
import { plugins as pluginsApi } from '@/lib/api'
import { translateApiMessage } from '@/lib/api-error-translations'
import { localized } from '@/lib/localized-text'
import { connectionPause, PAUSE_MESSAGE_KEY, pauseFromError } from '@/lib/plugin-connectors'
import { intervalLabel, relativeDate } from '@/lib/plugin-format'
import { cn } from '@/lib/utils'
import type { InstalledPlugin, PluginConnection, PluginField, PluginFileValue, PluginIntegration } from '@/types'

const STATUS_STYLE: Record<PluginConnection['status'], string> = {
  active: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300',
  pending: 'bg-muted text-muted-foreground',
  error: 'bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-300',
  needs_auth: 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300',
}

function errorMessage(err: unknown, fallback: string): string {
  if (axios.isAxiosError(err) && typeof err.response?.data?.detail === 'string') return translateApiMessage(err.response.data.detail)
  return fallback
}

/** A file's content in base64, as the API takes it. */
function readFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result).split(',', 2)[1] ?? '')
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(file)
  })
}

/** "None" in an optional choice. An option's value starts with a letter or a digit, so none can be this. */
const NO_CHOICE = '__none__'

const offers = (field: PluginField, value: unknown) => (field.options ?? []).some((option) => option.value === value)

/** The choices a connection holds that the installed version no longer offers: the plugin won't run until they are made again. */
function goneChoices(integration: PluginIntegration | undefined, connection: PluginConnection | null | undefined): PluginField[] {
  return (integration?.fields ?? []).filter((field) => {
    if (field.type !== 'choice' || !connection) return false
    const stored = connection.config?.[field.key]
    // A secret text field that became a choice left its value where a choice is never read.
    return stored === undefined ? connection.secret_fields.includes(field.key) : !offers(field, stored)
  })
}

/** The connections a workspace made through one installed plugin with code. */
export function PluginConnections({ plugin }: { plugin: InstalledPlugin }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const { canWrite } = useWorkspace()
  const queryClient = useQueryClient()
  const [adding, setAdding] = useState(false)
  const [editing, setEditing] = useState<PluginConnection | null>(null)
  const [removing, setRemoving] = useState<PluginConnection | null>(null)

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['plugin-connections'],
    queryFn: pluginsApi.connections,
    // A new connection syncs in the background: follow it until it settles.
    refetchInterval: (query) => (query.state.data?.some((c) => c.status === 'pending') ? 3000 : false),
  })
  const connections = (data ?? []).filter((c) => c.plugin_id === plugin.plugin_id)
  const integrations = new Map(plugin.integrations.map((i) => [i.key, i]))

  const refresh = () => queryClient.invalidateQueries({ queryKey: ['plugin-connections'] })
  const failed = (err: unknown, fallback: string) => {
    const pause = pauseFromError(err)
    if (!pause) return toast.error(errorMessage(err, fallback))
    void queryClient.invalidateQueries({ queryKey: ['plugins', 'installed'] })
    return toast.warning(t(PAUSE_MESSAGE_KEY[pause]))
  }

  const syncMutation = useMutation({
    mutationFn: pluginsApi.sync,
    onSuccess: (connection) => {
      void refresh()
      // Sync now answers once the sync settled: what it brought in shows right away.
      if (integrations.get(connection.integration)?.provides?.length) invalidateSyncedRecords(queryClient)
      if (connection.status === 'active') toast.success(t('plugins.connections.synced', { name: connection.name }))
      else toast.error(connection.last_error || t('plugins.connections.syncFailed'))
    },
    onError: (err) => failed(err, t('plugins.connections.syncFailed')),
  })

  const routineMutation = useMutation({
    mutationFn: pluginsApi.runRoutine,
    onSuccess: (connection, { routine }) => {
      void refresh()
      const ran = connection.routines?.find((r) => r.key === routine)
      if (ran && !ran.last_error) toast.success(t('plugins.connections.routineRan', { name: routineName(connection.integration, routine) }))
      else toast.error(ran?.last_error || t('plugins.connections.routineFailed'))
    },
    onError: (err) => failed(err, t('plugins.connections.routineFailed')),
  })

  const routineName = (integrationKey: string, key: string) => {
    const routine = integrations.get(integrationKey)?.routines?.find((r) => r.key === key)
    return routine ? localized(routine.name, lang) : key
  }

  const authorizeMutation = useMutation({
    mutationFn: pluginsApi.authorize,
    onSuccess: ({ authorize_url }) => window.location.assign(authorize_url),
    onError: (err) => toast.error(errorMessage(err, t('common.error'))),
  })

  return (
    <section className="space-y-4">
      <div className="flex items-start justify-between gap-4">
        <div className="space-y-1">
          <h2 className="text-sm font-semibold">{t('plugins.connections.title')}</h2>
          <p className="max-w-[65ch] text-sm text-muted-foreground">{t('plugins.connections.hint')}</p>
        </div>
        {canWrite && plugin.enabled !== false && plugin.integrations.length > 0 && (
          <Button size="sm" onClick={() => setAdding(true)}>
            <Plus size={14} className="me-1" />
            {t('plugins.connections.add')}
          </Button>
        )}
      </div>

      {isLoading ? (
        <Skeleton className="h-16 w-full rounded-xl" />
      ) : isError ? (
        <div className="flex items-center justify-between gap-3 rounded-xl border px-4 py-3 text-sm">
          <span className="text-muted-foreground">{t('plugins.connections.loadFailed')}</span>
          <Button variant="outline" size="sm" onClick={() => void refetch()}>
            <RefreshCw size={14} className="me-1" />
            {t('common.retry')}
          </Button>
        </div>
      ) : connections.length === 0 ? (
        <p className="rounded-xl border border-dashed px-6 py-8 text-center text-sm text-muted-foreground">
          {t('plugins.connections.none')}
        </p>
      ) : (
        <ul className="divide-y rounded-xl border bg-card">
          {connections.map((connection) => {
            const integration = integrations.get(connection.integration)
            // An integration with routines and no schedule of its own only runs its routines.
            const syncs =
              !integration || integration.sync_minutes !== null || !!integration.provides?.length || !integration.routines?.length
            // Sign-in integrations sign in again; for keys, "needs auth" means the key was refused.
            const signIn = connection.status === 'needs_auth' && integration?.auth === 'oauth'
            const statusKey =
              connection.status === 'needs_auth' && integration?.auth !== 'oauth' ? 'keysRefused' : connection.status
            // Nothing runs it for now, on purpose: no state to show, nothing to fix.
            const pause = connectionPause(plugin, connection.integration)
            const gone = pause ? [] : goneChoices(integration, connection)
            // Signing in again is how a sign-in integration is fixed, but not how a choice is changed.
            const editable = integration?.auth !== 'oauth' || integration.fields.some((f) => f.type === 'choice')
            // A routine only the other copy has waits for it: nothing to show or run here.
            const routines = connection.routines?.filter((r) => integration?.routines?.some((known) => known.key === r.key)) ?? []
            const busy =
              (syncMutation.isPending && syncMutation.variables === connection.id) ||
              (authorizeMutation.isPending && authorizeMutation.variables === connection.id)
            return (
              <li key={connection.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <p className="truncate text-sm font-medium">{connection.name}</p>
                    <span className={cn('rounded-full px-2 py-0.5 text-[11px] font-medium', pause ? STATUS_STYLE.pending : STATUS_STYLE[connection.status])}>
                      {pause ? t('plugins.local.paused') : t(`plugins.connections.status.${statusKey}`)}
                    </span>
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {localized(integration?.name ?? connection.integration_name ?? { en: connection.integration }, lang)}
                    {syncs && (
                      <>
                        {' · '}
                        {connection.last_sync_at
                          ? t('plugins.connections.lastSync', { when: relativeDate(connection.last_sync_at, lang) })
                          : t('plugins.connections.neverSynced')}
                      </>
                    )}
                  </p>
                  {pause ? (
                    <p className="text-xs text-muted-foreground">
                      {t(PAUSE_MESSAGE_KEY[pause])}
                    </p>
                  ) : gone.length > 0 ? (
                    gone.map((field) => (
                      <p key={field.key} className="text-xs text-rose-700 dark:text-rose-300">
                        {t('plugins.connections.choiceGone', { field: localized(field.label, lang) })}
                      </p>
                    ))
                  ) : connection.last_error && connection.status !== 'active' ? (
                    <p className="text-xs text-rose-700 dark:text-rose-300">{connection.last_error}</p>
                  ) : null}
                  {routines.length > 0 && (
                    <ul className="mt-2 space-y-1.5 border-s ps-3" aria-label={t('plugins.connections.routines')}>
                      {routines.map((routine) => {
                        const running =
                          routineMutation.isPending &&
                          routineMutation.variables?.connectionId === connection.id &&
                          routineMutation.variables?.routine === routine.key
                        return (
                          <li key={routine.key} className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs">
                            <span className="font-medium text-foreground">{routineName(connection.integration, routine.key)}</span>
                            <span className="text-muted-foreground">
                              {t('plugins.connections.routineEvery', { interval: intervalLabel(routine.every_minutes, lang) })}
                              {' · '}
                              {routine.last_run_at
                                ? t('plugins.connections.routineLastRun', { when: relativeDate(routine.last_run_at, lang) })
                                : t('plugins.connections.routineNeverRan')}
                            </span>
                            {canWrite && !pause && connection.status !== 'needs_auth' && (
                              <Button
                                size="sm"
                                variant="ghost"
                                className="h-6 px-1.5 text-xs"
                                disabled={running}
                                aria-label={t('plugins.connections.runRoutineAria', { name: routineName(connection.integration, routine.key) })}
                                onClick={() => routineMutation.mutate({ connectionId: connection.id, routine: routine.key })}
                              >
                                <Play size={12} className={cn('me-1', running && 'animate-pulse')} />
                                {t('plugins.connections.runRoutine')}
                              </Button>
                            )}
                            {routine.last_error && !pause && (
                              <span className="basis-full text-rose-700 dark:text-rose-300">{routine.last_error}</span>
                            )}
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </div>
                {canWrite && (
                  <div className="flex items-center gap-1">
                    {pause ? null : signIn ? (
                      <Button size="sm" variant="outline" disabled={busy} onClick={() => authorizeMutation.mutate(connection.id)}>
                        <LogIn size={14} className="me-1" />
                        {t('plugins.connections.signIn')}
                      </Button>
                    ) : syncs ? (
                      <Button size="sm" variant="outline" disabled={busy} onClick={() => syncMutation.mutate(connection.id)}>
                        <RefreshCw size={14} className={cn('me-1', busy && 'animate-spin')} />
                        {t('plugins.connections.syncNow')}
                      </Button>
                    ) : null}
                    {editable && !pause && (
                      // The same form that connected it: new keys, another choice, or a new name.
                      <Button size="sm" variant="outline" onClick={() => setEditing(connection)}>
                        <KeyRound size={14} className="me-1" />
                        {connection.status === 'needs_auth' && !signIn
                          ? t('plugins.connections.updateKeys')
                          : t('plugins.connections.edit')}
                      </Button>
                    )}
                    <Hint label={t('plugins.connections.remove')}>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-8 w-8 p-0 text-muted-foreground hover:text-destructive"
                        aria-label={t('plugins.connections.removeAria', { name: connection.name })}
                        onClick={() => setRemoving(connection)}
                      >
                        <Trash2 size={14} />
                      </Button>
                    </Hint>
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      )}

      {adding && (
        <PluginConnectionDialog plugin={plugin} onClose={() => setAdding(false)} onDone={() => void refresh()} />
      )}
      {editing && (
        <PluginConnectionDialog
          plugin={plugin}
          connection={editing}
          onClose={() => setEditing(null)}
          onDone={() => void refresh()}
        />
      )}
      {removing && (
        <RemoveConnectionDialog
          connection={removing}
          syncsAsBank={Boolean(removing.syncs_as_bank)}
          onClose={() => setRemoving(null)}
          onDone={() => void refresh()}
        />
      )}
    </section>
  )
}

/**
 * The form of a plugin's integration: a new connection, or (with `connection`)
 * new values for one, to reconnect after a password change. `integration`
 * preselects one, as when it's picked from Connect Bank.
 */
export function PluginConnectionDialog({
  plugin,
  integration: preselected,
  connection,
  onClose,
  onDone,
}: {
  plugin: InstalledPlugin
  integration?: string
  connection?: PluginConnection | null
  onClose: () => void
  /** Called with the saved connection, whose first sync may already be running. */
  onDone: (connection: PluginConnection) => void
}) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const quotaNotice = useQuotaNotice()
  const queryClient = useQueryClient()
  const [key, setKey] = useState(connection?.integration ?? preselected ?? plugin.integrations[0]?.key ?? '')
  const [name, setName] = useState(connection?.name ?? '')
  const [values, setValues] = useState<Record<string, string | PluginFileValue>>({})
  const integration: PluginIntegration | undefined = plugin.integrations.find((i) => i.key === key)
  const redirectUri = plugin.redirect_uri ?? `${window.location.origin}/plugins/oauth/callback`
  const choosing = !connection && !preselected && plugin.integrations.length > 1
  // Reconnecting: a field already set can stay blank, it keeps its value.
  const isSet = (field: string) =>
    !!connection && (field in (connection.config ?? {}) || connection.secret_fields.includes(field))

  const gone = goneChoices(integration, connection)
  /** What a choice shows: '' for none, undefined while the person still has to choose. */
  const choiceOf = (field: PluginField): string | undefined => {
    const picked = values[field.key]
    if (typeof picked === 'string') return picked
    if (gone.includes(field)) return undefined
    const stored = connection?.config?.[field.key]
    if (typeof stored === 'string') return stored
    // Left empty when it was connected: the default is only for a form that was never filled in.
    if (connection && !field.required) return ''
    return field.default ?? (field.required ? undefined : '')
  }
  // Choices go as shown, defaults and "None" included; other fields only when filled in.
  const sent = () => ({
    ...values,
    ...Object.fromEntries((integration?.fields ?? []).filter((f) => f.type === 'choice').map((f) => [f.key, choiceOf(f) ?? ''])),
  })

  const filled = (field: PluginField) => {
    const value = values[field.key]
    return typeof value === 'string' ? value.trim() !== '' : value !== undefined
  }
  // Another name or choice doesn't end a sign-in that works; new keys, or a connection that failed, sign in again.
  const signsIn =
    integration?.auth === 'oauth' &&
    (!connection ||
      connection.status === 'needs_auth' ||
      (connection.status === 'error' && gone.length === 0) ||
      integration.fields.some((f) => f.type !== 'choice' && filled(f)))

  const mutation = useMutation({
    mutationFn: async (): Promise<{ connection: PluginConnection; authorize_url: string | null }> => {
      if (!connection) {
        return pluginsApi.connect({ plugin_id: plugin.plugin_id, integration: key, name, values: sent() })
      }
      const updated = await pluginsApi.updateValues(connection.id, { name, values: sent() })
      if (!signsIn) return { connection: updated, authorize_url: null }
      // Saved already: the list shows it even if the sign-in link fails.
      void queryClient.invalidateQueries({ queryKey: ['plugin-connections'] })
      const { authorize_url } = await pluginsApi.authorize(connection.id)
      return { connection: updated, authorize_url }
    },
    onSuccess: ({ connection: saved, authorize_url }) => {
      onDone(saved)
      if (authorize_url) {
        window.location.assign(authorize_url)
        return
      }
      toast.success(t(connection ? 'plugins.connections.updated' : 'plugins.connections.added', { name: saved.name }))
      onClose()
    },
    onError: (err) => {
      if (quotaNotice.handle(err)) return
      const pause = pauseFromError(err)
      toast.error(pause ? t(PAUSE_MESSAGE_KEY[pause]) : errorMessage(err, t('common.error')))
    },
  })

  const missing =
    integration?.fields.some((f) => {
      if (f.type !== 'choice') return f.required && !filled(f) && !isSet(f.key)
      const choice = choiceOf(f)
      return choice === undefined || (f.required && choice === '')
    }) ?? true

  const pickFile = async (field: PluginField, file: File | undefined) => {
    // A new pick replaces the last one at once: a refused file never leaves the previous one to be sent.
    setValues((current) => {
      const next = { ...current }
      delete next[field.key]
      return next
    })
    if (!file) return
    const accept = field.accept ?? []
    const maxKb = field.max_kb ?? 512
    if (accept.length > 0 && !accept.some((ext) => file.name.toLowerCase().endsWith(ext))) {
      toast.error(t('plugins.connections.fileWrongType', { name: file.name, types: accept.join(', ') }))
      return
    }
    if (file.size > maxKb * 1024) {
      toast.error(t('plugins.connections.fileTooBig', { name: file.name, size: maxKb }))
      return
    }
    try {
      const content = await readFile(file)
      setValues((current) => ({ ...current, [field.key]: { name: file.name, content } }))
    } catch {
      toast.error(t('plugins.connections.fileReadFailed', { name: file.name }))
    }
  }

  const currentFile = (field: PluginField): string | null => {
    if (!isSet(field.key)) return null
    const stored = connection?.config?.[field.key]
    if (stored && typeof stored === 'object') return t('plugins.connections.currentFile', { name: stored.name })
    return t('plugins.connections.fileSaved')
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !mutation.isPending) onClose() }}>
      {/* The form grows with the plugin (several integrations to choose from, any number of fields),
          so the dialog scrolls instead of running past the screen. It scrolls whole: on a phone held
          sideways a pinned title and buttons would leave the fields no room. */}
      <DialogContent className="max-h-[calc(100dvh-2rem)] grid-cols-[minmax(0,1fr)] overflow-y-auto overscroll-contain sm:max-w-md">
        <DialogHeader>
          <DialogTitle>
            {connection
              ? t('plugins.connections.editTitle', { name: connection.name })
              : t('plugins.connections.addTitle', { name: localized(plugin.name, lang) })}
          </DialogTitle>
          <DialogDescription>
            {connection ? t('plugins.connections.editHint') : t('plugins.connections.addHint')}
          </DialogDescription>
        </DialogHeader>

        <form
          id="plugin-connection-form"
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault()
            if (!missing) mutation.mutate()
          }}
        >
          {choosing && (
            <div className="space-y-2">
              <Label>{t('plugins.connections.integration')}</Label>
              <div className="grid gap-2">
                {plugin.integrations.map((option) => (
                  <button
                    key={option.key}
                    type="button"
                    onClick={() => { setKey(option.key); setValues({}) }}
                    className={cn(
                      'rounded-lg border px-3 py-2 text-start text-sm transition-colors',
                      option.key === key ? 'border-primary bg-primary/5' : 'hover:bg-muted/50',
                    )}
                  >
                    <span className="font-medium">{localized(option.name, lang)}</span>
                    {option.description && (
                      <span className="block text-xs text-muted-foreground">{localized(option.description, lang)}</span>
                    )}
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="space-y-2">
            <Label htmlFor="plugin-connection-name">{t('plugins.connections.name')}</Label>
            <Input
              id="plugin-connection-name"
              value={name}
              maxLength={100}
              placeholder={integration ? localized(integration.name, lang) : ''}
              onChange={(event) => setName(event.target.value)}
            />
          </div>

          {integration?.fields.map((field) => (
            <div key={field.key} className="space-y-2">
              <Label htmlFor={`plugin-field-${field.key}`}>
                {localized(field.label, lang)}
                {!field.required && <span className="ms-1 font-normal text-muted-foreground">({t('plugins.connections.optional')})</span>}
              </Label>
              {field.type === 'file' ? (
                <>
                  <Input
                    id={`plugin-field-${field.key}`}
                    type="file"
                    accept={field.accept?.length ? field.accept.join(',') : undefined}
                    className="cursor-pointer file:me-3 file:cursor-pointer"
                    onChange={(event) => void pickFile(field, event.target.files?.[0])}
                  />
                  <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <FileUp size={12} className="shrink-0" />
                    {field.accept?.length
                      ? t('plugins.connections.fileAccepts', { types: field.accept.join(', '), size: field.max_kb ?? 512 })
                      : t('plugins.connections.fileAny', { size: field.max_kb ?? 512 })}
                    {currentFile(field) && <span>{' · '}{currentFile(field)}</span>}
                  </p>
                </>
              ) : field.type === 'choice' ? (
                <>
                  <Select
                    value={choiceOf(field) === '' ? NO_CHOICE : choiceOf(field) ?? ''}
                    onValueChange={(value) =>
                      setValues((current) => ({ ...current, [field.key]: value === NO_CHOICE ? '' : value }))
                    }
                  >
                    <SelectTrigger
                      id={`plugin-field-${field.key}`}
                      className="w-full min-w-0"
                      aria-describedby={gone.includes(field) ? `plugin-field-${field.key}-gone` : undefined}
                    >
                      <SelectValue placeholder={t('plugins.connections.choicePlaceholder')} />
                    </SelectTrigger>
                    <SelectContent>
                      {!field.required && <SelectItem value={NO_CHOICE}>{t('plugins.connections.choiceNone')}</SelectItem>}
                      {field.options?.map((option) => (
                        <SelectItem key={option.value} value={option.value}>
                          {localized(option.label, lang)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {gone.includes(field) && (
                    // Stays once a new option is picked, so the form doesn't jump.
                    <p id={`plugin-field-${field.key}-gone`} className="text-xs text-rose-700 dark:text-rose-300">
                      {t('plugins.connections.choiceGone', { field: localized(field.label, lang) })}
                    </p>
                  )}
                </>
              ) : (
                <Input
                  id={`plugin-field-${field.key}`}
                  type={field.secret ? 'password' : 'text'}
                  autoComplete="off"
                  placeholder={
                    isSet(field.key)
                      ? field.secret ? '••••••••' : String(connection?.config?.[field.key] ?? '')
                      : undefined
                  }
                  value={(values[field.key] as string | undefined) ?? ''}
                  onChange={(event) => setValues((current) => ({ ...current, [field.key]: event.target.value }))}
                />
              )}
            </div>
          ))}

          {integration?.fields.some((f) => f.secret) && (
            <p className="text-xs text-muted-foreground">
              {connection ? t('plugins.connections.keepBlank') : t('plugins.connections.secretNote')}
            </p>
          )}

          {signsIn && (
            <div className="space-y-1.5 rounded-lg border bg-muted/40 px-3 py-2.5 text-xs text-muted-foreground">
              <p>{t('plugins.connections.redirectHint')}</p>
              <div className="flex items-center gap-2">
                <code className="min-w-0 flex-1 select-all break-all font-mono text-foreground">{redirectUri}</code>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  className="h-7 w-7 p-0"
                  aria-label={t('plugins.connections.copy')}
                  onClick={async () => {
                    try {
                      if (!navigator.clipboard) throw new Error('no clipboard')
                      await navigator.clipboard.writeText(redirectUri)
                      toast.success(t('plugins.connections.copied'))
                    } catch {
                      // Some browsers refuse (no HTTPS, no permission): the address stays selectable.
                      toast.error(t('plugins.connections.copyFailed'))
                    }
                  }}
                >
                  <Copy size={13} />
                </Button>
              </div>
            </div>
          )}
        </form>

        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={mutation.isPending}>
            {t('common.cancel')}
          </Button>
          <Button type="submit" form="plugin-connection-form" disabled={mutation.isPending || missing || !integration}>
            {signsIn
              ? t('plugins.connections.continueSignIn')
              : connection ? t('common.save') : t('plugins.connections.connect')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function RemoveConnectionDialog({
  connection,
  syncsAsBank,
  onClose,
  onDone,
}: {
  connection: PluginConnection
  /** It syncs as a connected bank: removing it disconnects that bank and keeps its accounts as manual ones. */
  syncsAsBank: boolean
  onClose: () => void
  onDone: () => void
}) {
  const { t } = useTranslation()
  const mutation = useMutation({
    mutationFn: () => pluginsApi.disconnect(connection.id),
    onSuccess: () => {
      onDone()
      toast.success(t('plugins.connections.removed', { name: connection.name }))
      onClose()
    },
    onError: (err) => toast.error(errorMessage(err, t('common.error'))),
  })
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !mutation.isPending) onClose() }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('plugins.connections.removeTitle', { name: connection.name })}</DialogTitle>
          <DialogDescription>
            {t(syncsAsBank ? 'plugins.connections.removeBankHint' : 'plugins.connections.removeHint', { name: connection.name })}
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={mutation.isPending}>
            {t('common.cancel')}
          </Button>
          <Button variant="destructive" onClick={() => mutation.mutate()} disabled={mutation.isPending}>
            <Trash2 size={14} className="me-1" />
            {t('plugins.connections.remove')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
