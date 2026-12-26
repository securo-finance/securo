export type ToolResult = { ok?: boolean; data?: unknown; text?: string | null }

/** One model round: what it wrote, then the tools it called. A reply that ran
 *  tools twice is three rounds, and each shows as its own message, in order,
 *  instead of one message that keeps changing. */
export interface Round {
  key: string
  text: string
  tools: { key: string; name: string; args: Record<string, unknown>; result: ToolResult | null }[]
}

/** Text arriving after the round's tools ran starts the next round. */
export function appendText(rounds: Round[], text: string, id: string): Round[] {
  const last = rounds[rounds.length - 1]
  if (!last || last.tools.length > 0) {
    return [...rounds, { key: `${id}-${rounds.length}`, text, tools: [] }]
  }
  return [...rounds.slice(0, -1), { ...last, text: last.text + text }]
}

export function appendTool(rounds: Round[], name: string, args: Record<string, unknown>, id: string): Round[] {
  const base = rounds.length > 0 ? rounds : [{ key: `${id}-0`, text: '', tools: [] }]
  const last = base[base.length - 1]
  const tool = { key: `${last.key}-${last.tools.length}`, name, args, result: null }
  return [...base.slice(0, -1), { ...last, tools: [...last.tools, tool] }]
}

/** A result answers the oldest call of that tool still waiting. */
export function settleTool(rounds: Round[], name: string, result: ToolResult): Round[] {
  for (let r = 0; r < rounds.length; r++) {
    const i = rounds[r].tools.findIndex((t) => t.name === name && !t.result)
    if (i === -1) continue
    const tools = [...rounds[r].tools]
    tools[i] = { ...tools[i], result }
    return [...rounds.slice(0, r), { ...rounds[r], tools }, ...rounds.slice(r + 1)]
  }
  return rounds
}

/** Rounds as shown: a round that wrote nothing only called tools, so its
 *  calls join the round before it instead of stacking up as separate lines. */
export function coalesceRounds(rounds: Round[]): Round[] {
  const out: Round[] = []
  for (const round of rounds) {
    const prev = out[out.length - 1]
    if (prev && !round.text.trim()) {
      out[out.length - 1] = { ...prev, tools: [...prev.tools, ...round.tools] }
    } else {
      out.push(round)
    }
  }
  return out
}
