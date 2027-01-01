/**
 * Number / date display formatting.
 *
 * The admin-configurable `number_format` setting decides how numbers and dates
 * read:
 *  - Numbers/currency resolve to a representative BCP-47 locale whose
 *    thousands/decimal separators match the setting (`resolveDisplayLocale`).
 *  - Dates keep the user's app language for month/day *words* but take their
 *    field *order* (day-first vs month-first) from the setting
 *    (`resolveDateLocale`). So an English UI on the European format shows
 *    "4 Jun 2026" / "04/06/2026" — never the German "4. Juni".
 */

export type NumberFormat = 'auto' | 'comma_dot' | 'dot_comma' | 'space_comma'

/** Admin date-format setting. 'auto' derives the order from the number format. */
export type DateFormat = 'auto' | 'dmy' | 'mdy' | 'ymd'

export type DateOrder = 'mdy' | 'dmy' | 'ymd'

/** Explicit format → representative locale (separators only matter here). */
const FORMAT_LOCALE: Record<Exclude<NumberFormat, 'auto'>, string> = {
  comma_dot: 'en-US', // 1,000.00
  dot_comma: 'de-DE', // 1.000,00
  space_comma: 'fr-FR', // 1 000,00
}

/**
 * Currency code → locale used when the format is "auto". Picks the separator
 * convention native to each currency (e.g. EUR → 1.000,00, USD → 1,000.00).
 */
const CURRENCY_LOCALE: Record<string, string> = {
  BRL: 'pt-BR',
  USD: 'en-US',
  EUR: 'de-DE',
  GBP: 'en-GB',
  JPY: 'ja-JP',
  CAD: 'en-CA',
  AUD: 'en-AU',
  CHF: 'de-CH',
  CNY: 'zh-CN',
  ARS: 'es-AR',
  MXN: 'es-MX',
  CLP: 'es-CL',
  COP: 'es-CO',
  PEN: 'es-PE',
  UYU: 'es-UY',
  INR: 'en-IN',
  SEK: 'sv-SE',
  DKK: 'da-DK',
  NOK: 'nb-NO',
  PLN: 'pl-PL',
  CZK: 'cs-CZ',
  HUF: 'hu-HU',
  RON: 'ro-RO',
  CRC: 'es-CR',
  IDR: 'id-ID',
  DOP: 'es-DO',
  KZT: 'ru-KZ',
  RUB: 'ru-RU',
  GTQ: 'es-GT',
  PHP: 'en-PH',
  UAH: 'uk-UA',
  NZD: 'en-NZ',
  VND: 'vi-VN',
  SGD: 'en-SG',
  AZN: 'az-AZ',
  TRY: 'tr-TR',
  PKR: 'en-PK',
  MDL: 'ro-MD',
  AED: 'ar-AE',
  THB: 'th-TH',
  EGP: 'en-EG',
  MYR: 'ms-MY',
  SAR: 'en-SA',
  QAR: 'en-QA',
  JMD: 'en-JM',
  RSD: 'sr-RS',
  MKD: 'mk-MK',
  HKD: 'zh-HK',
  TWD: 'zh-TW',
  ZAR: 'en-ZA',
  GEL: 'en-GE',
  ILS: 'en-IL',
  TZS: 'en-TZ',
  MAD: 'de-DE',
  ISK: 'da-DK',
}

/**
 * Resolve the locale used for number/date display.
 *
 * @param numberFormat  Admin setting ('auto' or an explicit format).
 * @param currency      The user's display currency — drives "auto".
 * @param fallback      Locale to use when nothing else matches (UI language).
 */
export function resolveDisplayLocale(
  numberFormat: NumberFormat | undefined,
  currency: string | undefined,
  fallback = 'en-US',
): string {
  if (numberFormat && numberFormat !== 'auto') {
    return FORMAT_LOCALE[numberFormat]
  }
  if (currency && CURRENCY_LOCALE[currency]) {
    return CURRENCY_LOCALE[currency]
  }
  return fallback
}

/**
 * Currencies that conventionally write dates month-first (MM/DD). Everything
 * else defaults to day-first, which covers the rest of our supported set.
 */
const MONTH_FIRST_CURRENCIES = new Set(['USD'])

/**
 * Resolve the date field order. An explicit `dateFormat` wins; otherwise
 * ('auto') it derives from the number format, then the currency.
 */
export function resolveDateOrder(
  dateFormat: DateFormat | undefined,
  numberFormat: NumberFormat | undefined,
  currency: string | undefined,
): DateOrder {
  if (dateFormat === 'dmy' || dateFormat === 'mdy' || dateFormat === 'ymd') return dateFormat
  // auto → follow the number format's convention, then the currency.
  if (numberFormat === 'comma_dot') return 'mdy'
  if (numberFormat === 'dot_comma' || numberFormat === 'space_comma') return 'dmy'
  return currency && MONTH_FIRST_CURRENCIES.has(currency) ? 'mdy' : 'dmy'
}

/** Representative English locale per order (numbers carry no language). */
const ORDER_EN_LOCALE: Record<DateOrder, string> = {
  dmy: 'en-GB', // 04/06/2026
  mdy: 'en-US', // 6/4/2026
  ymd: 'en-CA', // 2026-06-04
}

/**
 * Resolve the locale used for *dates*. Keeps the app language (so month names
 * stay translated) but picks a regional variant whose date order matches the
 * chosen format. English exposes all three orders (en-US/en-GB/en-CA); pt-BR
 * and es are day-first natively. When a non-English UI is paired with a
 * non-native order we fall back to an English proxy so the order is still
 * honored (a rare combination).
 *
 * @param dateFormat    Admin date-format setting ('auto' or explicit order).
 * @param numberFormat  Number-format setting — feeds the 'auto' date order.
 * @param currency      Display currency — feeds 'auto' when number is 'auto'.
 * @param language      The resolved UI language ('en', 'pt-BR', 'es', …).
 */
export function resolveDateLocale(
  dateFormat: DateFormat | undefined,
  numberFormat: NumberFormat | undefined,
  currency: string | undefined,
  language: string,
): string {
  const order = resolveDateOrder(dateFormat, numberFormat, currency)
  if (language.startsWith('en')) return ORDER_EN_LOCALE[order]
  if (order === 'dmy') return language
  return ORDER_EN_LOCALE[order]
}

/**
 * Build a currency formatter, falling back to a known-good locale *and*
 * currency. A malformed locale throws just like a malformed currency code
 * does, and `useDisplayLocale` can surface one (i18next reads `?lng=` from
 * the querystring), so the fallback has to replace both.
 */
function currencyFormatter(currency: string, locale: string): Intl.NumberFormat {
  try {
    return new Intl.NumberFormat(locale, {
      style: 'currency',
      currency: currency || 'USD',
    })
  } catch {
    return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
  }
}

function compactCurrencyFormatter(currency: string, locale: string): Intl.NumberFormat {
  const options: Intl.NumberFormatOptions = {
    style: 'currency',
    currency: currency || 'USD',
    notation: 'compact',
    // Older engines default the minimum to 1 here and pad "R$20K" to "R$20.0K".
    minimumFractionDigits: 0,
    maximumFractionDigits: 1,
  }
  try {
    return new Intl.NumberFormat(locale, options)
  } catch {
    return new Intl.NumberFormat('en-US', { ...options, currency: 'USD' })
  }
}

/**
 * Format a numeric value as currency using Intl.NumberFormat.
 *
 * Fraction digits are left to Intl so each currency keeps its own precision:
 * pinning two would render JPY as "￥1,000.00" and CLP as "$1.000,00".
 */
/**
 * Keep a signed amount reading left to right inside right-to-left text.
 *
 * In a Hebrew (RTL) paragraph the bidi algorithm treats a leading "-" or "+"
 * as neutral and moves it to the far end, so "-₪110.00" renders as
 * "₪110.00-". Wrapping the amount in a left-to-right isolate (LRI ... PDI)
 * keeps the sign in front of the number. Left-to-right pages get the string
 * untouched.
 */
export function ltrAmount(text: string, rtl = typeof document !== 'undefined' && document.documentElement.dir === 'rtl'): string {
  return rtl ? `\u2066${text}\u2069` : text
}

/** "→" for left-to-right pages, "←" for right-to-left ones: for arrows inside plain strings. */
export function forwardArrow(): string {
  return typeof document !== 'undefined' && document.documentElement.dir === 'rtl' ? '\u2190' : '\u2192'
}

export function formatCurrency(
  value: number | null | undefined,
  currency = 'USD',
  locale = 'en-US',
): string {
  if (value == null) return '—'
  const formatter = currencyFormatter(currency, locale)
  // Anything that rounds to zero at the currency's own precision would render
  // with a stray minus ("-R$ 0,00"), which covers -0 as well as the sub-cent
  // residue that summed balances and FX conversions leave behind.
  const factor = 10 ** (formatter.resolvedOptions().maximumFractionDigits ?? 2)
  return ltrAmount(formatter.format(Math.round(value * factor) === 0 ? 0 : value))
}

/**
 * An asset quantity in the account's language, up to the 8 decimals the
 * backend keeps: "0,00000001" in pt-BR, "0.00000001" in en. Interpolating the
 * number raw gave "1e-8" below 0.000001 and always used a dot. No thousands
 * grouping, so whole and two-decimal quantities read as they did before.
 */
export function formatUnits(value: number, locale = 'en-US'): string {
  return ltrAmount(
    new Intl.NumberFormat(locale, { maximumFractionDigits: 8, useGrouping: false }).format(value),
  )
}

/**
 * A percentage in the account's language, with two decimals, as the
 * Performance tab writes returns: "+200,00%" in pt-BR, "+200.00%" in en.
 * `signed` puts a "+" on gains, so a return reads the same wherever it shows;
 * `digits` sets the decimals for a screen that shows fewer ("12%", "12,5%").
 */
export function percentFormat(
  locale = 'en-US',
  { signed = false, digits = 2 }: { signed?: boolean; digits?: number } = {},
): Intl.NumberFormat {
  return new Intl.NumberFormat(locale, {
    style: 'percent',
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    signDisplay: signed ? 'exceptZero' : 'auto',
  })
}

/** `percentFormat` for a value given in percent: 12.5 is "12.50%". */
export function formatPercent(
  value: number,
  locale = 'en-US',
  options: { signed?: boolean; digits?: number } = {},
): string {
  return ltrAmount(percentFormat(locale, options).format(value / 100))
}

/**
 * An asset quantity as a number input's value: dot decimal, no exponent.
 * `String(1e-8)` is "1e-8", which a number input accepts and shows as is.
 */
export function unitsInputValue(value: number | null | undefined): string {
  if (value == null) return ''
  return new Intl.NumberFormat('en-US', { maximumFractionDigits: 8, useGrouping: false }).format(value)
}

/**
 * Format a value as currency in compact notation ("-R$340 mil", "$1.2M").
 *
 * Chart axes give a tick a fixed width, and a full amount outgrows it as soon
 * as the balance reaches six figures: the label then renders past the axis and
 * the browser clips its leading characters, which costs a negative balance its
 * minus sign. Compact notation keeps the tick inside its width at any
 * magnitude, and the tooltip still carries the exact amount.
 */
export function formatCompactCurrency(
  value: number | null | undefined,
  currency = 'USD',
  locale = 'en-US',
): string {
  if (value == null) return '\u2014'
  return ltrAmount(compactCurrencyFormatter(currency, locale).format(value))
}

/**
 * Format a plain number in compact notation ("950", "12.5K", "9.9B", "10T";
 * "9,9 bi", "10 tri" in Portuguese), for chart ticks that carry no currency.
 *
 * Hand-built suffixes stopped at "M", so ten billion became "10000.0M" and
 * the axis clipped its leading digits; the locale's own compact forms go up
 * to trillions in a few characters.
 *
 * Pass the axis `step` (see `compactTickStep`) when ticks can sit close
 * together: one decimal turns 1.00B to 1.04B into five "1B" ticks, so the
 * precision then follows the step instead ("1.01B", "1.0025B").
 */
export function formatCompactNumber(value: number, locale = 'en-US', step?: number): string {
  const options: Intl.NumberFormatOptions = { notation: 'compact' }
  if (step && step > 0 && value !== 0 && Number.isFinite(value)) {
    // Digits from the value's leading one down to the step's, plus one for
    // steps like 2.5 x 10^n.
    const digits = Math.floor(Math.log10(Math.abs(value))) - Math.floor(Math.log10(step)) + 2
    options.maximumSignificantDigits = Math.min(Math.max(digits, 2), 21)
  } else {
    options.minimumFractionDigits = 0
    options.maximumFractionDigits = 1
  }
  let formatter: Intl.NumberFormat
  try {
    formatter = new Intl.NumberFormat(locale, options)
  } catch {
    formatter = new Intl.NumberFormat('en-US', options)
  }
  return ltrAmount(formatter.format(value))
}

/**
 * The smallest gap between ticks on an axis drawn over `values`, for
 * `formatCompactNumber`. Recharts' nice ticks are never closer than the
 * range split into `tickCount - 1` parts. Undefined when there is no range.
 */
export function compactTickStep(values: number[], tickCount = 5): number | undefined {
  let min = Infinity
  let max = -Infinity
  for (const v of values) {
    if (!Number.isFinite(v)) continue
    if (v < min) min = v
    if (v > max) max = v
  }
  if (!(max > min)) return undefined
  return (max - min) / (tickCount - 1)
}

/**
 * A money-out total, as the cards and tooltips that list outflows show it:
 * "−R$ 1.234,56" when money left, "+R$ 65,14" when more came back than left
 * (refunds on spending categories can push a month's outflows below zero).
 * Prefixing a fixed "-" to the formatted value gave "--R$ 65,14" then.
 * The sign is the minus sign (U+2212), as on Transactions and Recurring, and
 * an amount that rounds to zero carries none.
 */
export function formatOutflow(
  value: number,
  currency = 'USD',
  locale = 'en-US',
): string {
  const formatted = formatCurrency(Math.abs(value), currency, locale)
  const factor = 10 ** (currencyFormatter(currency, locale).resolvedOptions().maximumFractionDigits ?? 2)
  // Round the magnitude: Math.round(-0.5) is -0, which would drop the sign
  // from an amount that still formats as one cent.
  if (Math.round(Math.abs(value) * factor) === 0) return formatted
  return ltrAmount(`${value > 0 ? '\u2212' : '+'}${formatted}`)
}

/**
 * Format a transaction amount with its direction: `+` for a credit, the
 * minus sign `−` (U+2212, as the other money screens write it) for a
 * debit, in front of the magnitude. Amounts that round to zero at the
 * currency's precision carry no sign, so a zero debit never reads "−$0.00".
 */
export function formatSignedAmount(
  amount: number,
  type: string,
  currency = 'USD',
  locale = 'en-US',
): string {
  const magnitude = Math.abs(amount)
  const formatted = formatCurrency(magnitude, currency, locale)
  const factor = 10 ** (currencyFormatter(currency, locale).resolvedOptions().maximumFractionDigits ?? 2)
  if (Math.round(magnitude * factor) === 0) return formatted
  // Same rule as the backend rule engine: only a debit is negative.
  return ltrAmount(`${type === 'debit' ? '\u2212' : '+'}${formatted}`)
}

/**
 * Separators the display locale writes numbers with, derived from Intl so
 * they always agree with what `formatCurrency` renders. A malformed locale
 * (a stray `?lng=`) falls back to "1,234.56" instead of throwing.
 */
export function localeSeparators(locale: string): { group: string; decimal: string } {
  try {
    const parts = new Intl.NumberFormat(locale).formatToParts(12345.6)
    return {
      group: parts.find((p) => p.type === 'group')?.value ?? ',',
      decimal: parts.find((p) => p.type === 'decimal')?.value ?? '.',
    }
  } catch {
    return { group: ',', decimal: '.' }
  }
}

/**
 * How many digits each group holds when the locale groups an integer:
 * `last` for the group before the decimal point, `inner` for the ones before
 * it. 3 and 3 for "1,234,567"; 3 and 2 for en-IN's "12,34,567".
 */
export function localeGroupSizes(locale: string): { last: number; inner: number } {
  try {
    const pieces = new Intl.NumberFormat(locale)
      .formatToParts(1234567890)
      .filter((p) => p.type === 'integer')
      .map((p) => p.value.length)
    if (pieces.length < 2) return { last: 3, inner: 3 }
    return { last: pieces[pieces.length - 1], inner: pieces.length > 2 ? pieces[pieces.length - 2] : pieces[pieces.length - 1] }
  } catch {
    return { last: 3, inner: 3 }
  }
}

/**
 * Parse an amount typed by the user under the display locale's separator
 * convention: "1.234,56" on dot_comma, "1,234.56" on comma_dot, "1 234,56"
 * on space_comma. The same setting that decides how amounts are *shown*
 * (see `resolveDisplayLocale`) decides how typed input is read, so what the
 * user sees round-trips.
 *
 * Group separators are dropped once they sit where the locale writes them:
 * every group after the first holds as many digits as the locale's groups
 * (three, or en-IN's "12,34,567"). A badly placed one ("1.2345" under pt-BR,
 * "12,5,0" under en-US) makes the input invalid instead of quietly becoming
 * another number. The locale's decimal separator becomes the decimal point,
 * and anything left that isn't a plain number is rejected.
 * Returns null for empty or unparseable input — never NaN, so callers can't
 * accidentally persist one.
 */
export interface ParsedAmountParts {
  sign: 1 | -1
  integerPart: string
  fractionPart: string
}

/**
 * Parse a locale-formatted amount string into exact decimal parts before any
 * IEEE-754 floating-point conversion. Returns null for empty or invalid input.
 */
export function parseAmountParts(value: string, locale = 'en-US'): ParsedAmountParts | null {
  const { group, decimal } = localeSeparators(locale)
  const spaceGroups = /\s/.test(group)
  // Intl writes a negative as U+2212 under sv-SE, nb-NO or fi-FI, and some
  // locales put a direction mark before it: read them as the plain minus.
  let text = value
    .replace(/[\u200e\u200f\u061c]/g, '')
    .replace(/\u2212/g, '-')
    .trim()
  let sign: 1 | -1 = 1
  if (text.startsWith('-')) {
    sign = -1
    text = text.slice(1).trim()
  }
  // Spaces only ever appear as grouping. Under a space_comma locale they are
  // its group marks (JS \s covers the NBSP and narrow-NBSP Intl emits), so
  // they are checked like any other; elsewhere they are dropped.
  text = spaceGroups ? text.replace(/\s+/g, group) : text.replace(/\s/g, '')
  if (!text) return null
  // A lone group mark followed by one or two digits cannot be grouping
  // ("5.25" under ro-RO, "12,5" under en-US): it is the decimal point, as a
  // browser number field reads it (#2517). "1.500" under de-DE stays fifteen
  // hundred. After a lone zero it cannot be grouping either: "0.025" under
  // pt-BR is the rate 0.025, as a number field read it, not 25.
  if (!spaceGroups && !text.includes(decimal)) {
    const pieces = text.split(group)
    if (
      pieces.length === 2 &&
      (/^\d{1,2}$/.test(pieces[1]) || (pieces[0] === '0' && /^\d{3}$/.test(pieces[1])))
    ) {
      text = pieces.join(decimal)
    }
  }
  const decimalIndex = text.lastIndexOf(decimal)
  const groups = (decimalIndex >= 0 ? text.slice(0, decimalIndex) : text).split(group)
  if (groups.length > 1) {
    const sizes = localeGroupSizes(locale)
    const tail = groups.slice(1)
    // The first group is never wider than an inner one: en-IN writes
    // "1,23,456", so "123,456" is misplaced there.
    const first = groups[0].length
    const placed =
      first >= 1 &&
      first <= sizes.inner &&
      // No group starts a number with a zero: "0.025.000" is misplaced.
      !groups[0].startsWith('0') &&
      tail.every((piece, i) => piece.length === (i === tail.length - 1 ? sizes.last : sizes.inner))
    if (!placed) return null
  }
  const integerPart = groups.join('')
  const fractionPart = decimalIndex >= 0 ? text.slice(decimalIndex + 1) : ''
  if (!/^\d*$/.test(integerPart) || !/^\d*$/.test(fractionPart)) return null
  if (integerPart === '' && fractionPart === '') return null
  return { sign, integerPart, fractionPart }
}

export function parseAmountInput(value: string, locale = 'en-US'): number | null {
  const parts = parseAmountParts(value, locale)
  if (!parts) return null
  const parsed = Number(`${parts.integerPart || '0'}.${parts.fractionPart || '0'}`)
  return Number.isFinite(parsed) ? parts.sign * parsed : null
}

/** "1.234" or "1,234", signed or not: a decimal under one format and a
 *  group under the other. */
const AMBIGUOUS_MARK = /^-?\d+[.,]\d{3}$/

/**
 * {@link parseAmountParts}, refusing "1.234" and "1,234" when the locale is
 * only a guess.
 */
export function readTypedAmountParts(
  value: string,
  locale: string,
  guessed = false,
): ParsedAmountParts | null {
  const bare = value.replace(/[\u200e\u200f\u061c\s]/g, '').replace(/\u2212/g, '-')
  if (guessed && AMBIGUOUS_MARK.test(bare)) return null
  return parseAmountParts(value, locale)
}

/**
 * {@link parseAmountInput}, but refusing "1.234" and "1,234" when the locale
 * is only a guess (the number format setting failed or has not loaded): the
 * two formats read those 1000 times apart. The test reads the digits and
 * marks the parser reads, without the direction marks and spaces it drops or
 * takes as grouping, so "1, 500" is "1,500" to both, and the minus sign
 * (U+2212) as the plain minus, as the parser reads it.
 */
export function readTypedAmount(value: string, locale: string, guessed = false): number | null {
  const parts = readTypedAmountParts(value, locale, guessed)
  if (!parts) return null
  const parsed = Number(`${parts.integerPart || '0'}.${parts.fractionPart || '0'}`)
  return Number.isFinite(parsed) ? parts.sign * parsed : null
}

/** A number's shortest decimal text ("1.005", not 1.00499… in binary), with
 *  the exponent JavaScript writes below 1e-6 ("4.6e-7") spelled out
 *  ("0.00000046") digit for digit, never rounded on the way. */
function plainDecimalText(abs: number): string {
  const text = String(abs)
  const match = /^(\d)(?:\.(\d+))?e-(\d+)$/.exec(text)
  if (!match) return text
  return `0.${'0'.repeat(Number(match[3]) - 1)}${match[1]}${match[2] ?? ''}`
}

/** Rounded half up to `places` decimals on the number's own decimal digits
 *  ({@link plainDecimalText}), so 1.005 rounds to 1.01 at two places,
 *  1.0049999 to 1.00, and an asset quantity of 0.0000001 keeps it at eight
 *  places. Null past 1e21, where the text has an exponent too. */
export function roundHalfUp(value: number, places: number): number | null {
  if (!Number.isFinite(value) || Math.abs(value) >= 1e21) return null
  const text = plainDecimalText(Math.abs(value))
  const [whole, fraction = ''] = text.split('.')
  const scale = 10 ** places
  const units =
    Number(whole) * scale +
    Number(fraction.slice(0, places).padEnd(places, '0') || '0') +
    ((fraction[places] ?? '0') >= '5' ? 1 : 0)
  return (Math.sign(value) * units) / scale || 0
}

/** {@link roundHalfUp} to cents. */
export function toCents(value: number): number | null {
  return roundHalfUp(value, 2)
}

/**
 * Render a number into an amount input using the display locale's decimal
 * separator. No grouping: a group separator inside an editable field would
 * read back as noise, and `parseAmountInput` never needs it.
 */
export function formatAmountInput(
  value: number,
  locale = 'en-US',
  maximumFractionDigits = 2,
  minimumFractionDigits = 0,
): string {
  try {
    return new Intl.NumberFormat(locale, {
      useGrouping: false,
      maximumFractionDigits,
      minimumFractionDigits,
    }).format(value)
  } catch {
    // A malformed locale writes a dot number with the precision asked for, so
    // a tax rate of 0.0750 is not cut to 0.07 on its way back to the form.
    return value.toFixed(Math.min(Math.max(maximumFractionDigits, minimumFractionDigits, 0), 100))
  }
}
