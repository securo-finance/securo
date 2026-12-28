import { useId, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Button } from '@/components/ui/button'
import { useAmountNotation } from '@/hooks/use-amount-reader'
import { useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { unreadableAmount } from '@/lib/amount-bounds'
import { formatAmountInput } from '@/lib/format'
import { cn } from '@/lib/utils'

type AmountRangeProps = {
  min: string
  max: string
  onApply: (min: string, max: string) => void
  onReset: () => void
}

/**
 * The filter keeps its bounds as plain dot numbers, the way they sit in the
 * URL. One with more than two decimals is written whole, so it is refused
 * instead of rounded into another filter.
 */
function boundText(bound: string, locale: string): string {
  const value = Number(bound)
  return bound.trim() === '' || !Number.isFinite(value) ? '' : formatAmountInput(value, locale, 8)
}

/**
 * The amount range of the transactions filter, typed and read in the workspace
 * number format: "12,50" in pt-BR is twelve and a half. Mount it when the range
 * opens, so it starts from the applied bounds.
 */
export function TransactionsAmountRange(props: AmountRangeProps) {
  // The fields keep the notation they mount with, so they wait for the setting.
  return useDisplayLocaleSettled() ? <AmountRangeFields {...props} /> : null
}

function AmountRangeFields({ min, max, onApply, onReset }: AmountRangeProps) {
  const { t } = useTranslation()
  const id = useId()
  const notation = useAmountNotation()
  const [minText, setMinText] = useState(() => boundText(min, notation.locale))
  const [maxText, setMaxText] = useState(() => boundText(max, notation.locale))

  const read = (text: string) =>
    unreadableAmount(text, notation.locale, { min: 0 }) ? null : notation.read(text)
  const minValue = read(minText)
  const maxValue = read(maxText)

  const fields = [
    { key: 'min', label: t('transactions.filtersBar.amountMinLabel'), text: minText, setText: setMinText, value: minValue },
    { key: 'max', label: t('transactions.filtersBar.amountMaxLabel'), text: maxText, setText: setMaxText, value: maxValue },
  ].map((field) => ({ ...field, invalid: field.text.trim() !== '' && field.value === null }))
  const invalid = fields.some((field) => field.invalid)
  const canApply = !invalid && (minValue !== null || maxValue !== null)

  const apply = () => {
    if (invalid) return
    // Swap if user inverted the range so the filter still makes sense.
    const inverted = minValue !== null && maxValue !== null && minValue > maxValue
    const [low, high] = inverted ? [maxValue, minValue] : [minValue, maxValue]
    onApply(low === null ? '' : String(low), high === null ? '' : String(high))
  }

  return (
    <>
      <div className="grid grid-cols-2 gap-2">
        {fields.map((field) => (
          <div key={field.key}>
            <label
              htmlFor={`${id}-${field.key}`}
              className="block px-1 pb-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/80"
            >
              {field.label}
            </label>
            <input
              id={`${id}-${field.key}`}
              type="text"
              inputMode="decimal"
              placeholder={formatAmountInput(0, notation.locale, 2, 2)}
              value={field.text}
              onChange={(e) => field.setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  e.preventDefault()
                  apply()
                }
              }}
              aria-invalid={field.invalid || undefined}
              aria-describedby={field.invalid ? `${id}-error` : undefined}
              className={cn(
                'h-9 w-full rounded-md border border-border bg-card px-2 text-[13px] outline-none focus:border-primary/60 focus:ring-[2px] focus:ring-primary/15 sm:h-8',
                field.invalid && 'border-destructive focus:border-destructive focus:ring-destructive/20',
              )}
            />
          </div>
        ))}
      </div>
      {invalid && (
        <p id={`${id}-error`} role="alert" className="mt-2 text-xs text-destructive">
          {t('common.invalidAmount', { example: formatAmountInput(1234.56, notation.locale) })}
        </p>
      )}
      <p className="mt-2 text-[10.5px] leading-snug text-muted-foreground/80">
        {t('transactions.filtersBar.amountHint')}
      </p>
      <div className="mt-2 flex items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => {
            setMinText('')
            setMaxText('')
            onReset()
          }}
          className="text-[12px] font-medium text-muted-foreground transition-colors hover:text-foreground"
        >
          {t('transactions.filtersBar.reset')}
        </button>
        <Button type="button" size="sm" disabled={!canApply} onClick={apply}>
          {t('transactions.filtersBar.apply')}
        </Button>
      </div>
    </>
  )
}
