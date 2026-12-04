import { describe, expect, it } from 'vitest'
import { appendText, appendTool, coalesceRounds, settleTool, type Round } from './agent-rounds'

const id = 'draft-1'

describe('agent rounds', () => {
  it('starts a new message when text arrives after the round called tools', () => {
    let rounds: Round[] = []
    rounds = appendText(rounds, 'Vou olhar ', id)
    rounds = appendText(rounds, 'suas despesas.', id)
    rounds = appendTool(rounds, 'list_transactions', { days: 90 }, id)
    rounds = appendText(rounds, 'Agora por dia.', id)
    rounds = appendTool(rounds, 'aggregate', { group_by: 'day' }, id)
    rounds = appendText(rounds, 'Resultado: ...', id)

    expect(rounds.map((r) => r.text)).toEqual(['Vou olhar suas despesas.', 'Agora por dia.', 'Resultado: ...'])
    expect(rounds.map((r) => r.tools.map((t) => t.name))).toEqual([['list_transactions'], ['aggregate'], []])
    expect(new Set(rounds.map((r) => r.key)).size).toBe(3)
  })

  it('puts a tool called before any text in a round of its own', () => {
    const rounds = appendTool([], 'aggregate', {}, id)
    expect(rounds).toHaveLength(1)
    expect(rounds[0].text).toBe('')
    expect(rounds[0].tools[0].name).toBe('aggregate')
  })

  it('settles the oldest waiting call of a tool, across rounds', () => {
    let rounds = appendTool([], 'aggregate', { a: 1 }, id)
    rounds = appendText(rounds, 'next', id)
    rounds = appendTool(rounds, 'aggregate', { a: 2 }, id)

    rounds = settleTool(rounds, 'aggregate', { ok: true, data: 'first' })
    expect(rounds[0].tools[0].result).toEqual({ ok: true, data: 'first' })
    expect(rounds[1].tools[0].result).toBeNull()

    rounds = settleTool(rounds, 'aggregate', { ok: true, data: 'second' })
    expect(rounds[1].tools[0].result).toEqual({ ok: true, data: 'second' })
    expect(settleTool(rounds, 'aggregate', { ok: true })).toBe(rounds)
  })

  it('folds rounds that only called tools into the round before them', () => {
    const tool = (name: string) => ({ key: name, name, args: {}, result: null })
    const shown = coalesceRounds([
      { key: 'a', text: '', tools: [tool('t1')] },
      { key: 'b', text: '', tools: [tool('t2'), tool('t3')] },
      { key: 'c', text: 'Looking closer.', tools: [tool('t4')] },
      { key: 'd', text: '  ', tools: [tool('t5')] },
      { key: 'e', text: 'Done.', tools: [] },
    ])
    expect(shown.map((r) => [r.text, r.tools.map((t) => t.name)])).toEqual([
      ['', ['t1', 't2', 't3']],
      ['Looking closer.', ['t4', 't5']],
      ['Done.', []],
    ])
  })
})
