import type { TFunction } from 'i18next'
import { ArchiveX, CalendarClock, CalendarX, CalendarX2, Flag, Gauge, HandCoins, Link2, PiggyBank, ReceiptText, Repeat, Sparkles, Unplug, Users, type LucideIcon } from 'lucide-react'
import { forwardArrow } from '@/lib/format'
import { localized } from '@/lib/localized-text'
import type { AppNotification, AppNotificationKind, PluginNotification, QuotaCounterExcess } from '@/types'

export const NOTIFICATION_ICONS: Record<AppNotificationKind, LucideIcon> = {
  connection_error: Unplug,
  recurring_failed: CalendarX2,
  budget_threshold: PiggyBank,
  flag_overdue: Flag,
  reconciliation_pending: Link2,
  category_suggestions: Sparkles,
  invoice_overdue: ReceiptText,
  group_expense: Users,
  group_settlement: HandCoins,
  backup_failed: ArchiveX,
  quota_excess: Gauge,
  account_closing: CalendarX,
  agent_routine: CalendarClock,
  recurring_detected: Repeat,
}

/** One line per limit the account is above: where it stands and how many to remove to fit. */
export function quotaExcessLines(
  t: TFunction,
  counters: Array<Pick<QuotaCounterExcess, 'current' | 'maximum' | 'excess'> & { counter: string }>,
): string[] {
  return counters
    .filter((c) => c.excess > 0)
    .map((c) => t(`quota.counter.${c.counter}`, { current: c.current, maximum: c.maximum ?? 0, excess: c.excess }))
}

/** Whether this bundle has the words and the icon of a kind. */
export function isKnownKind(kind: string): kind is AppNotificationKind {
  return Object.hasOwn(NOTIFICATION_ICONS, kind)
}

/** One a plugin raised (ADR 0098): its own words, shown beside its name. */
export function isPluginNotification(item: AppNotification): item is AppNotification & PluginNotification {
  return item.kind.startsWith('plugin:')
}

export interface NotificationTextContext {
  t: TFunction
  date: (iso: string) => string
  money: (amount: string, currency: string) => string
  /** The interface language, for what a plugin wrote in several. */
  lang?: string
}

/** The sentence is written here, from ids and numbers, never by the server; a plugin's is its own. */
export function describeNotification(
  item: AppNotification,
  { t, date, money, lang = 'en' }: NotificationTextContext,
): { title: string; detail: string } {
  if (isPluginNotification(item)) {
    const { data } = item
    return {
      title: localized(data.text, lang),
      detail: [localized(data.plugin, lang), data.connection].filter(Boolean).join(' · '),
    }
  }
  switch (item.kind) {
    case 'connection_error':
      return {
        title: t('notifications.connection.title', { name: item.data.name }),
        detail:
          item.data.code === 'rate_limited'
            ? t('notifications.connection.rateLimited')
            : t(`accounts.syncFailure.${item.data.code}`),
      }
    case 'recurring_failed':
      return {
        title: t('notifications.recurring.title', { name: item.data.name }),
        detail: t('notifications.recurring.detail', { date: date(item.data.date) }),
      }
    case 'budget_threshold': {
      const percent = Math.floor((Number(item.data.actual) / Number(item.data.budget)) * 100)
      return {
        title:
          item.data.threshold >= 100
            ? t('notifications.budget.reached', { name: item.data.name })
            : t('notifications.budget.close', { name: item.data.name, percent }),
        detail: t('notifications.budget.detail', {
          actual: money(item.data.actual, item.data.currency),
          budget: money(item.data.budget, item.data.currency),
        }),
      }
    }
    case 'flag_overdue':
      return {
        title: t('notifications.flag.title', { number: item.data.count }),
        detail: t('notifications.flag.detail'),
      }
    case 'reconciliation_pending':
      return {
        title: t('notifications.match.title', { number: item.data.count }),
        detail: t('notifications.match.detail'),
      }
    case 'category_suggestions':
      return {
        title: t('notifications.categorySuggestion.title', { number: item.data.count }),
        detail: t('notifications.categorySuggestion.detail'),
      }
    case 'invoice_overdue':
      return {
        title: t('notifications.invoice.title', { name: item.data.name }),
        detail: t('notifications.invoice.detail', {
          amount: money(item.data.amount, item.data.currency),
          date: date(item.data.date),
        }),
      }
    case 'group_expense': {
      const { data } = item
      if ('count' in data) {
        return {
          title: t('notifications.group.batch', { actor: data.actor, number: data.count }),
          detail: data.group,
        }
      }
      return {
        title: t(data.changed ? 'notifications.group.changed' : 'notifications.group.added', {
          actor: data.actor,
          name: data.name,
        }),
        detail: t('notifications.group.share', { group: data.group, amount: money(data.share, data.currency) }),
      }
    }
    case 'group_settlement': {
      const { actor, payer, receiver, amount, currency, group } = item.data
      return {
        title: t('notifications.group.paid', { actor }),
        detail: `${payer} ${forwardArrow()} ${receiver}: ${money(amount, currency)} · ${group}`,
      }
    }
    case 'backup_failed':
      return {
        title: t('notifications.backup.title'),
        detail: t('notifications.backup.detail', { date: date(item.data.failed_at) }),
      }
    case 'quota_excess': {
      const { data } = item
      const lines = quotaExcessLines(t, data.counters).join(' · ')
      return {
        title: data.in_effect
          ? t('quota.aboveTitle')
          : t('quota.aboveTitleFrom', { date: date(data.effective_at) }),
        detail: data.sync_paused ? `${t('quota.syncPaused')} ${lines}` : lines,
      }
    }
    case 'account_closing':
      return {
        title: t('accountClosing.title', { date: date(item.data.closing_on) }),
        detail: t('accountClosing.detail'),
      }
    case 'agent_routine':
      // The title is the agent's own words, in the person's language (ADR 0070).
      return { title: item.data.title, detail: t('notifications.routine.detail', { name: item.data.routine }) }
    case 'recurring_detected':
      // The assistant found them when agents are on; otherwise Securo did (ADR 0077).
      return {
        title: t(item.data.assistant ? 'notifications.detected.assistant' : 'notifications.detected.neutral', {
          count: item.data.count,
        }),
        detail: t('notifications.detected.detail'),
      }
    // A kind newer than this bundle: said without its words, so the rest still shows.
    default:
      return { title: t('notifications.title'), detail: '' }
  }
}

/** Where it gets fixed. */
export function notificationTarget(item: AppNotification): string {
  if (isPluginNotification(item)) {
    // A record the connection synced, else the plugin's page, where its connections are.
    const { data } = item
    if (data.transaction_id) {
      const params = new URLSearchParams()
      if (data.description) params.set('q', data.description)
      params.set('highlight', data.transaction_id)
      return `/transactions?${params.toString()}`
    }
    if (data.account_id) return `/accounts/${data.account_id}`
    return `/plugins/${data.plugin_id}`
  }
  switch (item.kind) {
    case 'connection_error':
      return item.data.plugin_id ? `/plugins/${item.data.plugin_id}` : '/accounts'
    case 'recurring_failed':
      return '/recurring'
    case 'budget_threshold':
      return '/budgets'
    case 'flag_overdue':
      return '/transactions?flagged=overdue'
    case 'reconciliation_pending':
    case 'category_suggestions':
      return '/rules?tab=queue'
    case 'invoice_overdue':
      return `/invoices/${item.data.invoice_id}`
    case 'group_expense':
    case 'group_settlement':
      return `/groups/${item.data.group_id}`
    case 'backup_failed':
      return '/backups'
    case 'quota_excess':
      // Connections are removed from the accounts page; the other limits from the workspace menu.
      return item.data.counters.some((c) => c.counter === 'max_bank_connections' && c.excess > 0)
        ? '/accounts'
        : '/notifications'
    case 'account_closing':
      // Taking a backup to keep is what is left to do before the day.
      return '/backups'
    case 'agent_routine':
      return `/agents/${item.data.agent_id}?tab=routines&run=${item.data.run_id}`
    case 'recurring_detected':
      return '/recurring?source=detected'
    // A kind newer than this bundle.
    default:
      return '/notifications'
  }
}
