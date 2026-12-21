import { describe, expect, it } from 'vitest'
import { parsePercent, percentToRate, rateToPercent, taxForRate } from './withholding'

describe('taxForRate', () => {
  // The same cases as the backend's `test_tax_for_rate`
  // (backend/tests/test_rule_link_to_asset.py).
  it.each([
    [85, '15%', 'net', 15],
    [10, '15%', 'net', 1.76], // 11.7647 → 11.76
    [0.05, '15%', 'net', 0.01], // 0.0588 → 0.06
    [0.01, '15%', 'net', 0], // 0.01176 → 0.01: too small to tax
    [70, '30%', 'net', 30],
    [1234.56, '17.5%', 'net', 261.88], // 1496.4363 → 1496.44
    [100, '15%', 'gross', 15],
    [11.75, '15%', 'gross', 1.76], // 1.7625 → 1.76
    [0.1, '15%', 'gross', 0.02], // 0.015 → 0.02, half up
  ] as const)('%s at %s on a %s amount is %s', (amount, percent, basis, tax) => {
    const rate = parsePercent(percent, 'en-US')!
    expect(taxForRate(amount, rate, basis)).toBe(tax)
  })

  it('keeps the cents of a large amount exact', () => {
    // 9 999 999 999.99 ÷ 0.85, where a float would lose the last cent.
    expect(taxForRate(9_999_999_999.99, parsePercent('15%', 'en-US')!, 'net')).toBe(1_764_705_882.35)
  })
})

describe('parsePercent', () => {
  it('reads the percent in the display locale, like any other number', () => {
    expect(parsePercent('15%', 'en-US')).toBe(15)
    expect(parsePercent('15.2222%', 'en-US')).toBe(15.2222)
    expect(parsePercent(' 15,2222 % ', 'pt-BR')).toBe(15.2222)
    // A dot groups thousands in pt-BR, and this one is misplaced.
    expect(parsePercent('15.2222%', 'pt-BR')).toBeNull()
  })

  it('says an amount is not a percent', () => {
    expect(parsePercent('15', 'en-US')).toBeUndefined()
    expect(parsePercent('', 'en-US')).toBeUndefined()
  })

  it('refuses what is out of bounds or has more than six decimals', () => {
    expect(parsePercent('0%', 'en-US')).toBe(0)
    for (const text of ['100%', '120%', '-5%', 'abc%', '%', '15.2222222%']) {
      expect(parsePercent(text, 'en-US')).toBeNull()
    }
  })
})

describe('rates as the API stores them', () => {
  it('turns a percent into a rate and back', () => {
    for (const [percent, rate] of [[15, '0.15'], [17.5, '0.175'], [15.222222, '0.15222222'], [0.000001, '0.00000001'], [10, '0.1']] as const) {
      expect(percentToRate(percent)).toBe(rate)
      expect(rateToPercent(rate)).toBe(percent)
    }
    expect(rateToPercent(null)).toBeNull()
  })
})
