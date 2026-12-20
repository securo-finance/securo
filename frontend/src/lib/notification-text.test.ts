import { beforeAll, describe, expect, it } from 'vitest'

import i18next, { type TFunction } from 'i18next'

import { describeNotification, notificationTarget } from '@/lib/notification-text'
import en from '@/locales/en.json'
import ptBR from '@/locales/pt-BR.json'
import type { AppNotification } from '@/types'

it('tells an account closing with its day and sends it to the backups', () => {
  const item = {
    id: 'n',
    notified_at: '2026-11-29T10:00:00Z',
    read_at: null,
    resolved_at: null,
    kind: 'account_closing',
    data: { closing_on: '2026-12-31' },
  } as AppNotification
  const t = ((key: string, values?: Record<string, string>) => `${key}${values?.date ? ` ${values.date}` : ''}`) as TFunction
  const text = describeNotification(item, { t, date: (iso) => `day ${iso}`, money: (a) => a })
  expect(text).toEqual({ title: 'accountClosing.title day 2026-12-31', detail: 'accountClosing.detail' })
  expect(notificationTarget(item)).toBe('/backups')
})

it('sends a kind this bundle does not know to the page with all of them', () => {
  expect(notificationTarget({ kind: 'from_a_newer_server', data: {} } as unknown as AppNotification)).toBe('/notifications')
})

it("tells a routine's report in the agent's words and opens it in the agent's routines", () => {
  const item = {
    id: 'n',
    notified_at: '2026-12-04T10:00:00Z',
    read_at: null,
    resolved_at: null,
    kind: 'agent_routine',
    data: { routine_id: 'r1', run_id: 'run1', agent_id: 'a1', routine: 'Cheaper subscriptions', title: 'Found a cheaper plan' },
  } as AppNotification
  const t = ((key: string, values?: Record<string, string>) => `${key}${values?.name ? ` ${values.name}` : ''}`) as TFunction
  const text = describeNotification(item, { t, date: (iso) => iso, money: (a) => a })
  expect(text).toEqual({ title: 'Found a cheaper plan', detail: 'notifications.routine.detail Cheaper subscriptions' })
  expect(notificationTarget(item)).toBe('/agents/a1?tab=routines&run=run1')
})

describe('detected recurring records (ADR 0077)', () => {
  const bundles = i18next.createInstance()

  beforeAll(async () => {
    await bundles.init({
      lng: 'en',
      resources: { en: { translation: en }, 'pt-BR': { translation: ptBR } },
      interpolation: { escapeValue: false },
    })
  })

  function detected(count: number, assistant: boolean): AppNotification {
    return {
      id: 'n',
      notified_at: '2026-12-07T10:00:00Z',
      read_at: null,
      resolved_at: null,
      kind: 'recurring_detected',
      data: { count, recurring_ids: Array.from({ length: count }, (_, i) => `r${i}`), trigger: 'first_sync', assistant },
    }
  }

  function sentence(lng: string, count: number, assistant: boolean): string {
    const t = bundles.getFixedT(lng) as unknown as TFunction
    const { title, detail } = describeNotification(detected(count, assistant), { t, date: (iso) => iso, money: (a) => a })
    return `${title} ${detail}`
  }

  it.each([
    ['en', 3, true, "Your assistant found patterns in your transactions and created 3 recurring items. If any of them isn't really recurring, you can delete it."],
    ['en', 1, true, "Your assistant found patterns in your transactions and created 1 recurring item. If any of them isn't really recurring, you can delete it."],
    ['en', 3, false, "We found patterns in your transactions and created 3 recurring items. If any of them isn't really recurring, you can delete it."],
    ['en', 1, false, "We found patterns in your transactions and created 1 recurring item. If any of them isn't really recurring, you can delete it."],
    ['pt-BR', 3, true, 'Seu assistente encontrou padrões nas suas transações e criou 3 recorrências. Se alguma delas não for recorrente de verdade, é só excluir.'],
    ['pt-BR', 1, true, 'Seu assistente encontrou padrões nas suas transações e criou 1 recorrência. Se alguma delas não for recorrente de verdade, é só excluir.'],
    ['pt-BR', 3, false, 'Encontramos padrões nas suas transações e criamos 3 recorrências. Se alguma delas não for recorrente de verdade, é só excluir.'],
  ])('says it in %s for %i records (assistant: %s)', (lng, count, assistant, expected) => {
    expect(sentence(lng, count, assistant)).toBe(expected)
  })

  it('opens the recurring page on the detected records', () => {
    expect(notificationTarget(detected(2, true))).toBe('/recurring?source=detected')
  })
})

describe("a plugin's own notification (ADR 0098)", () => {
  const item = (data: Record<string, unknown> = {}) =>
    ({
      id: 'n',
      notified_at: '2026-12-20T10:00:00Z',
      read_at: null,
      resolved_at: null,
      kind: 'plugin:acme/wise:needs-review',
      data: {
        plugin_id: 'acme/wise',
        plugin: { en: 'Wise', 'pt-BR': 'Wise (BR)' },
        connection_id: 'c1',
        connection: 'Main account',
        text: { en: 'A payment needs you', 'pt-BR': 'Um pagamento precisa de você' },
        ...data,
      },
    }) as AppNotification
  const t = ((key: string) => key) as TFunction
  const text = (lang?: string) => describeNotification(item(), { t, date: (iso) => iso, money: (a) => a, lang })

  it("says the plugin's words in the person's language, beside the plugin's name", () => {
    expect(text('pt-BR')).toEqual({ title: 'Um pagamento precisa de você', detail: 'Wise (BR) · Main account' })
    // A language the plugin didn't write in reads its English.
    expect(text('de')).toEqual({ title: 'A payment needs you', detail: 'Wise · Main account' })
    expect(text()).toEqual({ title: 'A payment needs you', detail: 'Wise · Main account' })
    const unnamed = describeNotification(item({ connection: '' }), { t, date: (iso) => iso, money: (a) => a })
    expect(unnamed.detail).toBe('Wise')
  })

  it('leads to what the connection synced, else to the plugin', () => {
    expect(notificationTarget(item({ transaction_id: 't1', description: 'Transfer to Ana' }))).toBe(
      '/transactions?q=Transfer+to+Ana&highlight=t1',
    )
    expect(notificationTarget(item({ account_id: 'a1' }))).toBe('/accounts/a1')
    expect(notificationTarget(item())).toBe('/plugins/acme/wise')
  })
})
