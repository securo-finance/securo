/**
 * A category or group name the API refuses: nothing but spaces and the
 * characters that take no room on screen (zero width space, non-joiner and
 * joiner, word joiner, byte order mark). The same rule as `_name` in
 * backend/app/schemas/category.py, checked first so the dialog can say so
 * next to the field. Python counts U+001C to U+001F and U+0085 as spaces
 * and JavaScript's `\s` doesn't, so they are listed too. Anchored at both
 * ends with one class, it reads a long name once.
 */
// eslint-disable-next-line no-control-regex -- U+001C to U+001F are on purpose: Python strips them
const BLANK = /^[\s\u001c-\u001f\u0085\u200b-\u200d\u2060\ufeff]*$/

export function isBlankName(name: string): boolean {
  return BLANK.test(name)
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
