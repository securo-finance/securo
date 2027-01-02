import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Bell } from 'lucide-react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { PluginAvatar } from '@/components/plugin-avatar'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { useWorkspace } from '@/contexts/workspace-context'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { usePluginIcons } from '@/hooks/use-plugin-icons'
import { notifications as notificationsApi } from '@/lib/api'
import { localized } from '@/lib/localized-text'
import { isKnownKind, NOTIFICATION_ICONS } from '@/lib/notification-text'
import type { NotificationPreference } from '@/types'

/** The only channel there is so far; another one would be a switch beside it. */
const IN_APP = 'in_app'

/** The kinds a plugin declares, under its name (ADR 0098). */
interface PluginGroup {
  id: string
  name: string
  rows: NotificationPreference[]
}

function byPlugin(rows: NotificationPreference[], lang: string): PluginGroup[] {
  const groups = new Map<string, PluginGroup>()
  for (const row of rows) {
    if (!row.plugin_id || !row.kind.startsWith('plugin:')) continue
    const group = groups.get(row.plugin_id) ?? {
      id: row.plugin_id,
      name: localized(row.plugin ?? { en: row.plugin_id }, lang),
      rows: [],
    }
    group.rows.push(row)
    groups.set(row.plugin_id, group)
  }
  return [...groups.values()]
}

function PreferenceRow({
  kind,
  icon,
  label,
  hint,
  checked,
  onChange,
}: {
  kind: string
  icon: ReactNode
  label: string
  hint?: string
  checked: boolean
  onChange: (next: boolean) => void
}) {
  const labelId = `notification-preference-${kind}`
  return (
    <li className="flex items-center gap-3 px-4 py-3">
      <span
        aria-hidden
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-muted text-muted-foreground"
      >
        {icon}
      </span>
      <div className="min-w-0 flex-1">
        <p id={labelId} className="break-words text-sm font-medium">
          {label}
        </p>
        {hint && <p className="break-words text-xs text-muted-foreground">{hint}</p>}
      </div>
      <Switch checked={checked} aria-labelledby={labelId} onCheckedChange={onChange} />
    </li>
  )
}

/** What this person wants to hear of in this workspace, one switch per kind. */
export function NotificationPreferences() {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const queryClient = useQueryClient()
  const { current } = useWorkspace()
  const { pluginsEnabled } = useFeatureFlags()
  const queryKey = ['notification-preferences', current?.id]
  const { data, isError, refetch } = useQuery({
    queryKey,
    queryFn: notificationsApi.preferences,
    enabled: !!current,
  })
  const plugins = byPlugin(data ?? [], lang)
  const pluginIcons = usePluginIcons(pluginsEnabled && plugins.length > 0)
  const put = (change: { kind: NotificationPreference['kind']; channel: string; enabled: boolean; workspaceId?: string }) =>
    queryClient.setQueryData<NotificationPreference[]>(['notification-preferences', change.workspaceId], (rows) =>
      rows?.map((row) =>
        row.kind === change.kind
          ? { ...row, channels: { ...row.channels, [change.channel]: change.enabled } }
          : row,
      ),
    )
  const save = useMutation({
    mutationKey: queryKey,
    // One at a time and in order, so the last click is the last one saved.
    scope: { id: 'notification-preferences' },
    mutationFn: notificationsApi.setPreference,
    // The switch answers at once, and goes back if it could not be saved.
    onMutate: async (change) => {
      await queryClient.cancelQueries({ queryKey })
      put(change)
    },
    onError: (_error, change) => {
      put({ ...change, enabled: !change.enabled })
      toast.error(t('notifications.preferences.saveError'))
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['notifications'] }),
    // After the last of them, what is shown is what was saved.
    onSettled: () => {
      if (queryClient.isMutating({ mutationKey: queryKey }) === 1) return queryClient.invalidateQueries({ queryKey })
    },
  })
  const toggle = (kind: NotificationPreference['kind']) => (next: boolean) =>
    save.mutate({ kind, channel: IN_APP, enabled: next, workspaceId: current?.id })

  if (isError && !data) {
    return (
      <div className="rounded-xl border border-border bg-card px-6 py-14 text-center text-sm text-muted-foreground">
        <p>{t('notifications.preferences.loadError')}</p>
        <Button variant="outline" size="sm" className="mt-3" onClick={() => void refetch()}>
          {t('common.retry')}
        </Button>
      </div>
    )
  }
  if (!data) return <Skeleton className="h-64 w-full rounded-xl" />

  return (
    <div className="space-y-3">
      <p className="px-1 text-sm text-muted-foreground">{t('notifications.preferences.hint')}</p>
      <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
        {data.flatMap(({ kind, channels }) => {
          if (!isKnownKind(kind)) return []
          const Icon = NOTIFICATION_ICONS[kind]
          return [
            <PreferenceRow
              key={kind}
              kind={kind}
              icon={<Icon size={16} />}
              label={t(`notifications.kind.${kind}.label`)}
              hint={t(`notifications.kind.${kind}.hint`)}
              checked={channels[IN_APP]}
              onChange={toggle(kind)}
            />,
          ]
        })}
      </ul>
      {plugins.map((plugin) => (
        <section key={plugin.id} className="space-y-2 pt-3" aria-labelledby={`notification-plugin-${plugin.id}`}>
          <h3 id={`notification-plugin-${plugin.id}`} className="flex items-center gap-2 px-1 text-sm font-semibold">
            <PluginAvatar
              seed={plugin.id}
              label={plugin.name}
              src={pluginIcons.get(plugin.id)}
              className="h-6 w-6 rounded-md text-[10px]"
            />
            <span className="min-w-0 break-words">{plugin.name}</span>
          </h3>
          <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
            {plugin.rows.map((row) => (
              <PreferenceRow
                key={row.kind}
                kind={row.kind}
                icon={<Bell size={16} />}
                label={localized(row.name ?? { en: row.kind }, lang)}
                hint={row.description ? localized(row.description, lang) : undefined}
                checked={row.channels[IN_APP]}
                onChange={toggle(row.kind)}
              />
            ))}
          </ul>
        </section>
      ))}
    </div>
  )
}
