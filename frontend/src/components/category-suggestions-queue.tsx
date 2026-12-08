/** The agent's category suggestions, in the same waiting list as the
 *  reconciliation suggestions (ADR 0076).
 *
 *  Rules > Waiting for you is the one place where the software proposes
 *  and a person decides, whether the proposal came from a rule or from a
 *  model. So a suggested category waits here, not on the transaction list.
 *  Hidden when nothing waits: the list below already says so.
 */
import { useTranslation } from 'react-i18next'
import { Check, CheckCheck, Sparkles, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Hint } from '@/components/ui/tooltip'
import { formatCurrency } from '@/lib/format'
import { iconAction } from '@/lib/icon-action'
import { cn } from '@/lib/utils'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useCategorySuggestionActions, useCategorySuggestions } from '@/hooks/use-category-suggestions'

export function CategorySuggestionsQueue({ canWrite }: { canWrite: boolean }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const { suggestions } = useCategorySuggestions()
  const { accept, reject, busy } = useCategorySuggestionActions()

  if (suggestions.length === 0) return null

  return (
    <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden mb-6" data-testid="category-suggestions-queue">
      <div className="px-4 sm:px-5 py-4 border-b border-border flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="text-sm font-semibold text-foreground">
            {t('categoryFallback.queueTitle')}
            <span className="ms-2 text-[10px] font-semibold bg-amber-50 text-amber-700 dark:bg-amber-950 dark:text-amber-300 px-1.5 py-0.5 rounded-full">
              {suggestions.length}
            </span>
          </p>
          <p className="text-xs text-muted-foreground mt-0.5">{t('categoryFallback.queueHint')}</p>
        </div>
        {canWrite && suggestions.length > 1 && (
          <Button
            size="sm"
            variant="outline"
            className="h-8 gap-1.5"
            disabled={busy}
            onClick={() => accept(suggestions.map((s) => s.transaction_id))}
          >
            <CheckCheck size={13} />
            {t('categoryFallback.acceptAll', { count: suggestions.length })}
          </Button>
        )}
      </div>
      <div className="divide-y divide-border">
        {suggestions.map((s) => (
          <div key={s.transaction_id} className="px-4 sm:px-5 py-3 flex items-start justify-between gap-4">
            <div className="flex-1 min-w-0">
              <p className="text-sm font-medium text-foreground flex items-center gap-2">
                <span className="truncate">{s.description}</span>
                <Hint
                  label={s.confidence != null
                    ? t('categoryFallback.suggestedByAgentConfidence', { confidence: s.confidence })
                    : t('categoryFallback.agentBadge')}
                >
                  <span className="inline-flex shrink-0 items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-violet-700 bg-violet-50 border border-violet-200 dark:bg-violet-500/10 dark:text-violet-300 dark:border-violet-500/30 px-1.5 py-0.5 rounded-full">
                    <Sparkles size={10} aria-hidden />
                    {t('categoryFallback.agentBadge')}
                  </span>
                </Hint>
              </p>
              <p className="text-xs text-muted-foreground mt-0.5">
                {new Date(`${s.date}T00:00:00`).toLocaleDateString(dateLocale)}
                {s.payee && s.payee !== s.description && <>{' · '}{s.payee}</>}
                {' · '}
                {t('categoryFallback.mayBe')}{' '}
                <span className="font-medium text-foreground">{s.category_name}</span>
              </p>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <span className="text-sm font-bold tabular-nums text-foreground">
                {mask(formatCurrency(Number(s.amount), s.currency, locale))}
              </span>
              {canWrite && (
                <div className="flex items-center gap-1">
                  <Hint label={t('categoryFallback.accept')}>
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-8 gap-1"
                      disabled={busy}
                      onClick={() => accept([s.transaction_id])}
                      aria-label={t('categoryFallback.accept')}
                    >
                      <Check size={13} />
                      <span className="hidden sm:inline">{t('categoryFallback.accept')}</span>
                    </Button>
                  </Hint>
                  <Hint label={t('categoryFallback.reject')}>
                    <Button
                      size="sm"
                      variant="ghost"
                      className={cn('h-8 gap-1', iconAction)}
                      disabled={busy}
                      onClick={() => reject([s.transaction_id])}
                      aria-label={t('categoryFallback.reject')}
                    >
                      <X size={13} />
                    </Button>
                  </Hint>
                </div>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
