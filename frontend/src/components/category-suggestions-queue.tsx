/** The agent's category suggestions, in the same waiting list as the
 *  reconciliation suggestions (ADR 0076).
 *
 *  Rules > Waiting for you is the one place where the software proposes
 *  and a person decides, whether the proposal came from a rule or from a
 *  model. So a suggested category waits here, not on the transaction list.
 *  Each row opens on the agent's category in a picker: the person keeps it
 *  or picks another, and the choice is what the agent reads back next time.
 *  Filing one offers the uncategorized transactions that look like it, so
 *  the same purchase is filed once for all its occurrences.
 *  Hidden when nothing waits: the list below already says so.
 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { Check, CheckCheck, Loader2, Sparkles, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Hint } from '@/components/ui/tooltip'
import { CategorySelect } from '@/components/category-select'
import {
  categories as categoriesApi,
  categoryFallback,
  categoryGroups as categoryGroupsApi,
  type CategorySuggestion,
  type SimilarTransaction,
} from '@/lib/api'
import { formatSignedAmount } from '@/lib/format'
import { iconAction } from '@/lib/icon-action'
import { cn } from '@/lib/utils'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useCategorySuggestionActions, useCategorySuggestions } from '@/hooks/use-category-suggestions'

/** How many of the similar transactions the offer names before "and N more". */
const SIMILAR_SHOWN = 4

interface Offer {
  transactionId: string
  categoryId: string
  similar: SimilarTransaction[]
  // All of them, listed or not: more than listed are filed page by page.
  total: number
}

export function CategorySuggestionsQueue({ canWrite }: { canWrite: boolean }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const { suggestions } = useCategorySuggestions()
  const { decide, reject, busy } = useCategorySuggestionActions()
  const editable = canWrite && suggestions.length > 0
  const { data: categoryList = [] } = useQuery({
    queryKey: ['categories'],
    queryFn: categoriesApi.list,
    enabled: editable,
  })
  const { data: groupList = [] } = useQuery({
    queryKey: ['categoryGroups'],
    queryFn: categoryGroupsApi.list,
    enabled: editable,
  })
  // The person's pick per row, when it differs from the agent's.
  const [choices, setChoices] = useState<Record<string, string>>({})
  const [offer, setOffer] = useState<Offer | null>(null)
  const [checking, setChecking] = useState<string | null>(null)

  if (suggestions.length === 0) return null

  const chosen = (s: CategorySuggestion) => choices[s.transaction_id] ?? s.category_id
  const corrected = (s: CategorySuggestion) => chosen(s) !== s.category_id
  const categoryName = (id: string, fallback = '') => categoryList.find((c) => c.id === id)?.name ?? fallback
  const formatDate = (value: string) => new Date(`${value}T00:00:00`).toLocaleDateString(dateLocale)

  const forget = (ids: string[]) => {
    setChoices((current) => {
      const next = { ...current }
      for (const id of ids) delete next[id]
      return next
    })
    setOffer(null)
  }

  const file = (ids: string[], categoryId: string, similarTo?: string) =>
    decide(
      ids.map((id) => ({ transaction_id: id, category_id: categoryId })),
      {
        onSuccess: () => forget(ids),
        similarTo: similarTo ? { transactionId: similarTo, categoryId } : undefined,
      },
    )

  // Filing one first looks for the others like it; only when there are
  // some does the person get asked, otherwise it is filed at once. A lookup
  // that fails files nothing: the person tries again rather than missing
  // the similar ones without knowing.
  const apply = async (s: CategorySuggestion) => {
    const categoryId = chosen(s)
    setChecking(s.transaction_id)
    let found: { transactions: SimilarTransaction[]; total: number }
    try {
      found = await categoryFallback.similar(s.transaction_id)
    } catch {
      toast.error(t('categoryFallback.similarError'))
      return
    } finally {
      setChecking(null)
    }
    if (found.transactions.length > 0) {
      setOffer({ transactionId: s.transaction_id, categoryId, similar: found.transactions, total: found.total })
      return
    }
    file([s.transaction_id], categoryId)
  }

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
            onClick={() =>
              decide(
                suggestions.map((s) => ({ transaction_id: s.transaction_id, category_id: chosen(s) })),
                { onSuccess: () => forget(suggestions.map((s) => s.transaction_id)) },
              )
            }
          >
            <CheckCheck size={13} />
            {t('categoryFallback.acceptAll', { count: suggestions.length })}
          </Button>
        )}
      </div>
      <div className="divide-y divide-border">
        {suggestions.map((s) => {
          const isCorrected = corrected(s)
          const open = offer?.transactionId === s.transaction_id ? offer : null
          return (
            <div key={s.transaction_id} className="px-4 sm:px-5 py-3">
              <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
                <div className="flex-1 min-w-[12rem]">
                  <p className="text-sm font-medium text-foreground flex items-center gap-2">
                    <span className="min-w-0 line-clamp-2 [overflow-wrap:anywhere] sm:line-clamp-1">{s.description}</span>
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
                    {formatDate(s.date)}
                    {s.payee && s.payee !== s.description && <>{' · '}{s.payee}</>}
                    {canWrite ? (
                      isCorrected && (
                        <>
                          {' · '}
                          <span className="line-through decoration-muted-foreground/60">
                            {t('categoryFallback.agentSuggested', { category: s.category_name })}
                          </span>
                        </>
                      )
                    ) : (
                      <>
                        {' · '}
                        {t('categoryFallback.mayBe')}{' '}
                        <span className="font-medium text-foreground">{s.category_name}</span>
                      </>
                    )}
                  </p>
                </div>
                {/* On a phone the amount takes a line of its own, so the picker
                    and the two buttons share the full width below it. */}
                <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto sm:flex-nowrap sm:shrink-0 sm:ms-auto">
                  <span
                    className={cn(
                      'basis-full shrink-0 text-sm font-bold tabular-nums sm:basis-auto sm:me-1',
                      s.type === 'credit' ? 'text-emerald-600' : 'text-rose-500',
                    )}
                  >
                    {mask(formatSignedAmount(Number(s.amount), s.type, s.currency, locale))}
                  </span>
                  {canWrite && (
                    <>
                      <span id={`category-for-${s.transaction_id}`} className="sr-only">
                        {t('categoryFallback.categoryFor', { description: s.description })}
                      </span>
                      <CategorySelect
                        value={chosen(s)}
                        onChange={(value) => {
                          setChoices((current) => {
                            const next = { ...current }
                            if (!value || value === s.category_id) delete next[s.transaction_id]
                            else next[s.transaction_id] = value
                            return next
                          })
                          if (open) setOffer(null)
                        }}
                        categories={categoryList}
                        groups={groupList}
                        currentCategory={categoryList.find((c) => c.id === s.category_id) ?? null}
                        placeholder={s.category_name}
                        disabled={busy || checking !== null}
                        labelledBy={`category-for-${s.transaction_id}`}
                        // The trigger shrinks on a phone; the list keeps a usable width.
                        contentProps={{ className: 'min-w-56' }}
                        className={cn(
                          'h-8 min-w-0 flex-1 text-xs sm:w-48 sm:flex-none',
                          isCorrected && 'border-primary ring-1 ring-primary/30',
                        )}
                      />
                      <Hint label={t('categoryFallback.accept')}>
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-8 shrink-0 gap-1"
                          disabled={busy || checking !== null}
                          onClick={() => void apply(s)}
                          aria-label={t('categoryFallback.accept')}
                        >
                          {checking === s.transaction_id
                            ? <Loader2 size={13} className="animate-spin" />
                            : <Check size={13} />}
                          <span className="hidden sm:inline">{t('categoryFallback.accept')}</span>
                        </Button>
                      </Hint>
                      <Hint label={t('categoryFallback.reject')}>
                        <Button
                          size="sm"
                          variant="ghost"
                          className={cn('h-8 shrink-0 gap-1', iconAction)}
                          disabled={busy || checking !== null}
                          onClick={() => {
                            if (open) setOffer(null)
                            reject([s.transaction_id])
                          }}
                          aria-label={t('categoryFallback.reject')}
                        >
                          <X size={13} />
                        </Button>
                      </Hint>
                    </>
                  )}
                </div>
              </div>
              {open && (
                <div
                  className="mt-3 rounded-lg border border-primary/30 bg-primary/5 px-3 py-3"
                  data-testid="category-similar-offer"
                >
                  <p className="text-xs font-semibold text-foreground">
                    {t('categoryFallback.similarTitle', { count: open.total })}
                  </p>
                  <p className="text-xs text-muted-foreground mt-0.5">
                    {t('categoryFallback.similarHint', { category: categoryName(open.categoryId, s.category_name) })}
                  </p>
                  <ul className="mt-2 space-y-1">
                    {open.similar.slice(0, SIMILAR_SHOWN).map((o) => (
                      <li key={o.transaction_id} className="flex items-center justify-between gap-3 text-xs">
                        <span className="truncate text-foreground">{o.description}</span>
                        <span className="shrink-0 tabular-nums text-muted-foreground">
                          {formatDate(o.date)} ·{' '}
                          <span className={o.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'}>
                            {mask(formatSignedAmount(Number(o.amount), o.type, o.currency, locale))}
                          </span>
                        </span>
                      </li>
                    ))}
                  </ul>
                  {open.total > SIMILAR_SHOWN && (
                    <p className="text-xs text-muted-foreground mt-1">
                      {t('categoryFallback.moreSimilar', { count: open.total - SIMILAR_SHOWN })}
                    </p>
                  )}
                  <div className="flex flex-wrap gap-2 mt-3">
                    <Button
                      size="sm"
                      className="h-8 gap-1.5"
                      disabled={busy}
                      onClick={() =>
                        file(
                          [s.transaction_id, ...open.similar.map((o) => o.transaction_id)],
                          open.categoryId,
                          open.total > open.similar.length ? s.transaction_id : undefined,
                        )
                      }
                    >
                      <CheckCheck size={13} />
                      {t('categoryFallback.applyToAll', { count: open.total + 1 })}
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-8"
                      disabled={busy}
                      onClick={() => file([s.transaction_id], open.categoryId)}
                    >
                      {t('categoryFallback.onlyThisOne')}
                    </Button>
                  </div>
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
