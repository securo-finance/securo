import { describe, expect, it } from 'vitest'
import { isAppLink, isNavigateResult } from './agent-navigation'

describe('isAppLink', () => {
  it.each([
    '/reports?tab=cashflow',
    '/accounts/3f1c2a7e-9b4d-4c1e-8a2f-6d5e4b3c2a10',
    '/transactions?category=a%2Fb#top',
    '/',
  ])('keeps %s inside Securo', (href) => {
    expect(isAppLink(href)).toBe(true)
  })

  it.each([
    undefined,
    '',
    'https://evil.example',
    'reports',
    '//evil.example',
    '/\\evil.example',
    '/\\/evil.example',
    '/\t/evil.example',
    '/\n/evil.example',
    '/\r/evil.example',
    '//a.securo.invalid/reports',
    '//b.securo.invalid/reports',
    '/\\a.securo.invalid/reports',
  ])('treats %j as another site', (href) => {
    expect(isAppLink(href)).toBe(false)
  })
})

describe('isNavigateResult', () => {
  const page = { kind: 'navigate', page: 'reports', title: 'Reports', filters: {}, label: 'Open', open: false }

  it('accepts a page inside Securo', () => {
    expect(isNavigateResult('show_page', { ...page, url: '/reports?tab=cashflow' })).toBe(true)
  })

  it('refuses a url the browser resolves to another site', () => {
    expect(isNavigateResult('show_page', { ...page, url: '/\\evil.example' })).toBe(false)
  })
})
