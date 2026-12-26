import { useId } from 'react'
import { useTranslation } from 'react-i18next'

import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { type AmountBounds, unreadableAmount } from '@/lib/amount-bounds'
import { formatAmountInput } from '@/lib/format'

/**
 * A number field read with the display locale's separators, the same way the
 * transaction dialog reads its amount. A browser number field always took the
 * dot, so "10.25" meant one amount here and another there (#2517, #2518).
 * Give it a `label`, or an `ariaLabel` when the label is elsewhere.
 * `stale` refuses text that lost its meaning when the format changed (see
 * `relocaleDraft`), whatever it reads as now.
 */
export function AmountField({
  label,
  ariaLabel,
  value,
  onChange,
  locale,
  bounds,
  placeholder,
  disabled,
  className,
  stale = false,
}: {
  label?: string
  ariaLabel?: string
  value: string
  onChange: (value: string) => void
  locale: string
  bounds?: AmountBounds
  placeholder?: string
  disabled?: boolean
  className?: string
  stale?: boolean
}) {
  const { t } = useTranslation()
  const id = useId()
  const invalid = stale || unreadableAmount(value, locale, bounds)
  return (
    <>
      {label && <Label htmlFor={id}>{label}</Label>}
      <Input
        id={id}
        type="text"
        inputMode="decimal"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        disabled={disabled}
        className={className}
        aria-label={label ? undefined : ariaLabel}
        aria-invalid={invalid || undefined}
        aria-describedby={invalid ? `${id}-error` : undefined}
      />
      {invalid && (
        <p id={`${id}-error`} role="alert" className="text-xs text-destructive">
          {t('common.invalidAmount', { example: formatAmountInput(1234.56, locale) })}
        </p>
      )}
    </>
  )
}
