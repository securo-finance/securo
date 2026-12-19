/**
 * A category or group name the API refuses: nothing left once the spaces and
 * the characters that take no room on screen (zero width space, non-joiner
 * and joiner, word joiner, byte order mark) are taken off its ends. The same
 * rule as `_name` in backend/app/schemas/category.py, checked first so the
 * dialog can say so next to the field.
 */
const EDGES = /^[\s\u200b-\u200d\u2060\ufeff]+|[\s\u200b-\u200d\u2060\ufeff]+$/g

export function isBlankName(name: string): boolean {
  return name.replace(EDGES, '') === ''
}

/** The message the API answers a blank name with (a 422 on `name`). */
export const BLANK_NAME_MESSAGE = 'name must not be blank'

/** Whether a failed request was the API refusing a blank name. */
export function isBlankNameError(error: unknown): boolean {
  const detail = (error as { response?: { status?: number; data?: { detail?: unknown } } })
    ?.response
  if (detail?.status !== 422 || !Array.isArray(detail.data?.detail)) return false
  return detail.data.detail.some(
    (d: { loc?: unknown[]; msg?: string }) =>
      d?.loc?.[d.loc.length - 1] === 'name' && (d.msg ?? '').endsWith(BLANK_NAME_MESSAGE),
  )
}
