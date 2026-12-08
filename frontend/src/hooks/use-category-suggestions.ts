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
    mutationFn: (choices: CategoryChoice[]) => categoryFallback.decide(choices),
    onSuccess: (result) => {
      refresh()
      toast.success(t('categoryFallback.accepted', { count: result.changed }))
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
    decide: (choices: CategoryChoice[], options?: { onSuccess?: () => void }) =>
      decide.mutate(choices, { onSuccess: () => options?.onSuccess?.() }),
    reject: (ids: string[]) => reject.mutate(ids),
    busy: decide.isPending || reject.isPending,
  }
}
