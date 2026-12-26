import i18n from 'i18next'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import en from '@/locales/en.json'
import ptBR from '@/locales/pt-BR.json'

vi.mock('@/lib/api', () => ({ WORKSPACE_STORAGE_KEY: 'workspace' }))

import { chatErrorText, streamChat, type AgentStreamEvent } from './agents-stream'

function respond(status: number, body: string) {
  vi.stubGlobal('localStorage', { getItem: () => null })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(body, { status, statusText: 'Forbidden' })))
}

async function events(): Promise<AgentStreamEvent[]> {
  const seen: AgentStreamEvent[] = []
  await streamChat({ agentId: 'a1', content: 'hi', onEvent: (ev) => seen.push(ev) })
  return seen
}

afterEach(() => vi.unstubAllGlobals())

describe('streamChat refused before the stream opens', () => {
  it('turns a quota refusal into an error that names the counter and its maximum', async () => {
    respond(403, JSON.stringify({
      detail: { code: 'quota_exceeded', counter: 'max_assistant_messages_per_month', current: 50, maximum: 50 },
    }))
    const [ev] = await events()
    expect(ev).toMatchObject({
      kind: 'error',
      error_code: 'quota_exceeded',
      quota: { counter: 'max_assistant_messages_per_month', current: 50, maximum: 50 },
    })
  })

  it('keeps the status and the text for any other refusal', async () => {
    respond(404, '{"detail":"agent not found"}')
    const [ev] = await events()
    expect(ev).toEqual({ kind: 'error', error_code: '404', error_message: '{"detail":"agent not found"}' })
  })
})

// Homologation round 8: a refusal the backend writes in English reached a
// person who asked in Portuguese. Each one the chat can show is translated.
describe('chat refusals in the reader language', () => {
  beforeAll(async () => {
    await i18n.init({
      lng: 'pt-BR',
      fallbackLng: false,
      resources: { en: { translation: en }, 'pt-BR': { translation: ptBR } },
    })
  })

  it('shows the managed instance refusal of another agent in pt-BR', async () => {
    await i18n.changeLanguage('pt-BR')
    respond(403, '{"detail":"Not available on this instance"}')
    const [ev] = await events()
    expect(chatErrorText(ev as { error_code?: string; error_message?: string }))
      .toBe('Isso não está disponível aqui.')
  })

  it.each([
    ['unavailable', 'The assistant is not available right now. Try again in a moment.',
      'O assistente não está disponível agora. Tente de novo em instantes.'],
    ['max_iterations', 'Agent reached its tool-call limit.',
      'O assistente parou depois de passos demais. Tente pedir em partes menores.'],
    ['unknown', 'Something went wrong while answering. Try again.',
      'Algo deu errado ao responder. Tente de novo.'],
  ])('shows the executor %s error in pt-BR', async (code, message, expected) => {
    await i18n.changeLanguage('pt-BR')
    expect(chatErrorText({ error_code: code, error_message: message })).toBe(expected)
  })

  it('shows the same refusal in English to an English reader', async () => {
    await i18n.changeLanguage('en')
    expect(chatErrorText({ error_code: '403', error_message: '{"detail":"Not available on this instance"}' }))
      .toBe("This isn't available here.")
  })

  it('shows a known message alone even when English reads the same', async () => {
    await i18n.changeLanguage('en')
    expect(chatErrorText({ error_code: 'cancelled', error_message: 'Stopped.' })).toBe('Stopped.')
    await i18n.changeLanguage('pt-BR')
    expect(chatErrorText({ error_code: 'cancelled', error_message: 'Stopped.' })).toBe('Parado.')
  })

  it('keeps the code in front of a message it cannot translate', () => {
    expect(chatErrorText({ error_code: '404', error_message: '{"detail":"agent not found"}' }))
      .toBe('404: agent not found')
  })
})
