import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { AlertCircle, Brain, HelpCircle, Undo2 } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { agents } from '@/lib/api'
import type { MemoryChange } from '@/lib/api'
import { MEMORY_KEY } from '@/components/agents/memory-section'

function notFound(err: unknown): boolean {
  return (err as { response?: { status?: number } })?.response?.status === 404
}

function Tags({ change }: { change: MemoryChange }) {
  const { t } = useTranslation()
  const tag = 'ms-1.5 rounded border border-border px-1 py-px text-[10px] uppercase tracking-wide'
  return (
    <>
      {change.scope === 'general' && <span className={tag}>{t('agents.memory.receipt.everyone')}</span>}
      {change.agent_only && <span className={tag}>{t('agents.memory.thisAgent')}</span>}
    </>
  )
}

/** A fact that may replace one already kept: the person decides, nothing was written. */
function Question({ agentId, change }: { agentId: string; change: MemoryChange }) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const [answer, setAnswer] = useState<'replaced' | 'keptBoth' | 'ignored' | null>(null)
  const decide = useMutation({
    mutationFn: async (choice: 'replaced' | 'keptBoth') => {
      if (choice === 'replaced') {
        try {
          await agents.memory.edit(change.id, { content: change.content })
        } catch (err) {
          // The old entry is gone meanwhile: keep the new fact on its own.
          if (!notFound(err)) throw err
          await agents.memory.add(agentId, change.scope, change.content!, change.agent_only)
        }
      } else {
        await agents.memory.add(agentId, change.scope, change.content!, change.agent_only)
      }
      return choice
    },
    onSuccess: (choice) => {
      setAnswer(choice)
      qc.invalidateQueries({ queryKey: [MEMORY_KEY, agentId] })
    },
    onError: () => toast.error(t('agents.memory.saveFailed')),
  })
  return (
    <div className="space-y-1 rounded-md border border-dashed border-border px-2 py-1.5" data-testid="memory-question">
      <p className="flex items-start gap-1.5">
        <HelpCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <span>
          {t('agents.memory.receipt.ask', { previous: change.previous, content: change.content })}
          <Tags change={change} />
        </span>
      </p>
      {answer ? (
        <p className="ps-5 font-medium">{t(`agents.memory.receipt.${answer}`)}</p>
      ) : (
        <div className="flex flex-wrap gap-1 ps-4">
          <Button size="sm" variant="outline" className="h-6 px-2 text-xs" disabled={decide.isPending} onClick={() => decide.mutate('replaced')}>
            {t('agents.memory.receipt.replace')}
          </Button>
          <Button size="sm" variant="outline" className="h-6 px-2 text-xs" disabled={decide.isPending} onClick={() => decide.mutate('keptBoth')}>
            {t('agents.memory.receipt.keepBoth')}
          </Button>
          <Button size="sm" variant="ghost" className="h-6 px-2 text-xs" disabled={decide.isPending} onClick={() => setAnswer('ignored')}>
            {t('agents.memory.receipt.ignore')}
          </Button>
        </div>
      )}
    </div>
  )
}

export function MemoryReceipt({ agentId, changes, full = false }: { agentId: string; changes: MemoryChange[]; full?: boolean }) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const [undone, setUndone] = useState(false)
  const applied = changes.filter((c) => c.op !== 'ask')
  const questions = changes.filter((c) => c.op === 'ask')
  const undo = useMutation({
    // Back to how it was, last change first.
    mutationFn: async () => {
      for (const c of [...applied].reverse()) {
        try {
          if (c.op === 'add') await agents.memory.remove(c.id)
          else if (c.op === 'update' && c.previous) await agents.memory.edit(c.id, { content: c.previous })
          else if (c.op === 'remove' && c.previous) await agents.memory.add(agentId, c.scope, c.previous, c.agent_only)
        } catch (err) {
          // Gone already (undone before, or forgotten on the agent's page): nothing to undo.
          if (!notFound(err)) throw err
        }
      }
    },
    onSuccess: () => {
      setUndone(true)
      qc.invalidateQueries({ queryKey: [MEMORY_KEY, agentId] })
    },
    onError: () => toast.error(t('agents.memory.undoFailed')),
  })
  if (full) {
    return (
      <p className="flex items-start gap-2 px-1 text-xs text-amber-700 dark:text-amber-400" data-testid="memory-receipt">
        <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> {t('agents.memory.receipt.full')}
      </p>
    )
  }
  if (changes.length === 0) return null
  return (
    <div className="space-y-1.5 px-1 text-xs text-muted-foreground" data-testid="memory-receipt">
      {applied.length > 0 && (
        <div className="flex items-start gap-2">
          <Brain className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <div className="min-w-0 flex-1 space-y-0.5">
            {applied.map((c) => (
              <p key={`${c.op}-${c.id}`} className={undone ? 'line-through' : undefined}>
                <span className="font-medium">{t(`agents.memory.receipt.${c.op}`)}</span>{' '}
                {c.op === 'remove' ? c.previous : c.content}
                <Tags change={c} />
              </p>
            ))}
          </div>
          {undone ? (
            <span className="shrink-0">{t('agents.memory.undone')}</span>
          ) : (
            <Button size="sm" variant="ghost" className="h-6 shrink-0 gap-1 px-1.5 text-xs" disabled={undo.isPending} onClick={() => undo.mutate()}>
              <Undo2 className="h-3 w-3" /> {t('agents.memory.undo')}
            </Button>
          )}
        </div>
      )}
      {questions.map((c) => <Question key={`ask-${c.id}`} agentId={agentId} change={c} />)}
    </div>
  )
}
