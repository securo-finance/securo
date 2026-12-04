import { describe, expect, it } from 'vitest'

import { agentLabel } from './agent-label'

const t = ((key: string) => (key === 'nav.assistant' ? 'Assistente' : key)) as never

describe('agentLabel', () => {
  it("names a managed instance's assistant in the interface's language", () => {
    expect(agentLabel({ name: 'Assistant', is_managed: true }, t)).toBe('Assistente')
  })

  it('names any other agent by its own name', () => {
    expect(agentLabel({ name: 'Analista de gastos', is_managed: false }, t)).toBe('Analista de gastos')
  })
})
