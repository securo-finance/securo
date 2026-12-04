import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Brain, Undo2 } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { agents } from '@/lib/api'
import type { MemoryChange } from '@/lib/api'
import { MEMORY_KEY } from '@/components/agents/memory-section'

/** A `remember` result: what the agent saved, said in one quiet line, with Undo. */
export function isMemoryResult(name: string, data: unknown): data is { kind: 'memory'; changes: MemoryChange[] } {
  const short = name.split('__').pop()
  return short === 'remember' && Boolean(data) && (data as { kind?: string }).kind === 'memory'
    && Array.isArray((data as { changes?: unknown }).changes)
}

export function MemoryReceipt({ agentId, changes }: { agentId: string; changes: MemoryChange[] }) {
  const { t } = useTranslation()
  const qc = useQueryClient()
  const [undone, setUndone] = useState(false)
  const undo = useMutation({
    // Back to how it was, last change first.
    mutationFn: async () => {
      for (const c of [...changes].reverse()) {
        try {
          if (c.op === 'add') await agents.memory.remove(c.id)
          else if (c.op === 'update' && c.previous) await agents.memory.edit(c.id, c.previous)
          else if (c.op === 'remove' && c.previous) await agents.memory.add(agentId, c.scope, c.previous)
        } catch (err) {
          // Gone already (undone before, or forgotten on the agent's page): nothing to undo.
          if ((err as { response?: { status?: number } })?.response?.status !== 404) throw err
        }
      }
    },
    onSuccess: () => {
      setUndone(true)
      qc.invalidateQueries({ queryKey: [MEMORY_KEY, agentId] })
    },
    onError: () => toast.error(t('agents.memory.undoFailed')),
  })
  if (changes.length === 0) return null
  return (
    <div className="flex items-start gap-2 px-1 text-xs text-muted-foreground" data-testid="memory-receipt">
      <Brain className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <div className="min-w-0 flex-1 space-y-0.5">
        {changes.map((c) => (
          <p key={`${c.op}-${c.id}`} className={undone ? 'line-through' : undefined}>
            <span className="font-medium">{t(`agents.memory.receipt.${c.op}`)}</span>{' '}
            {c.op === 'remove' ? c.previous : c.content}
            {c.scope === 'agent' && (
              <span className="ms-1.5 rounded border border-border px-1 py-px text-[10px] uppercase tracking-wide">
                {t('agents.memory.receipt.everyone')}
              </span>
            )}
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
  )
}
