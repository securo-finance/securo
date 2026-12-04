import { describe, expect, it } from 'vitest'
import { providerCapabilities } from './provider-capabilities'

describe('providerCapabilities', () => {
  it('gives voice only to OpenAI-shaped providers', () => {
    expect(providerCapabilities('openai')).toEqual(['chat', 'documents', 'voice'])
    expect(providerCapabilities('openai_compatible')).toEqual(['chat', 'documents', 'voice'])
    expect(providerCapabilities('ollama')).toEqual(['chat', 'documents'])
    expect(providerCapabilities('anthropic')).toEqual(['chat', 'documents'])
  })
})
