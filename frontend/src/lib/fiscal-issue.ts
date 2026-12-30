import { isAxiosError } from 'axios'

import { fiscalError } from '@/lib/fiscal-setup'
import type {
  FiscalConfigField,
  FiscalDocument,
  FiscalEnvironment,
  FiscalIssuer,
  FiscalTaxId,
} from '@/types'

/**
 * Issuing a fiscal document from an invoice: what to ask, where to fix what is
 * missing or was refused, and how long to keep an eye on it.
 *
 * As in `fiscal-setup.ts`, the fields of an issuer are described here; one that
 * isn't described still gets a plain text field for whatever it says is missing.
 */

const NFSE = 'nfse-nacional'
const LABELS = 'fiscalDocuments.nfse.'

/** Where a document keeps what it says of the client, besides the name and the tax ids. */
export const CLIENT_DETAILS = 'counterparty.details.'
export const BRAZILIAN_ADDRESS = ['postal_code', 'street', 'number', 'complement', 'district', 'municipality']
export const ADDRESS_ABROAD = ['city', 'region', 'postal_code', 'street', 'number', 'complement', 'district']

/** Kept with the client, and asked with the money: what they withhold. */
const WITHHELD = ['federal_withholding', 'irrf_rate', 'social_withheld', 'inss_rate']
export const isWithheld = (key: string) => WITHHELD.some((part) => key === CLIENT_DETAILS + part)

const field = (
  key: string,
  kind: FiscalConfigField['kind'],
  rest: Partial<FiscalConfigField> = {},
): FiscalConfigField => {
  const [group, name] = key.startsWith('counterparty.details.')
    ? ['customer', key.slice('counterparty.details.'.length)]
    : ['details', key.replace('details.', '')]
  return { key, kind, label: `${LABELS}${group}.${name}`, required: false, choices: [], ...rest }
}

const NFSE_FIELDS = [
  field('counterparty.name', 'text', { label: 'payees.name' }),
  field('counterparty.details.postal_code', 'text'),
  field('counterparty.details.street', 'text'),
  field('counterparty.details.number', 'text'),
  field('counterparty.details.complement', 'text'),
  field('counterparty.details.district', 'text'),
  field('counterparty.details.municipality', 'lookup', { label: `${LABELS}config.municipality` }),
  field('counterparty.details.city', 'text', { label: `${LABELS}config.municipality` }),
  field('counterparty.details.region', 'text'),
  field('counterparty.details.no_tax_id_reason', 'select', { choices: ['1', '2'] }),
  field('counterparty.details.federal_withholding', 'boolean'),
  field('counterparty.details.irrf_rate', 'percentage'),
  field('counterparty.details.social_withheld', 'boolean'),
  field('counterparty.details.inss_rate', 'percentage'),
  field('details.exchange_rate', 'percentage'),
  field('details.iss_withheld', 'boolean'),
  field('details.iss_rate', 'percentage'),
  field('details.service_municipality', 'lookup'),
  field('details.iss_treatment', 'select', { required: true, choices: ['taxed', 'export'] }),
  field('details.service_mode', 'select', { choices: ['1', '2', '3', '4', '5'] }),
  field('details.relationship', 'select', { choices: ['0', '1', '2', '3', '4', '5', '6'] }),
]

export const isNfse = (issuer: FiscalIssuer) => issuer.key === NFSE

/** How to ask for one field, by the name the server gives it. */
export function issueField(issuer: FiscalIssuer, key: string): FiscalConfigField {
  const known = isNfse(issuer) && NFSE_FIELDS.find((each) => each.key === key)
  if (known) return known
  const code = issuer.config_fields.find((each) => `details.${each.key}` === key)
  return code ? { ...code, key } : { key, kind: 'text', label: key, required: false, choices: [] }
}

/**
 * Where something missing is filled in: a field of the form, by its key, or
 * "setup" for what belongs to the company. Null is for what only the invoice
 * itself changes.
 */
export function fieldOfMissing(issuer: FiscalIssuer, at: string): string | null {
  const code = /^(?:config|items\.\d+\.fiscal_refs)\.(.+)$/.exec(at)?.[1]
  // Any document may say another code than the usual one.
  if (code && issuer.item_codes.includes(code)) return `details.${code}`
  if (at.startsWith('config.') || at.startsWith('issuer.')) return 'setup'
  return /^(details|counterparty)\./.test(at) ? at : null
}

/** A CPF or a CNPJ, by its length, as changes to what the client has. */
export function splitTaxId(typed: string, saved: string[]): FiscalTaxId[] {
  const value = typed.trim()
  const kind = value.replace(/\W/g, '').length > 11 ? 'cnpj' : 'cpf'
  return ['cpf', 'cnpj']
    .filter((each) => (value && each === kind) || saved.includes(each))
    .map((each) => ({ kind: each, value: each === kind ? value : '' }))
    .sort((a, b) => Number(!a.value) - Number(!b.value))
}

// --- Refusals ----------------------------------------------------------------

export type RefusalFix = 'form' | 'setup' | null

const range = (from: number, to: number) =>
  Array.from({ length: to - from + 1 }, (_, step) => `E${String(from + step).padStart(4, '0')}`)

/** The government's codes a person can act on (annex I of the DPS layout, 1.02). */
const NFSE_REFUSALS: [string, RefusalFix, string[]][] = [
  ['customerTaxId', 'form', ['E0188', 'E0190', 'E0206', 'E0207']],
  ['customerAddress', 'form', ['E0235', ...range(237, 239), 'E0241', ...range(243, 245), 'E0653']],
  ['companyCity', 'setup', ['E0041', 'E0082', 'E0084']],
  ['cityNotOpen', null, ['E0037', 'E0038', 'E0039']],
  ['registrationNeeded', 'setup', ['E0116']],
  ['registrationNotWanted', 'setup', ['E0120']],
  ['registrationBlocked', null, ['E0119', 'E0125']],
  ['simples', 'setup', ['E0160']],
  ['specialRegime', 'setup', ['E0176', 'E0177', 'E0178']],
  ['service', 'form', ['E0310', 'E0312', 'E0313', 'E0314', 'E0316']],
  ['withholding', 'form', ['E0580', 'E0583', 'E0588', 'E0655']],
  [
    'federalWithholding',
    'form',
    [
      'E0428', 'E0676', 'E0677', 'E0686', 'E0692', 'E0694', 'E0696', ...range(699, 701),
      'E0720', 'E0724', 'E1506',
    ],
  ],
  ['rateNotWanted', 'form', ['E0600', 'E0602', 'E0604', 'E0617', 'E0625', 'E0631', 'E0635']],
  ['rateNeeded', 'form', ['E0595', 'E0619', 'E0621', 'E0628', 'E0640']],
  ['date', null, ['E0015', 'E0016', 'E0018', 'E0023', 'E0025']],
  ['taxed', 'form', ['E0529']],
  ['export', 'form', ['E0530']],
  ['certificate', 'setup', ['invalid_credential', 'E0716', ...range(1200, 1209)]],
  ['unavailable', 'form', ['unavailable']],
  ['missing', 'form', ['missing_data']],
]

/** What a refusal means and where it is fixed. "other" is said in the original words. */
export function refusalOf(code: string): { reason: string; fix: RefusalFix } {
  const found = NFSE_REFUSALS.find(([, , codes]) => codes.includes(code))
  return found ? { reason: found[0], fix: found[1] } : { reason: 'other', fix: 'form' }
}

// --- Cancelling ----------------------------------------------------------------

/** The reasons each issuer takes, for those that have a list. */
export const CANCEL_REASON: Record<string, string[] | undefined> = { [NFSE]: ['1', '2', '9'] }

/** In Portuguese for everyone: the tax authorities read it, and take no other alphabet. */
const REASON_TEXT: Record<string, string> = {
  '1': 'Nota emitida com erro nos dados.',
  '2': 'O serviço não foi prestado.',
}
export const cancelReasonText = (code: string) => REASON_TEXT[code] ?? ''

/** 15 to 255 characters in the Latin alphabet, for the national NFS-e. */
export function isGoodCancelText(issuer: string, text: string): boolean {
  const written = text.trim()
  if (issuer !== NFSE) return written.length > 0
  const foreign = [...written].some((each) => /\p{L}/u.test(each) && !/\p{Script=Latin}/u.test(each))
  return written.length >= 15 && written.length <= 255 && !foreign
}

/** Annex II of the layout, 1.02. `city`: the city may still cancel it by itself. */
const CANCEL_REFUSALS: [string, 'city' | 'setup' | null, string[]][] = [
  ['deadline', 'city', ['E0822']],
  ['value', 'city', ['E0823']],
  ['noCustomer', 'city', ['E0824']],
  ['taxesPaid', 'city', ['E0827']],
  ['blocked', 'city', ['E0820', 'E0844']],
  ['underReview', null, ['E0840']],
  ['certificate', 'setup', ['invalid_credential', 'E0716', ...range(1200, 1209)]],
  ['unavailable', null, ['unavailable']],
  ['missing', null, ['missing_data']],
]

/** Why a cancellation didn't go through and who can still do it. */
export function cancelRefusalOf(code: string): { reason: string; path: 'city' | 'setup' | null } {
  const found = CANCEL_REFUSALS.find(([, , codes]) => codes.includes(code))
  return found ? { reason: found[0], path: found[1] } : { reason: 'other', path: null }
}

// --- Documents of an invoice ---------------------------------------------------

const UNSETTLED = ['pending', 'processing', 'unknown']
export const isUnsettled = (each: FiscalDocument) => UNSETTLED.includes(each.status)
const isOver = (each: FiscalDocument) => each.status === 'refused' || each.status === 'cancelled'

/** The one the invoice's page is about: the real one first, then the newest. */
export const mainDocument = (documents: FiscalDocument[]): FiscalDocument | undefined =>
  documents.find((each) => each.environment === 'production' && !isOver(each)) ??
  documents.find((each) => each.environment === 'production') ??
  documents[0]

/** Whether the page offers to issue. One that was refused offers it by itself. */
export function startsAnother(documents: FiscalDocument[], environment: FiscalEnvironment): boolean {
  return !documents.some(
    (each) =>
      each.environment === environment || (each.environment === 'production' && !isOver(each)),
  )
}

/** Whether it can be asked for again from this document. */
export const mayIssueAgain = (each: FiscalDocument, environment: FiscalEnvironment) =>
  isOver(each) && each.environment === environment

export const SOON = 4_000
const LATER = 20_000
const A_WHILE = 2 * 60_000

const since = (iso: string, now: number) => now - new Date(iso).getTime()

/** Sent, and the government took longer than it ever does when it is up. */
export const isHeldUp = (each: FiscalDocument, now: number) =>
  each.status === 'pending' && since(each.requested_at, now) > 60_000

/** Asked to be cancelled, with the answer still to come. */
export const isBeingCancelled = (each: FiscalDocument) =>
  each.status === 'issued' && !!each.cancel_requested_at

export const isCancelHeldUp = (each: FiscalDocument, now: number) =>
  isBeingCancelled(each) && since(each.cancel_requested_at!, now) > 60_000

export const mayCancel = (each: FiscalDocument) =>
  each.status === 'issued' && each.can_cancel && !each.cancel_requested_at

/** The one that stops the invoice from being voided and can be cancelled first. */
export const standsInTheWay = (documents: FiscalDocument[]) =>
  documents.find((each) => each.environment === 'production' && mayCancel(each))

/** The files an issued document comes with; of others, any will do. */
const lacksFiles = (each: FiscalDocument) =>
  each.document_type === 'nfse'
    ? ['xml', 'pdf'].some((format) => each.files.every((file) => file.format !== format))
    : each.files.length === 0

/** In how long to look again, or false when nothing is about to change. */
export function nextCheck(documents: FiscalDocument[], now = Date.now()): number | false {
  const waits = documents.flatMap((each) => {
    if (isUnsettled(each)) return since(each.requested_at, now) < A_WHILE ? SOON : LATER
    if (isBeingCancelled(each)) {
      return since(each.cancel_requested_at!, now) < A_WHILE ? SOON : LATER
    }
    const [bare, settledAt] =
      each.status === 'cancelled'
        ? [each.files.every((file) => file.format !== 'cancellation'), each.cancelled_at]
        : [each.status === 'issued' && lacksFiles(each), each.issued_at]
    return bare && since(settledAt ?? each.requested_at, now) < 5 * A_WHILE ? SOON : []
  })
  return waits.length > 0 ? Math.min(...waits) : false
}

// --- What went wrong -------------------------------------------------------------

export interface IssueError {
  code:
    | 'needs_setup'
    | 'missing_data'
    | 'already_requested'
    | 'environment_changed'
    | 'turned_off'
    | 'mixed_invoice'
    | 'not_needed'
    /** Refused before anything was sent. */
    | 'rejected'
    /** It may have been issued: only the invoice's documents tell. */
    | 'no_answer'
  message?: string
}

/** Refusals the server names and the page has words for. */
const SAID = [
  'missing_data',
  'already_requested',
  'environment_changed',
  'turned_off',
  'mixed_invoice',
  'not_needed',
] as const

export function issueError(error: unknown): IssueError {
  const answer = isAxiosError(error) ? error.response : undefined
  if (!answer || answer.status >= 500) return { code: 'no_answer' }
  const code = (answer.data?.detail as { code?: string } | undefined)?.code
  if (code === 'invalid_credential') return { code: 'needs_setup', message: fiscalError(error).key }
  if (code === 'not_set_up') return { code: 'needs_setup' }
  const known = SAID.find((each) => each === code)
  if (known) return { code: known }
  return { code: 'rejected' }
}
