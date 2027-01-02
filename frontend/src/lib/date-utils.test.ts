import { describe, expect, it } from 'vitest'

import { dateTickFormatter, dayHeading, localDateString, todayInTimezone, weekdayShortLabels } from './date-utils'

describe('todayInTimezone', () => {
  // 01:00 UTC on May 19 is still May 18 in Sao Paulo and already May 19 in Tokyo.
  const instant = new Date('2026-05-19T01:00:00Z')

  it('returns the calendar day of the given zone', () => {
    expect(todayInTimezone('America/Sao_Paulo', instant)).toBe('2026-05-18')
    expect(todayInTimezone('Asia/Tokyo', instant)).toBe('2026-05-19')
  })

  it('falls back to the browser day without a zone or with an unknown one', () => {
    expect(todayInTimezone(undefined, instant)).toBe(localDateString(instant))
    expect(todayInTimezone('Mars/Olympus_Mons', instant)).toBe(localDateString(instant))
  })
})

describe('localDateString', () => {
  it('formats the browser-local calendar day', () => {
    const originalTimezone = process.env.TZ

    try {
      process.env.TZ = 'America/Los_Angeles'
      expect(localDateString(new Date('2026-07-01T06:30:00Z'))).toBe('2026-06-30')
    } finally {
      if (originalTimezone === undefined) delete process.env.TZ
      else process.env.TZ = originalTimezone
    }
  })
})

describe('weekdayShortLabels', () => {
  it('starts the week on Sunday regardless of the viewer timezone', () => {
    const originalTimezone = process.env.TZ

    try {
      process.env.TZ = 'America/Santo_Domingo'
      expect(weekdayShortLabels('en-US')).toEqual(['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'])

      process.env.TZ = 'Pacific/Kiritimati'
      expect(weekdayShortLabels('en-US')).toEqual(['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'])
    } finally {
      if (originalTimezone === undefined) delete process.env.TZ
      else process.env.TZ = originalTimezone
    }
  })

  it('translates the labels for the requested locale', () => {
    expect(weekdayShortLabels('es-ES')[0]).toMatch(/^dom/i)
  })
})

describe('dateTickFormatter', () => {
  it('labels monthly points by month and year', () => {
    const dates = ['2026-09-30', '2026-10-31', '2026-11-20']
    expect(dates.map(dateTickFormatter(dates, 'en-US'))).toEqual(['Sep 26', 'Oct 26', 'Nov 26'])
  })

  it('shows the day when points share a month, so the axis does not repeat "Nov 26"', () => {
    const dates = ['2026-11-03', '2026-11-10', '2026-11-20']
    const labels = dates.map(dateTickFormatter(dates, 'en-US'))
    expect(labels).toEqual(['Nov 3', 'Nov 10', 'Nov 20'])
    expect(new Set(labels).size).toBe(dates.length)
  })

  it('keeps the year on day labels when the points cross one', () => {
    const dates = ['2025-12-30', '2026-01-02', '2026-01-05']
    expect(dates.map(dateTickFormatter(dates, 'en-US'))).toEqual(['Dec 30, 25', 'Jan 2, 26', 'Jan 5, 26'])
  })
})

describe('dayHeading', () => {
  it.each([
    ['2026-12-29', 'Hoje, 29 de dez.'],
    ['2026-12-28', 'Ontem, 28 de dez.'],
    ['2026-12-30', 'Amanhã, 30 de dez.'],
    ['2026-12-27', 'Dom., 27 de dez.'],
    ['2027-01-10', 'Dom., 10 de jan. de 2027'],
    // The date format picks an English locale for USD under a Portuguese interface.
    ['2026-12-29', 'Hoje, 29 de dez.', 'en-US'],
    // Same language: the date format still decides the order.
    ['2026-12-27', 'Sun 27 Dec', 'en-GB', 'en'],
  ])('titles %s as %s', (day, title, dateLocale = 'pt-BR', language = 'pt-BR') => {
    expect(dayHeading(day, '2026-12-29', dateLocale, language)).toBe(title)
  })
})
