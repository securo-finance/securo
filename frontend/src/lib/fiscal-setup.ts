import { isAxiosError } from 'axios'

import { formatAmountInput } from '@/lib/format'
import type {
  FiscalConfig,
  FiscalConfigField,
  FiscalCredential,
  FiscalIssuer,
  FiscalIssuerSetup,
  FiscalProblem,
} from '@/types'

/**
 * Every save of an issuer's setup, wherever on the page. Each one writes the
 * whole of it, environment included, so they go one at a time.
 */
export const savingSetup = (issuer: string) => ['saving-fiscal-setup', issuer]

/**
 * What the setup page asks for, and in which order.
 *
 * An issuer says which settings it takes; a layout here says how to ask a
 * person for them. An issuer without one still works: all its settings are
 * asked for in one step, and what it signs with in another.
 */

export type FiscalStepId = 'company' | 'taxes' | 'service' | 'certificate' | 'settings'

export interface FiscalStep {
  id: FiscalStepId
  /** Settings asked for up front, and the ones that can't be left out. */
  fields: string[]
  required: string[]
  /** Settings most people never touch, one click away. */
  more: string[]
  /** Documents of the company itself, kept with its invoice details. */
  taxIds: string[]
  /** Documents can be issued without this step. */
  optional: boolean
}

const step = (id: FiscalStepId, rest: Partial<FiscalStep> = {}): FiscalStep => ({
  id,
  fields: [],
  required: [],
  more: [],
  taxIds: [],
  optional: false,
  ...rest,
})

const NFSE = 'nfse-nacional'
/** What a service decides by itself in most cases, asked only when it doesn't. */
const NFSE_OF_THE_SERVICE = ['nbs', 'tax_class', 'operation_code']
const NFSE_SHARES = ['federal_tax_share', 'state_tax_share', 'municipal_tax_share']
/** Every tax inside the Simples payment, which is how almost every company does it. */
const NFSE_ALL_IN_SIMPLES = '1'

const text = (value: unknown): string => (typeof value === 'string' ? value.trim() : '')

/** The layout read the way the issuer does: a default counts as chosen. */
function nfseRegime(config: FiscalConfig) {
  const regime = text(config.tax_regime)
  const simplesRegime = text(config.simples_regime) || NFSE_ALL_IN_SIMPLES
  return {
    regime,
    simplesRegime,
    // The government refuses a special regime for a MEI (E0174) and for who
    // pays the ISS inside the Simples (E0175).
    takesSpecial:
      regime === 'normal' || (regime === 'simples' && simplesRegime !== NFSE_ALL_IN_SIMPLES),
  }
}

function nfseSteps(config: FiscalConfig, asked: string[]): FiscalStep[] {
  const { regime, takesSpecial } = nfseRegime(config)
  const rate = regime === 'simples' ? ['simples_rate'] : regime === 'normal' ? NFSE_SHARES : []
  const ofTheService = config.service_code ? NFSE_OF_THE_SERVICE : []
  return [
    step('company', { taxIds: ['cnpj'], fields: ['municipality'], required: ['municipality'] }),
    step('taxes', {
      fields: ['tax_regime', ...rate],
      required: ['tax_regime', ...rate],
      more: regime
        ? [
            ...(regime === 'simples' ? ['simples_regime'] : []),
            ...(takesSpecial ? ['special_regime'] : []),
            'send_municipal_registration',
          ]
        : [],
      taxIds: config.send_municipal_registration === true ? ['im'] : [],
    }),
    step('service', {
      fields: ['service_code', ...ofTheService.filter((key) => asked.includes(key))],
      required: ['service_code', ...ofTheService.filter((key) => asked.includes(key))],
      more: config.service_code
        ? [...ofTheService.filter((key) => !asked.includes(key)), 'municipal_service_code']
        : [],
      optional: true,
    }),
    step('certificate'),
  ]
}

export const isSealed = (field: FiscalConfigField) =>
  field.kind === 'certificate' || field.kind === 'secret'

/** What says which company issues, where an issuer without a layout works. */
const COMPANY_TAX_ID: Record<string, string> = { BR: 'cnpj' }

/** The id a setting's control has on the page, for its label and to put the focus on it. */
export const fieldId = (key: string) => `fiscal-${key.replace(/\W/g, '-')}`

/** `asked`: settings the choice before them left open, so they stay in sight once answered. */
export function fiscalSteps(
  issuer: FiscalIssuer,
  config: FiscalConfig,
  asked: string[] = [],
): FiscalStep[] {
  if (issuer.key === NFSE) return nfseSteps(config, asked)
  const open = issuer.config_fields.filter((field) => !isSealed(field))
  const sealed = issuer.config_fields.some(isSealed)
  const company = COMPANY_TAX_ID[issuer.jurisdiction]
  return [
    ...(open.length || company
      ? [
          step('settings', {
            taxIds: company ? [company] : [],
            fields: open.map((field) => field.key),
            required: open.filter((field) => field.required).map((field) => field.key),
          }),
        ]
      : []),
    ...(sealed ? [step('certificate')] : []),
  ]
}

/** The settings that come with the ones given and still have no answer. */
export function leftOpen(config: FiscalConfig): string[] {
  return config.service_code ? NFSE_OF_THE_SERVICE.filter((key) => !text(config[key])) : []
}

/** What applies while nothing else is chosen, for the screen to say so. */
export const usualAnswer = (issuer: FiscalIssuer, key: string): string =>
  issuer.key !== NFSE
    ? ''
    : ({ simples_regime: NFSE_ALL_IN_SIMPLES, special_regime: '0' }[key] ?? '')

/** IBS and CBS paid with the rest, where the tax class takes nothing off them. */
function paysInSimples(config: FiscalConfig): boolean {
  const { regime, simplesRegime } = nfseRegime(config)
  return regime === 'mei' || (regime === 'simples' && simplesRegime === NFSE_ALL_IN_SIMPLES)
}

/** Settings filled in for a regime the company left, to be asked for this time. */
export function outdatedBy(
  issuer: FiscalIssuer,
  before: FiscalConfig,
  after: FiscalConfig,
): string[] {
  if (issuer.key !== NFSE || !text(after.tax_class)) return []
  return paysInSimples(before) && !paysInSimples(after) ? ['tax_class'] : []
}

/** What to save: with the usual answer where it matters, without what no longer applies. */
export function settledConfig(issuer: FiscalIssuer, config: FiscalConfig): FiscalConfig {
  if (issuer.key !== NFSE) return config
  const { regime, simplesRegime, takesSpecial } = nfseRegime(config)
  const settled = { ...config }
  if (regime === 'simples') settled.simples_regime = simplesRegime
  if (!takesSpecial) delete settled.special_regime
  return settled
}

const EXPIRING_DAYS = 30
const DAY = 24 * 60 * 60 * 1000

export type CertificateState = 'valid' | 'expiring' | 'expired'

export function certificateState(validUntil: string | null, now = Date.now()): CertificateState {
  if (!validUntil) return 'valid'
  const left = new Date(validUntil).getTime() - now
  if (left <= 0) return 'expired'
  return left <= EXPIRING_DAYS * DAY ? 'expiring' : 'valid'
}

/** The saved item a person recognizes: the one that says whose it is. */
export function certificateOf(setup: FiscalIssuerSetup): FiscalCredential | undefined {
  return setup.credentials.find((item) => item.valid_until || item.holder) ?? setup.credentials[0]
}

export function isStepDone(
  each: FiscalStep,
  issuer: FiscalIssuer,
  setup: FiscalIssuerSetup,
  taxIds: Record<string, string>,
): boolean {
  if (each.id === 'certificate') {
    const saved = new Set(setup.credentials.map((item) => item.key))
    return (
      issuer.config_fields.every((f) => !isSealed(f) || !f.required || saved.has(f.key)) &&
      setup.credentials.every((item) => certificateState(item.valid_until) !== 'expired')
    )
  }
  return (
    each.required.every((key) => typeof setup.config[key] === 'boolean' || text(setup.config[key])) &&
    each.taxIds.every((kind) => taxIds[kind])
  )
}

/** The step to open: the next one after `after` not done, else the first one in the way. */
export function nextStep(
  steps: FiscalStep[],
  done: (each: FiscalStep) => boolean,
  after?: FiscalStepId,
): FiscalStepId | null {
  if (after) {
    const later = steps.slice(steps.findIndex((each) => each.id === after) + 1)
    const next = later.find((each) => !done(each))
    if (next) return next.id
  }
  return steps.find((each) => !each.optional && !done(each))?.id ?? null
}

/** The step where a problem the issuer found is fixed. */
export function stepOfProblem(steps: FiscalStep[], problem: FiscalProblem): FiscalStepId | undefined {
  if (problem.field.startsWith('issuer.tax_ids')) {
    return steps.find((each) => each.taxIds.length > 0)?.id
  }
  const key = problem.field.replace(/^config\./, '')
  return steps.find((each) => each.fields.includes(key) || each.more.includes(key))?.id
}

/**
 * What an issuer says, for the person: a text of ours by its key, or its own
 * words. A key without a text is no help, so the field is pointed at instead.
 */
export const issuerSays = (
  t: (key: string, fallback: string) => string,
  message: string,
): string =>
  t(message, /\s/.test(message) ? message : t('fiscalDocuments.setup.checkField', ''))

/** A saved percentage ("6.5") as the person writes numbers. */
export function percentageText(saved: unknown, locale: string): string {
  const value = text(saved)
  return value && Number.isFinite(Number(value)) ? formatAmountInput(Number(value), locale) : value
}

/** What was typed as the server takes it, or null when it isn't a percentage. */
export function percentageValue(
  typed: string,
  read: (value: string) => number | null,
): string | null {
  if (!typed.trim()) return ''
  const value = read(typed.replace('%', ''))
  if (value === null || value < 0 || value > 100) return null
  const plain = String(value)
  return /^\d+(\.\d{1,2})?$/.test(plain) ? plain : null
}

const REASONS = [
  'not_a_certificate',
  'wrong_password',
  'no_private_key',
  'expired',
  'not_yet_valid',
  'wrong_kind',
  'other_holder',
  'missing',
  'unreadable',
  'rejected',
]

/** Why a request failed, as something a screen can say, and the field to say it on. */
export function fiscalError(error: unknown): { key: string; field?: string; status?: number } {
  const generic = 'fiscalDocuments.setup.saveFailed'
  if (!isAxiosError(error)) return { key: generic }
  const status = error.response?.status
  if (status === 413) return { key: 'fiscalDocuments.certificate.error.too_large', field: 'certificate', status }
  const detail: unknown = error.response?.data?.detail
  if (typeof detail === 'string' && detail.startsWith('invalid_tax_id')) {
    return { key: 'payees.invalidTaxId', field: `tax:${detail.split(':')[1]}`, status }
  }
  if (!detail || typeof detail !== 'object') return { key: generic, status }
  const { code, reason, field } = detail as { code?: string; reason?: string; field?: string }
  if (code?.startsWith('invalid_tax_id')) {
    return { key: 'payees.invalidTaxId', field: `tax:${code.split(':')[1]}`, status }
  }
  if (code === 'invalid_credential') {
    const known = reason && REASONS.includes(reason) ? reason : 'rejected'
    return { key: `fiscalDocuments.certificate.error.${known}`, field, status }
  }
  if (code === 'invalid_config') return { key: 'fiscalDocuments.setup.checkField', field, status }
  return { key: generic, status }
}
