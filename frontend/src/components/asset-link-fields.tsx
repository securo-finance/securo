import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'

import { AmountField } from '@/components/amount-field'
import { CashBasisSwitch, HoldingPicker, IncomeTypeSelect } from '@/components/asset-income'
import { Label } from '@/components/ui/label'
import { useDisplayLocale, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { amountText, readAmount, relocaleDraft } from '@/lib/amount-bounds'
import { assets as assetsApi } from '@/lib/api'
import { sortHoldings } from '@/lib/asset-label'
import { TAX_RATE_BOUNDS } from '@/lib/withholding'
import type { AssetLinkAction } from '@/types'

/** How whole credits are linked, by a rule or several at once: the holding
 * they are income from, the payout's type, whether the credits are before
 * tax, and an optional flat rate of tax withheld. */
export function AssetLinkFields({
  id,
  value,
  onChange,
  visibleLabels = false,
  basisLabel,
}: {
  id: string
  value: AssetLinkAction
  onChange: (value: AssetLinkAction) => void
  /** Labels above the holding and the type; a rule's action row, where they
   * are the action's value, only names them for assistive technology. */
  visibleLabels?: boolean
  /** The before-tax switch's text, when it speaks of several credits. */
  basisLabel?: string
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const localeSettled = useDisplayLocaleSettled()
  const holdingsQuery = useQuery({
    queryKey: ['assets', 'archived'],
    queryFn: () => assetsApi.list(true),
  })
  const options = useMemo(() => sortHoldings(holdingsQuery.data ?? []), [holdingsQuery.data])
  // The rate as typed, in the display format; the value keeps the decimal.
  const [rate, setRate] = useState(() => ({
    locale,
    text: amountText(value.withholding_rate, locale, TAX_RATE_BOUNDS.places),
    stale: false,
  }))
  // The number format can land, or change, with the dialog open.
  if (rate.locale !== locale) {
    // Text that lost its meaning stays as typed, refused, until it is edited.
    setRate(rate.stale
      ? { ...rate, locale }
      : { locale, ...relocaleDraft(rate.text, rate.locale, locale, TAX_RATE_BOUNDS.places) })
  }
  const changeRate = (text: string) => {
    setRate({ locale, text, stale: false })
    const percent = readAmount(text, locale, TAX_RATE_BOUNDS)
    onChange({
      ...value,
      // Text that does not read stays NaN in the value, so Save waits.
      withholding_rate: text.trim() && percent == null ? NaN : percent || null,
    })
  }
  const status = holdingsQuery.data ? 'success' : holdingsQuery.isError ? 'error' : 'pending'

  return (
    <>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <div className="min-w-0 space-y-1">
          {visibleLabels && <Label htmlFor={`${id}-holding`}>{t('assetIncome.holding')}</Label>}
          <HoldingPicker
            id={`${id}-holding`}
            ariaLabel={visibleLabels ? undefined : t('assetIncome.holding')}
            value={value.asset_id ?? ''}
            holding={options.find((a) => a.id === value.asset_id)}
            options={options}
            status={status}
            onChange={(assetId) => onChange({ ...value, asset_id: assetId })}
          />
        </div>
        <div className="min-w-0 space-y-1">
          {visibleLabels && <Label htmlFor={`${id}-type`}>{t('assetIncome.type')}</Label>}
          <IncomeTypeSelect
            id={`${id}-type`}
            ariaLabel={visibleLabels ? undefined : t('assetIncome.type')}
            value={value.income_type}
            onChange={(income_type) => onChange({ ...value, income_type })}
          />
        </div>
        <div className="space-y-1">
          <AmountField
            label={`${t('rules.linkTaxRate')} (%)`}
            value={rate.text}
            onChange={changeRate}
            locale={locale}
            bounds={TAX_RATE_BOUNDS}
            stale={rate.stale}
            placeholder="0"
            disabled={!localeSettled}
          />
        </div>
      </div>
      <CashBasisSwitch
        id={`${id}-basis`}
        label={basisLabel}
        value={value.cash_basis ?? 'net'}
        onChange={(cash_basis) => onChange({ ...value, cash_basis })}
      />
    </>
  )
}
