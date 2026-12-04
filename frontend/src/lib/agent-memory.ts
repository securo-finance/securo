import type { MemoryChange } from '@/lib/api'

/** What a learning round in the chat carries (ADR 0071). */
export interface MemoryResult {
  kind: 'memory'
  changes: MemoryChange[]
  /** Nothing saved because memory is full: the person merges or removes entries. */
  full?: boolean
}

/** A `remember` round: shown as one quiet line with Undo, not as a tool call. */
export function isMemoryResult(name: string, data: unknown): data is MemoryResult {
  return name === 'remember' && Boolean(data) && (data as { kind?: string }).kind === 'memory'
    && Array.isArray((data as { changes?: unknown }).changes)
}
