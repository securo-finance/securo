import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { ArrowRight, Check, MessageCircle, PartyPopper, Sparkles, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useAssistant } from '@/contexts/assistant-context'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { auth as authApi, connections, dashboard, onboarding as onboardingApi } from '@/lib/api'
import { formatCurrency } from '@/lib/format'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { gettingStartedSteps } from '@/lib/getting-started'
import type { OnboardingFinding, UserPreferences } from '@/types'
import { cn } from '@/lib/utils'

/**
 * The first steps on the dashboard, for an account that just went through
 * the welcome. Each step ticks from the workspace's own data, so doing it
 * from anywhere in the app counts; the card goes away once hidden or once
 * every required step is done and the person closes it.
 */
export function GettingStartedCard() {
  const { t } = useTranslation()
  const { user, updateUser } = useAuth()
  const { canWrite, canManage, hasModule } = useWorkspace()
  const assistant = useAssistant()
  const active = user?.preferences?.getting_started === 'active' && canWrite

  const { data: progress } = useQuery({
    queryKey: ['dashboard', 'getting-started'],
    queryFn: dashboard.gettingStarted,
    enabled: active,
    staleTime: 0,
  })
  const { data: providers } = useQuery({
    queryKey: ['connections', 'providers'],
    queryFn: connections.getProviders,
    enabled: active && hasModule('accounts'),
    staleTime: 1000 * 60 * 10,
  })

  const { data: answered } = useQuery({
    queryKey: ['onboarding'],
    queryFn: onboardingApi.get,
    enabled: active,
    staleTime: Infinity,
  })
  const { data: discovery } = useQuery({
    queryKey: ['dashboard', 'onboarding-discovery'],
    queryFn: onboardingApi.discovery,
    enabled: active && Boolean(progress?.transactions),
    staleTime: 0,
  })
  const finding = useFindingText(discovery?.finding ?? null)

  if (!active || !progress || !user) return null

  const steps = gettingStartedSteps({
    progress,
    hasModule,
    canManage,
    bankProviders: (providers ?? []).some((p) => p.configured),
    intents: answered?.answers?.intents ?? [],
    audience: answered?.answers?.audience,
    team: answered?.answers?.audience === 'business' && ['few', 'many'].includes(answered?.answers?.branch?.people ?? ''),
    numbers: answered?.answers?.numbers,
  })
  if (steps.length === 0) return null
  const doneCount = steps.filter((s) => s.done).length
  const finished = steps.every((s) => s.done || s.optional)

  const close = async (state: NonNullable<UserPreferences['getting_started']>) => {
    // Gone from the screen at once; the account catches up when the save lands.
    updateUser({ ...user, preferences: { ...user.preferences, getting_started: state } })
    try {
      const updated = await authApi.updateMe({
        preferences: { ...(user.preferences || {}), getting_started: state },
      })
      updateUser(updated)
    } catch {
      // Hidden for this session either way; it comes back on the next sign-in.
    }
  }

  const firstName = (user.preferences?.display_name ?? '').trim().split(/\s+/)[0]
  // The step to do now: the first required one not done, else the first left.
  const next = steps.find((s) => !s.done && !s.optional) ?? steps.find((s) => !s.done)

  return (
    <section
      data-tour="getting-started"
      aria-labelledby="getting-started-title"
      className="mb-6 rounded-xl border bg-card p-5 shadow-sm animate-in fade-in slide-in-from-bottom-2 duration-500 motion-reduce:animate-none sm:p-6"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h2 id="getting-started-title" className="flex items-center gap-2 text-lg font-semibold">
            {finished && <PartyPopper size={18} className="text-primary" />}
            {finished
              ? t('gettingStarted.doneTitle')
              : firstName
                ? t('gettingStarted.welcomeNamed', { name: firstName })
                : t('gettingStarted.welcome')}
          </h2>
          <p className="text-sm text-muted-foreground">
            {finished ? t('gettingStarted.doneDesc') : t('gettingStarted.startHere')}
          </p>
        </div>
        {finished ? (
          <Button size="sm" onClick={() => void close('done')}>
            {t('gettingStarted.close')}
          </Button>
        ) : (
          <Button
            variant="ghost"
            size="icon"
            className="-me-2 -mt-1 shrink-0 text-muted-foreground"
            aria-label={t('gettingStarted.hide')}
            title={t('gettingStarted.hide')}
            onClick={() => void close('hidden')}
          >
            <X size={16} />
          </Button>
        )}
      </div>

      {finding && (
        <p className="mt-4 flex items-start gap-2 rounded-lg bg-primary/5 px-3 py-2.5 text-sm">
          <Sparkles size={15} className="mt-0.5 shrink-0 text-primary" />
          <span>{finding}</span>
        </p>
      )}

      <div className="mt-4 flex items-center gap-3">
        <div
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={steps.length}
          aria-valuenow={doneCount}
          aria-label={t('gettingStarted.progress', { done: doneCount, total: steps.length })}
          className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted"
        >
          <div
            className="h-full rounded-full bg-primary transition-all duration-500"
            style={{ width: `${(doneCount / steps.length) * 100}%` }}
          />
        </div>
        <span className="text-xs tabular-nums text-muted-foreground">
          {t('gettingStarted.progress', { done: doneCount, total: steps.length })}
        </span>
      </div>

      <ol className="mt-4 grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
        {steps.map((step, index) => {
          const Icon = step.icon
          const isNext = step === next
          return (
            <li key={step.key} className={cn(isNext && 'sm:col-span-2 xl:col-span-3')}>
              <Link
                to={step.to}
                state={step.state}
                aria-current={isNext ? 'step' : undefined}
                className={cn(
                  'group flex h-full items-start gap-3 rounded-lg border p-3 transition-colors',
                  step.done && 'bg-muted/40',
                  !step.done && !isNext && 'hover:border-primary/40 hover:bg-primary/5',
                  isNext && 'flex-wrap border-primary/50 bg-primary/5 p-4 ring-1 ring-primary/20 sm:flex-nowrap sm:items-center',
                )}
              >
                <span
                  className={cn(
                    'flex size-8 shrink-0 items-center justify-center rounded-full text-sm font-semibold tabular-nums',
                    step.done ? 'bg-primary text-primary-foreground' : isNext ? 'bg-primary text-primary-foreground' : 'bg-primary/10 text-primary',
                  )}
                  aria-hidden
                >
                  {step.done ? <Check size={15} strokeWidth={3} /> : index + 1}
                </span>
                <span className="min-w-0 flex-1">
                  {isNext && (
                    <span className="mb-0.5 block text-[11px] font-semibold uppercase tracking-wide text-primary">
                      {t('gettingStarted.nextStep')}
                    </span>
                  )}
                  <span className="flex flex-wrap items-center gap-x-2 text-sm font-medium">
                    {!isNext && !step.done && <Icon size={14} className="hidden text-muted-foreground sm:inline" aria-hidden />}
                    <span className={cn(step.done && 'text-muted-foreground line-through decoration-muted-foreground/40')}>
                      {t(`gettingStarted.steps.${step.labelKey ?? step.key}.title`)}
                    </span>
                    {step.optional && !step.done && (
                      <span className="text-[11px] font-normal text-muted-foreground">{t('gettingStarted.optional')}</span>
                    )}
                  </span>
                  <span className="mt-0.5 block text-xs text-muted-foreground">
                    {t(`gettingStarted.steps.${step.labelKey ?? step.key}.desc`)}
                  </span>
                </span>
                {isNext ? (
                  <span className="inline-flex h-8 w-full items-center justify-center gap-1.5 rounded-md bg-primary px-3 text-sm font-medium text-primary-foreground transition-colors group-hover:bg-primary/90 sm:w-auto">
                    {t('gettingStarted.start')}
                    <ArrowRight size={14} className="rtl:rotate-180" aria-hidden />
                  </span>
                ) : (
                  !step.done && (
                    <ArrowRight
                      size={14}
                      className="mt-1 shrink-0 text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100 rtl:rotate-180"
                      aria-hidden
                    />
                  )
                )}
              </Link>
            </li>
          )
        })}
      </ol>

      {assistant.available && !finished && (
        <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t pt-4">
          <p className="text-sm text-muted-foreground">{t('gettingStarted.askAssistantHint')}</p>
          <Button variant="outline" size="sm" onClick={assistant.open}>
            <MessageCircle size={14} className="me-1.5" />
            {t('gettingStarted.askAssistant')}
          </Button>
        </div>
      )}
    </section>
  )
}

/** The first finding of their own, in words (`onboarding_discovery_service`). */
function useFindingText(finding: OnboardingFinding | null): string | null {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  if (!finding) return null
  const money = (value: number) => mask(formatCurrency(value, finding.currency, locale))
  switch (finding.kind) {
    case 'top_category': {
      // Early in a month the finding can be last month's: name it then.
      const now = new Date()
      const past = finding.month !== `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`
      const month = new Date(`${finding.month}-01T00:00:00`).toLocaleDateString(locale, { month: 'long' })
      const key = `gettingStarted.finding.topCategory${past ? 'Past' : ''}${finding.next_category && finding.ratio ? 'Vs' : ''}`
      return t(key, {
        category: finding.category,
        amount: money(finding.amount),
        ratio: finding.ratio?.toLocaleString(locale),
        next: finding.next_category,
        month,
      })
    }
    case 'reserve':
      return t('gettingStarted.finding.reserve', {
        average: money(finding.average_expenses),
        months: String(finding.months),
        target: money(finding.target),
        covered: String(finding.covered),
      })
    case 'subscriptions':
      return t('gettingStarted.finding.subscriptions', {
        count: finding.count,
        amount: money(finding.monthly),
      })
  }
}
