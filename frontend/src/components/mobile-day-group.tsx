import { useTranslation } from 'react-i18next'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { dayHeading, todayInTimezone } from '@/lib/date-utils'
import { resolveSupportedLang } from '@/lib/i18n'
import { MOBILE_LIST_CARD } from '@/lib/mobile-list-card'

/** One day of a phone transaction list: its title, and its rows in a card. */
export function MobileDayGroup({
  date,
  locale,
  children,
}: {
  date: string
  locale: string
  children: React.ReactNode
}) {
  const today = todayInTimezone(useEffectiveTimezone())
  const { i18n } = useTranslation()
  const language = resolveSupportedLang(i18n.resolvedLanguage ?? i18n.language)
  return (
    <section>
      <h2 className="px-1 pb-1 text-[13px] font-semibold leading-5 text-foreground">
        {dayHeading(date, today, locale, language)}
      </h2>
      <div className={MOBILE_LIST_CARD}>{children}</div>
    </section>
  )
}
