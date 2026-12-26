import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { AlertTriangle } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { agents } from '@/lib/api'
import type { AgentToolHandle } from '@/lib/api'
import { useWorkspace } from '@/contexts/workspace-context'

export function ToolsSection({ agentId }: { agentId: string }) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const { canWrite } = useWorkspace()
  const { data, isLoading } = useQuery({
    queryKey: ['agent-tools', agentId],
    queryFn: () => agents.tools(agentId),
  })

  const [draft, setDraft] = useState<AgentToolHandle[]>([])
  useEffect(() => {
    setDraft(data?.tools ?? [])
  }, [data?.tools])

  const save = useMutation({
    mutationFn: () => agents.setTools(agentId, draft.map((t) => ({ server: t.server, tool_name: t.name, enabled: t.enabled }))),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-tools', agentId] })
      toast.success(t('agents.tools.saved'))
    },
    onError: () => toast.error(t('agents.tools.saveFailed')),
  })

  if (isLoading) return <div className="text-sm text-muted-foreground">{t('agents.tools.loading')}</div>

  const grouped = draft.reduce<Record<string, AgentToolHandle[]>>((acc, tool) => {
    ;(acc[tool.server] ||= []).push(tool)
    return acc
  }, {})

  const dirty = draft.some((tool, i) => (data?.tools[i]?.enabled ?? true) !== tool.enabled)
  const enabledCount = draft.filter((tool) => tool.enabled).length

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div>
          <h3 className="text-sm font-semibold">{t('agents.tools.title')}</h3>
          <p className="text-xs text-muted-foreground">
            {t('agents.tools.subtitle')}{' '}
            <Link to="/agents/connections#mcp-servers" className="underline underline-offset-2 hover:text-foreground">
              {t('agents.mcpServers.manage')}
            </Link>
          </p>
          {draft.length > 0 && (
            <p className="text-xs text-muted-foreground mt-1" data-testid="tools-enabled-count">
              {t('agents.tools.enabledCount', { enabled: enabledCount, total: draft.length })}
            </p>
          )}
        </div>
        {canWrite && (
          <div className="flex items-center gap-2">
            {enabledCount < draft.length && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => setDraft((d) => d.map((x) => ({ ...x, enabled: true })))}
              >
                {t('agents.tools.enableAll')}
              </Button>
            )}
            <Button size="sm" disabled={!dirty || save.isPending} onClick={() => save.mutate()}>
              {save.isPending ? t('agents.tools.saving') : t('agents.tools.save')}
            </Button>
          </div>
        )}
      </div>

      {(data?.unreachable?.length ?? 0) > 0 && (
        // A server that didn't answer: its tools are missing below, not gone.
        <div
          className="flex items-start gap-2 rounded-lg border border-amber-300/60 bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:border-amber-500/30 dark:bg-amber-950/30 dark:text-amber-200"
          data-testid="tools-unreachable"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{t('agents.tools.unreachable', { servers: data?.unreachable?.join(', ') })}</span>
        </div>
      )}

      {Object.keys(grouped).length === 0 ? (
        <div className="rounded-lg border border-dashed p-6 text-sm text-muted-foreground text-center">
          {t('agents.tools.empty')}
        </div>
      ) : (
        <div className="space-y-5">
          {Object.entries(grouped).map(([server, items]) => (
            <div key={server}>
              <div className="text-xs uppercase tracking-wider text-muted-foreground mb-2">{server}</div>
              <div className="rounded-lg border divide-y">
                {items.map((tool) => (
                  <div key={`${tool.server}.${tool.name}`} className="flex items-center gap-3 px-3 py-2.5">
                    <div className="min-w-0 flex-1">
                      <div className="text-sm font-medium flex items-center gap-2">
                        {tool.name}
                        {tool.is_proposal && (
                          <span className="text-[10px] uppercase tracking-wider px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-200">
                            {t('agents.tools.proposeBadge')}
                          </span>
                        )}
                      </div>
                      <div className="text-xs text-muted-foreground line-clamp-2">{tool.description}</div>
                    </div>
                    <Switch
                      checked={tool.enabled}
                      disabled={!canWrite}
                      onCheckedChange={(v) => {
                        setDraft((d) => d.map((x) => (x.server === tool.server && x.name === tool.name ? { ...x, enabled: !!v } : x)))
                      }}
                    />
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
