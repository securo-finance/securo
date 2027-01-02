import type { TFunction } from 'i18next'
import type { RoutineSchedule } from '@/lib/api'

/** Monday first, as the server counts them (0 = Monday). */
export const WEEKDAYS = [0, 1, 2, 3, 4, 5, 6] as const

/** A weekday's short name in the UI language (0 = Monday). */
export function weekdayName(day: number, lang: string, style: 'short' | 'long' = 'short'): string {
  // 2024-01-01 was a Monday.
  return new Intl.DateTimeFormat(lang, { weekday: style, timeZone: 'UTC' }).format(new Date(Date.UTC(2024, 0, 1 + day)))
}

/** "Every day at 08:00", in the UI language. */
export function describeSchedule(rule: RoutineSchedule, t: TFunction, lang: string): string {
  switch (rule.frequency) {
    case 'hourly':
      return t('agents.routines.schedule.hourly', { count: rule.every })
    case 'daily':
      return t('agents.routines.schedule.daily', { time: rule.time })
    case 'weekly': {
      if (rule.weekdays.length === 5 && rule.weekdays.every((d) => d < 5)) {
        return t('agents.routines.schedule.weekdays', { time: rule.time })
      }
      const days = rule.weekdays.map((d) => weekdayName(d, lang)).join(', ')
      return t('agents.routines.schedule.weekly', { days, time: rule.time })
    }
    case 'monthly':
      return t('agents.routines.schedule.monthly', { day: rule.day, time: rule.time })
    case 'once': {
      const when = new Date(rule.at)
      const text = Number.isNaN(when.getTime())
        ? rule.at
        : new Intl.DateTimeFormat(lang, { dateStyle: 'medium', timeStyle: 'short' }).format(when)
      return t('agents.routines.schedule.once', { when: text })
    }
  }
}
