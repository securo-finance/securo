import { describe, expect, it } from 'vitest'

import { chatTimeLabel, showsChatTime } from './chat-time'

const at = (s: string) => new Date(s)

describe('showsChatTime', () => {
  it('shows it above the first message', () => {
    expect(showsChatTime(null, at('2026-12-04T10:00:00'))).toBe(true)
  })

  it('groups messages close together, and shows it again after a pause or on another day', () => {
    expect(showsChatTime(at('2026-12-04T10:00:00'), at('2026-12-04T10:14:00'))).toBe(false)
    expect(showsChatTime(at('2026-12-04T10:00:00'), at('2026-12-04T10:15:00'))).toBe(true)
    expect(showsChatTime(at('2026-12-04T23:58:00'), at('2026-12-05T00:01:00'))).toBe(true)
  })
})

describe('chatTimeLabel', () => {
  const now = at('2026-12-04T15:00:00')

  it('is the time alone today', () => {
    expect(chatTimeLabel(at('2026-12-04T09:05:00'), now, 'en-GB')).toBe('09:05')
  })

  it('says yesterday in the locale', () => {
    expect(chatTimeLabel(at('2026-12-03T21:30:00'), now, 'en-GB')).toBe('Yesterday 21:30')
    expect(chatTimeLabel(at('2026-12-03T21:30:00'), now, 'pt-BR')).toBe('Ontem 21:30')
  })

  it('gives the date before that, and the year only when it is another one', () => {
    expect(chatTimeLabel(at('2026-11-28T08:00:00'), now, 'en-GB')).toBe('28 Nov, 08:00')
    expect(chatTimeLabel(at('2025-11-28T08:00:00'), now, 'en-GB')).toBe('28 Nov 2025, 08:00')
  })
})
