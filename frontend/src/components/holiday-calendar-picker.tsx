import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'

import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { financialMonths } from '@/lib/api'
import { countryName } from '@/lib/country-name'

// Radix Select cannot hold an empty value, so "none" stands for it.
const NONE = '__none__'

interface Props {
  /** A country (`FI`) or country and subdivision (`BR-SP`), or null for weekends only. */
  value: string | null
  onChange: (next: string | null) => void
  disabled?: boolean
  idPrefix: string
}

/** Picks the holiday calendar a rule avoids, from the same list recurring schedules use. */
export function HolidayCalendarPicker({ value, onChange, disabled, idPrefix }: Props) {
  const { t, i18n } = useTranslation()
  const uiLocale = i18n.language
  const [country = '', ...rest] = (value ?? '').split('-')
  const region = rest.join('-')
  const { data: calendars, isError } = useQuery({
    queryKey: ['holiday-calendars'],
    queryFn: financialMonths.holidayCalendars,
    staleTime: Infinity,
  })
  const countries = useMemo(
    () =>
      (calendars ?? [])
        .map((c) => ({ ...c, name: countryName(c.country, uiLocale) }))
        .sort((a, b) => a.name.localeCompare(b.name, uiLocale)),
    [calendars, uiLocale],
  )
  const regions = useMemo(
    () =>
      [...(countries.find((c) => c.country === country)?.subdivisions ?? [])].sort((a, b) =>
        a.name.localeCompare(b.name, uiLocale),
      ),
    [countries, country, uiLocale],
  )

  return (
    <div className="flex flex-wrap items-center gap-3">
      <Label htmlFor={`${idPrefix}-country`} className="text-[13px]">
        {t('workspace.financialMonthHolidays')}
      </Label>
      <Select
        value={country || NONE}
        onValueChange={(v) => onChange(v === NONE ? null : v)}
        disabled={disabled}
      >
        <SelectTrigger id={`${idPrefix}-country`} className="h-10 rounded-lg w-full sm:w-56">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={NONE}>{t('workspace.financialMonthHolidaysNone')}</SelectItem>
          {country && !countries.some((c) => c.country === country) && (
            <SelectItem value={country}>{countryName(country, uiLocale)}</SelectItem>
          )}
          {countries.map((c) => (
            <SelectItem key={c.country} value={c.country}>
              {c.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {country && (regions.length > 0 || region) && (
        <Select
          value={region || NONE}
          onValueChange={(v) => onChange(v === NONE ? country : `${country}-${v}`)}
          disabled={disabled}
        >
          <SelectTrigger aria-label={t('workspace.financialMonthHolidayRegion')} className="h-10 rounded-lg w-full sm:w-56">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NONE}>{t('workspace.financialMonthHolidayNational')}</SelectItem>
            {region && !regions.some((r) => r.code === region) && <SelectItem value={region}>{region}</SelectItem>}
            {regions.map((r) => (
              <SelectItem key={r.code} value={r.code}>
                {r.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      )}
      {country === 'BR' && (
        <p className="basis-full text-[12px] text-muted-foreground">{t('recurring.holidayCalendarBRHelp')}</p>
      )}
      {isError && !calendars && (
        <span className="text-[12px] text-destructive">{t('recurring.holidayCalendarsLoadError')}</span>
      )}
    </div>
  )
}
