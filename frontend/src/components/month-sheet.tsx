import { useMemo, useState, type PointerEvent, type ReactNode } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { CheckCircle2, Circle, CircleDashed, CircleDot } from 'lucide-react'
import { toast } from 'sonner'

import { Failed, type DashboardScope } from '@/components/dashboard-widgets'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { Hint } from '@/components/ui/tooltip'
import { useWorkspace } from '@/contexts/workspace-context'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { useMonthSheet } from '@/hooks/use-month-sheet'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { transactions } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { addDays, daysBetween } from '@/lib/financial-month'
import { formatCurrency } from '@/lib/format'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { cn } from '@/lib/utils'
import type { MonthSheet, MonthSheetRow } from '@/types'

const SECTIONS = ['income', 'fixed', 'cards', 'variable'] as const
type GroupKey = (typeof SECTIONS)[number] | 'outside'

// Each group keeps one colour in the filter and beside its rows. They differ in
// lightness too, not only in hue.
const COLORS: Record<GroupKey, string> = {
  income: 'bg-emerald-600 dark:bg-emerald-500',
  fixed: 'bg-indigo-800 dark:bg-indigo-600',
  cards: 'bg-indigo-400 dark:bg-indigo-300',
  variable: 'bg-amber-600 dark:bg-amber-500',
  outside: 'bg-slate-400 dark:bg-slate-500',
}

const STATUS_ICONS = {
  settled: CheckCircle2,
  partial: CircleDot,
  waiting: Circle,
  planned: CircleDashed,
  open: CircleDashed,
}

const ROWS_SHOWN = 10
// Days a chart label needs between itself and the closing balance's, at the end.
const RISE_ROOM = 8
const FALL_ROOM = 4

/** One line of the month, with its amount signed by what it does to the balance. */
interface Movement {
  key: string
  group: GroupKey
  name: string
  date: string | null
  amount: number
  upcoming: boolean
  /** Set when no rate converts the amount, listed then in its own currency. */
  currency?: string
  /** What it does to the balance, in the sheet's currency, when that is known. */
  cash?: number
  /** Missing for a movement that is neither income nor spending. */
  row?: MonthSheetRow
}

type Money = (value: string | number) => string

function useMoney(currency: string): Money {
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  return (value) => mask(formatCurrency(Number(value), currency, locale))
}

/** The day, in the person's own words for it. */
function useDayLabel() {
  const locale = useDateLocale()
  return (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString(locale, { day: '2-digit', month: 'short' })
}

const sum = (values: number[]) => values.reduce((total, value) => total + value, 0)

/** The sentence under the headline: what is still missing in the month. */
export function MonthSheetStory({ sheet }: { sheet: MonthSheet }) {
  const { t } = useTranslation()
  const money = useMoney(sheet.currency)
  const ahead = sheet.balance === null
  let text: string | null = null
  if (ahead || sheet.expected_balance === null) {
    text = sheet.opening_balance === null
      ? null
      : t(ahead ? 'widgets.monthSheet.storyAhead' : 'widgets.monthSheet.storyBegan', { opening: money(sheet.opening_balance) })
  } else {
    const ahead = cashMovements(listMovements(sheet, t('widgets.monthSheet.outsideOther'))).filter((item) => item.upcoming)
    const receive = ahead.filter((item) => item.amount > 0)
    const pay = ahead.filter((item) => item.amount < 0)
    const total = (items: Movement[]) => money(Math.abs(sum(items.map((item) => item.amount))))
    if (pay.length > 0 && receive.length > 0) {
      text = t('widgets.monthSheet.payAndReceive', { pay: total(pay), receive: total(receive) })
    } else if (pay.length > 0) {
      text = pay.length === 1
        ? t('widgets.monthSheet.payOne', { name: pay[0].name, amount: total(pay) })
        : t('widgets.monthSheet.payMany', { amount: total(pay) })
    } else if (receive.length > 0) {
      text = receive.length === 1
        ? t('widgets.monthSheet.receiveOne', { name: receive[0].name, amount: total(receive) })
        : t('widgets.monthSheet.receiveMany', { amount: total(receive) })
    } else {
      text = t('widgets.monthSheet.nothingPending')
    }
  }
  return text && <p className="mt-2 text-sm">{text}</p>
}

/** The balance card opened up: the month as a line of its balance, and under it
 * what is still to happen and what already did. */
export function MonthSheetDetail({ scope, spending, savings, netWorth, accrual, onAccrualChange }: {
  scope: DashboardScope
  /** The card's own figures, kept beside the month. */
  spending: ReactNode
  savings: ReactNode
  netWorth: ReactNode
  /** Whether the spending figure counts a card purchase when its bill is due. */
  accrual: boolean
  onAccrualChange: (accrual: boolean) => void
}) {
  const { t } = useTranslation()
  const { data: sheet, isLoading, isError, refetch } = useMonthSheet(scope, !scope.noAccounts)
  const money = useMoney(sheet?.currency ?? scope.currency)
  const movements = useMemo(() => (sheet ? listMovements(sheet, t('widgets.monthSheet.outsideOther')) : []), [sheet, t])

  return (
    <div className="flex flex-col gap-6">
      {isError && <Failed onRetry={() => void refetch()} />}
      {isLoading && <Skeleton className="h-64 w-full" />}
      {sheet && sheet.opening_balance !== null && <BalanceLine key={sheet.start} sheet={sheet} movements={cashMovements(movements)} money={money} />}
      <div className="grid items-start gap-6 @3xl:grid-cols-[minmax(0,1fr)_16rem] @5xl:gap-10">
        <div className="min-w-0">
          {isLoading && <Skeleton className="h-64 w-full" />}
          {sheet && <Movements key={sheet.start} sheet={sheet} movements={movements} money={money} />}
        </div>
        <aside className="flex flex-col gap-5 rounded-xl bg-muted/50 p-5">
          {/* First in the panel: nothing above the switch changes height when it is used. */}
          <div className="flex items-center gap-2.5">
            <Switch id="overview-accrual" checked={accrual} onCheckedChange={onAccrualChange} />
            <label htmlFor="overview-accrual" className="text-sm font-medium">{t('widgets.monthSheet.accrual')}</label>
          </div>
          <div>
            {spending}
            <p className="mt-2 min-h-8 text-xs text-muted-foreground">
              {t(accrual ? 'widgets.monthSheet.accrualHint' : 'widgets.monthSheet.purchaseHint')}
            </p>
          </div>
          {savings}
          {netWorth}
        </aside>
      </div>
    </div>
  )
}

/** The movements the balance moves by, each at what it moves it. */
function cashMovements(movements: Movement[]): Movement[] {
  return movements.flatMap((item) => (item.cash === undefined ? [] : [{ ...item, amount: item.cash }]))
}

function listMovements(sheet: MonthSheet, unnamed: string): Movement[] {
  const rows = SECTIONS.flatMap((group) => sheet[group].rows.map((row, index): Movement => {
    // An amount no rate converts is out of the balance, yet still owed.
    const left = row.unconverted_currency
      ? (row.status === 'settled' ? 0 : Number(row.amount) - Number(row.settled_amount))
      : Number(row.remaining)
    // Money back is negative in its section, so "left" is any non-zero.
    const amount = left !== 0 ? left : Number(row.amount)
    const sign = group === 'income' ? 1 : -1
    // A row with no rate still has what the account is charged for it.
    const charged = Number(row.remaining)
    // What a settled bill moved in another month is not this month's cash.
    const moved = left !== 0 ? left : Number(row.amount) - Number(row.paid_outside_month)
    return {
      // One transaction can sit in two sections (a split with money back).
      key: row.transaction_id
        ? `${group}-${row.transaction_id}`
        : `${group}-${row.recurring_id ?? row.account_id}-${row.date}-${index}`,
      group,
      name: row.description,
      date: row.date,
      amount: sign * amount,
      cash: row.unconverted_currency
        ? (charged ? sign * charged : undefined)
        : (moved ? sign * moved : undefined),
      // Marked paid ahead of its date, a row with no rate still has its
      // charge to make: it stays among what is to come until the cash moves.
      upcoming: left !== 0 || charged !== 0,
      currency: row.unconverted_currency ?? undefined,
      row,
    }
  }))
  const outside = [...sheet.outside_items, ...sheet.outside_ahead].map((item, index): Movement => ({
    key: `outside-${index}`,
    group: 'outside',
    name: item.name ?? unnamed,
    date: item.date,
    amount: Number(item.amount),
    cash: Number(item.amount),
    upcoming: index >= sheet.outside_items.length,
  }))
  return [...rows, ...outside]
}

/** The balance through the month: a full line for what happened, a dashed one
 * for what is expected. It starts from the opening balance, so a month that
 * spends more than it earns shows where the money came from. */
function BalanceLine({ sheet, movements, money }: { sheet: MonthSheet; movements: Movement[]; money: Money }) {
  const { t } = useTranslation()
  const dayLabel = useDayLabel()
  const [active, setActive] = useState<number | null>(null)
  // Days are counted from the first one the month covers (ADR 0105), which is
  // not the 1st under a financial month rule.
  const length = daysBetween(sheet.start, sheet.end) + 1
  const ahead = sheet.balance === null
  const running = !ahead && sheet.expected_balance !== null
  const dayOf = (iso: string) => daysBetween(sheet.start, iso) + 1
  const today = ahead ? 0 : running ? dayOf(sheet.today) : length

  const isoOf = (day: number) => addDays(sheet.start, day - 1)

  const levels: number[] = [Number(sheet.opening_balance)]
  const real = new Map(sheet.days.map((day) => [dayOf(day.date), Number(day.balance)]))
  const expected = new Map<number, number>()
  for (const item of movements) {
    if (!item.upcoming || !item.date) continue
    // What is late can only happen from now on, an earlier month's included.
    const day = item.date < sheet.start ? today + 1 : Math.max(dayOf(item.date), today + 1)
    expected.set(Math.min(day, length), (expected.get(Math.min(day, length)) ?? 0) + item.amount)
  }
  for (let day = 1; day <= length; day++) {
    const before = day === today + 1 && !ahead ? Number(sheet.balance) : levels[day - 1]
    // Today is the balance itself, whatever the days before it add up to.
    const reached = day === today && running ? Number(sheet.balance) : (real.get(day) ?? before)
    levels.push(day <= today ? reached : before + (expected.get(day) ?? 0))
  }
  // On the last day nothing can come later, so what is missing ends the line.
  const closing = Number(sheet.expected_balance ?? sheet.balance)

  const low = Math.min(0, ...levels, closing)
  const high = Math.max(...levels, closing, low + 1)
  const x = (day: number) => ((day - 1) / length) * 100
  const y = (value: number) => ((high - value) / (high - low)) * 100
  const steps = (from: number, to: number) => {
    const points: string[] = []
    for (let day = from; day <= to; day++) {
      points.push(`${x(day)} ${y(levels[day - 1])}`, `${x(day)} ${y(levels[day])}`)
    }
    return points
  }
  const nowX = x(today + 0.5)
  const nowPoint = `${nowX} ${y(Number(sheet.balance ?? 0))}`
  const past = today === 0 ? [] : [...steps(1, today), running ? nowPoint : `100 ${y(closing)}`]
  const future = ahead ? [...steps(1, length), `100 ${y(closing)}`]
    : running ? [nowPoint, ...steps(today + 1, length), `100 ${y(closing)}`] : []

  // Only the two days that shaped the month are named; the rest is in the list.
  const change = (day: number) => levels[day] - levels[day - 1]
  const days = Array.from({ length }, (_, index) => index + 1)
  const rise = days.reduce((best, day) => (change(day) > change(best) ? day : best), 1)
  const fall = days.reduce((best, day) => (change(day) < change(best) ? day : best), 1)
  const matters = (day: number) => Math.abs(change(day)) > (high - low) * 0.15
  const mainName = (day: number) => {
    const moved = change(day)
    const groups = new Map<GroupKey, number>()
    for (const item of movements) {
      if (item.date === isoOf(day) && Math.sign(item.amount) === Math.sign(moved)) {
        groups.set(item.group, (groups.get(item.group) ?? 0) + item.amount)
      }
    }
    const main = [...groups].sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))[0]
    return main ? t(`widgets.monthSheet.${main[0]}`) : dayLabel(isoOf(day))
  }
  const signed = (value: number) => `${value > 0 ? '+' : '−'}${money(Math.abs(value))}`
  const notes = [
    // The rise is named to the right of its day, the fall to the left.
    ...(change(rise) > 0 && matters(rise) && rise <= length - RISE_ROOM ? [{ day: rise, from: rise, to: Math.min(length, rise + 3), end: false }] : []),
    ...(change(fall) < 0 && matters(fall) && fall > 4 && fall <= length - FALL_ROOM && Math.abs(fall - rise) > 5
      ? [{ day: fall, from: fall - 4, to: fall - 1, end: true }] : []),
  ]

  const move = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect()
    setActive(Math.max(1, Math.min(length, Math.ceil(((event.clientX - box.left) / box.width) * length))))
  }
  const activeIso = active && isoOf(active)
  const label = 'pointer-events-none absolute whitespace-nowrap text-xs leading-4 text-muted-foreground'
  const strong = 'block text-[13px] font-semibold tabular-nums text-foreground'

  return (
    <figure dir="ltr" className="pt-9">
      <div
        role="img"
        aria-label={t('widgets.monthSheet.chart', { opening: money(sheet.opening_balance!), closing: money(closing) })}
        className="relative h-44 @3xl:h-52"
        onPointerMove={move}
        onPointerDown={move}
        onPointerLeave={() => setActive(null)}
      >
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="absolute inset-0 size-full overflow-visible text-primary">
          {past.length > 0 && (
            <>
              <path d={`M${past.join(' L')} L${running ? nowX : 100} ${y(0)} L0 ${y(0)} Z`} fill="currentColor" opacity={0.08} />
              <path d={`M${past.join(' L')}`} fill="none" stroke="currentColor" strokeWidth={2.5} strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
            </>
          )}
          {future.length > 0 && (
            <path d={`M${future.join(' L')}`} fill="none" stroke="currentColor" strokeWidth={2.5} strokeDasharray="3 6" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
          )}
          <path d={`M0 ${y(0)} H100`} className="stroke-border" vectorEffect="non-scaling-stroke" />
        </svg>
        {active && <div className="pointer-events-none absolute inset-y-0 w-px bg-foreground/30" style={{ left: `${x(active + 0.5)}%` }} />}
        {running && (
          <>
            <div className="pointer-events-none absolute inset-y-0 border-s border-dashed border-muted-foreground/60" style={{ left: `${nowX}%` }} />
            <div className="pointer-events-none absolute size-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-primary ring-2 ring-card" style={{ left: `${nowX}%`, top: `${y(Number(sheet.balance))}%` }} />
          </>
        )}
        {active === null && (
          <>
            {notes.map(({ day, from, to, end }) => (
              <div
                key={day}
                className={cn(label, 'hidden @2xl:block', end ? '-translate-x-full -translate-y-full pe-1 text-right' : '-translate-y-full')}
                style={{ left: `${x(day)}%`, top: `calc(${y(Math.max(...levels.slice(from, to + 1)))}% - 8px)` }}
              >
                {mainName(day)}
                <strong className={strong}>{signed(change(day))}</strong>
              </div>
            ))}
            {running && today <= length - RISE_ROOM && (
              // A narrow chart has no room for it beside the closing balance late in the month.
              <div className={cn(label, '-translate-y-full ps-2.5', today > length / 2 && 'hidden @2xl:block')} style={{ left: `${nowX}%`, top: `calc(${y(Math.max(Number(sheet.balance), ...levels.slice(today + 1, today + 6)))}% - 8px)` }}>
                {t('widgets.monthSheet.today')}
                <strong className={strong}>{money(sheet.balance!)}</strong>
              </div>
            )}
            <div className={cn(label, 'right-0 -translate-y-full text-right')} style={{ top: `calc(${y(Math.max(closing, ...levels.slice(-4)))}% - 8px)` }}>
              {dayLabel(isoOf(length))}
              <strong className={strong}>{money(closing)}</strong>
            </div>
          </>
        )}
        {active !== null && activeIso && (
          <div
            className={cn('pointer-events-none absolute -top-9 z-10 w-max max-w-56 rounded-lg border border-border bg-popover px-3 py-2 text-xs text-popover-foreground shadow-md', active > length / 2 ? '-translate-x-full -ms-2' : 'ms-2')}
            style={{ left: `${x(active + 0.5)}%` }}
          >
            <p className="flex justify-between gap-4 font-medium">
              <span>{dayLabel(activeIso)}</span>
              <span className="tabular-nums">{money(levels[active])}</span>
            </p>
            {movements.filter((item) => item.date === activeIso).slice(0, 5).map((item) => (
              <p key={item.key} className="mt-1 flex justify-between gap-4 text-muted-foreground">
                <span className="truncate">{item.name}</span>
                <span className="shrink-0 tabular-nums">{signed(item.amount)}</span>
              </p>
            ))}
          </div>
        )}
      </div>
      <div aria-hidden="true" className="relative mt-2 h-4 text-xs tabular-nums text-muted-foreground">
        {[1, 8, 15, 22, 29].filter((day) => day <= length).map((day) => (
          <span key={day} className="absolute" style={{ left: `${x(day)}%` }}>{Number(isoOf(day).slice(8))}</span>
        ))}
      </div>
    </figure>
  )
}

/** The month's movements, narrowed to one group by the buttons above them. */
function Movements({ sheet, movements, money }: { sheet: MonthSheet; movements: Movement[]; money: Money }) {
  const { t } = useTranslation()
  const { canWrite } = useWorkspace()
  const queryClient = useQueryClient()
  const [group, setGroup] = useState<GroupKey | null>(null)
  const toggle = useMutation({
    mutationFn: (row: MonthSheetRow) =>
      transactions.update(row.transaction_id!, { is_paid: row.status !== 'settled' }),
    onSuccess: () => invalidateFinancialQueries(queryClient),
    onError: (error) => toast.error(extractApiError(error)),
  })
  // A category names the group better when there is only one.
  const categories = new Set([...sheet.outside_items, ...sheet.outside_ahead].map((item) => item.category))
  const outsideName = categories.size === 1 ? [...categories][0] : null
  const groups = ([...SECTIONS, 'outside'] as const)
    .filter((key) => movements.some((item) => item.group === key))
    .map((key) => ({
      key,
      name: (key === 'outside' && outsideName) || t(`widgets.monthSheet.${key}`),
      total: key === 'outside' ? Number(sheet.outside) + sum(sheet.outside_ahead.map((item) => Number(item.amount))) : Number(sheet[key].total),
    }))
  // The month can change under the filter, and leave its group empty.
  const chosen = groups.some((item) => item.key === group) ? group : null
  const visible = movements.filter((item) => chosen === null || item.group === chosen)
  const byDate = (a: Movement, b: Movement) => (a.date ?? '').localeCompare(b.date ?? '')
  const list = (items: Movement[], title: string, empty: string) => (
    <MovementList
      key={`${title}-${chosen}`}
      title={title}
      empty={empty}
      items={items}
      money={money}
      onToggle={canWrite ? (row) => toggle.mutate(row) : undefined}
      busyId={toggle.isPending ? toggle.variables?.transaction_id : undefined}
    />
  )
  // Nothing is expected of a past month, but a row can still be waiting in it.
  const past = sheet.balance !== null && sheet.expected_balance === null
  const upcoming = visible.filter((item) => item.upcoming)
  const done = visible.filter((item) => !item.upcoming)
  const pill = 'inline-flex min-h-10 items-center gap-2 rounded-xl border px-3.5 text-sm font-medium transition-colors'
  const look = (selected: boolean) => cn(pill, selected ? 'border-primary bg-primary/10' : 'border-border hover:bg-muted')

  return (
    <div className="flex flex-col gap-6">
      <div role="group" aria-label={t('widgets.monthSheet.filter')} className="flex flex-wrap gap-2">
        <button type="button" aria-pressed={chosen === null} onClick={() => setGroup(null)} className={look(chosen === null)}>
          {t('widgets.monthSheet.all')}
        </button>
        {groups.map(({ key, name, total }) => (
          <button key={key} type="button" aria-pressed={chosen === key} onClick={() => setGroup(chosen === key ? null : key)} className={look(chosen === key)}>
            <span aria-hidden="true" className={cn('size-2.5 shrink-0 rounded-[3px]', COLORS[key])} />
            {name}
            <span dir="ltr" className="font-normal tabular-nums text-muted-foreground">{money(total)}</span>
          </button>
        ))}
      </div>
      {(!past || upcoming.length > 0) && list(upcoming.sort(byDate), t(past ? 'widgets.monthSheet.waiting' : 'widgets.monthSheet.upcoming'), t('widgets.monthSheet.nothingUpcoming'))}
      {/* A month ahead has a past only when a bill of its was paid early. */}
      {(sheet.balance !== null || done.length > 0) && list(done.sort(byDate).reverse(), t('widgets.monthSheet.past'), t('widgets.monthSheet.nothingPast'))}
    </div>
  )
}

function MovementList({ title, empty, items, money, onToggle, busyId }: {
  title: string
  empty: string
  items: Movement[]
  money: Money
  onToggle?: (row: MonthSheetRow) => void
  busyId?: string | null
}) {
  const { t } = useTranslation()
  const [all, setAll] = useState(false)
  const hidden = items.length - ROWS_SHOWN
  return (
    <section>
      <h3 className="mb-1 text-sm font-semibold">{title}</h3>
      {items.length === 0 && <p className="py-2 text-sm text-muted-foreground">{empty}</p>}
      <ul>
        {(all ? items : items.slice(0, ROWS_SHOWN)).map((item) => (
          <MovementRow key={item.key} item={item} money={money} onToggle={onToggle} busy={busyId != null && busyId === item.row?.transaction_id} />
        ))}
      </ul>
      {hidden > 0 && (
        <button type="button" aria-expanded={all} onClick={() => setAll(!all)} className="min-h-10 text-sm font-medium text-primary hover:underline">
          {all ? t('widgets.monthSheet.showLess') : t('widgets.monthSheet.showMore', { n: hidden })}
        </button>
      )}
    </section>
  )
}

function MovementRow({ item, money: sheetMoney, onToggle, busy }: {
  item: Movement
  money: Money
  onToggle?: (row: MonthSheetRow) => void
  busy: boolean
}) {
  const { t } = useTranslation()
  const dayLabel = useDayLabel()
  const { row } = item
  const ownMoney = useMoney(item.currency ?? 'USD')
  const money = item.currency ? ownMoney : sheetMoney
  const income = row?.kind === 'income'
  const settled = !row || row.status === 'settled'
  const status = row && (settled
    ? t(income ? 'widgets.monthSheet.received' : 'widgets.monthSheet.paid')
    : t(`widgets.monthSheet.${row.status}`))
  const Icon = STATUS_ICONS[row?.status ?? 'settled']
  const icon = (
    <Icon size={16} aria-hidden="true" className={settled ? 'text-emerald-600 dark:text-emerald-400' : 'text-muted-foreground'} />
  )
  const action = t(
    settled ? 'widgets.monthSheet.markWaiting' : income ? 'widgets.monthSheet.markReceived' : 'widgets.monthSheet.markPaid',
  )
  const day = item.date && dayLabel(item.date)
  const paidElsewhere = Number(row?.paid_outside_month ?? 0)
  // Being planned is what the list already says.
  const state = [
    row && !settled && row.status !== 'planned'
      && (row.status === 'partial' ? `${status} ${money(row.settled_amount)}` : status),
    paidElsewhere !== 0 && t(paidElsewhere < Number(row!.amount)
      ? 'widgets.monthSheet.partlyNotFromAccounts' : 'widgets.monthSheet.notFromAccounts'),
    item.currency && t('assets.noFxRate'),
  ].filter(Boolean).join(' · ')

  return (
    <li className="flex min-h-11 items-center gap-3 py-1.5 text-sm">
      {row && onToggle && row.can_settle && row.transaction_id ? (
        <Hint label={action}>
          <button
            type="button"
            disabled={busy}
            aria-label={`${action}: ${item.name}`}
            onClick={() => onToggle(row)}
            className="-m-1 shrink-0 rounded-full p-1 hover:bg-muted disabled:opacity-50"
          >
            {icon}
          </button>
        </Hint>
      ) : status ? (
        <Hint label={status}>
          <span role="img" aria-label={status} className="shrink-0">{icon}</span>
        </Hint>
      ) : (
        <span className="w-4 shrink-0" />
      )}
      <span className="hidden w-16 shrink-0 whitespace-nowrap text-xs tabular-nums text-muted-foreground @xl:block">{day}</span>
      <span aria-hidden="true" className={cn('size-2.5 shrink-0 rounded-[3px]', COLORS[item.group])} />
      <span className="min-w-0 flex-1">
        {row?.detail && row.detail !== item.name ? (
          <Hint label={row.detail}><span className="block truncate">{item.name}</span></Hint>
        ) : (
          <span className="block truncate">{item.name}</span>
        )}
        {/* Narrow, the day goes under the name and leaves it the width. */}
        {/* The note on where the money left from is read whole, on as many lines as it takes. */}
        <span className={cn('block text-xs text-muted-foreground', !paidElsewhere && 'truncate')}>
          <span className="@xl:hidden">
            {/* A bill is dated by when it is due, which can be after it was paid. */}
            {row?.kind === 'card' ? t('widgets.monthSheet.due', { date: day }) : day}
            {state && ' · '}
          </span>
          {row?.kind === 'card' && <span className="hidden @xl:inline">{t('widgets.monthSheet.dueDate')}{state && ' · '}</span>}
          {state}
        </span>
      </span>
      <span dir="ltr" className={cn('shrink-0 font-medium tabular-nums', item.amount > 0 && 'text-emerald-700 dark:text-emerald-400')}>
        {item.amount > 0 ? '+' : '−'}{money(Math.abs(item.amount))}
      </span>
    </li>
  )
}
