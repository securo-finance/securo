import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { CornerDownRight, Loader2, Sparkles } from 'lucide-react'
import { categoryFallback, type CategoryFallback, type CategoryFallbackMode } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { Segmented } from '@/components/invoice-ui'
import { Button } from '@/components/ui/button'

const SELECT_CLASS =
  'h-8 min-w-[12rem] rounded-md border border-border bg-background px-2 text-sm text-foreground focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px] disabled:opacity-60'

/**
 * The last line of the categorization rules: what happens to a transaction
 * none of them matched (ADR 0076). Rules read as "if ... else if ...", so
 * this is their "else": leave it uncategorized, or ask an agent.
 */
export function CategoryFallbackRow({ canWrite }: { canWrite: boolean }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  // A run takes a little while in the background: poll until it settles.
  const [polling, setPolling] = useState(false)

  const { data } = useQuery({
    queryKey: ['category-fallback'],
    queryFn: () => categoryFallback.get(),
    // Stops on its own once nothing is left to read.
    refetchInterval: (query) => (polling && (query.state.data?.older ?? 0) > 0 ? 3000 : false),
  })

  useEffect(() => {
    if (!polling) return
    const id = window.setTimeout(() => setPolling(false), 90_000)
    return () => window.clearTimeout(id)
  }, [polling])

  const save = useMutation({
    mutationFn: (body: { agent_id: string | null; mode: CategoryFallbackMode }) => categoryFallback.update(body),
    onSuccess: (next) => queryClient.setQueryData(['category-fallback'], next),
    onError: (err) => toast.error(extractApiError(err) || t('categoryFallback.saveError')),
  })

  const run = useMutation({
    mutationFn: () => categoryFallback.runNow(),
    onSuccess: () => {
      toast.success(t('categoryFallback.runQueued'))
      setPolling(true)
    },
    onError: (err) => toast.error(extractApiError(err) || t('categoryFallback.runError')),
  })

  // Suggestions written by a run show up in the waiting list and its count.
  const pending = data?.pending
  useEffect(() => {
    queryClient.invalidateQueries({ queryKey: ['category-suggestions'] })
  }, [pending, queryClient])

  if (!data) return null
  const running = polling && data.older > 0

  const usingAgent = data.agent_id !== null
  const update = (patch: Partial<Pick<CategoryFallback, 'agent_id' | 'mode'>>) =>
    save.mutate({ agent_id: data.agent_id, mode: data.mode, ...patch })

  const chooseAgent = () => {
    const first = data.agents[0]
    if (first) update({ agent_id: first.id })
  }

  return (
    <div className="border-t border-border bg-muted/30 px-4 sm:px-5 py-4" data-testid="category-fallback">
      <div className="flex items-start gap-3">
        <CornerDownRight size={16} className="mt-0.5 shrink-0 text-muted-foreground" aria-hidden />
        <div className="min-w-0 flex-1 space-y-3">
          <div>
            <p className="text-sm font-semibold text-foreground">{t('categoryFallback.title')}</p>
            <p className="text-xs text-muted-foreground mt-0.5">{t('categoryFallback.hint')}</p>
          </div>

          {canWrite ? (
            <Segmented<'none' | 'agent'>
              value={usingAgent ? 'agent' : 'none'}
              onChange={(v) => {
                if (v === 'none') update({ agent_id: null })
                // Clicking the active option keeps the agent already picked.
                else if (!usingAgent) chooseAgent()
              }}
              testIdPrefix="category-fallback-choice"
              options={[
                { value: 'none', label: t('categoryFallback.leaveUncategorized') },
                {
                  value: 'agent',
                  label: (
                    <>
                      <Sparkles size={12} aria-hidden /> {t('categoryFallback.askAgent')}
                    </>
                  ),
                },
              ]}
            />
          ) : (
            <p className="text-sm text-foreground">
              {usingAgent
                ? t('categoryFallback.readOnlyAgent', { name: data.agent_name ?? '' })
                : t('categoryFallback.leaveUncategorized')}
            </p>
          )}

          {canWrite && !usingAgent && data.agents.length === 0 && (
            <p className="text-xs text-muted-foreground">
              {t('categoryFallback.noAgents')}{' '}
              <Link to="/agents" className="font-medium text-primary hover:underline">
                {t('categoryFallback.createAgent')}
              </Link>
            </p>
          )}

          {usingAgent && canWrite && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
              <label className="flex items-center gap-2 text-xs text-muted-foreground">
                {t('categoryFallback.agent')}
                <select
                  className={SELECT_CLASS}
                  value={data.agent_id ?? ''}
                  disabled={save.isPending}
                  onChange={(e) => update({ agent_id: e.target.value })}
                  aria-label={t('categoryFallback.agent')}
                >
                  {!data.agent_is_mine && data.agent_id && (
                    <option value={data.agent_id}>{t('categoryFallback.othersAgent', { name: data.agent_name ?? '' })}</option>
                  )}
                  {data.agents.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.model ? `${a.name} · ${a.model}` : a.name}
                    </option>
                  ))}
                </select>
              </label>
              <div className="flex items-center gap-2 text-xs text-muted-foreground">
                {t('categoryFallback.mode')}
                {/* Another member's agent can only be replaced, not changed:
                    its mode is theirs until someone picks an agent of their own. */}
                {!data.agent_is_mine ? (
                  <span className="text-foreground">
                    {t(data.mode === 'apply' ? 'categoryFallback.modeApply' : 'categoryFallback.modeSuggest')}
                  </span>
                ) : (
                <Segmented<CategoryFallbackMode>
                  value={data.mode}
                  onChange={(mode) => update({ mode })}
                  testIdPrefix="category-fallback-mode"
                  options={[
                    { value: 'suggest', label: t('categoryFallback.modeSuggest') },
                    { value: 'apply', label: t('categoryFallback.modeApply') },
                  ]}
                />
                )}
              </div>
            </div>
          )}

          {usingAgent && (
            <>
              <p className="text-xs text-muted-foreground">
                {data.mode === 'suggest' ? t('categoryFallback.modeSuggestHint') : t('categoryFallback.modeApplyHint')}{' '}
                {t('categoryFallback.privacyHint')} {t('categoryFallback.autoHint')}
              </p>
              <div className="flex flex-wrap items-center gap-3">
                {data.pending > 0 && (
                  <Link
                    to="/rules?tab=queue"
                    className="inline-flex items-center gap-1.5 rounded-full border border-violet-200 bg-violet-50 px-2.5 py-1 text-xs font-medium text-violet-700 hover:bg-violet-100 dark:border-violet-500/30 dark:bg-violet-500/10 dark:text-violet-300"
                  >
                    <Sparkles size={12} aria-hidden />
                    {t('categoryFallback.pending', { count: data.pending })}
                  </Link>
                )}
                {canWrite && data.older > 0 && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="h-8 gap-1.5"
                    disabled={run.isPending || running}
                    onClick={() => run.mutate()}
                  >
                    {run.isPending || running ? <Loader2 size={13} className="animate-spin" /> : <Sparkles size={13} />}
                    {running ? t('categoryFallback.running') : t('categoryFallback.runNow', { count: data.older })}
                  </Button>
                )}
                {data.waiting === 0 && data.pending === 0 && (
                  <span className="text-xs text-muted-foreground">{t('categoryFallback.allRead')}</span>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
