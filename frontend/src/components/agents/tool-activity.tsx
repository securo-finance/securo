import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { ChevronDown, ChevronRight, Loader2, Wrench } from 'lucide-react'
import { ToolDebugChip, type ToolResultView } from '@/components/agents/tool-debug-chip'
import { toolActivity } from '@/lib/agent-tool-activity'

export interface ToolCallView {
  key: string
  name: string
  args?: Record<string, unknown> | null
  result: ToolResultView | null
}

/**
 * A turn's tool calls, folded into one quiet line. The calls, with their
 * arguments and results, only show when the person opens it.
 */
export function ToolCallsGroup({ calls }: { calls: ToolCallView[] }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  if (calls.length === 0) return null
  const failed = calls.some((c) => c.result?.ok === false)

  return (
    <div className="text-xs">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="inline-flex items-center gap-1.5 rounded px-1 py-0.5 -ms-1 text-muted-foreground hover:text-foreground hover:bg-muted/60"
      >
        {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5 rtl:-scale-x-100" />}
        <Wrench className="h-3 w-3" />
        <span>{t('agents.chat.toolCalls', { n: calls.length })}</span>
        {failed && <span className="text-rose-600" aria-hidden>✗</span>}
      </button>
      {open && (
        <div className="mt-1.5 space-y-1.5">
          {calls.map((c) => (
            <ToolDebugChip key={c.key} name={c.name} args={c.args} result={c.result} pending={!c.result} />
          ))}
        </div>
      )}
    </div>
  )
}

/** What the agent is doing while a turn runs: thinking, or running a tool. */
export function AgentActivityStatus({ tool, spinner = true }: { tool: string | null; spinner?: boolean }) {
  const { t } = useTranslation()
  return (
    <div role="status" className="flex items-center gap-2 text-xs text-muted-foreground px-1">
      {spinner && <Loader2 className="h-3.5 w-3.5 animate-spin shrink-0" />}
      <span className="truncate">
        {tool ? t(`agents.chat.activity.${toolActivity(tool)}`) : t('agents.chat.thinking')}
      </span>
    </div>
  )
}
