import { useId, useState } from 'react'
import { format } from 'date-fns'
import { CalendarIcon } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { useDateLocale } from '@/hooks/use-display-locale'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { Button } from '@/components/ui/button'
import { Calendar } from '@/components/ui/calendar'
import { resolveDateFnsLocale } from '@/lib/date-fns-locale'
import { cn } from '@/lib/utils'

interface DatePickerInputProps {
  value: string
  onChange: (value: string) => void
  placeholder?: string
  className?: string
  disabled?: boolean
  /** Allow optional date fields to be cleared from the calendar. */
  clearable?: boolean
  align?: 'start' | 'center' | 'end'
  /** The id of the trigger button, so a `<Label htmlFor>` names this field. */
  id?: string
  /**
   * The id of the label naming this field. The trigger is named after it and
   * the date it shows, so a screen reader announces both on focus.
   */
  labelledBy?: string
  /** The first day that can be picked, as `yyyy-MM-dd`. */
  minDate?: string
  /** The last day that can be picked, as `yyyy-MM-dd`. */
  maxDate?: string
}

function DatePickerInput({
  value,
  onChange,
  placeholder,
  className,
  disabled,
  clearable = false,
  align = 'start',
  id,
  labelledBy,
  minDate,
  maxDate,
}: DatePickerInputProps) {
  const valueId = useId()
  const { t, i18n } = useTranslation()
  const [open, setOpen] = useState(false)
  const dateFnsLocale = resolveDateFnsLocale(i18n.resolvedLanguage ?? i18n.language)
  const dateLocale = useDateLocale()

  const selectedDate = value ? new Date(value + 'T00:00:00') : undefined
  const firstDate = minDate ? new Date(minDate + 'T00:00:00') : undefined
  const displayText = selectedDate
    ? selectedDate.toLocaleDateString(dateLocale)
    : placeholder || 'dd/mm/yyyy'

  return (
    <Popover open={open} onOpenChange={disabled ? undefined : setOpen}>
      <PopoverTrigger asChild>
        <button
          id={id}
          type="button"
          disabled={disabled}
          aria-labelledby={labelledBy ? `${labelledBy} ${valueId}` : undefined}
          className={cn(
            'inline-flex items-center gap-2 border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground hover:bg-muted/50 transition-colors cursor-pointer disabled:opacity-50 disabled:pointer-events-none min-w-[120px]',
            !value && 'text-muted-foreground',
            className,
          )}
        >
          <CalendarIcon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
          <span id={valueId}>{displayText}</span>
        </button>
      </PopoverTrigger>
      <PopoverContent align={align} collisionPadding={8} className="w-auto max-h-[var(--radix-popover-content-available-height)] overflow-y-auto overscroll-contain p-0">
        <Calendar
          mode="single"
          locale={dateFnsLocale}
          selected={selectedDate}
          defaultMonth={selectedDate ?? firstDate ?? new Date()}
          minDate={firstDate}
          maxDate={maxDate ? new Date(maxDate + 'T00:00:00') : undefined}
          onSelect={(date) => {
            if (!date) return
            onChange(format(date, 'yyyy-MM-dd'))
            setOpen(false)
          }}
        />
        {clearable && (
          <div className="border-t border-border p-2">
            <Button
              type="button"
              variant="ghost"
              className="w-full"
              disabled={!value || disabled}
              onClick={() => {
                onChange('')
                setOpen(false)
              }}
            >
              {t('common.clearDate')}
            </Button>
          </div>
        )}
      </PopoverContent>
    </Popover>
  )
}

export { DatePickerInput }
