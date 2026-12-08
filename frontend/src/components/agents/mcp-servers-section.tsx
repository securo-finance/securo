import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { useLocation, useNavigate } from 'react-router-dom'
import { AlertCircle, CheckCircle2, Puzzle, Plus, RefreshCw, Server, Settings2, Trash2, Wrench } from 'lucide-react'
import { toast } from 'sonner'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { useWorkspace } from '@/contexts/workspace-context'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { usePluginIcons } from '@/hooks/use-plugin-icons'
import { PluginAvatar } from '@/components/plugin-avatar'
import { agents } from '@/lib/api'
import type { McpServer } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'

const MCP_SERVERS_KEY = ['agent-mcp-servers'] as const

/**
 * The MCP servers this workspace's agents can use (ADR 0069): Securo's own,
 * any the instance sets, and the workspace's, added by hand or brought by a
 * plugin. Each agent then picks which of their tools it may call.
 */
export function McpServersSection() {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const navigate = useNavigate()
  // The servers get what the agents send them: only the owner changes them.
  const { canManage } = useWorkspace()
  // Plugins are optional: with them off, nothing here points at them.
  const { pluginsEnabled } = useFeatureFlags()
  const { data: servers, isLoading } = useQuery({ queryKey: MCP_SERVERS_KEY, queryFn: () => agents.mcpServers.list() })
  // A plugin's server shows its plugin's icon, as the catalog lists it and
  // Securo serves it; read only when such a server is on screen.
  const pluginIcons = usePluginIcons(pluginsEnabled && (servers ?? []).some((s) => s.source === 'plugin'))
  const [adding, setAdding] = useState(false)
  const [editing, setEditing] = useState<McpServer | null>(null)
  const [removing, setRemoving] = useState<McpServer | null>(null)
  const [found, setFound] = useState<Record<string, { name: string; description: string }[]>>({})

  // Linked from an agent's Tools tab: scroll here once the list is in.
  const { hash } = useLocation()
  useEffect(() => {
    if (hash === '#mcp-servers' && servers) document.getElementById('mcp-servers')?.scrollIntoView({ block: 'start' })
  }, [hash, servers])

  const refresh = () => qc.invalidateQueries({ queryKey: MCP_SERVERS_KEY })
  const failed = (fallback: string) => (err: unknown) => toast.error(extractApiError(err, fallback))

  const toggle = useMutation({
    mutationFn: (s: McpServer) => agents.mcpServers.update(s.id!, { enabled: !s.enabled }),
    onSuccess: refresh,
    onError: failed(t('agents.mcpServers.saveFailed')),
  })
  const check = useMutation({
    mutationFn: (s: McpServer) => agents.mcpServers.check(s.id!),
    onSuccess: (result) => {
      setFound((f) => ({ ...f, [result.server.name]: result.tools }))
      refresh()
    },
    onError: failed(t('agents.mcpServers.checkFailed')),
  })
  const remove = useMutation({
    mutationFn: (s: McpServer) => agents.mcpServers.remove(s.id!),
    onSuccess: () => {
      setRemoving(null)
      refresh()
      toast.success(t('agents.mcpServers.removed'))
    },
    onError: failed(t('agents.mcpServers.saveFailed')),
  })

  return (
    <section id="mcp-servers" className="mt-8 scroll-mt-20" data-testid="mcp-servers">
      <div className="mb-3 flex flex-wrap items-end justify-between gap-3">
        <div className="max-w-2xl">
          <h2 className="text-base font-semibold">{t('agents.mcpServers.title')}</h2>
          <p className="mt-0.5 text-sm text-muted-foreground">{t('agents.mcpServers.subtitle')}</p>
        </div>
        {canManage && (
          <div className="flex gap-2">
            {pluginsEnabled && (
              <Button size="sm" variant="outline" className="h-8 gap-1.5" onClick={() => navigate('/plugins')}>
                <Puzzle size={13} /> {t('agents.mcpServers.browsePlugins')}
              </Button>
            )}
            <Button size="sm" className="h-8 gap-1.5" onClick={() => setAdding(true)}>
              <Plus size={13} /> {t('agents.mcpServers.add')}
            </Button>
          </div>
        )}
      </div>

      <div className="overflow-hidden rounded-xl border border-border bg-card shadow-sm">
        {isLoading ? (
          <div className="p-6 text-sm text-muted-foreground">{t('agents.loading')}</div>
        ) : (
          <ul className="divide-y divide-border">
            {(servers ?? []).map((s) => (
              <li key={s.name} className="px-4 py-3" data-testid={`mcp-server-${s.name}`}>
                <div className="flex flex-wrap items-start gap-3">
                  {s.source === 'plugin' && s.plugin_id ? (
                    <PluginAvatar
                      seed={s.plugin_id}
                      label={s.label}
                      src={pluginIcons.get(s.plugin_id)}
                      className="h-9 w-9 text-xs"
                    />
                  ) : (
                    <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-muted">
                      <Server className="h-4 w-4 text-muted-foreground" />
                    </div>
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium" id={`mcp-server-label-${s.name}`}>{s.label}</span>
                      <Badge variant="outline" className="text-[10px] uppercase tracking-wide">{t(`agents.mcpServers.source.${s.source}`)}</Badge>
                      <Status server={s} />
                    </div>
                    <p className="mt-0.5 truncate text-xs text-muted-foreground">
                      {s.source === 'builtin' ? t('agents.mcpServers.builtinHint') : s.description || s.address}
                      {s.source !== 'builtin' && (
                        <span className="ms-1 font-mono text-[11px] text-muted-foreground/80">· {s.name}</span>
                      )}
                    </p>
                    {found[s.name] && <ToolList tools={found[s.name]} />}
                  </div>
                  {canManage && s.id && (
                    <div className="flex items-center gap-1.5">
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-8 gap-1.5 text-xs"
                        disabled={check.isPending && check.variables?.id === s.id}
                        onClick={() => check.mutate(s)}
                      >
                        <RefreshCw className={check.isPending && check.variables?.id === s.id ? 'h-3.5 w-3.5 animate-spin' : 'h-3.5 w-3.5'} />
                        {t('agents.mcpServers.check')}
                      </Button>
                      {/* A plugin server with nothing to fill in has nothing to edit. */}
                      {(s.source === 'manual' || s.fields.length > 0) && (
                        <Button size="sm" variant="ghost" className="h-8 gap-1.5 text-xs" onClick={() => setEditing(s)}>
                          <Settings2 className="h-3.5 w-3.5" />
                          {s.source === 'plugin' && !s.ready ? t('agents.mcpServers.setUp') : t('agents.mcpServers.edit')}
                        </Button>
                      )}
                      {s.source === 'manual' && (
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-8 w-8 p-0 text-muted-foreground hover:text-destructive"
                          aria-label={t('agents.mcpServers.remove')}
                          onClick={() => setRemoving(s)}
                        >
                          <Trash2 className="h-4 w-4" />
                        </Button>
                      )}
                      <Switch
                        checked={s.enabled}
                        onCheckedChange={() => toggle.mutate(s)}
                        // The Switch passes aria-labelledby through (not aria-label): named by the server's label.
                        aria-labelledby={`mcp-server-label-${s.name}`}
                      />
                    </div>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>

      <ManualServerDialog open={adding} onOpenChange={setAdding} onSaved={refresh} />
      {editing?.source === 'manual' && (
        <ManualServerDialog open server={editing} onOpenChange={(o) => !o && setEditing(null)} onSaved={refresh} />
      )}
      {editing?.source === 'plugin' && (
        <PluginServerDialog server={editing} onClose={() => setEditing(null)} onSaved={refresh} />
      )}
      <Dialog open={!!removing} onOpenChange={(o) => !o && setRemoving(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>{t('agents.mcpServers.removeTitle', { name: removing?.label })}</DialogTitle>
            <DialogDescription>{t('agents.mcpServers.removeHint')}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setRemoving(null)}>{t('common.cancel')}</Button>
            <Button variant="destructive" disabled={remove.isPending} onClick={() => removing && remove.mutate(removing)}>
              {t('agents.mcpServers.remove')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  )
}

function Status({ server }: { server: McpServer }) {
  const { t } = useTranslation()
  if (server.source === 'builtin' || server.source === 'instance') return null
  if (!server.enabled) return <span className="text-xs text-muted-foreground">{t('agents.mcpServers.status.off')}</span>
  if (!server.ready) {
    return <span className="text-xs text-amber-600 dark:text-amber-400">{t('agents.mcpServers.status.needsSetup')}</span>
  }
  if (server.last_error) {
    return (
      <span className="inline-flex items-center gap-1 text-xs text-destructive" title={server.last_error}>
        <AlertCircle className="h-3.5 w-3.5" /> {server.last_error}
      </span>
    )
  }
  if (server.tool_count !== null) {
    return (
      <span className="inline-flex items-center gap-1 text-xs text-emerald-600 dark:text-emerald-400">
        <CheckCircle2 className="h-3.5 w-3.5" /> {t('agents.mcpServers.status.tools', { count: server.tool_count })}
      </span>
    )
  }
  return <span className="text-xs text-muted-foreground">{t('agents.mcpServers.status.unchecked')}</span>
}

function ToolList({ tools }: { tools: { name: string; description: string }[] }) {
  const { t } = useTranslation()
  if (tools.length === 0) return <p className="mt-2 text-xs text-muted-foreground">{t('agents.mcpServers.noTools')}</p>
  return (
    <ul className="mt-2 flex flex-wrap gap-1.5" data-testid="mcp-server-tools">
      {tools.map((tool) => (
        <li
          key={tool.name}
          title={tool.description}
          className="inline-flex items-center gap-1 rounded-md bg-muted px-2 py-0.5 font-mono text-[11px] text-muted-foreground"
        >
          <Wrench className="h-3 w-3" /> {tool.name}
        </li>
      ))}
    </ul>
  )
}

function ManualServerDialog({
  open,
  server,
  onOpenChange,
  onSaved,
}: {
  open: boolean
  server?: McpServer
  onOpenChange: (open: boolean) => void
  onSaved: () => void
}) {
  const { t } = useTranslation()
  const [label, setLabel] = useState(server?.label ?? '')
  const [url, setUrl] = useState('')
  const [headerName, setHeaderName] = useState(server?.header_name ?? '')
  const [headerValue, setHeaderValue] = useState('')
  const editing = !!server
  const save = useMutation({
    mutationFn: async () => {
      if (!server) {
        return agents.mcpServers.create({
          label: label.trim(),
          url: url.trim(),
          header_name: headerName.trim() || undefined,
          header_value: headerValue || undefined,
        })
      }
      return agents.mcpServers.update(server.id!, {
        label: label.trim(),
        ...(url.trim() ? { url: url.trim() } : {}),
        ...(headerName.trim()
          ? { header_name: headerName.trim(), header_value: headerValue }
          : server.header_name
            ? { clear_header: true }
            : {}),
      })
    },
    onSuccess: () => {
      onSaved()
      onOpenChange(false)
      toast.success(t('agents.mcpServers.saved'))
      if (!editing) {
        setLabel('')
        setUrl('')
        setHeaderName('')
        setHeaderValue('')
      }
    },
    onError: (err) => toast.error(extractApiError(err, t('agents.mcpServers.saveFailed'))),
  })
  const canSave = label.trim() && (editing || url.trim()) && !save.isPending

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{editing ? t('agents.mcpServers.editTitle') : t('agents.mcpServers.addTitle')}</DialogTitle>
          <DialogDescription>{t('agents.mcpServers.addHint')}</DialogDescription>
        </DialogHeader>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault()
            if (canSave) save.mutate()
          }}
        >
          <div className="space-y-1.5">
            <Label htmlFor="mcp-label">{t('agents.mcpServers.fields.label')}</Label>
            <Input id="mcp-label" value={label} onChange={(e) => setLabel(e.target.value)} maxLength={120} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="mcp-url">{t('agents.mcpServers.fields.url')}</Label>
            <Input
              id="mcp-url"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder={editing ? server?.address : 'https://example.com/mcp'}
              dir="ltr"
            />
            {editing && <p className="text-[11px] text-muted-foreground">{t('agents.mcpServers.keepUrl')}</p>}
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label htmlFor="mcp-header">{t('agents.mcpServers.fields.header')}</Label>
              <Input
                id="mcp-header"
                value={headerName}
                onChange={(e) => setHeaderName(e.target.value)}
                placeholder="Authorization"
                dir="ltr"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="mcp-header-value">{t('agents.mcpServers.fields.headerValue')}</Label>
              <Input
                id="mcp-header-value"
                type="password"
                autoComplete="off"
                value={headerValue}
                onChange={(e) => setHeaderValue(e.target.value)}
                placeholder={server?.has_secret ? t('agents.mcpServers.kept') : 'Bearer …'}
                disabled={!headerName.trim()}
                dir="ltr"
              />
            </div>
          </div>
          <p className="text-[11px] text-muted-foreground">{t('agents.mcpServers.headerHint')}</p>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
            <Button type="submit" disabled={!canSave}>{t('agents.mcpServers.save')}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function PluginServerDialog({ server, onClose, onSaved }: { server: McpServer; onClose: () => void; onSaved: () => void }) {
  const { t } = useTranslation()
  const [values, setValues] = useState<Record<string, string>>(
    Object.fromEntries(server.fields.map((f) => [f.key, f.secret ? '' : (f.value ?? '')])),
  )
  const save = useMutation({
    mutationFn: () => agents.mcpServers.update(server.id!, { values }),
    onSuccess: () => {
      onSaved()
      onClose()
      toast.success(t('agents.mcpServers.saved'))
    },
    onError: (err) => toast.error(extractApiError(err, t('agents.mcpServers.saveFailed'))),
  })
  const missing = server.fields.some((f) => f.required && !f.filled && !values[f.key]?.trim())

  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t('agents.mcpServers.setUpTitle', { name: server.label })}</DialogTitle>
          <DialogDescription>{t('agents.mcpServers.setUpHint', { host: server.address })}</DialogDescription>
        </DialogHeader>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault()
            if (!missing) save.mutate()
          }}
        >
          {server.fields.map((f) => (
            <div key={f.key} className="space-y-1.5">
              <Label htmlFor={`mcp-field-${f.key}`}>
                {f.label}
                {!f.required && <span className="ms-1 text-muted-foreground">({t('agents.mcpServers.optional')})</span>}
              </Label>
              <Input
                id={`mcp-field-${f.key}`}
                type={f.secret ? 'password' : 'text'}
                autoComplete="off"
                value={values[f.key] ?? ''}
                onChange={(e) => setValues((v) => ({ ...v, [f.key]: e.target.value }))}
                placeholder={f.secret && f.filled ? t('agents.mcpServers.kept') : undefined}
                dir="ltr"
              />
            </div>
          ))}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
            <Button type="submit" disabled={missing || save.isPending}>{t('agents.mcpServers.save')}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
