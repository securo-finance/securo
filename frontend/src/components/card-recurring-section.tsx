import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { EyeOff, RotateCcw } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useWorkspace } from '@/contexts/workspace-context'
import { recurring as recurringApi } from '@/lib/api'
import { formatCurrency } from '@/lib/format'
import { cn } from '@/lib/utils'
import type { CardRecurringItem } from '@/types'

// "Not a subscription" is kept in this browser, per workspace: a hint about
// what to show, not data, so it needs no table and no migration.
const storageKey = (workspaceId: string | null | undefined) =>
  `securo.cardRecurring.hidden.${workspaceId ?? 'none'}`

function readHidden(key: string): Set<string> {
  try {
    return new Set(JSON.parse(localStorage.getItem(key) ?? '[]') as string[])
  } catch {
    return new Set()
  }
}

export function CardRecurringSection() {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { current } = useWorkspace()
  const key = storageKey(current?.id)
  const [stored, setStored] = useState(() => ({ key, hidden: readHidden(key) }))
  // Another workspace keeps its own list: re-read it when the key changes.
  const hidden = stored.key === key ? stored.hidden : readHidden(key)
  const setHidden = (next: Set<string>) => setStored({ key, hidden: next })
  const [showHidden, setShowHidden] = useState(false)

  const { data, isLoading, isError } = useQuery({
    queryKey: ['card-recurring', current?.id],
    queryFn: () => recurringApi.cardDetected(),
  })

  const toggle = (item: CardRecurringItem) => {
    const next = new Set(hidden)
    if (next.has(item.key)) next.delete(item.key)
    else next.add(item.key)
    localStorage.setItem(key, JSON.stringify([...next]))
    setHidden(next)
  }

  const visible = useMemo(
    () => (data?.items ?? []).filter((i) => showHidden || !hidden.has(i.key)),
    [data, hidden, showHidden],
  )
  const hiddenCount = (data?.items ?? []).filter((i) => hidden.has(i.key)).length
  const subscriptions = visible.filter((i) => i.kind === 'subscription')
  const habits = visible.filter((i) => i.kind === 'habit')
  // Totals leave out what was hidden, so they match the list on screen.
  const activeMonthly = subscriptions
    .filter((i) => i.is_active && !hidden.has(i.key))
    .reduce((sum, i) => sum + Number(i.monthly_cost), 0)
  const habitsAnnual = habits
    .filter((i) => !hidden.has(i.key))
    .reduce((sum, i) => sum + Number(i.annual_cost), 0)
  const money = (value: number | string) =>
    mask(formatCurrency(Number(value), data?.currency ?? 'BRL', locale))

  const row = (item: CardRecurringItem) => (
    <li
      key={item.key}
      data-testid="card-recurring-row"
      className={cn(
        'px-4 sm:px-5 py-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm border-b border-border last:border-0',
        (hidden.has(item.key) || !item.is_active) && 'opacity-60',
      )}
    >
      <span className="font-medium text-foreground min-w-0 flex-1 truncate" title={item.merchant_names.join(' / ')}>
        {item.merchant_names[0] ?? item.brand}
      </span>
      <span className="text-xs text-muted-foreground">
        {item.is_active ? t('cardRecurring.active') : t('cardRecurring.stopped')}
        {' · '}
        {t('cardRecurring.charges', { count: item.occurrence_count })}
      </span>
      <span className="tabular-nums text-foreground">
        {item.kind === 'subscription'
          ? t('cardRecurring.perMonth', { amount: money(item.monthly_cost) })
          : t('cardRecurring.perYear', { amount: money(item.annual_cost) })}
      </span>
      <Button
        variant="ghost"
        size="sm"
        onClick={() => toggle(item)}
        aria-label={hidden.has(item.key) ? t('cardRecurring.unhide') : t('cardRecurring.hide')}
        title={hidden.has(item.key) ? t('cardRecurring.unhide') : t('cardRecurring.hide')}
      >
        {hidden.has(item.key) ? <RotateCcw size={14} aria-hidden /> : <EyeOff size={14} aria-hidden />}
      </Button>
    </li>
  )

  return (
    <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden mt-6">
      <div className="px-4 sm:px-5 py-4 border-b border-border flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="text-sm font-semibold text-foreground">{t('cardRecurring.title')}</p>
          <p className="text-xs text-muted-foreground">{t('cardRecurring.description')}</p>
        </div>
        {hiddenCount > 0 && (
          <Button variant="outline" size="sm" onClick={() => setShowHidden((v) => !v)}>
            {showHidden ? t('cardRecurring.hideHidden') : t('cardRecurring.showHidden', { count: hiddenCount })}
          </Button>
        )}
      </div>

      {isLoading && <p className="px-5 py-4 text-sm text-muted-foreground">{t('common.loading')}</p>}
      {isError && <p className="px-5 py-4 text-sm text-rose-500">{t('common.error')}</p>}

      {data && (
        <>
          {data.unconverted_currencies.length > 0 && (
            <p className="px-5 py-2 text-xs text-amber-600 border-b border-border">
              {t('cardRecurring.unconverted', { currencies: data.unconverted_currencies.join(', ') })}
            </p>
          )}
          <div className="px-4 sm:px-5 pt-4 pb-1 flex flex-wrap items-baseline justify-between gap-2">
            <p className="text-xs font-semibold uppercase text-muted-foreground">{t('cardRecurring.subscriptions')}</p>
            <p className="text-sm tabular-nums">{t('cardRecurring.activeTotal', { amount: money(activeMonthly) })}</p>
          </div>
          {subscriptions.length > 0
            ? <ul>{subscriptions.map(row)}</ul>
            : <p className="px-5 pb-3 text-sm text-muted-foreground">{t('cardRecurring.none')}</p>}
          <div className="px-4 sm:px-5 pt-4 pb-1 flex flex-wrap items-baseline justify-between gap-2 border-t border-border">
            <p className="text-xs font-semibold uppercase text-muted-foreground">{t('cardRecurring.habits')}</p>
            <p className="text-sm tabular-nums">{t('cardRecurring.habitsTotal', { amount: money(habitsAnnual) })}</p>
          </div>
          {habits.length > 0
            ? <ul>{habits.map(row)}</ul>
            : <p className="px-5 pb-3 text-sm text-muted-foreground">{t('cardRecurring.none')}</p>}
          {data.installment_rows_left_out > 0 && (
            <p className="px-5 py-3 text-xs text-muted-foreground border-t border-border">
              {t('cardRecurring.installmentsLeftOut', { count: data.installment_rows_left_out })}
            </p>
          )}
        </>
      )}
    </div>
  )
}
