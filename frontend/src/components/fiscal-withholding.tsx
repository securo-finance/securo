import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import { FieldShell, FiscalField } from '@/components/fiscal-field'
import { Input } from '@/components/ui/input'
import { useAmountNotation } from '@/hooks/use-amount-reader'
import { CLIENT_DETAILS, issueField } from '@/lib/fiscal-issue'
import { fieldId } from '@/lib/fiscal-setup'
import { formatAmountInput } from '@/lib/format'
import type { FiscalConfig, FiscalIssuer } from '@/types'

/** The usual rate, for most services. */
const USUAL_INCOME_TAX = '1.5'

/**
 * The federal taxes a client withholds. Whether they are due depends on the
 * contract, so nothing turns this on but the person; what it then suggests is
 * the usual rates.
 */
export function FiscalWithholding({
  issuer,
  values,
  inDas = false,
  errorOf,
  onChange,
}: {
  issuer: FiscalIssuer
  values: FiscalConfig
  /** The company pays the rest inside the DAS, so only social security is asked. */
  inDas?: boolean
  errorOf: (key: string) => string | undefined
  onChange: (values: FiscalConfig) => void
}) {
  const written = (part: string) => (typeof values[part] === 'string' ? (values[part] as string) : '')
  const toggle = (part: string, set: (on: boolean) => void) => {
    const key = CLIENT_DETAILS + part
    return (
      <FiscalField
        issuer={issuer.key}
        field={issueField(issuer, key)}
        value={values[part]}
        config={{}}
        error={errorOf(key)}
        onChange={(on) => set(on === true)}
        onPick={() => {}}
      />
    )
  }
  const rate = (part: string) => (
    <Rate
      key={part}
      issuer={issuer}
      part={part}
      value={written(part)}
      error={errorOf(CLIENT_DETAILS + part)}
      onChange={(value) => onChange({ [part]: value })}
    />
  )
  // Said before, or by another company: in sight, so it can be cleared.
  const asks = (part: string) => !inDas || !!values[part] || !!errorOf(CLIENT_DETAILS + part)

  return (
    <div className="space-y-4">
      {toggle('federal_withholding', (on) =>
        onChange({
          federal_withholding: on,
          ...(on &&
            !inDas && {
              irrf_rate: written('irrf_rate') || USUAL_INCOME_TAX,
              social_withheld: values.social_withheld ?? true,
            }),
        }),
      )}
      {values.federal_withholding === true && (
        <>
          {asks('irrf_rate') && rate('irrf_rate')}
          {asks('social_withheld') &&
            toggle('social_withheld', (social_withheld) => onChange({ social_withheld }))}
          {rate('inss_rate')}
        </>
      )}
    </div>
  )
}

/** Typed in the person's notation, kept as a plain number. */
function Rate({
  issuer,
  part,
  value,
  error,
  onChange,
}: {
  issuer: FiscalIssuer
  part: string
  value: string
  error?: string
  onChange: (value: string) => void
}) {
  const { t } = useTranslation()
  const notation = useAmountNotation()
  const [typed, setTyped] = useState(() =>
    value && Number.isFinite(Number(value)) ? formatAmountInput(Number(value), notation.locale, 10) : value,
  )
  const { key, label } = issueField(issuer, CLIENT_DETAILS + part)
  return (
    <FieldShell id={fieldId(key)} label={t(label)} hint={t(`${label}_hint`)} error={error}>
      {(aria) => (
        <Input
          {...aria}
          id={fieldId(key)}
          inputMode="decimal"
          autoComplete="off"
          className="max-sm:h-11"
          value={typed}
          onChange={({ target }) => {
            setTyped(target.value)
            const read = notation.read(target.value.replace('%', ''))
            // Unreadable goes as it is: the server says what it expects.
            onChange(read === null ? target.value.trim() : String(read))
          }}
        />
      )}
    </FieldShell>
  )
}
