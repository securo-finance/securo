import { describe, expect, it } from 'vitest'

import { parseColor } from './color'

describe('parseColor', () => {
  it('reads a six-digit hex, with or without the #, as lowercase #rrggbb', () => {
    expect(parseColor('#E1B99D')).toBe('#e1b99d')
    expect(parseColor('e1b99d')).toBe('#e1b99d')
    expect(parseColor('  #e1b99d  ')).toBe('#e1b99d')
  })

  it('expands a three-digit hex', () => {
    expect(parseColor('#abc')).toBe('#aabbcc')
    expect(parseColor('F0A')).toBe('#ff00aa')
  })

  it('reads rgb() and bare comma-separated channels', () => {
    expect(parseColor('rgb(225, 185, 157)')).toBe('#e1b99d')
    expect(parseColor('RGB(225,185,157)')).toBe('#e1b99d')
    expect(parseColor('225, 185, 157')).toBe('#e1b99d')
    expect(parseColor('0,0,0')).toBe('#000000')
    expect(parseColor('255, 255, 255')).toBe('#ffffff')
  })

  it('rejects anything else', () => {
    for (const bad of [
      '',
      '#',
      '#e1b99',
      '#e1b99d0',
      '#ggg',
      'rgb(256, 0, 0)',
      'rgb(1, 2)',
      '1, 2, 3, 4',
      'rgb(1.5, 2, 3)',
      '-1, 2, 3',
      'red',
    ]) {
      expect(parseColor(bad), bad).toBeNull()
    }
  })
})
