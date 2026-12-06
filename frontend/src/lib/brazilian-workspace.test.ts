import { describe, expect, it } from 'vitest'

import { isBrazilianWorkspace } from '@/lib/brazilian-workspace'

describe('isBrazilianWorkspace', () => {
  it('follows the country the workspace files in when it has one', () => {
    expect(isBrazilianWorkspace({ tax_jurisdiction: 'BR', default_currency: 'USD' })).toBe(true)
    expect(isBrazilianWorkspace({ tax_jurisdiction: 'br', default_currency: 'USD' })).toBe(true)
    expect(isBrazilianWorkspace({ tax_jurisdiction: 'PT', default_currency: 'BRL' })).toBe(false)
  })

  it('goes by a BRL currency when no country is set', () => {
    expect(isBrazilianWorkspace({ tax_jurisdiction: null, default_currency: 'BRL' })).toBe(true)
    expect(isBrazilianWorkspace({ tax_jurisdiction: '', default_currency: 'brl' })).toBe(true)
    expect(isBrazilianWorkspace({ tax_jurisdiction: null, default_currency: 'EUR' })).toBe(false)
  })

  it('is false without a workspace', () => {
    expect(isBrazilianWorkspace(null)).toBe(false)
    expect(isBrazilianWorkspace(undefined)).toBe(false)
  })
})
