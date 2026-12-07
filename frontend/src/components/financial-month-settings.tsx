import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { FinancialMonthError } from '@/components/financial-month-error'
import { HolidayCalendarPicker } from '@/components/holiday-calendar-picker'
import { useFinancialMonthTable } from '@/hooks/use-financial-month-table'
import { monthOf, shiftKey, spanOfKey } from '@/lib/financial-month'
import { ruleFromForm, type FinancialMonthForm } from '@/lib/financial-month-form'
import { spanLabel } from '@/lib/financial-month-label'

interface Props {
  value: FinancialMonthForm
  onChange: (next: FinancialMonthForm) => void
  /** Today in the workspace's calendar, `YYYY-MM-DD`. */
  today: string
  disabled?: boolean
}

export function FinancialMonthSettings({ value, onChange, today, disabled }: Props) {
  const { t, i18n } = useTranslation()
  const rule = ruleFromForm(value)
  // The preview reads the draft rule the way the app will: from the server when it needs the holiday calendars.
  const { table, pending, failed, retry } = useFinancialMonthTable(rule, today)
  const current = monthOf(table, today)
  const referenceYear = Number(today.slice(0, 4))
  const preview = [0, 1, 2].map((n) => spanOfKey(table, shiftKey(current.key, n)))
  // What is being typed, so the field can be empty on the way to another day.
  const [dayDraft, setDayDraft] = useState<string | null>(null)
  const clampDay = (raw: string) => Math.min(31, Math.max(1, Math.trunc(Number(raw)) || 1))

  return (
    <div className="space-y-1.5 md:col-span-2" data-testid="financial-month-settings">
      <Label htmlFor="ws-financial-month" className="text-[13px]">
        {t('workspace.financialMonth')}
      </Label>
      <div className="flex flex-wrap items-center gap-3">
        <Select
          value={value.mode}
          onValueChange={(v) => onChange({ ...value, mode: v as FinancialMonthForm['mode'] })}
          disabled={disabled}
        >
          <SelectTrigger id="ws-financial-month" className="h-10 rounded-lg w-full sm:w-64">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="calendar">{t('workspace.financialMonthModeCalendar')}</SelectItem>
            <SelectItem value="fixed_day">{t('workspace.financialMonthModeFixed')}</SelectItem>
            <SelectItem value="first_working_day">{t('workspace.financialMonthModeFirstWorking')}</SelectItem>
            <SelectItem value="last_working_day">{t('workspace.financialMonthModeLastWorking')}</SelectItem>
          </SelectContent>
        </Select>
        {value.mode === 'fixed_day' && (
          <>
            <Label htmlFor="ws-financial-month-day" className="text-[13px]">
              {t('workspace.financialMonthDay')}
            </Label>
            <Input
              id="ws-financial-month-day"
              type="number"
              min={1}
              max={31}
              className="h-10 w-20 rounded-lg"
              value={dayDraft ?? value.day}
              onChange={(e) => {
                setDayDraft(e.target.value)
                if (e.target.value !== '') onChange({ ...value, day: clampDay(e.target.value) })
              }}
              onBlur={() => setDayDraft(null)}
              disabled={disabled}
            />
            <div className="flex items-center gap-2">
              <Switch
                id="ws-financial-month-shift"
                checked={value.shiftToBankingDay}
                onCheckedChange={(shiftToBankingDay) => onChange({ ...value, shiftToBankingDay })}
                disabled={disabled}
              />
              <Label htmlFor="ws-financial-month-shift" className="text-[13px]">
                {t('workspace.financialMonthShift')}
              </Label>
            </div>
          </>
        )}
      </div>
      {value.mode !== 'calendar' && (value.mode !== 'fixed_day' || value.shiftToBankingDay) && (
        <HolidayCalendarPicker
          idPrefix="ws-financial-month-holidays"
          value={value.holidayCalendar}
          onChange={(holidayCalendar) => onChange({ ...value, holidayCalendar })}
          disabled={disabled}
        />
      )}
      <p className="text-[11px] text-muted-foreground leading-relaxed">{t('workspace.financialMonthHint')}</p>
      {failed && <FinancialMonthError onRetry={retry} />}
      {value.mode !== 'calendar' && !pending && !failed && (
        <div className="text-[12px] text-muted-foreground">
          <span className="font-medium">{t('workspace.financialMonthPreview')}</span>
          <ul className="mt-1 space-y-0.5">
            {preview.map((span) => (
              <li key={span.key}>{spanLabel(span, i18n.language, referenceYear)}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}
