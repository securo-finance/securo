/**
 * When a chat shows the time between messages, and how it reads.
 *
 * A time goes above the first message, and above any message that comes
 * after a pause or on another day, the way messaging apps group a
 * conversation. Pure, so the rules are tested on their own.
 */

/** A pause long enough to show the time again. */
export const CHAT_TIME_GAP_MS = 15 * 60 * 1000

function sameDay(a: Date, b: Date): boolean {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
}

/** Whether a message sent at `current` gets a time above it. */
export function showsChatTime(previous: Date | null, current: Date): boolean {
  if (!previous) return true
  return !sameDay(previous, current) || current.getTime() - previous.getTime() >= CHAT_TIME_GAP_MS
}

/** "14:32" today, "Yesterday 14:32" (in the locale's words), else the date
 *  and the time; the year only when it is not this one. */
export function chatTimeLabel(at: Date, now: Date, locale: string): string {
  const time = at.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit' })
  if (sameDay(at, now)) return time
  const yesterday = new Date(now)
  yesterday.setDate(now.getDate() - 1)
  if (sameDay(at, yesterday)) {
    const word = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(-1, 'day')
    return `${word.charAt(0).toLocaleUpperCase(locale)}${word.slice(1)} ${time}`
  }
  const date = at.toLocaleDateString(locale, {
    day: 'numeric',
    month: 'short',
    ...(at.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }),
  })
  return `${date}, ${time}`
}
