/** What an AI provider can be used for in Securo, by its kind. */
export type ProviderCapability = 'chat' | 'documents' | 'voice'

// Every kind chats and reads documents (whether it reads images depends on
// the model, which document reading detects). Only OpenAI-shaped servers
// have a transcription endpoint (ADR 0066).
const VOICE_KINDS = new Set(['openai', 'openai_compatible'])

export function providerCapabilities(kind: string): ProviderCapability[] {
  return VOICE_KINDS.has(kind) ? ['chat', 'documents', 'voice'] : ['chat', 'documents']
}
