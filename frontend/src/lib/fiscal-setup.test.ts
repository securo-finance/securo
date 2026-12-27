import { describe, expect, it } from 'vitest'

import { certificateState, fiscalError, issuerSays, percentageValue } from '@/lib/fiscal-setup'

const DAY = 24 * 60 * 60 * 1000
const NOW = Date.UTC(2026, 0, 1)

describe('certificateState', () => {
  it.each([
    [31, 'valid'],
    [30, 'expiring'],
    [1, 'expiring'],
    [0, 'expired'],
    [-1, 'expired'],
  ])('%i days left is %s', (days, state) => {
    expect(certificateState(new Date(NOW + days * DAY).toISOString(), NOW)).toBe(state)
  })

  it('says nothing about one without a date', () => {
    expect(certificateState(null, NOW)).toBe('valid')
  })
})

describe('issuerSays', () => {
  const t = (key: string, fallback?: string) =>
    ({ known: 'Known', 'fiscalDocuments.setup.checkField': 'Check this' })[key] ?? fallback ?? key
  it.each([
    ['known', 'Known'],
    // An issuer from outside writes its own words, and they are what helps.
    ['Your tax number is missing.', 'Your tax number is missing.'],
    // A key nobody translated helps no one.
    ['other.issuer.missing', 'Check this'],
  ])('%j is said as %j', (message, said) => {
    expect(issuerSays(t, message)).toBe(said)
  })
})

describe('percentageValue', () => {
  const read = (value: string) => {
    const parsed = Number(value.trim().replace(',', '.'))
    return Number.isNaN(parsed) ? null : parsed
  }
  it.each([
    ['', ''],
    ['0', '0'],
    ['6,5', '6.5'],
    ['6,54 %', '6.54'],
    ['100', '100'],
    ['100,01', null],
    ['-1', null],
    ['6,543', null],
    ['six', null],
  ])('%j is %j', (typed, value) => {
    expect(percentageValue(typed, read)).toBe(value)
  })
})

describe('fiscalError', () => {
  const refused = (status: number, detail?: unknown) => ({
    isAxiosError: true,
    response: { status, data: { detail } },
  })
  it.each([
    [refused(413), 'fiscalDocuments.certificate.error.too_large', 'certificate'],
    [
      refused(400, { code: 'invalid_credential', reason: 'expired', field: 'certificate' }),
      'fiscalDocuments.certificate.error.expired',
      'certificate',
    ],
    [
      refused(400, { code: 'invalid_credential', reason: 'something new', field: 'certificate' }),
      'fiscalDocuments.certificate.error.rejected',
      'certificate',
    ],
    [refused(400, { code: 'invalid_config', field: 'nbs' }), 'fiscalDocuments.setup.checkField', 'nbs'],
    [refused(400, { code: 'invalid_tax_id:cnpj:length' }), 'payees.invalidTaxId', 'tax:cnpj'],
    [refused(500), 'fiscalDocuments.setup.saveFailed', undefined],
    [new Error('x'), 'fiscalDocuments.setup.saveFailed', undefined],
  ])('%#', (error, key, field) => {
    const said = fiscalError(error)
    expect(said.key).toBe(key)
    expect(said.field).toBe(field)
  })
})
