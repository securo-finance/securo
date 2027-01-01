import { Fragment, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'

import { CountrySelect } from '@/components/country-select'
import { FieldShell, FiscalField } from '@/components/fiscal-field'
import { FormDialogBody } from '@/components/form-dialog'
import { More, Problem } from '@/components/fiscal-parts'
import { FiscalWithholding } from '@/components/fiscal-withholding'
import { Button } from '@/components/ui/button'
import { DialogFooter } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { useAmountNotation } from '@/hooks/use-amount-reader'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { fiscalOptionKey, useFiscalOptionLabel } from '@/hooks/use-fiscal-option-label'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { fiscal as fiscalApi, fiscalDocuments } from '@/lib/api'
import { countryName } from '@/lib/country-name'
import {
  ADDRESS_ABROAD,
  BRAZILIAN_ADDRESS,
  CLIENT_DETAILS,
  fieldOfMissing,
  isNfse,
  isWithheld,
  issueField,
  splitTaxId,
} from '@/lib/fiscal-issue'
import { fieldId, issuerSays } from '@/lib/fiscal-setup'
import { formatAmountInput, formatCurrency, toCents } from '@/lib/format'
import { formatTaxId } from '@/lib/tax-id'
import type {
  FiscalConfig,
  FiscalEnvironment,
  FiscalIssuePayload,
  FiscalIssuer,
  FiscalPreview,
} from '@/types'

const CUSTOMER = 'counterparty.'
const ADDRESS = CLIENT_DETAILS
const DETAILS = 'details.'
const NAME = 'counterparty.name'
const TAX_ID = 'counterparty.tax_ids'
const COUNTRY = 'counterparty.details.country'
/** The tax class of a sale here is wrong for one abroad, and the reverse. */
const OTHER_SIDE: FiscalConfig = { tax_class: '' }

/** What says the service by code, after the service itself. */
const CODES_OF_THE_SERVICE = ['nbs', 'tax_class', 'operation_code']
const NUMBERS = ['iss_rate', 'exchange_rate']
/** Any other kind is of a client abroad. */
const BRAZILIAN_IDS = ['cpf', 'cnpj', 'im', 'ie']

const PAUSE = 400

const text = (value: unknown) => (typeof value === 'string' ? value : '')

interface Changes {
  details: FiscalConfig
  customer: FiscalConfig
  name?: string
  taxId?: string
}

/**
 * What goes in the document, and whatever it still needs.
 *
 * The server says what is missing as the person fills things in. A field that
 * was asked for stays in sight once answered, and nothing turns red before the
 * person has touched it or tried to issue.
 */
export function FiscalIssueForm({
  lead,
  invoiceId,
  issuer,
  regime,
  simplesRegime,
  start,
  sending,
  refusals,
  notice,
  onSubmit,
  onClose,
}: {
  /** Said before the fields, and scrolled away with them. */
  lead: React.ReactNode
  invoiceId: string
  issuer: FiscalIssuer
  regime: string
  simplesRegime: string
  /** As it is before anything is changed here. */
  start: FiscalPreview
  sending: boolean
  refusals: number
  notice: string | null
  onSubmit: (payload: FiscalIssuePayload, environment: FiscalEnvironment) => void
  onClose: () => void
}) {
  const { t, i18n } = useTranslation()
  const queryClient = useQueryClient()
  const locale = useDisplayLocale()
  const notation = useAmountNotation()
  const { mask } = usePrivacyMode()
  const nfse = isNfse(issuer)

  const [changes, setChanges] = useState<Changes>({ details: {}, customer: {} })
  const [abroad, setAbroad] = useState(() => !!start.customer.country && start.customer.country !== 'BR')
  const [workedAbroad, setWorkedAbroad] = useState(() => !!start.details.service_country)
  const [asked, setAsked] = useState<string[]>([])
  const [left, setLeft] = useState<string[]>([])
  const [attempts, setAttempts] = useState(0)
  const [editing, setEditing] = useState(false)
  const [withAddress, setWithAddress] = useState(false)

  // --- What would be sent -------------------------------------------------------

  /** Typed in the person's notation, sent as a plain number. */
  const plain = (typed: string) => {
    const value = notation.read(typed.replace('%', ''))
    // Unreadable goes as it is: the server says what it expects.
    return value === null ? typed : String(value)
  }

  // A service known only by its code leaves open what usually comes with it.
  const service = text(changes.details.service_code ?? start.applied.service_code)
  // What a sale across the border may declare. "ZZ" is a country still to choose.
  const across: FiscalConfig = {
    customer_country: abroad ? text(changes.customer.country ?? start.customer.country) || 'ZZ' : '',
    service_country: workedAbroad ? text(changes.details.service_country ?? start.details.service_country) || 'ZZ' : '',
  }
  const lacksCodes = CODES_OF_THE_SERVICE.some((key) => asked.includes(DETAILS + key))
  const usualFor = { ...across, tax_regime: regime, simples_regime: simplesRegime }
  const usual = useQuery({
    queryKey: ['fiscal-usual-codes', issuer.key, service, usualFor],
    queryFn: () => fiscalDocuments.options(issuer.key, { field: 'service_code', query: service, config: usualFor }),
    enabled: nfse && !!service && lacksCodes && changes.details.service_code === undefined,
    staleTime: Infinity,
  })
  const found = usual.data?.find((option) => option.value === service)
  const comesWith =
    found && changes.details.service_code === undefined
      ? Object.fromEntries(
          Object.entries({ ...found.sets, service_code: service }).filter(
            ([key, value]) => value && !start.applied[key] !== (key === 'service_code'),
          ),
        )
      : {}

  const details: FiscalConfig = { ...start.details, ...comesWith, ...changes.details }
  const customer: FiscalConfig = { ...start.customer, ...changes.customer }
  const saved = Object.fromEntries(start.customer_tax_ids.map((each) => [each.kind, each.value]))
  const savedTaxId = saved.cnpj ?? saved.cpf ?? ''
  const payload: FiscalIssuePayload = { invoice_id: invoiceId }
  if (Object.keys(comesWith).length > 0 || Object.keys(changes.details).length > 0) {
    payload.details = Object.fromEntries(
      Object.entries(details).map(([key, value]) => [
        key,
        NUMBERS.includes(key) && changes.details[key] !== undefined ? plain(text(value)) : value,
      ]),
    )
  }
  if (Object.keys(changes.customer).length > 0) payload.customer = customer
  if (changes.name !== undefined) payload.customer_name = changes.name
  // The number of a client abroad may be on their record: erased here, it goes from there.
  const recorded = start.customer_tax_ids.filter((each) => !BRAZILIAN_IDS.includes(each.kind))
  const erased = abroad && changes.customer.foreign_tax_id === '' ? recorded : []
  if (changes.taxId !== undefined || erased.length > 0) {
    payload.customer_tax_ids = [
      ...(changes.taxId !== undefined ? splitTaxId(changes.taxId, Object.keys(saved)) : []),
      ...erased.map(({ kind }) => ({ kind, value: '' })),
    ]
  }
  const written = JSON.stringify(payload)
  const changed = Object.keys(payload).length > 1

  const [sent, setSent] = useState(written)
  useEffect(() => {
    const timer = setTimeout(() => setSent(written), PAUSE)
    return () => clearTimeout(timer)
  }, [written])
  const live = useQuery({
    queryKey: ['fiscal-preview', invoiceId, sent],
    queryFn: () => fiscalDocuments.preview(JSON.parse(sent) as FiscalIssuePayload),
    enabled: changed && JSON.parse(sent) && Object.keys(JSON.parse(sent)).length > 1,
    placeholderData: keepPreviousData,
    retry: false,
  })
  const preview = (changed && live.data) || start
  const upToDate = !changed || (sent === written && !!live.data && !live.isFetching && !live.isPlaceholderData)

  // --- What it still needs ------------------------------------------------------

  const missing = new Map<string, string>()
  for (const each of preview.missing) {
    const at = fieldOfMissing(issuer, each.field)
    if (at && at !== 'setup' && !missing.has(at)) missing.set(at, each.message)
  }
  // Its codes come with the service: nobody can answer for them before it.
  if (nfse && missing.has('details.service_code') && !service) {
    for (const code of CODES_OF_THE_SERVICE) missing.delete(DETAILS + code)
  }
  // Without the country the server takes the client for a Brazilian one, and
  // asks for what only a Brazilian one has.
  if (abroad && !text(customer.country)) {
    for (const key of [...missing.keys()]) {
      if (key === TAX_ID || key.startsWith(ADDRESS)) missing.delete(key)
    }
    missing.set(COUNTRY, 'fiscalDocuments.nfse.missing.country')
  }
  if (workedAbroad && !text(details.service_country)) {
    missing.set('details.service_country', 'fiscalDocuments.nfse.missing.country')
  }
  const ofTheInvoice = preview.missing.filter((each) => fieldOfMissing(issuer, each.field) === null)

  const news = [...missing.keys()].filter((key) => !asked.includes(key))
  if (news.length > 0) setAsked([...asked, ...news])

  const isChanged = (key: string) =>
    key === NAME
      ? changes.name !== undefined
      : key === TAX_ID
        ? changes.taxId !== undefined || changes.customer.foreign_tax_id !== undefined
        : key.startsWith(ADDRESS)
          ? changes.customer[key.slice(ADDRESS.length)] !== undefined
          : changes.details[key.slice(DETAILS.length)] !== undefined
  const errorOf = (key: string) => {
    const message = missing.get(key)
    if (!message || (attempts === 0 && !(isChanged(key) && left.includes(fieldId(key))))) return undefined
    return issuerSays(t, message)
  }

  const form = useRef<HTMLFormElement>(null)
  // After the fields it points to are on the page: the first one that is wrong.
  const pointed = useRef(0)
  const wrong = [...missing.keys()].map((key) => `#${fieldId(key)}`).join(',')
  useEffect(() => {
    if (attempts === pointed.current || !wrong) return
    pointed.current = attempts
    form.current?.querySelector<HTMLElement>(wrong)?.focus()
  }, [attempts, wrong])
  const [heard, setHeard] = useState(refusals)
  if (heard !== refusals) {
    setHeard(refusals)
    setAttempts(attempts + 1)
  }

  // --- Changing things ------------------------------------------------------------

  const setDetails = (values: FiscalConfig) =>
    setChanges((before) => ({ ...before, details: { ...before.details, ...values } }))
  const setCustomer = (values: FiscalConfig) =>
    setChanges((before) => ({ ...before, customer: { ...before.customer, ...values } }))

  const kinds = useQuery({ queryKey: ['tax-id-kinds'], queryFn: fiscalApi.taxIdKinds })
  const masked = (value: string) => {
    if (/[a-z]/i.test(value)) return value
    const kind = value.replace(/\D/g, '').length > 11 ? 'cnpj' : 'cpf'
    return formatTaxId(value, kinds.data?.kinds.find((each) => each.kind === kind)?.mask ?? null)
  }

  const answers: FiscalConfig = {
    ...preview.applied,
    ...details,
    ...across,
    tax_regime: regime,
    simples_regime: simplesRegime,
  }
  const valueOf = (key: string): string | boolean | undefined => {
    if (key === NAME) return changes.name ?? start.customer_name ?? ''
    if (key.startsWith(ADDRESS)) return customer[key.slice(ADDRESS.length)]
    const name = key.replace(DETAILS, '')
    if (NUMBERS.includes(name) && changes.details[name] === undefined) {
      const value = text(details[name])
      return value ? formatAmountInput(Number(value), notation.locale, 10) : ''
    }
    // A choice taken back says so; one never made shows what applies.
    return details[name] ?? preview.applied[name]
  }
  const change = (key: string, value: string | boolean) => {
    if (key === NAME) setChanges((before) => ({ ...before, name: String(value) }))
    else if (key.startsWith(ADDRESS)) setCustomer({ [key.slice(ADDRESS.length)]: value })
    else setDetails({ [key.replace(DETAILS, '')]: value })
  }
  const LOOKUPS: Record<string, string> = {
    'counterparty.details.municipality': 'municipality',
    'details.service_municipality': 'municipality',
  }
  const render = (key: string) => {
    const lookup = LOOKUPS[key] ?? key.replace(DETAILS, '')
    const known = issueField(issuer, key)
    // One nobody described: what is wrong with it is all there is to say.
    const field = known.label === key && missing.get(key) ? { ...known, label: missing.get(key) ?? key } : known
    return (
      <FiscalField
        key={key}
        issuer={issuer.key}
        field={field}
        lookup={lookup}
        value={valueOf(key)}
        config={answers}
        hint={
          key === 'details.tax_class' && (abroad || workedAbroad)
            ? t('fiscalDocuments.nfse.details.tax_class_abroad_hint')
            : undefined
        }
        error={errorOf(key)}
        onChange={(value) => change(key, value)}
        onPick={(option) => {
          queryClient.setQueryData(fiscalOptionKey(issuer.key, lookup, option.value), option.label)
          if (key !== 'details.service_code') return change(key, option.value)
          // The codes go together: the ones of another service would be wrong.
          const others = Object.fromEntries(CODES_OF_THE_SERVICE.map((code) => [code, '']))
          setDetails({ ...others, municipal_service_code: '', ...option.sets, service_code: option.value })
          setAsked((before) => [
            ...new Set([...before, ...option.review.map((code) => DETAILS + code)]),
          ])
        }}
      />
    )
  }

  // --- The client -------------------------------------------------------------------

  const customerKeys = asked.filter((key) => key.startsWith(CUSTOMER) && !isWithheld(key))
  const editsCustomer = editing || abroad !== (text(start.customer.country) !== '' && start.customer.country !== 'BR') || customerKeys.length > 0
  const typedTaxId = changes.taxId ?? savedTaxId
  const isCompany = typedTaxId.replace(/\W/g, '').length > 11
  const hasAddress = BRAZILIAN_ADDRESS.some((part) => text(customer[part]))
  const showsAddress =
    abroad || isCompany || hasAddress || withAddress || customerKeys.some((key) => key.startsWith(ADDRESS))
  const city = useFiscalOptionLabel(issuer.key, 'municipality', text(customer.municipality), {})
  const foreignId =
    changes.customer.foreign_tax_id === ''
      ? ''
      : text(customer.foreign_tax_id) || (recorded[0]?.value ?? '')
  const inShort = [
    abroad ? foreignId : typedTaxId && masked(typedTaxId),
    [text(customer.street), text(customer.number)].filter(Boolean).join(', '),
    abroad
      ? [text(customer.city), text(customer.country) && countryName(text(customer.country), i18n.language)]
          .filter(Boolean)
          .join(', ')
      : city,
  ].filter(Boolean)

  // --- The rest ----------------------------------------------------------------------

  const treatment = text(details.iss_treatment)
  const acrossTheBorder = abroad || workedAbroad || treatment === 'export'
  const inDas = regime === 'simples' && (simplesRegime || '1') === '1'
  const withheld = details.iss_withheld === true
  const up = (...names: string[]) => names.map((name) => DETAILS + name)
  const upFront = up('service_code', 'description', 'exchange_rate', 'iss_treatment')
  const extra = nfse
    ? [
        ...up(...CODES_OF_THE_SERVICE.filter(() => !!service), 'municipal_service_code'),
        ...up('iss_withheld'),
        ...(withheld || (regime === 'normal' || (regime === 'simples' && !inDas)) ? up('iss_rate') : []),
        ...(workedAbroad ? [] : up('service_municipality')),
        ...(acrossTheBorder ? up('service_mode', 'relationship') : []),
      ]
    : []
  const askedDetails = asked.filter((key) => key.startsWith(DETAILS) && !upFront.includes(key))
  // The codes of a service are part of saying which one it is.
  const beside = askedDetails.filter((key) => CODES_OF_THE_SERVICE.includes(key.slice(DETAILS.length)))
  const others = askedDetails.filter(
    (key) => !beside.includes(key) && !['details.service_country', 'details.result_country'].includes(key),
  )
  const kept =
    preview.codes_kept_in &&
    issuer.item_codes.some((code) => text(changes.details[code]) || text(comesWith[code]))
  const money = (value: string) => mask(formatCurrency(Number(value), preview.currency, locale))
  // Worked out from the answers before, it would be wrong for the ones on the screen.
  const taken = (value: string) => (upToDate ? money(value) : '—')
  const regimeField = issuer.config_fields.find((each) => each.key === 'tax_regime')

  // Nobody withholds from a MEI, nor does a person or a client abroad.
  const mayWithhold = nfse && !abroad && isCompany && regime !== 'mei'
  // In sight for a client who withheld before, or where it was refused.
  const showsWithholding =
    start.customer.federal_withholding === true || (attempts > 0 && asked.some(isWithheld))
  const withholding = (mayWithhold || customer.federal_withholding === true || showsWithholding) && nfse && (
    <>
      <FiscalWithholding
        issuer={issuer}
        values={customer}
        inDas={regime === 'simples' && simplesRegime !== '3'}
        errorOf={errorOf}
        onChange={setCustomer}
      />
      {preview.customer_saved && Object.keys(changes.customer).some((part) => isWithheld(CLIENT_DETAILS + part)) && (
        <p className="text-xs text-muted-foreground">{t('fiscalDocuments.issue.keptCustomer')}</p>
      )}
    </>
  )
  const toReceive = preview.withheld.every((each) => each.amount !== null)
    ? toCents(preview.withheld.reduce((rest, each) => rest - Number(each.amount), Number(preview.total)))
    : null

  const descriptionId = fieldId('details.description')
  const descriptionError = errorOf('details.description')

  const submit = () => {
    if (sending) return
    const pending = missing.size > 0 && (upToDate || missing.has(COUNTRY) || missing.has('details.service_country'))
    if (pending || (upToDate && ofTheInvoice.length > 0)) return setAttempts(attempts + 1)
    onSubmit(payload, start.environment)
  }

  return (
    <form
      ref={form}
      noValidate
      className="flex min-h-0 min-w-0 flex-1 flex-col gap-4"
      onSubmit={(event) => {
        event.preventDefault()
        // A picker inside is a portal, but its events still come through here.
        event.stopPropagation()
        submit()
      }}
      onBlur={({ target }) => {
        if (target.id && !left.includes(target.id)) setLeft([...left, target.id])
      }}
    >
      <FormDialogBody className="space-y-5">
        {lead}
        {ofTheInvoice.map((each) => (
          <Problem key={each.field}>{issuerSays(t, each.message)}</Problem>
        ))}

        <Group
          title={t('invoices.field.client')}
          action={
            !editsCustomer && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="max-sm:h-11"
                onClick={() => setEditing(true)}
                data-testid="fiscal-customer-edit"
              >
                {t('common.edit')}
              </Button>
            )
          }
        >
          {editsCustomer ? (
            <>
              {render(NAME)}
              {nfse && (
                <ToggleRow
                  id="fiscal-customer-abroad"
                  label={t('fiscalDocuments.issue.customerAbroad')}
                  checked={abroad}
                  onChange={(next) => {
                    setEditing(true)
                    setAbroad(next)
                    setCustomer({ country: '' })
                    setDetails(OTHER_SIDE)
                  }}
                />
              )}
              {nfse && !abroad && (
                <FieldShell
                  id={fieldId(TAX_ID)}
                  label={t('fiscalDocuments.nfse.customer.tax_id')}
                  error={errorOf(TAX_ID)}
                >
                  {(aria) => (
                    <Input
                      {...aria}
                      id={fieldId(TAX_ID)}
                      autoComplete="off"
                      className="max-sm:h-11"
                      value={masked(typedTaxId)}
                      onChange={({ target }) =>
                        setChanges((before) => ({ ...before, taxId: target.value }))
                      }
                    />
                  )}
                </FieldShell>
              )}
              {nfse && abroad && (
                <>
                  <FieldShell
                    id={fieldId(COUNTRY)}
                    label={t('fiscalDocuments.nfse.customer.country')}
                    error={errorOf(COUNTRY)}
                  >
                    {(aria) => (
                      <CountrySelect
                        {...aria}
                        id={fieldId(COUNTRY)}
                        value={text(customer.country)}
                        without={['BR']}
                        onChange={(country) => setCustomer({ country })}
                      />
                    )}
                  </FieldShell>
                  <FieldShell
                    id={fieldId(TAX_ID)}
                    label={t('fiscalDocuments.nfse.customer.foreign_tax_id')}
                    error={errorOf(TAX_ID)}
                  >
                    {(aria) => (
                      <Input
                        {...aria}
                        id={fieldId(TAX_ID)}
                        autoComplete="off"
                        className="max-sm:h-11"
                        value={foreignId}
                        onChange={({ target }) => setCustomer({ foreign_tax_id: target.value })}
                      />
                    )}
                  </FieldShell>
                  {!foreignId && render(`${ADDRESS}no_tax_id_reason`)}
                </>
              )}
              {nfse && showsAddress && (
                <>
                  {start.customer_address && !hasAddress && (
                    <p className="text-xs text-muted-foreground">
                      {t('fiscalDocuments.issue.savedAddress')}{' '}
                      <span className="whitespace-pre-line text-foreground">{start.customer_address}</span>
                    </p>
                  )}
                  <div className="grid gap-4 sm:grid-cols-2">
                    {(abroad ? ADDRESS_ABROAD : BRAZILIAN_ADDRESS).map((part) => render(ADDRESS + part))}
                  </div>
                </>
              )}
              {nfse && !showsAddress && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="-ms-3 max-sm:h-11"
                  onClick={() => setWithAddress(true)}
                >
                  {t('fiscalDocuments.issue.addAddress')}
                </Button>
              )}
              {!nfse && customerKeys.filter((key) => key !== NAME).map(render)}
              {preview.customer_saved && (
                <p className="text-xs text-muted-foreground">{t('fiscalDocuments.issue.keptCustomer')}</p>
              )}
            </>
          ) : (
            <div className="text-sm" data-testid="fiscal-customer">
              <p className="break-words font-medium">{valueOf(NAME)}</p>
              <p className="break-words text-muted-foreground">{inShort.join(' · ')}</p>
            </div>
          )}
        </Group>

        <Group title={t('invoices.products.kind.service')}>
          {nfse && render('details.service_code')}
          {beside.map(render)}
          {kept && (
            <p className="text-xs text-muted-foreground">
              {t(`fiscalDocuments.issue.kept.${preview.codes_kept_in}`)}
            </p>
          )}
          <FieldShell
            id={descriptionId}
            label={t('invoices.label.description')}
            error={descriptionError}
          >
            {(aria) => (
              <textarea
                {...aria}
                id={descriptionId}
                rows={3}
                maxLength={2000}
                value={text(valueOf('details.description'))}
                onChange={({ target }) => setDetails({ description: target.value })}
                className="w-full resize-y rounded-md border border-input bg-card px-3 py-2 text-sm shadow-xs outline-none transition-[color,box-shadow] focus-visible:border-ring focus-visible:ring-[2px] focus-visible:ring-ring/30 aria-invalid:border-destructive dark:bg-input/30"
              />
            )}
          </FieldShell>
          {nfse && acrossTheBorder && (
            <>
              {render('details.iss_treatment')}
              {treatment === 'export' && !workedAbroad && (abroad ? askedDetails.includes('details.result_country') : true) && (
                <FieldShell
                  id={fieldId('details.result_country')}
                  label={t('fiscalDocuments.nfse.details.result_country')}
                  error={errorOf('details.result_country')}
                >
                  {(aria) => (
                    <CountrySelect
                      {...aria}
                      id={fieldId('details.result_country')}
                      value={text(details.result_country)}
                      without={['BR']}
                      onChange={(result_country) => setDetails({ result_country })}
                    />
                  )}
                </FieldShell>
              )}
            </>
          )}
          {others.map(render)}
        </Group>

        <Group title={t('invoices.label.total')}>
          <dl className="grid grid-cols-[1fr_auto] gap-x-4 gap-y-1 text-sm">
            {Number(preview.discount) > 0 && (
              <>
                <dt className="text-muted-foreground">{t('invoices.schedules.terms.discount')}</dt>
                <dd className="text-end tabular-nums">{money(preview.discount)}</dd>
              </>
            )}
            <dt className="text-muted-foreground">{t('invoices.label.total')}</dt>
            <dd className="text-end font-semibold tabular-nums">{money(preview.total)}</dd>
            {preview.withheld.map((each) => (
              <Fragment key={each.tax}>
                <dt className="text-muted-foreground">{t('fiscalDocuments.issue.withheld', { tax: each.tax })}</dt>
                <dd className="text-end tabular-nums">
                  {each.amount === null
                    ? t('fiscalDocuments.issue.withheldUnknown')
                    : taken(String(-Number(each.amount)))}
                </dd>
              </Fragment>
            ))}
            {preview.withheld.length > 0 && toReceive !== null && (
              <>
                <dt className="text-muted-foreground">{t('fiscalDocuments.issue.netToReceive')}</dt>
                <dd className="text-end font-semibold tabular-nums">{taken(String(toReceive))}</dd>
              </>
            )}
            {regimeField && regime && (
              <>
                <dt className="text-muted-foreground">{t(regimeField.label, regimeField.label)}</dt>
                <dd className="text-end">{t(`${regimeField.label}_${regime}`, regime)}</dd>
              </>
            )}
          </dl>
          {nfse && preview.currency !== 'BRL' && render('details.exchange_rate')}
          {showsWithholding && withholding}
        </Group>

        {nfse && (
          <More>
            {extra.filter((key) => !beside.includes(key) && !others.includes(key)).map(render)}
            {!showsWithholding && withholding}
            <ToggleRow
              id="fiscal-worked-abroad"
              label={t('fiscalDocuments.nfse.details.service_abroad')}
              checked={workedAbroad}
              onChange={(next) => {
                setWorkedAbroad(next)
                setDetails({ ...OTHER_SIDE, service_country: '' })
              }}
            />
            {workedAbroad && (
              <FieldShell
                id={fieldId('details.service_country')}
                label={t('fiscalDocuments.nfse.details.service_country')}
                error={errorOf('details.service_country')}
              >
                {(aria) => (
                  <CountrySelect
                    {...aria}
                    id={fieldId('details.service_country')}
                    value={text(details.service_country)}
                    without={['BR']}
                    onChange={(service_country) => setDetails({ service_country })}
                  />
                )}
              </FieldShell>
            )}
          </More>
        )}

        {notice && (
          <div role="alert">
            <Problem>{notice}</Problem>
          </div>
        )}
      </FormDialogBody>
      <DialogFooter className="items-center">
        <p role="status" className="min-h-5 text-sm text-muted-foreground sm:me-auto">
          {missing.size > 0 && t('fiscalDocuments.issue.stillMissing', { total: missing.size })}
        </p>
        <Button type="button" variant="outline" className="max-sm:h-11 max-sm:w-full" onClick={onClose}>
          {t(sending ? 'common.close' : 'common.cancel')}
        </Button>
        <Button
          type="submit"
          className="max-sm:h-11 max-sm:w-full"
          aria-disabled={sending || undefined}
          data-testid="fiscal-issue-submit"
        >
          {t(
            sending
              ? 'fiscalDocuments.issue.sending'
              : start.environment === 'production'
                ? 'fiscalDocuments.issue.submit'
                : 'fiscalDocuments.issue.submitTest',
          )}
        </Button>
      </DialogFooter>
    </form>
  )
}

function Group({
  title,
  action,
  children,
}: {
  title: string
  action?: React.ReactNode
  children: React.ReactNode
}) {
  return (
    <section aria-label={title} className="space-y-4 border-t border-border pt-4">
      <div className="flex min-h-8 items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{title}</h3>
        {action}
      </div>
      {children}
    </section>
  )
}

function ToggleRow({
  id,
  label,
  checked,
  onChange,
}: {
  id: string
  label: string
  checked: boolean
  onChange: (next: boolean) => void
}) {
  return (
    <div className="flex items-center justify-between gap-4">
      <Label htmlFor={id}>{label}</Label>
      <span className="flex shrink-0 items-center max-sm:min-h-11">
        <Switch id={id} checked={checked} onCheckedChange={onChange} />
      </span>
    </div>
  )
}
