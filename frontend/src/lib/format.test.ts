import { describe, expect, it } from 'vitest'

import {
  compactTickStep,
  formatAmountInput,
  formatCompactCurrency,
  formatCompactNumber,
  formatCurrency,
  formatOutflow,
  formatSignedAmount,
  formatUnits,
  parseAmountInput,
  readTypedAmount,
  resolveDateLocale,
  resolveDateOrder,
  resolveDisplayLocale,
  roundHalfUp,
  unitsInputValue,
} from '@/lib/format'

describe('formatUnits', () => {
  it('writes the smallest quantity as a plain decimal in the account language', () => {
    expect(formatUnits(0.00000001, 'pt-BR')).toBe('0,00000001')
    expect(formatUnits(0.00000001, 'en-US')).toBe('0.00000001')
    expect(formatUnits(1.628024, 'pt-BR')).toBe('1,628024')
  })

  it('keeps whole and two-decimal quantities as before', () => {
    expect(formatUnits(10, 'pt-BR')).toBe('10')
    expect(formatUnits(12500, 'en-US')).toBe('12500')
    expect(formatUnits(2.5, 'en-US')).toBe('2.5')
  })
})

describe('unitsInputValue', () => {
  it('fills a number input without an exponent', () => {
    expect(unitsInputValue(0.00000001)).toBe('0.00000001')
    expect(unitsInputValue(10)).toBe('10')
    expect(unitsInputValue(null)).toBe('')
  })
})

/**
 * Intl separates the symbol from the digits with a non-breaking or narrow
 * no-break space depending on locale and ICU version. Asserting on the raw
 * string makes these tests fail on a Node upgrade rather than on a real
 * regression, so collapse every kind of space to a plain one.
 */
function normalize(value: string): string {
  // JS \s already covers U+00A0 and the narrow U+202F that Intl emits.
  return value.replace(/\s/g, ' ')
}

describe('resolveDisplayLocale', () => {
  it('honours an explicit number format over the currency', () => {
    expect(resolveDisplayLocale('dot_comma', 'USD')).toBe('de-DE')
    expect(resolveDisplayLocale('comma_dot', 'BRL')).toBe('en-US')
    expect(resolveDisplayLocale('space_comma', 'BRL')).toBe('fr-FR')
  })

  it('derives the locale from the currency when the format is auto', () => {
    expect(resolveDisplayLocale('auto', 'BRL')).toBe('pt-BR')
    expect(resolveDisplayLocale('auto', 'EUR')).toBe('de-DE')
    expect(resolveDisplayLocale('auto', 'JPY')).toBe('ja-JP')
    expect(resolveDisplayLocale('auto', 'INR')).toBe('en-IN')
    expect(resolveDisplayLocale('auto', 'RSD')).toBe('sr-RS')
    expect(resolveDisplayLocale('auto', 'MKD')).toBe('mk-MK')
    expect(resolveDisplayLocale('auto', 'HKD')).toBe('zh-HK')
    expect(resolveDisplayLocale('auto', 'TWD')).toBe('zh-TW')
    expect(resolveDisplayLocale('auto', 'ZAR')).toBe('en-ZA')
    expect(resolveDisplayLocale('auto', 'GEL')).toBe('en-GE')
    expect(resolveDisplayLocale('auto', 'ILS')).toBe('en-IL')
    expect(resolveDisplayLocale('auto', 'TZS')).toBe('en-TZ')
    expect(resolveDisplayLocale('auto', 'MAD')).toBe('de-DE')
    expect(resolveDisplayLocale('auto', 'ISK', 'pt-BR')).toBe('da-DK')
  })

  it('treats a missing number format like auto', () => {
    expect(resolveDisplayLocale(undefined, 'BRL')).toBe('pt-BR')
  })

  it('falls back when the currency is unknown or absent', () => {
    expect(resolveDisplayLocale('auto', 'XYZ')).toBe('en-US')
    expect(resolveDisplayLocale('auto', undefined)).toBe('en-US')
    expect(resolveDisplayLocale('auto', undefined, 'pt-BR')).toBe('pt-BR')
  })
})

describe('resolveDateOrder', () => {
  it('honours an explicit date format above everything else', () => {
    expect(resolveDateOrder('ymd', 'comma_dot', 'USD')).toBe('ymd')
    expect(resolveDateOrder('dmy', 'comma_dot', 'USD')).toBe('dmy')
    expect(resolveDateOrder('mdy', 'dot_comma', 'BRL')).toBe('mdy')
  })

  it('derives the order from the number format when the date format is auto', () => {
    expect(resolveDateOrder('auto', 'comma_dot', 'BRL')).toBe('mdy')
    expect(resolveDateOrder('auto', 'dot_comma', 'USD')).toBe('dmy')
    expect(resolveDateOrder('auto', 'space_comma', 'USD')).toBe('dmy')
  })

  it('falls back to the currency when both settings are auto', () => {
    expect(resolveDateOrder('auto', 'auto', 'USD')).toBe('mdy')
    expect(resolveDateOrder('auto', 'auto', 'BRL')).toBe('dmy')
    expect(resolveDateOrder('auto', 'auto', 'EUR')).toBe('dmy')
    expect(resolveDateOrder('auto', 'auto', 'INR')).toBe('dmy')
  })

  it('defaults to day-first when nothing is configured', () => {
    // Day-first covers the majority of the supported currency set, so it is
    // the safer default for a user who never opened the settings screen.
    expect(resolveDateOrder(undefined, undefined, undefined)).toBe('dmy')
  })
})

describe('resolveDateLocale', () => {
  it('picks the English regional variant that matches the order', () => {
    expect(resolveDateLocale('mdy', 'auto', 'USD', 'en')).toBe('en-US')
    expect(resolveDateLocale('dmy', 'auto', 'USD', 'en')).toBe('en-GB')
    expect(resolveDateLocale('ymd', 'auto', 'USD', 'en')).toBe('en-CA')
  })

  it('keeps a day-first language as itself, so month names stay translated', () => {
    // The whole point: a pt-BR user on the default order must not get
    // English month names.
    expect(resolveDateLocale('auto', 'auto', 'BRL', 'pt-BR')).toBe('pt-BR')
    expect(resolveDateLocale('dmy', 'auto', 'EUR', 'es')).toBe('es')
  })

  it('borrows an English proxy when a language is paired with a foreign order', () => {
    expect(resolveDateLocale('mdy', 'auto', 'BRL', 'pt-BR')).toBe('en-US')
    expect(resolveDateLocale('ymd', 'auto', 'BRL', 'pt-BR')).toBe('en-CA')
  })

  it('treats any en- variant as English', () => {
    expect(resolveDateLocale('dmy', 'auto', 'USD', 'en-GB')).toBe('en-GB')
  })
})

describe('formatCurrency', () => {
  it('renders an em dash for a missing value rather than "0"', () => {
    // A null balance means "unknown", and showing 0 would be a lie.
    expect(formatCurrency(null)).toBe('—')
    expect(formatCurrency(undefined)).toBe('—')
  })

  it('formats with the separators of the given locale', () => {
    expect(normalize(formatCurrency(1234.5, 'USD', 'en-US'))).toBe('$1,234.50')
    expect(normalize(formatCurrency(1234.5, 'BRL', 'pt-BR'))).toBe('R$ 1.234,50')
    expect(normalize(formatCurrency(1234.5, 'EUR', 'de-DE'))).toBe('1.234,50 €')
    expect(normalize(formatCurrency(100000, 'INR', 'en-IN'))).toBe('₹1,00,000.00')
  })

  it('keeps each currency at its own precision', () => {
    // Pinning two decimals would render yen as "￥1,000.00".
    expect(normalize(formatCurrency(1000, 'JPY', 'ja-JP'))).toBe('￥1,000')
    expect(normalize(formatCurrency(1000, 'CLP', 'es-CL'))).toBe('$1.000')
    expect(normalize(formatCurrency(1000, 'ISK', 'da-DK'))).toBe('1.000 ISK')
  })

  it('renders negatives with a sign', () => {
    expect(normalize(formatCurrency(-42, 'USD', 'en-US'))).toBe('-$42.00')
  })

  it('never renders a negative zero', () => {
    // -0 reaches this from a summed balance that cancels out. "-R$ 0,00" on a
    // dashboard reads as a bug to the user.
    expect(normalize(formatCurrency(-0, 'BRL', 'pt-BR'))).toBe('R$ 0,00')
    expect(normalize(formatCurrency(-0, 'USD', 'en-US'))).toBe('$0.00')
  })

  it('swallows sub-cent residue left by FX conversion instead of signing it', () => {
    expect(normalize(formatCurrency(-0.001, 'USD', 'en-US'))).toBe('$0.00')
    expect(normalize(formatCurrency(-0.004, 'USD', 'en-US'))).toBe('$0.00')
  })

  it('still signs a value that rounds to a real cent', () => {
    expect(normalize(formatCurrency(-0.006, 'USD', 'en-US'))).toBe('-$0.01')
  })

  it('applies the zero rule at the currency precision, not always two decimals', () => {
    // JPY has no minor unit, so anything under half a yen is zero here.
    expect(normalize(formatCurrency(-0.4, 'JPY', 'ja-JP'))).toBe('￥0')
  })

  it('falls back to USD in en-US when the locale is malformed', () => {
    // i18next reads ?lng= from the querystring, so a hand-typed URL can put
    // junk in here. Throwing would blank the whole screen.
    expect(normalize(formatCurrency(10, 'USD', 'not a locale'))).toBe('$10.00')
  })

  it('falls back when the currency code is malformed', () => {
    expect(normalize(formatCurrency(10, 'not-a-currency', 'en-US'))).toBe('$10.00')
  })

  it('treats an empty currency as USD', () => {
    expect(normalize(formatCurrency(10, '', 'en-US'))).toBe('$10.00')
  })

  it('defaults to USD in en-US with no options', () => {
    expect(normalize(formatCurrency(5))).toBe('$5.00')
  })

  it('formats zero without a sign', () => {
    expect(normalize(formatCurrency(0, 'USD', 'en-US'))).toBe('$0.00')
  })
})

describe('formatSignedAmount', () => {
  it('prefixes credits with + and debits with the minus sign', () => {
    expect(formatSignedAmount(100, 'credit', 'USD', 'en-US')).toBe('+$100.00')
    expect(formatSignedAmount(100, 'debit', 'USD', 'en-US')).toBe('\u2212$100.00')
  })

  it('writes a debit with the same minus sign as formatOutflow', () => {
    const debit = normalize(formatSignedAmount(120, 'debit', 'BRL', 'pt-BR'))
    expect(debit).toBe('\u2212R$ 120,00')
    expect(debit).toBe(normalize(formatOutflow(120, 'BRL', 'pt-BR')))
    expect(debit).not.toContain('-')
  })

  it('takes the sign from the type, not from a stored negative amount', () => {
    expect(formatSignedAmount(-100, 'debit', 'USD', 'en-US')).toBe('\u2212$100.00')
    expect(formatSignedAmount(-100, 'credit', 'USD', 'en-US')).toBe('+$100.00')
    // any type other than debit counts as positive, like the rule engine
    expect(formatSignedAmount(100, 'other', 'USD', 'en-US')).toBe('+$100.00')
  })

  it('leaves amounts that round to zero unsigned', () => {
    expect(formatSignedAmount(0, 'debit', 'USD', 'en-US')).toBe('$0.00')
    expect(formatSignedAmount(0.004, 'debit', 'USD', 'en-US')).toBe('$0.00')
    expect(formatSignedAmount(0, 'credit', 'USD', 'en-US')).toBe('$0.00')
    // Precision follows the currency: 0.4 JPY rounds to zero.
    expect(normalize(formatSignedAmount(0.4, 'debit', 'JPY', 'ja-JP'))).toBe(
      normalize(formatCurrency(0, 'JPY', 'ja-JP')),
    )
  })
})

describe('parseAmountInput', () => {
  it('reads comma decimals under a dot_comma locale', () => {
    expect(parseAmountInput('1,50', 'de-DE')).toBe(1.5)
    expect(parseAmountInput('1.234,56', 'de-DE')).toBe(1234.56)
    expect(parseAmountInput('1.500', 'de-DE')).toBe(1500)
  })

  it('reads dot decimals under a comma_dot locale', () => {
    expect(parseAmountInput('1.5', 'en-US')).toBe(1.5)
    expect(parseAmountInput('1,234.56', 'en-US')).toBe(1234.56)
  })

  it('reads space grouping under a space_comma locale', () => {
    expect(parseAmountInput('1 234,56', 'fr-FR')).toBe(1234.56)
    // Intl renders the group as NBSP/narrow-NBSP; typed input round-trips.
    expect(parseAmountInput('1\u00a0234,56', 'fr-FR')).toBe(1234.56)
    expect(parseAmountInput('1\u202f234,56', 'fr-FR')).toBe(1234.56)
  })

  it('keeps sign and defaults to en-US', () => {
    expect(parseAmountInput('-2.50')).toBe(-2.5)
    expect(parseAmountInput('-1.234,56', 'de-DE')).toBe(-1234.56)
  })

  it('accepts a bare fraction and a bare integer', () => {
    expect(parseAmountInput(',5', 'de-DE')).toBe(0.5)
    expect(parseAmountInput('.5', 'en-US')).toBe(0.5)
    expect(parseAmountInput('42', 'de-DE')).toBe(42)
  })

  it('rejects empty and non-numeric input with null, never NaN', () => {
    expect(parseAmountInput('', 'en-US')).toBeNull()
    expect(parseAmountInput('   ', 'en-US')).toBeNull()
    expect(parseAmountInput('abc', 'en-US')).toBeNull()
    expect(parseAmountInput('12abc', 'en-US')).toBeNull()
    expect(parseAmountInput('1.2.3', 'en-US')).toBeNull()
    expect(parseAmountInput('-', 'en-US')).toBeNull()
  })

  it('reads the other mark as the decimal point when it cannot be grouping (#2517)', () => {
    expect(parseAmountInput('5.25', 'ro-RO')).toBe(5.25)
    expect(parseAmountInput('10.25', 'de-DE')).toBe(10.25)
    expect(parseAmountInput('-0.5', 'pt-BR')).toBe(-0.5)
    expect(parseAmountInput('12,50', 'en-US')).toBe(12.5)
    // Three digits after it is still a thousands group, and two marks stay grouping.
    expect(parseAmountInput('1.500', 'ro-RO')).toBe(1500)
    expect(parseAmountInput('1,500', 'en-US')).toBe(1500)
    expect(parseAmountInput('1.234.567', 'de-DE')).toBe(1234567)
    expect(parseAmountInput('1,00,000', 'en-IN')).toBe(100000)
    // After a lone zero three digits are decimals too: "0.025" is a rate, not 25.
    expect(parseAmountInput('0.025', 'pt-BR')).toBe(0.025)
    expect(parseAmountInput('-0.025', 'de-DE')).toBe(-0.025)
    expect(parseAmountInput('0,025', 'en-US')).toBe(0.025)
    expect(parseAmountInput('0.025.000', 'pt-BR')).toBeNull()
    expect(parseAmountInput('01.500', 'pt-BR')).toBeNull()
    // A longer tail is a badly placed group, not a tiny amount.
    expect(parseAmountInput('0,0001', 'en-US')).toBeNull()
    // A dot under space grouping is still refused, not guessed (#1072).
    expect(parseAmountInput('5.25', 'fr-FR')).toBeNull()
    // Both marks: the locale decides, as before.
    expect(parseAmountInput('1.234,5', 'de-DE')).toBe(1234.5)
  })

  it('reads the minus sign and direction marks Intl writes (#2517)', () => {
    for (const locale of ['sv-SE', 'nb-NO', 'fi-FI', 'he-IL']) {
      expect(parseAmountInput(formatAmountInput(-5.25, locale), locale)).toBe(-5.25)
    }
    expect(parseAmountInput('\u22125,25', 'sv-SE')).toBe(-5.25)
  })

  it('survives a malformed locale', () => {
    expect(parseAmountInput('1.5', 'not a locale')).toBe(1.5)
  })

  it('refuses a thousands mark that is not followed by a full group', () => {
    // Saved as 12345 and 1250 before: a misplaced mark must not become another number.
    expect(parseAmountInput('1.2345', 'pt-BR')).toBeNull()
    expect(parseAmountInput('1.2345', 'de-DE')).toBeNull()
    expect(parseAmountInput('1.2345,67', 'pt-BR')).toBeNull()
    expect(parseAmountInput('12,5,0', 'en-US')).toBeNull()
    expect(parseAmountInput('1,2,3', 'en-US')).toBeNull()
    expect(parseAmountInput('1,23,456', 'en-US')).toBeNull()
    expect(parseAmountInput('1 234 5', 'fr-FR')).toBeNull()
    // A first group longer than the locale's groups is misplaced too.
    expect(parseAmountInput('1234.567', 'pt-BR')).toBeNull()
    expect(parseAmountInput('1234,567.5', 'en-US')).toBeNull()
    expect(parseAmountInput('.500', 'de-DE')).toBeNull()
    expect(parseAmountInput('123,456.78', 'en-IN')).toBeNull()
    expect(parseAmountInput('12,345.78', 'en-IN')).toBe(12345.78)
    expect(parseAmountInput('123,456.78', 'en-US')).toBe(123456.78)
    // Groups where the locale writes them still read, en-IN's included.
    expect(parseAmountInput('12.345', 'pt-BR')).toBe(12345)
    expect(parseAmountInput('1.234.567,89', 'pt-BR')).toBe(1234567.89)
    expect(parseAmountInput('1,234,567.89', 'en-US')).toBe(1234567.89)
    expect(parseAmountInput('12,34,567.89', 'en-IN')).toBe(1234567.89)
    expect(parseAmountInput('1 234 567,89', 'fr-FR')).toBe(1234567.89)
    expect(parseAmountInput('- 1 234,5', 'fr-FR')).toBe(-1234.5)
    // Spaces typed under a locale that does not group with them are dropped, as before.
    expect(parseAmountInput('1 234,56', 'pt-BR')).toBe(1234.56)
  })

  it('keeps reading the amounts QA confirmed on #2523', () => {
    expect(parseAmountInput('1.234,56', 'de-DE')).toBe(1234.56)
    expect(parseAmountInput('5,25', 'de-DE')).toBe(5.25)
    expect(parseAmountInput('1.200,50', 'de-DE')).toBe(1200.5)
    expect(parseAmountInput('9.876,5', 'ro-RO')).toBe(9876.5)
    expect(parseAmountInput('0,99', 'ro-RO')).toBe(0.99)
    expect(parseAmountInput('2.000,75', 'ro-RO')).toBe(2000.75)
    expect(parseAmountInput('1 234,56', 'fr-FR')).toBe(1234.56)
    expect(parseAmountInput('12,3', 'fr-FR')).toBe(12.3)
    expect(parseAmountInput('48,00', 'fr-FR')).toBe(48)
    expect(parseAmountInput('1,234.56', 'en-US')).toBe(1234.56)
  })
})

describe('readTypedAmount', () => {
  it('refuses a signed "1.234" too when the format is only a guess', () => {
    for (const text of ['-1.234', '-1,234', '\u22121.234', '- 1.234']) {
      expect(readTypedAmount(text, 'pt-BR', true)).toBeNull()
    }
    expect(readTypedAmount('-1.234', 'pt-BR')).toBe(-1234)
    expect(readTypedAmount('-1,23', 'pt-BR', true)).toBe(-1.23)
  })
})

describe('formatAmountInput', () => {
  it('writes the locale decimal separator without grouping', () => {
    expect(formatAmountInput(1234.56, 'de-DE')).toBe('1234,56')
    expect(formatAmountInput(1234.56, 'en-US')).toBe('1234.56')
    expect(formatAmountInput(1234.56, 'fr-FR')).toBe('1234,56')
  })

  it('round-trips through parseAmountInput', () => {
    for (const locale of ['en-US', 'de-DE', 'fr-FR']) {
      expect(parseAmountInput(formatAmountInput(9876.54, locale), locale)).toBe(9876.54)
    }
  })

  it('honours the fraction-digit cap', () => {
    expect(formatAmountInput(1 / 3, 'en-US', 6)).toBe('0.333333')
    expect(formatAmountInput(2, 'en-US')).toBe('2')
  })

  it('keeps the cents when a minimum is asked for', () => {
    // Money fields write both decimals: "129,90", never "129,9".
    expect(formatAmountInput(129.9, 'pt-BR', 2, 2)).toBe('129,90')
    expect(formatAmountInput(350, 'en-US', 2, 2)).toBe('350.00')
    expect(parseAmountInput(formatAmountInput(129.9, 'de-DE', 2, 2), 'de-DE')).toBe(129.9)
  })

  it('falls back to a dot format on a malformed locale', () => {
    expect(formatAmountInput(1.5, 'not a locale')).toBe('1.50')
    expect(formatAmountInput(0.075, 'not a locale', 4)).toBe('0.0750')
  })
})

describe('formatCompactNumber', () => {
  it('goes past millions to billions and trillions', () => {
    // Hand-built suffixes stopped at "M": ten billion read "10000.0M" and the
    // 56px axis clipped it to "0000.0M".
    expect(formatCompactNumber(9.9e9, 'en-US')).toBe('9.9B')
    expect(formatCompactNumber(1e10, 'en-US')).toBe('10B')
    expect(formatCompactNumber(1e13, 'en-US')).toBe('10T')
  })

  it('uses the locale forms', () => {
    expect(normalize(formatCompactNumber(9.9e9, 'pt-BR'))).toBe('9,9 bi')
    expect(normalize(formatCompactNumber(1e10, 'pt-BR'))).toBe('10 bi')
    expect(normalize(formatCompactNumber(1e13, 'pt-BR'))).toBe('10 tri')
  })

  it('keeps small ticks and the sign', () => {
    expect(formatCompactNumber(950, 'en-US')).toBe('950')
    expect(formatCompactNumber(12_500, 'en-US')).toBe('12.5K')
    expect(formatCompactNumber(-2_400_000, 'en-US')).toBe('-2.4M')
  })

  it('stays short enough for the axis at every magnitude', () => {
    for (const value of [9.9e9, 1e10, 1e13, -1e13]) {
      expect(normalize(formatCompactNumber(value, 'pt-BR')).length).toBeLessThanOrEqual(7)
    }
  })

  it('tells close ticks apart on a narrow range', () => {
    // A value chart scaled to its own min and max puts 1.00B to 1.04B on
    // the axis: one decimal turned every tick into "1B".
    const ticks = [1e9, 1.01e9, 1.02e9, 1.03e9, 1.04e9]
    const step = compactTickStep([1e9, 1.04e9])
    expect(ticks.map(v => formatCompactNumber(v, 'en-US', step))).toEqual([
      '1B', '1.01B', '1.02B', '1.03B', '1.04B',
    ])
    expect(ticks.map(v => normalize(formatCompactNumber(v, 'pt-BR', step)))).toEqual([
      '1 bi', '1,01 bi', '1,02 bi', '1,03 bi', '1,04 bi',
    ])
  })

  it('tells quarter steps apart', () => {
    const ticks = [1e9, 1.0025e9, 1.005e9, 1.0075e9, 1.01e9]
    const step = compactTickStep(ticks)
    expect(ticks.map(v => formatCompactNumber(v, 'en-US', step))).toEqual([
      '1B', '1.0025B', '1.005B', '1.0075B', '1.01B',
    ])
  })

  it('keeps the short form when the range is wide', () => {
    const step = compactTickStep([0, 1e10])
    expect(formatCompactNumber(7.5e9, 'en-US', step)).toBe('7.5B')
    expect(formatCompactNumber(0, 'en-US', step)).toBe('0')
    expect(compactTickStep([5e9, 5e9])).toBeUndefined()
    expect(compactTickStep([])).toBeUndefined()
  })
})

describe('formatCompactCurrency', () => {
  it('keeps a six-figure amount short enough for a chart tick', () => {
    // The full form is "-R$340,000.00": far past the width an axis tick gets,
    // which is what clipped the minus sign off a loan's balance chart.
    const compact = normalize(formatCompactCurrency(-340000, 'BRL', 'en-US'))
    expect(compact.length).toBeLessThan('-R$340,000.00'.length)
    expect(compact.startsWith('-')).toBe(true)
  })

  it('keeps the sign on every magnitude', () => {
    for (const value of [-1_500_000, -340_000, -1_200, -5]) {
      expect(normalize(formatCompactCurrency(value, 'USD', 'en-US')).startsWith('-')).toBe(true)
    }
  })

  it('leaves a whole amount without a zero decimal', () => {
    // Node 22 pads this to "R$20.0K" by default and Node 24 does not.
    expect(normalize(formatCompactCurrency(20000, 'BRL', 'en-US'))).toBe('R$20K')
    expect(normalize(formatCompactCurrency(20500, 'BRL', 'en-US'))).toBe('R$20.5K')
  })

  it('renders a null value as the empty-value glyph', () => {
    expect(formatCompactCurrency(null)).toBe('\u2014')
  })

  it('falls back to a dollar format on a malformed locale', () => {
    expect(normalize(formatCompactCurrency(1500, 'USD', 'not a locale'))).toBe('$1.5K')
  })
})

describe('formatOutflow', () => {
  it('writes money out with one minus sign', () => {
    expect(normalize(formatOutflow(1234.56, 'BRL', 'pt-BR'))).toBe('\u2212R$ 1.234,56')
    expect(formatOutflow(1234.56, 'USD', 'en-US')).toBe('\u2212$1,234.56')
  })

  it('writes outflows below zero as money back, never with two signs', () => {
    expect(normalize(formatOutflow(-65.14, 'BRL', 'pt-BR'))).toBe('+R$ 65,14')
    expect(formatOutflow(-65.14, 'USD', 'en-US')).toBe('+$65.14')
  })

  it('leaves amounts that round to zero unsigned', () => {
    expect(formatOutflow(0, 'USD', 'en-US')).toBe('$0.00')
    expect(formatOutflow(-0.004, 'USD', 'en-US')).toBe('$0.00')
    expect(normalize(formatOutflow(0.4, 'JPY', 'ja-JP'))).toBe(normalize(formatCurrency(0, 'JPY', 'ja-JP')))
  })

  it('keeps the sign on an amount half a unit from zero, which still formats as one unit', () => {
    expect(formatOutflow(-0.005, 'USD', 'en-US')).toBe('+$0.01')
    expect(formatOutflow(0.005, 'USD', 'en-US')).toBe('\u2212$0.01')
    expect(normalize(formatOutflow(-0.5, 'JPY', 'ja-JP'))).toBe(`+${normalize(formatCurrency(1, 'JPY', 'ja-JP'))}`)
  })
})

describe('roundHalfUp', () => {
  it('rounds half up on the decimal digits', () => {
    expect(roundHalfUp(1.005, 2)).toBe(1.01)
    expect(roundHalfUp(1.0049999, 2)).toBe(1)
    expect(roundHalfUp(-10.255, 2)).toBe(-10.26)
  })

  it('keeps a value below 1e-6 when the places reach it', () => {
    // String(1e-7) is "1e-7": read as text it lost its digits and became 0.
    expect(roundHalfUp(1e-7, 8)).toBe(1e-7)
    expect(roundHalfUp(9e-7, 6)).toBe(0.000001)
    expect(roundHalfUp(-3e-8, 8)).toBe(-3e-8)
  })

  it('still rounds a tiny value to zero at fewer places', () => {
    expect(roundHalfUp(1e-7, 2)).toBe(0)
    expect(roundHalfUp(4e-7, 6)).toBe(0)
  })

  it('rounds a tiny value once, not again after spelling it out', () => {
    // toFixed(7) wrote 0.00000046 as 0.0000005, which then rounded up.
    expect(roundHalfUp(0.00000046, 6)).toBe(0)
    expect(roundHalfUp(0.0000000049, 8)).toBe(0)
    expect(roundHalfUp(0.0000000146, 8)).toBe(0.00000001)
    expect(roundHalfUp(0.00000055, 6)).toBe(0.000001)
  })
})
