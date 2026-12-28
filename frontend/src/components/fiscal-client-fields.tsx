import { useTranslation } from 'react-i18next'
import { useQueryClient } from '@tanstack/react-query'

import { CountrySelect } from '@/components/country-select'
import { FieldShell, FiscalField } from '@/components/fiscal-field'
import { FiscalWithholding } from '@/components/fiscal-withholding'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { fiscalOptionKey } from '@/hooks/use-fiscal-option-label'
import { ADDRESS_ABROAD, BRAZILIAN_ADDRESS, CLIENT_DETAILS, isNfse, issueField } from '@/lib/fiscal-issue'
import { fieldId } from '@/lib/fiscal-setup'
import type { FiscalConfig, FiscalIssuer } from '@/types'

const COUNTRY = `${CLIENT_DETAILS}country`
const TAX_ID = 'counterparty.tax_ids'

/** What belongs only to a client here, or only to one abroad. */
const OF_THE_OTHER: FiscalConfig = {
  country: '',
  municipality: '',
  city: '',
  region: '',
  foreign_tax_id: '',
  no_tax_id_reason: '',
}

/**
 * What a fiscal document says of a client, on the client's own record: the
 * same answers the issue form takes, so a client complete here is never asked
 * about there.
 */
export function FiscalClientFields({
  issuer,
  details,
  abroad,
  hasOtherTaxId,
  isCompany,
  missing,
  errorOf,
  onAbroad,
  onChange,
}: {
  issuer: FiscalIssuer
  details: FiscalConfig
  abroad: boolean
  /** A document of another country among the client's tax ids. */
  hasOtherTaxId: boolean
  /** Of this country: only those withhold federal taxes. */
  isCompany: boolean
  /** The details its last check found missing. */
  missing: string[]
  errorOf: (key: string) => string | undefined
  onAbroad: (abroad: boolean) => void
  onChange: (values: FiscalConfig) => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const text = (key: string) => (typeof details[key] === 'string' ? (details[key] as string) : '')

  const render = (part: string) => {
    const key = CLIENT_DETAILS + part
    return (
      <FiscalField
        key={key}
        issuer={issuer.key}
        field={issueField(issuer, key)}
        lookup={part}
        value={details[part]}
        config={{}}
        error={errorOf(key)}
        onChange={(value) => onChange({ [part]: value })}
        onPick={(option) => {
          queryClient.setQueryData(fiscalOptionKey(issuer.key, part, option.value), option.label)
          onChange({ [part]: option.value })
        }}
      />
    )
  }

  // An issuer of its own asks by plain text for whatever it says is missing.
  if (!isNfse(issuer)) return [...new Set([...Object.keys(details), ...missing])].map(render)
  return (
    <>
      <div className="flex items-center justify-between gap-4">
        <Label htmlFor="payee-form-abroad">{t('fiscalDocuments.issue.customerAbroad')}</Label>
        <span className="flex shrink-0 items-center max-sm:min-h-11">
          <Switch
            id="payee-form-abroad"
            checked={abroad}
            onCheckedChange={(next) => {
              onAbroad(next)
              onChange(OF_THE_OTHER)
            }}
          />
        </span>
      </div>
      {abroad && (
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
                value={text('country')}
                without={['BR']}
                onChange={(country) => onChange({ country })}
              />
            )}
          </FieldShell>
          {(!hasOtherTaxId || text('foreign_tax_id')) && (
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
                  value={text('foreign_tax_id')}
                  onChange={({ target }) => onChange({ foreign_tax_id: target.value })}
                />
              )}
            </FieldShell>
          )}
          {!hasOtherTaxId && !text('foreign_tax_id') && render('no_tax_id_reason')}
        </>
      )}
      <div className="grid items-start gap-4 sm:grid-cols-2">
        {(abroad ? ADDRESS_ABROAD : BRAZILIAN_ADDRESS).map(render)}
      </div>
      {((isCompany && !abroad) || details.federal_withholding === true) && (
        <FiscalWithholding issuer={issuer} values={details} errorOf={errorOf} onChange={onChange} />
      )}
    </>
  )
}
