import { expect, it } from 'vitest'

import type { TFunction } from 'i18next'

import { describeNotification, notificationTarget } from '@/lib/notification-text'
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
