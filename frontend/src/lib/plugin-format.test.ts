import { describe, expect, it } from 'vitest'

import { intervalLabel, repositoryLinkLabel } from './plugin-format'

describe('intervalLabel', () => {
  it('names a schedule in the largest whole unit, in the UI language', () => {
    expect(intervalLabel(15, 'en')).toBe('15 minutes')
    expect(intervalLabel(60, 'en')).toBe('1 hour')
    expect(intervalLabel(90, 'en')).toBe('90 minutes')
    expect(intervalLabel(10080, 'en')).toBe('7 days')
    expect(intervalLabel(120, 'pt-BR')).toBe('2 horas')
  })
})

describe('repositoryLinkLabel', () => {
  const REPO = 'https://github.com/Maria/casa'
  it.each([
    [`${REPO}/pull/21`, '#21'],
    [`${REPO.toLowerCase()}/issues/3`, '#3'],
    [`${REPO}/compare/v0.5.0...v0.6.0`, 'v0.5.0...v0.6.0'],
    [`${REPO}/pull/21/files`, null],
    [`${REPO}-fork/pull/21`, null],
    ['https://acme.example/pull/21', null],
  ])('%s reads as %s', (href, label) => {
    expect(repositoryLinkLabel(href, REPO)).toBe(label)
  })
})
