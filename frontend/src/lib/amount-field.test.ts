import { describe, expect, it } from 'vitest'
import { MAX_STORED_AMOUNT, readAmountField } from '@/lib/amount-field'

describe('readAmountField', () => {
  it('reads the display format, not the browser one', () => {
    expect(readAmountField('10,25', 'pt-BR')).toEqual({ value: 10.25, error: null })
    expect(readAmountField('1.234,56', 'pt-BR')).toEqual({ value: 1234.56, error: null })
    expect(readAmountField('1,234.56', 'en-US')).toEqual({ value: 1234.56, error: null })
  })

  it('never reads "10.25" under pt-BR as 1025', () => {
    // A lone mark followed by two digits is the decimal point (#2517).
    expect(readAmountField('10.25', 'pt-BR').value).toBe(10.25)
    // A misplaced group is refused (#2552).
    expect(readAmountField('10.2500', 'pt-BR')).toEqual({ value: null, error: 'invalid' })
  })

  it('leaves an empty field without a value or an error', () => {
    expect(readAmountField('', 'pt-BR')).toEqual({ value: null, error: null })
    expect(readAmountField('   ', 'en-US')).toEqual({ value: null, error: null })
  })

  it('refuses text, more than two decimals and amounts past the column', () => {
    expect(readAmountField('abc', 'en-US').error).toBe('invalid')
    expect(readAmountField('10,255', 'de-DE').error).toBe('invalid')
    expect(readAmountField('0.001', 'en-US').error).toBe('invalid')
    // Trailing zeros read as two decimals once a number, but were typed as four.
    expect(readAmountField('10,2500', 'pt-BR').error).toBe('invalid')
    expect(readAmountField('10.2500', 'en-US').error).toBe('invalid')
    // Past the column, though Number() rounds it down to the largest stored amount.
    expect(readAmountField('9999999999999.991', 'en-US').error).toBe('invalid')
  })

  it('counts only the digits after the decimal mark', () => {
    // A pasted direction mark is dropped by the parser, so it is not a decimal.
    expect(readAmountField('10.25\u200f', 'en-US')).toEqual({ value: 10.25, error: null })
    expect(readAmountField('10,25 ', 'pt-BR')).toEqual({ value: 10.25, error: null })
    expect(readAmountField('10000000000000', 'en-US').error).toBe('tooLarge')
    expect(readAmountField(String(MAX_STORED_AMOUNT), 'en-US').value).toBe(MAX_STORED_AMOUNT)
  })

  it('takes a negative amount unless told not to', () => {
    expect(readAmountField('-10000', 'en-US')).toEqual({ value: -10000, error: null })
    expect(readAmountField('-5', 'en-US', { allowNegative: false })).toEqual({ value: null, error: 'negative' })
    expect(readAmountField('0', 'en-US', { allowNegative: false })).toEqual({ value: 0, error: null })
  })
})
