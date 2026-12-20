import { describe, expect, it } from 'vitest'

import { relocaleAmount, relocaleDraft, unreadableAmount } from './amount-bounds'

describe('relocaleAmount', () => {
  it.each([
    ['1,000', 'en-US', 'de-DE', 2, '1000'],
    ['60,000.5', 'en-US', 'pt-BR', 2, '60000,5'],
    ['1.234,5', 'de-DE', 'en-US', 2, '1234.5'],
    ['1.234567', 'en-US', 'pt-BR', 6, '1,234567'],
    ['-0.5', 'en-US', 'de-DE', 6, '-0,5'],
  ])('writes %s from %s in %s with the same number', (text, from, to, places, expected) => {
    expect(relocaleAmount(text, from, to, places)).toBe(expected)
  })

  it.each([
    ['1.234', 'en-US', 'de-DE'],
    ['10,555', 'pt-BR', 'en-US'],
    ['12,5,0', 'en-US', 'de-DE'],
    ['abc', 'en-US', 'de-DE'],
    // en-IN puts at most two digits before an inner group, so "123,456" is
    // misplaced there; de-DE groups by threes and would read "123.456".
    ['123,456', 'en-IN', 'de-DE'],
    ['123,456', 'en-IN', 'de-CH'],
  ])('keeps %s from %s unreadable in %s', (text, from, to) => {
    expect(unreadableAmount(text, from)).toBe(true)
    expect(unreadableAmount(relocaleAmount(text, from, to), to)).toBe(true)
  })

  it('leaves empty text and an unchanged locale alone', () => {
    expect(relocaleAmount('', 'en-US', 'de-DE')).toBe('')
    expect(relocaleAmount('1,000', 'en-US', 'en-US')).toBe('1,000')
  })
})

describe('relocaleDraft', () => {
  it.each([
    ['1 2', 'en-US'],
    ['1 2', 'de-DE'],
    ['1\u00a02', 'en-US'],
    ['12 34', 'de-DE'],
  ])('marks %s typed under fr-FR as stale in %s, where it would read', (text, to) => {
    expect(unreadableAmount(text, 'fr-FR')).toBe(true)
    const { text: rewritten, stale } = relocaleDraft(text, 'fr-FR', to)
    expect(unreadableAmount(rewritten, to)).toBe(false)
    expect(stale).toBe(true)
  })

  it.each([
    ['1,000', 'en-US', 'de-DE'],
    ['1.234', 'en-US', 'de-DE'],
    ['', 'fr-FR', 'en-US'],
  ])('does not mark %s from %s in %s', (text, from, to) => {
    expect(relocaleDraft(text, from, to).stale).toBe(false)
  })
})
