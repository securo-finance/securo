import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { categoryFallback, rules as rulesApi, type CategoryRuleHint } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { useFeatureFlags } from '@/hooks/use-feature-flags'

export const CATEGORY_SUGGESTIONS_KEY = ['category-suggestions'] as const

/**
 * The agent's category suggestions waiting for a person (ADR 0076), read by
 * the waiting list and by its tab's count. Off, it asks for nothing.
 */
export function useCategorySuggestions() {
  const { categoryFallbackEnabled } = useFeatureFlags()
  const { data = [] } = useQuery({
    queryKey: CATEGORY_SUGGESTIONS_KEY,
    queryFn: () => categoryFallback.suggestions(),
    enabled: categoryFallbackEnabled,
  })
  return { enabled: categoryFallbackEnabled, suggestions: data }
}

export interface CategoryChoice {
  transaction_id: string
  category_id: string
}

/** File every similar transaction of this one under this category, past the first page. */
export interface SimilarTo {
  transactionId: string
  categoryId: string
}

/**
 * Decide and reject, with the rule offer once a payee (or a description)
 * has been filed under one category often enough. Deciding takes the
 * category the person chose for each row: the agent's, or a correction the
 * agent reads back on its next run.
 */
export function useCategorySuggestionActions() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: CATEGORY_SUGGESTIONS_KEY })
    queryClient.invalidateQueries({ queryKey: ['category-fallback'] })
    invalidateFinancialQueries(queryClient)
  }

  const createRule = useMutation({
    mutationFn: (hint: CategoryRuleHint) =>
      rulesApi.create({
        name: hint.label,
        conditions_op: 'and',
        conditions: [{ field: hint.field, op: hint.field === 'description' ? 'contains' : 'equals', value: hint.value }],
        actions: [{ op: 'set_category', value: hint.category_id }],
        priority: 0,
        is_active: true,
      } as Parameters<typeof rulesApi.create>[0]),
    onSuccess: () => {
      toast.success(t('categoryFallback.ruleCreated'))
      queryClient.invalidateQueries({ queryKey: ['rules'] })
      // The rule applies to the transactions already there too.
      invalidateFinancialQueries(queryClient)
    },
    onError: (err) => toast.error(extractApiError(err) || t('categoryFallback.saveError')),
  })

  const decide = useMutation({
    // With `similarTo`, the similar ones beyond the first page are filed
    // too: each page leaves the list once filed, so asking again brings the
    // next, until none is left (or a page changes nothing).
    mutationFn: async ({ choices, similarTo }: { choices: CategoryChoice[]; similarTo?: SimilarTo }) => {
      const result = await categoryFallback.decide(choices)
      if (!similarTo) return { ...result, incomplete: false }
      let { changed, rule_hints } = result
      // The first page is filed already: a later page that fails leaves
      // the rest uncategorized, and the person is told so, not that
      // nothing happened.
      try {
        for (;;) {
          const next = await categoryFallback.similar(similarTo.transactionId)
          if (next.transactions.length === 0) break
          const page = await categoryFallback.decide(
            next.transactions.map((s) => ({ transaction_id: s.transaction_id, category_id: similarTo.categoryId })),
          )
          changed += page.changed
          if (page.rule_hints.length) rule_hints = page.rule_hints
          if (page.changed === 0) break
        }
      } catch {
        return { changed, rule_hints, incomplete: true }
      }
      return { changed, rule_hints, incomplete: false }
    },
    // Whatever was filed shows, even when a request failed.
    onSettled: () => refresh(),
    onSuccess: (result) => {
      if (result.incomplete) toast.error(t('categoryFallback.partlyFiled', { count: result.changed }))
      else toast.success(t('categoryFallback.accepted', { count: result.changed }))
      // Accepted often enough for one payee: offer the rule that makes the
      // agent unnecessary for it next time.
      for (const hint of result.rule_hints) {
        toast(t('categoryFallback.ruleHint', { label: hint.label, category: hint.category_name, count: hint.count }), {
          duration: 15_000,
          action: { label: t('categoryFallback.createRule'), onClick: () => createRule.mutate(hint) },
        })
      }
    },
    onError: (err) => toast.error(extractApiError(err) || t('categoryFallback.saveError')),
  })

  const reject = useMutation({
    mutationFn: (ids: string[]) => categoryFallback.reject(ids),
    onSuccess: () => refresh(),
    onError: (err) => toast.error(extractApiError(err) || t('categoryFallback.saveError')),
  })

  return {
    decide: (choices: CategoryChoice[], options?: { onSuccess?: () => void; similarTo?: SimilarTo }) =>
      decide.mutate(
        { choices, similarTo: options?.similarTo },
        { onSuccess: () => options?.onSuccess?.() },
      ),
    reject: (ids: string[]) => reject.mutate(ids),
    busy: decide.isPending || reject.isPending,
  }
}
