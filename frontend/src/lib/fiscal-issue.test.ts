import { AxiosError, type AxiosResponse } from 'axios'
import { describe, expect, it } from 'vitest'

import {
  cancelRefusalOf,
  fieldOfMissing,
  isGoodCancelText,
  issueError,
  mainDocument,
  nextCheck,
  refusalOf,
  splitTaxId,
  standsInTheWay,
  startsAnother,
} from '@/lib/fiscal-issue'
import type { FiscalDocument, FiscalIssuer } from '@/types'

const issuer = {
  key: 'nfse-nacional',
  item_codes: ['service_code', 'nbs', 'tax_class'],
} as FiscalIssuer

const document = (patch: Partial<FiscalDocument> = {}): FiscalDocument => ({
  id: 'doc-1',
  competence_date: null,
  invoice_id: 'inv-1',
  issuer: 'nfse-nacional',
  document_type: 'nfse',
  document_name: 'NFS-e',
  environment: 'test',
  status: 'issued',
  series: '1',
  number: 1,
  external_id: null,
  document_number: null,
  verification_url: null,
  refusals: [],
  files: [
    { id: 'f-1', format: 'pdf', filename: 'a.pdf' },
    { id: 'f-0', format: 'xml', filename: 'a.xml' },
  ],
  customer_name: null,
  currency: 'BRL',
  total: '100.00',
  created_at: '2026-12-27T12:00:00Z',
  requested_at: '2026-12-27T12:00:00Z',
  issued_at: null,
  cancelled_at: null,
  can_cancel: true,
  cancel_requested_at: null,
  cancel_reason: null,
  cancel_refusals: [],
  ...patch,
})

describe('fieldOfMissing', () => {
  it.each([
    ['config.service_code', 'details.service_code'],
    ['items.2.fiscal_refs.nbs', 'details.nbs'],
    ['details.iss_rate', 'details.iss_rate'],
    ['counterparty.tax_ids', 'counterparty.tax_ids'],
    ['config.municipality', 'setup'],
    ['config.certificate', 'setup'],
    ['issuer.tax_ids', 'setup'],
    ['total', null],
    ['competence_date', null],
  ])('sends %s to %s', (field, where) => {
    expect(fieldOfMissing(issuer, field)).toBe(where)
  })
})

describe('refusalOf', () => {
  it('knows the ones a person can act on, and where', () => {
    expect(refusalOf('E0206')).toEqual({ reason: 'customerTaxId', fix: 'form' })
    expect(refusalOf('E0160')).toEqual({ reason: 'simples', fix: 'setup' })
    expect(refusalOf('E1203')).toEqual({ reason: 'certificate', fix: 'setup' })
    expect(refusalOf('unavailable')).toEqual({ reason: 'unavailable', fix: 'form' })
    expect(refusalOf('E0699')).toEqual({ reason: 'federalWithholding', fix: 'form' })
  })

  it('says so when it is one nobody described', () => {
    expect(refusalOf('E9999')).toEqual({ reason: 'other', fix: 'form' })
  })
})

describe('mainDocument', () => {
  it('puts a real document before a newer test', () => {
    const test = document({ id: 'test' })
    const real = document({ id: 'real', environment: 'production' })
    expect(mainDocument([test, real])?.id).toBe('real')
  })

  it('is the newest otherwise', () => {
    expect(mainDocument([document({ id: 'b' }), document({ id: 'a' })])?.id).toBe('b')
    expect(mainDocument([])).toBeUndefined()
  })
})

describe('startsAnother', () => {
  it('offers to issue while there is none in this environment', () => {
    expect(startsAnother([], 'test')).toBe(true)
    expect(startsAnother([document()], 'production')).toBe(true)
  })

  it('never offers over a document that is there or on its way', () => {
    expect(startsAnother([document()], 'test')).toBe(false)
    expect(startsAnother([document({ status: 'unknown' })], 'test')).toBe(false)
    expect(startsAnother([document({ environment: 'production' })], 'test')).toBe(false)
  })

  it('leaves a refused one to its own action', () => {
    expect(startsAnother([document({ status: 'refused' })], 'test')).toBe(false)
  })
})

describe('nextCheck', () => {
  const now = Date.parse('2026-12-27T12:00:30Z')

  it('looks often at first and less after', () => {
    expect(nextCheck([document({ status: 'pending' })], now)).toBe(4000)
    expect(nextCheck([document({ status: 'pending' })], now + 10 * 60_000)).toBe(20000)
  })

  it('stops once there is nothing to wait for', () => {
    expect(nextCheck([document()], now)).toBe(false)
    expect(nextCheck([document({ status: 'refused' })], now)).toBe(false)
  })

  it('waits for the files of one just issued, but not forever', () => {
    const bare = document({ files: [], issued_at: '2026-12-27T12:00:00Z' })
    expect(nextCheck([bare], now)).toBe(4000)
    expect(nextCheck([bare], now + 60 * 60_000)).toBe(false)
  })

  it('waits for the PDF of an NFS-e when only the XML is there', () => {
    const xml = { id: 'f-1', format: 'xml', filename: 'n.xml' }
    const half = document({ files: [xml], issued_at: '2026-12-27T12:00:00Z' })
    expect(nextCheck([half], now)).toBe(4000)
    expect(nextCheck([{ ...half, document_type: 'other' }], now)).toBe(false)
    expect(nextCheck([half], now + 60 * 60_000)).toBe(false)
  })
})

describe('cancelling', () => {
  const now = Date.parse('2026-12-27T12:00:30Z')
  const asked = '2026-12-27T12:00:00Z'

  it('keeps looking until the answer comes', () => {
    const waiting = document({ cancel_requested_at: asked })
    expect(nextCheck([waiting], now)).toBe(4000)
    expect(nextCheck([waiting], now + 10 * 60_000)).toBe(20000)
  })

  it('waits for the receipt of one just cancelled, but not forever', () => {
    const cancelled = document({ status: 'cancelled', cancelled_at: asked })
    expect(nextCheck([cancelled], now)).toBe(4000)
    expect(nextCheck([cancelled], now + 60 * 60_000)).toBe(false)
    const receipt = { id: 'f-2', format: 'cancellation', filename: 'c.xml' }
    expect(nextCheck([{ ...cancelled, files: [receipt] }], now)).toBe(false)
  })

  it.each([
    ['E0822', 'deadline', 'city'],
    ['E0844', 'blocked', 'city'],
    ['E0840', 'underReview', null],
    ['invalid_credential', 'certificate', 'setup'],
    ['E9999', 'other', null],
  ])('explains %s as %s', (code, reason, path) => {
    expect(cancelRefusalOf(code)).toEqual({ reason, path })
  })

  it('takes only what the government takes as a reason', () => {
    const good = (text: string) => isGoodCancelText('nfse-nacional', text)
    expect(good('O serviço não foi prestado.')).toBe(true)
    expect(good('   too short     ')).toBe(false)
    expect(good('Услуга не была оказана клиенту')).toBe(false)
    expect(isGoodCancelText('another', 'Wrong')).toBe(true)
  })

  it('finds only a real one standing in the way of voiding', () => {
    const real = document({ id: 'real', environment: 'production' })
    expect(standsInTheWay([document(), real])?.id).toBe('real')
    expect(standsInTheWay([document()])).toBeUndefined()
    expect(standsInTheWay([{ ...real, status: 'cancelled' }])).toBeUndefined()
  })
})

describe('splitTaxId', () => {
  it('tells a CPF from a CNPJ and removes the other', () => {
    expect(splitTaxId('529.982.247-25', ['cnpj', 'email'])).toEqual([
      { kind: 'cpf', value: '529.982.247-25' },
      { kind: 'cnpj', value: '' },
    ])
    expect(splitTaxId('11.222.333/0001-81', [])).toEqual([{ kind: 'cnpj', value: '11.222.333/0001-81' }])
  })

  it('takes a CNPJ with letters', () => {
    expect(splitTaxId('12.ABC.345/01DE-35', [])[0].kind).toBe('cnpj')
  })

  it('removes what is there when emptied', () => {
    expect(splitTaxId(' ', ['cpf', 'ein'])).toEqual([{ kind: 'cpf', value: '' }])
  })
})

describe('issueError', () => {
  const failed = (status: number, detail: unknown) =>
    new AxiosError('x', undefined, undefined, undefined, { status, data: { detail } } as AxiosResponse)

  it('reads what the server says', () => {
    expect(issueError(failed(409, { code: 'already_requested' })).code).toBe('already_requested')
    expect(issueError(failed(422, { code: 'missing_data', fields: [] })).code).toBe('missing_data')
    expect(issueError(failed(422, [{ msg: 'too long' }])).code).toBe('rejected')
  })

  it('sends a bad certificate to the settings, saying why', () => {
    expect(issueError(failed(400, { code: 'invalid_credential', reason: 'expired' }))).toEqual({
      code: 'needs_setup',
      message: 'fiscalDocuments.certificate.error.expired',
    })
    expect(issueError(failed(409, { code: 'not_set_up' })).code).toBe('needs_setup')
  })

  it('never takes silence for a refusal', () => {
    expect(issueError(new AxiosError('Network Error')).code).toBe('no_answer')
    expect(issueError(failed(502, 'Bad gateway')).code).toBe('no_answer')
  })
})
