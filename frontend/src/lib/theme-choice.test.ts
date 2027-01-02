import { describe, expect, it } from 'vitest'
import { themeChoice } from './theme-choice'

describe('themeChoice', () => {
  it('keeps a known theme', () => {
    expect(themeChoice('light')).toBe('light')
    expect(themeChoice('system')).toBe('system')
  })

  it('treats an unknown or missing theme as the light default', () => {
    expect(themeChoice(undefined)).toBe('light')
    expect(themeChoice('sepia')).toBe('light')
    expect(themeChoice('__proto__')).toBe('light')
  })
})
