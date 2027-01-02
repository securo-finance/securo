import { useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import type { TFunction } from 'i18next'
import { agents, type AgentRunNow, type AgentUnreadAnswer } from '@/lib/api'

export const ACTIVE_RUNS_KEY = ['agent-runs', 'mine'] as const
export const UNREAD_ANSWERS_KEY = ['agent-runs', 'unread'] as const

/**
 * The agents' answers going right now for this person (ADR 0068), for the
 * agent button: checked often while something runs, rarely otherwise.
 */
export function useActiveRuns(enabled: boolean): AgentRunNow[] {
  const { data } = useQuery({
    queryKey: ACTIVE_RUNS_KEY,
    queryFn: () => agents.runs.mine(),
    enabled,
    refetchInterval: (q) => ((q.state.data as AgentRunNow[] | undefined)?.length ? 3000 : 20000),
    refetchOnWindowFocus: true,
  })
  const runs = data ?? []
  // A run that just ended may have left an answer nobody saw yet.
  const qc = useQueryClient()
  const before = useRef(runs.length)
  useEffect(() => {
    if (runs.length < before.current) void qc.invalidateQueries({ queryKey: UNREAD_ANSWERS_KEY })
    before.current = runs.length
  }, [runs.length, qc])
  return runs
}

/** Answers the agents finished that this person has not seen yet. */
export function useUnreadAnswers(enabled: boolean): AgentUnreadAnswer[] {
  const { data } = useQuery({
    queryKey: UNREAD_ANSWERS_KEY,
    queryFn: () => agents.conversations.unread(),
    enabled,
    refetchInterval: 30000,
    refetchOnWindowFocus: true,
  })
  return data?.items ?? []
}

/** What is going on, in words, for the accessible name of whatever shows it. */
export function agentStatus(t: TFunction, working: number, unseen: number): string[] {
  return [
    working ? t('agents.working.buttonBusy', { count: working }) : null,
    unseen ? t('agents.unread.count', { count: unseen }) : null,
  ].filter((part) => part !== null)
}

/** "securo__list_transactions" -> "list transactions". */
export function toolLabel(name: string): string {
  const bare = name.includes('__') ? name.slice(name.lastIndexOf('__') + 2) : name
  return bare.replace(/_/g, ' ')
}
