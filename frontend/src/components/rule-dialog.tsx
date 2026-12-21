import { useEffect, useMemo, useState } from 'react'
import { Hint } from '@/components/ui/tooltip'
import { iconDanger } from '@/lib/icon-action'
import { useTranslation } from 'react-i18next'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { getAccountName, sortAccountsByDisplayName } from '@/lib/account-utils'
import {
  assetLinkValue,
  assignedConditionPayeeIds,
  availableConditionPayees,
  groupShareValue,
  isInvalidAssetLinkAction,
  isInvalidDescriptionAction,
  isInvalidGroupShareAction,
  parseRulePriority,
  previewableActions,
} from '@/lib/rule-form-utils'
import { assets as assetsApi, groups as groupsApi, rules as rulesApi } from '@/lib/api'
import { formatCurrency, formatSignedAmount } from '@/lib/format'
import { percentToRate, rateToPercent, TAX_RATE_BOUNDS } from '@/lib/withholding'
import { amountText, readAmount, relocaleDraft } from '@/lib/amount-bounds'
import { useHasModule } from '@/contexts/workspace-context'
import { HoldingPicker, IncomeTypeSelect, type HoldingOption } from '@/components/asset-income'
import { Switch } from '@/components/ui/switch'
import { useDisplayLocale, useDisplayLocaleSettled, useDateLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { AmountField } from '@/components/amount-field'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog'
import { X, Plus, ChevronDown, Eye, ArrowRight, Link2 } from 'lucide-react'
import { cn } from '@/lib/utils'
import { CategorySelect } from '@/components/category-select'
import { flattenConditions, isConditionGroup } from '@/lib/rule-conditions'
import { CONDITION_FIELDS, getOpsForField } from '@/lib/rule-summary'
import type {
  AssetLinkAction,
  Category,
  CategoryGroup,
  GroupShareAction,
  Payee,
  Rule,
  RuleCondition,
  RuleConditionNode,
  RuleAction,
  RulePreviewItem,
} from '@/types'

function defaultValueForField(field: string) {
  if (field === 'type') return 'debit'
  if (field === 'status') return 'pending'
  return ''
}

function newCondition(): RuleCondition {
  return { field: 'description', op: 'contains', value: '' }
}

/** Apply one edit to a leaf, resetting op/value when the field changes. */
function applyLeafChange(
  condition: RuleCondition,
  key: keyof RuleCondition,
  val: string | number,
): RuleCondition {
  if (key !== 'field') return { ...condition, [key]: val }
  return {
    ...condition,
    field: String(val),
    op: getOpsForField(String(val))[0].value,
    value: defaultValueForField(String(val)),
  }
}

const SELECT_CLASS = 'border border-border rounded-lg px-2 py-1.5 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary'

/** AND/OR switch, used for the rule itself and for each nested group. */
function OpToggle({ value, onChange }: { value: 'and' | 'or'; onChange: (op: 'and' | 'or') => void }) {
  const { t } = useTranslation()
  return (
    <div className="flex items-center gap-1 bg-muted rounded-lg p-0.5">
      {(['and', 'or'] as const).map(op => (
        <button
          key={op}
          type="button"
          className={cn(
            'px-3 py-1 text-xs font-semibold rounded-md transition-all',
            value === op ? 'bg-card shadow-sm text-foreground' : 'text-muted-foreground hover:text-foreground'
          )}
          onClick={() => onChange(op)}
        >
          {op === 'and' ? t('rules.andOp') : t('rules.orOp')}
        </button>
      ))}
    </div>
  )
}

function ConditionRow({
  condition, accounts, payees, categories, categoryGroups, currentCategories, currentCategoryGroups, onChange, onRemove,
}: {
  condition: RuleCondition
  accounts: { id: string; name: string; display_name?: string | null }[]
  payees: Payee[]
  categories: Category[]
  categoryGroups: CategoryGroup[]
  currentCategories: Category[]
  currentCategoryGroups: CategoryGroup[]
  onChange: (key: keyof RuleCondition, val: string | number) => void
  onRemove: () => void
}) {
  const { t } = useTranslation()
  const selectedGroupId = condition.field === 'category_group_id' ? String(condition.value) : ''
  const currentHiddenGroup =
    selectedGroupId && !categoryGroups.some((group) => group.id === selectedGroupId)
      ? currentCategoryGroups.find((group) => group.id === selectedGroupId)
      : undefined
  return (
    <div className="relative grid min-w-0 grid-cols-2 gap-2 pe-7 sm:flex sm:items-center sm:pe-0">
      <select
        className={`${SELECT_CLASS} w-full sm:w-32 sm:shrink-0`}
        value={condition.field}
        onChange={(e) => onChange('field', e.target.value)}
      >
        {CONDITION_FIELDS.map(f => (
          <option key={f.value} value={f.value}>{t(f.label)}</option>
        ))}
      </select>
      <select
        className={`${SELECT_CLASS} w-full sm:w-32 sm:shrink-0`}
        value={condition.op}
        onChange={(e) => onChange('op', e.target.value)}
      >
        {getOpsForField(condition.field).map(o => (
          <option key={o.value} value={o.value}>{t(o.label)}</option>
        ))}
      </select>
      {condition.field === 'type' ? (
        <select
          className={`${SELECT_CLASS} col-span-2 w-full min-w-0 sm:w-0 sm:flex-1`}
          value={String(condition.value)}
          onChange={(e) => onChange('value', e.target.value)}
        >
          <option value="debit">{t('rules.typeExpense')}</option>
          <option value="credit">{t('rules.typeIncome')}</option>
        </select>
      ) : condition.field === 'status' ? (
        <select
          className={`${SELECT_CLASS} col-span-2 w-full min-w-0 sm:w-0 sm:flex-1`}
          value={String(condition.value)}
          onChange={(e) => onChange('value', e.target.value)}
        >
          <option value="pending">{t('rules.statusPending')}</option>
          <option value="posted">{t('rules.statusPosted')}</option>
        </select>
      ) : condition.field === 'account_id' ? (
        <select
          className={`${SELECT_CLASS} col-span-2 w-full min-w-0 sm:w-0 sm:flex-1`}
          value={String(condition.value)}
          onChange={(e) => onChange('value', e.target.value)}
        >
          <option value="">{t('rules.selectAccount')}</option>
          {accounts.map(acc => (
            <option key={acc.id} value={acc.id}>{getAccountName(acc)}</option>
          ))}
        </select>
      ) : condition.field === 'payee_id' ? (
        <select
          className={`${SELECT_CLASS} col-span-2 w-full min-w-0 sm:w-0 sm:flex-1`}
          value={String(condition.value)}
          onChange={(e) => onChange('value', e.target.value)}
        >
          <option value="">{t('rules.selectPayee')}</option>
          {payees.map(p => (
            <option key={p.id} value={p.id}>{p.name}</option>
          ))}
        </select>
      ) : condition.field === 'category_id' ? (
        <div className="col-span-2 w-full min-w-0 sm:w-0 sm:flex-1">
          <CategorySelect
            value={String(condition.value)}
            onChange={(val) => onChange('value', val)}
            categories={categories}
            groups={categoryGroups}
            currentCategory={currentCategories.find(
              (category) => category.id === String(condition.value),
            )}
            placeholder={t('rules.selectCategory')}
            className={`${SELECT_CLASS} w-full`}
          />
        </div>
      ) : condition.field === 'category_group_id' ? (
        <select
          className={`${SELECT_CLASS} col-span-2 w-full min-w-0 sm:w-0 sm:flex-1`}
          value={String(condition.value)}
          onChange={(e) => onChange('value', e.target.value)}
        >
          <option value="">{t('rules.selectCategoryGroup')}</option>
          {currentHiddenGroup && (
            <option key={currentHiddenGroup.id} value={currentHiddenGroup.id}>
              {currentHiddenGroup.name}
            </option>
          )}
          {categoryGroups.map(group => (
            <option key={group.id} value={group.id}>{group.name}</option>
          ))}
        </select>
      ) : (
        <Input
          className="col-span-2 h-8 w-full min-w-0 text-sm sm:w-0 sm:flex-1"
          value={String(condition.value)}
          onChange={(e) => onChange('value', e.target.value)}
          placeholder={condition.field === 'amount' ? '0.00' : condition.field === 'date' ? 'YYYY-MM-DD' : t('rules.valuePlaceholder')}
          type={condition.field === 'amount' ? 'number' : condition.field === 'date' ? 'date' : 'text'}
          // The provider's label is not translated, so offer the exact values
          // this workspace already received instead of making people type one.
          list={condition.field === 'provider_category' ? 'provider-category-suggestions' : undefined}
        />
      )}
      <button
        type="button"
        className="absolute end-0 top-1 shrink-0 p-1 text-muted-foreground transition-colors hover:text-rose-500 sm:static"
        onClick={onRemove}
      >
        <X size={13} />
      </button>
    </div>
  )
}

/** What a "Link to holding" action does to one previewed credit, on a line of
 * its own under the description: the holding it would link with the payout's
 * type and figures, or why it would not. */
function PreviewLink({ item }: { item: RulePreviewItem }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const { link } = item
  if (link) {
    const money = (value: string) => mask(formatCurrency(Number(value), link.currency, locale))
    return (
      <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11px] text-muted-foreground">
        <span className="inline-flex items-center gap-0.5 font-semibold text-primary">
          <Link2 size={11} aria-hidden="true" />
          {link.ticker ?? link.asset_name}
        </span>
        <span>{t(`assetIncome.types.${link.income_type}`)}</span>
        <span className="tabular-nums">
          {link.gross != null && link.tax_withheld != null
            ? t('rules.previewLinkFigures', { gross: money(link.gross), tax: money(link.tax_withheld) })
            : t('rules.previewLinkNoRate', { currency: link.currency })}
        </span>
      </div>
    )
  }
  if (!item.link_skip) return null
  return <div className="mt-0.5 text-[11px]">{t(`rules.previewLinkSkip.${item.link_skip}`)}</div>
}

/** Rows per preview request. Each one re-evaluates the whole ledger, so the
 * page is large enough that reading through a broad rule's matches is a few
 * requests rather than dozens. The API caps it at 100. */
const PREVIEW_PAGE_SIZE = 50

/** Collapsible "what would this rule do?" panel.
 *
 * Matching runs on the backend against the same engine that applies rules, so
 * the table shows exactly what saving the draft would produce — including the
 * transactions it matches but leaves untouched because they already have a
 * category. The counts cover every match; the table is one window of them at a
 * time, so a broad rule — the kind this panel exists to catch before it is
 * saved — can be read through rather than judged by its first screenful. Any
 * edit to the draft collapses the panel rather than leaving a stale table on
 * screen.
 */
function RulePreviewPanel({
  conditionsOp, conditions, actions, isActive, applyToExisting, overwriteExistingCategories,
  disabled, open, onOpenChange,
}: {
  conditionsOp: 'and' | 'or'
  conditions: RuleConditionNode[]
  actions: RuleAction[]
  // The save-time flags go to the backend too: an inactive rule, or one not
  // being applied to existing transactions, changes nothing when saved, and
  // the preview has to say so rather than promise changes that won't happen.
  isActive: boolean
  applyToExisting: boolean
  overwriteExistingCategories: boolean
  disabled: boolean
  // Open state lives in the parent: the dialog widens while the table is
  // expanded, so both have to react to the same toggle.
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()

  // A half-filled action row is a draft in progress, not a rule to reject, so
  // it is left out of the request the backend validates.
  const draftActions = useMemo(() => previewableActions(actions), [actions])

  // Keyed on the whole draft, so flipping a flag refetches while the panel
  // stays open — and a slower response for a previous draft can never land on
  // top of the current one. Paged, because a rule matching four figures of
  // transactions is one worth reading past the first page of.
  const preview = useInfiniteQuery({
    queryKey: [
      'rule-preview', conditionsOp, conditions, draftActions,
      isActive, applyToExisting, overwriteExistingCategories,
    ],
    queryFn: ({ pageParam }) => rulesApi.preview({
      conditions_op: conditionsOp,
      conditions,
      actions: draftActions,
      is_active: isActive,
      apply_to_existing: applyToExisting,
      overwrite_existing_categories: overwriteExistingCategories,
      limit: PREVIEW_PAGE_SIZE,
      offset: pageParam,
    }),
    initialPageParam: 0,
    // The counts are exact whatever window came back, so what is already on
    // screen is the offset of the next page.
    getNextPageParam: (lastPage, pages) => {
      const shown = pages.reduce((total, page) => total + page.sample.length, 0)
      return shown < lastPage.matched ? shown : undefined
    },
    enabled: open,
    staleTime: Infinity,
    gcTime: 0,
  })

  // Editing the rule itself collapses the panel rather than leaving a table
  // that describes a draft the user has moved on from. The flags don't: their
  // whole point is watching the numbers move.
  useEffect(() => {
    onOpenChange(false)
  }, [conditionsOp, conditions, actions, onOpenChange])

  // Every page carries the same counts; the rows accumulate.
  const data = preview.data?.pages[0]
  const sample = useMemo(
    () => preview.data?.pages.flatMap(page => page.sample) ?? [],
    [preview.data],
  )

  return (
    <div className="rounded-lg border border-border">
      <button
        type="button"
        disabled={disabled}
        aria-expanded={open}
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-sm text-foreground transition-colors hover:bg-muted/60 disabled:cursor-not-allowed disabled:opacity-50"
        onClick={() => onOpenChange(!open)}
      >
        <span className="flex items-center gap-1.5 font-medium">
          <Eye size={13} /> {t('rules.preview')}
        </span>
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          {data && t('rules.previewMatched', { matched: data.matched })}
          <ChevronDown size={14} className={cn('transition-transform', open && 'rotate-180')} />
        </span>
      </button>

      {open && (
        <div className="border-t border-border p-3">
          {preview.isError ? (
            <p className="text-xs text-rose-500">{t('rules.previewError')}</p>
          ) : /* also while a flag change is being recomputed: the old numbers
                 no longer describe the flags now on screen. Fetching a further
                 page is not that — those rows are appended to a table that is
                 still current. */
          !data || (preview.isFetching && !preview.isFetchingNextPage) ? (
            <p className="text-xs text-muted-foreground">{t('common.loading')}</p>
          ) : data.matched === 0 ? (
            <p className="text-xs text-muted-foreground">{t('rules.previewEmpty')}</p>
          ) : (
            <div className="space-y-2">
              <p className="text-xs text-muted-foreground">
                {t('rules.previewSummary', { matched: data.matched, changed: data.will_change })}
                {!!data.will_share && <> · {t('rules.previewShared', { shared: data.will_share })}</>}
                {!!data.will_link && <> · {t('rules.previewLinked', { linked: data.will_link })}</>}
                {!data.will_apply && (
                  <> · <span className="font-medium text-amber-600 dark:text-amber-400">
                    {isActive ? t('rules.previewNotAppliedToExisting') : t('rules.previewInactive')}
                  </span></>
                )}
                {sample.length < data.matched && (
                  <> · {t('rules.previewSampleNote', { shown: sample.length })}</>
                )}
              </p>
              <div className="max-h-56 overflow-y-auto overflow-x-auto">
                <table className="w-full text-xs">
                  <thead className="sticky top-0 bg-card text-muted-foreground">
                    <tr className="border-b border-border text-start">
                      <th className="py-1.5 pe-2 font-medium">{t('transactions.date')}</th>
                      <th className="py-1.5 pe-2 font-medium">{t('transactions.description')}</th>
                      <th className="py-1.5 pe-2 text-end font-medium">{t('transactions.amount')}</th>
                      <th className="py-1.5 font-medium">{t('transactions.category')}</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border">
                    {sample.map(item => (
                      <tr key={item.id} className={cn(!item.will_change && 'text-muted-foreground')}>
                        <td className="whitespace-nowrap py-1.5 pe-2 tabular-nums">
                          {new Date(item.date + 'T00:00:00').toLocaleDateString(dateLocale)}
                        </td>
                        <td className="max-w-[22rem] py-1.5 pe-2">
                          <div className="truncate" title={item.description}>
                            {item.description}
                            {item.will_share && (
                              <span className="ms-1.5 rounded-full bg-primary/10 px-1.5 text-[10px] font-semibold text-primary">
                                {t('splitGroups.sharedShortBadge')}
                              </span>
                            )}
                          </div>
                          <PreviewLink item={item} />
                        </td>
                        <td className={cn(
                          'whitespace-nowrap py-1.5 pe-2 text-end tabular-nums',
                          item.will_change && (item.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'),
                        )}>
                          {mask(formatSignedAmount(item.amount, item.type, item.currency, locale))}
                        </td>
                        <td className="py-1.5">
                          {item.will_change && item.current_has_category_lines ? (
                            // A rule never recategorizes a split row; it can
                            // still change its payee or notes.
                            <span className="truncate">{t('categoryLines.badgeShort')}</span>
                          ) : item.will_change && (item.link || item.will_share) && item.new_category_id === item.current_category_id ? (
                            // Only linked or shared: the category stays.
                            <span className="truncate">
                              {item.current_category_name ?? t('transactions.uncategorized')}
                            </span>
                          ) : item.will_change ? (
                            <span className="flex items-center gap-1">
                              <span className="truncate">
                                {item.current_category_name ?? t('transactions.uncategorized')}
                              </span>
                              <ArrowRight size={11} className="shrink-0 text-muted-foreground" />
                              <span className="truncate font-medium text-emerald-600">
                                {item.new_category_name ?? t('transactions.uncategorized')}
                              </span>
                            </span>
                          ) : (
                            <span className="flex items-center gap-1">
                              <span className="truncate">
                                {item.current_has_category_lines
                                  ? t('categoryLines.badgeShort')
                                  : item.current_category_name ?? t('transactions.uncategorized')}
                              </span>
                              <span className="shrink-0 rounded-full bg-muted px-1.5 text-[10px] font-semibold">
                                {t('rules.previewNoChange')}
                              </span>
                            </span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {preview.hasNextPage && (
                <button
                  type="button"
                  className="w-full rounded-md border border-border py-1.5 text-xs font-medium text-foreground transition-colors hover:bg-muted/60 disabled:cursor-not-allowed disabled:opacity-50"
                  disabled={preview.isFetchingNextPage}
                  onClick={() => preview.fetchNextPage()}
                >
                  {preview.isFetchingNextPage
                    ? t('common.loading')
                    : t('rules.previewLoadMore', {
                        more: Math.min(PREVIEW_PAGE_SIZE, data.matched - sample.length),
                      })}
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/** The value of an `add_to_group` action: the choices of the bulk "Add to
 * group", for every expense the rule matches. */
function GroupShareFields({
  value,
  onChange,
}: {
  value: GroupShareAction | null
  onChange: (value: GroupShareAction) => void
}) {
  const { t } = useTranslation()
  const { data: groups = [] } = useQuery({
    queryKey: ['groups'],
    queryFn: () => groupsApi.list(false),
  })
  const ownedGroups = groups.filter((g) => g.is_owner && !g.is_archived)
  const groupId = value?.group_id ?? ''
  const shareType = value?.share_type ?? 'equal'
  const members = ownedGroups.find((g) => g.id === groupId)?.members ?? []
  // No members named means all of them, as in the bulk action. A member
  // since removed from the group is dropped on the next edit.
  const named = (value?.member_splits ?? []).filter((s) => members.some((m) => m.id === s.group_member_id))
  const chosen: GroupShareAction['member_splits'] = named.length
    ? named
    : members.map((m) => ({ group_member_id: m.id }))
  // A rule saved through the API may hold its percentages as text ("70").
  const percentSum = chosen.reduce((sum, s) => sum + Number(s.share_pct ?? 0), 0)

  const update = (patch: Partial<GroupShareAction>) =>
    onChange({ group_id: groupId, share_type: shareType, member_splits: chosen, ...patch })

  if (ownedGroups.length === 0) {
    return (
      <span className="min-w-0 text-sm text-muted-foreground sm:w-0 sm:flex-1">
        {t('splitGroups.splitNoGroups')}
      </span>
    )
  }
  return (
    <div className="w-full min-w-0 space-y-2 sm:w-0 sm:flex-1">
      <div className="flex gap-2">
        <select
          className={`${SELECT_CLASS} min-w-0 flex-1`}
          aria-label={t('splitGroups.group')}
          value={groupId}
          onChange={(e) => onChange({ group_id: e.target.value, share_type: shareType, member_splits: [] })}
          required
        >
          <option value="">{t('rules.selectGroup')}</option>
          {ownedGroups.map((g) => (
            <option key={g.id} value={g.id}>{g.name}</option>
          ))}
        </select>
        <select
          className={SELECT_CLASS}
          aria-label={t('splitGroups.shareType')}
          value={shareType}
          onChange={(e) => update({ share_type: e.target.value as GroupShareAction['share_type'] })}
        >
          <option value="equal">{t('splitGroups.shareEqual')}</option>
          <option value="percent">{t('splitGroups.sharePercent')}</option>
        </select>
      </div>
      {members.map((m) => {
        const split = chosen.find((s) => s.group_member_id === m.id)
        return (
          <div key={m.id} className="flex items-center gap-2">
            <label className="flex min-w-0 flex-1 items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={!!split}
                // At least one member takes part: none named means all of them.
                disabled={!!split && chosen.length === 1}
                onChange={(e) => update({
                  member_splits: e.target.checked
                    ? [...chosen, { group_member_id: m.id }]
                    : chosen.filter((s) => s !== split),
                })}
                className="h-4 w-4 rounded border-border accent-primary"
              />
              <span className="truncate">
                {m.name}
                {m.is_self && <span className="ms-1.5 text-xs text-primary">({t('splitGroups.you')})</span>}
              </span>
            </label>
            {shareType === 'percent' && split && (
              <Input
                type="number"
                step="0.01"
                className="h-8 w-20 text-sm"
                aria-label={`${m.name} %`}
                value={split.share_pct ?? ''}
                onChange={(e) => update({
                  member_splits: chosen.map((s) => (s === split
                    ? { ...s, share_pct: e.target.value === '' ? undefined : Number(e.target.value) }
                    : s)),
                })}
              />
            )}
          </div>
        )
      })}
      {shareType === 'percent' && (
        <p className={cn('text-xs', Math.abs(percentSum - 100) < 0.005 ? 'text-emerald-600' : 'text-amber-600')}>
          {t('splitGroups.percentSum', { total: percentSum.toFixed(2) })}
        </p>
      )}
    </div>
  )
}

const NEW_ASSET_LINK: AssetLinkAction = { asset_id: '', income_type: 'dividend', cash_basis: 'net' }

/** The value of a `link_to_asset` action: the holding a matching credit is
 * income from, the payout's type, whether the credit is before tax, and an
 * optional flat rate of tax withheld. */
function AssetLinkFields({
  index,
  value,
  onChange,
}: {
  index: number
  value: AssetLinkAction | null
  onChange: (value: AssetLinkAction) => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const localeSettled = useDisplayLocaleSettled()
  const holdingsQuery = useQuery({
    queryKey: ['assets', 'archived'],
    queryFn: () => assetsApi.list(true),
  })
  const options = useMemo<HoldingOption[]>(
    () =>
      [...(holdingsQuery.data ?? [])].sort(
        (a, b) => Number(a.is_archived) - Number(b.is_archived) || a.name.localeCompare(b.name),
      ),
    [holdingsQuery.data],
  )
  const current: AssetLinkAction = value ?? NEW_ASSET_LINK
  // The rate as typed, in the display format; the action keeps the decimal.
  const [rate, setRate] = useState(() => ({
    locale,
    text: amountText(rateToPercent(value?.withholding_rate), locale, TAX_RATE_BOUNDS.places),
    stale: false,
  }))
  // The number format can land, or change, with the dialog open.
  if (rate.locale !== locale) {
    // Text that lost its meaning stays as typed, refused, until it is edited.
    setRate(rate.stale
      ? { ...rate, locale }
      : { locale, ...relocaleDraft(rate.text, rate.locale, locale, TAX_RATE_BOUNDS.places) })
  }
  const changeRate = (text: string) => {
    setRate({ locale, text, stale: false })
    const percent = readAmount(text, locale, TAX_RATE_BOUNDS)
    onChange({
      ...current,
      // Text that does not read stays invalid in the action, so Save waits.
      withholding_rate: text.trim() && percent == null ? 'invalid' : percent ? percentToRate(percent) : null,
    })
  }
  const id = `action-${index}-link`
  const status = holdingsQuery.data ? 'success' : holdingsQuery.isError ? 'error' : 'pending'

  return (
    <div className="w-full min-w-0 space-y-2 sm:w-0 sm:flex-1">
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <HoldingPicker
          id={`${id}-holding`}
          ariaLabel={t('assetIncome.holding')}
          value={current.asset_id ?? ''}
          holding={options.find((a) => a.id === current.asset_id)}
          options={options}
          status={status}
          onChange={(assetId) => onChange({ ...current, asset_id: assetId })}
        />
        <IncomeTypeSelect
          id={`${id}-type`}
          ariaLabel={t('assetIncome.type')}
          value={current.income_type}
          onChange={(income_type) => onChange({ ...current, income_type })}
        />
        <div className="space-y-1">
          <AmountField
            label={`${t('rules.linkTaxRate')} (%)`}
            value={rate.text}
            onChange={changeRate}
            locale={locale}
            bounds={TAX_RATE_BOUNDS}
            stale={rate.stale}
            placeholder="0"
            disabled={!localeSettled}
          />
        </div>
      </div>
      <div className="flex items-start gap-3">
        <Switch
          id={`${id}-basis`}
          checked={current.cash_basis === 'gross'}
          onCheckedChange={(on) => onChange({ ...current, cash_basis: on ? 'gross' : 'net' })}
          aria-labelledby={`${id}-basis-label`}
        />
        <div className="min-w-0">
          <Label id={`${id}-basis-label`} htmlFor={`${id}-basis`}>{t('assetIncome.grossBasis')}</Label>
          <span className="block text-xs text-muted-foreground">
            {current.cash_basis === 'gross' ? t('assetIncome.grossBasisHint') : t('assetIncome.netBasisHint')}
          </span>
        </div>
      </div>
      <p className="text-xs text-muted-foreground">{t('rules.linkHint')}</p>
    </div>
  )
}

export interface RuleDialogInitialData {
  name?: string
  conditions?: RuleConditionNode[]
  actions?: RuleAction[]
  applyToExisting?: boolean
  overwriteExistingCategories?: boolean
}

export function RuleDialog({
  open, onClose, rule, existingRules, categories, categoryGroups, currentCategories = [], currentCategoryGroups = [], accounts, payees, onSave, loading, initialData,
}: {
  open: boolean
  onClose: () => void
  rule: Rule | null
  existingRules?: Rule[]
  categories: Category[]
  categoryGroups: CategoryGroup[]
  currentCategories?: Category[]
  currentCategoryGroups?: CategoryGroup[]
  accounts: { id: string; name: string; display_name?: string | null }[]
  payees: Payee[]
  onSave: (data: Partial<Rule>) => void
  loading: boolean
  initialData?: RuleDialogInitialData
}) {
  const { t } = useTranslation()
  const hasModule = useHasModule()
  const sortedAccounts = useMemo(() => sortAccountsByDisplayName(accounts), [accounts])

  const defaultConditions: RuleConditionNode[] = initialData?.conditions ?? rule?.conditions ?? [newCondition()]
  const defaultActions: RuleAction[] = initialData?.actions ?? rule?.actions as RuleAction[] ?? [{ op: 'set_category', value: '' }]

  const [name, setName] = useState(initialData?.name ?? rule?.name ?? '')
  const [conditionsOp, setConditionsOp] = useState<'and' | 'or'>(rule?.conditions_op ?? 'and')
  const [conditions, setConditions] = useState<RuleConditionNode[]>(
    defaultConditions.length ? defaultConditions : [newCondition()]
  )
  const [actions, setActions] = useState<RuleAction[]>(
    defaultActions.length ? defaultActions : [{ op: 'set_category', value: '' }]
  )
  // One key per action row, so removing a row or changing what it does keeps
  // the others' fields and the focus.
  const [actionKeys, setActionKeys] = useState<number[]>(() => actions.map((_, i) => i))
  const [priority, setPriority] = useState(String(rule?.priority ?? 0))
  // Read, never written here: the row owns the switch. Kept so an edit
  // preserves the rule's own state instead of resetting it to on, and so
  // the preview can still say "this will match, but the rule is off".
  const [isActive] = useState(rule?.is_active ?? true)
  const [applyToExisting, setApplyToExisting] = useState(initialData?.applyToExisting ?? !rule)
  const [overwriteExistingCategories, setOverwriteExistingCategories] = useState(
    initialData?.overwriteExistingCategories ?? false
  )
  const [previewOpen, setPreviewOpen] = useState(false)
  const [showAllPayees, setShowAllPayees] = useState(false)

  // Signed amounts are not obvious from a bare number box, so say it once,
  // right where the threshold is typed: income positive, expenses negative.
  const hasAmountCondition = useMemo(
    () => flattenConditions(conditions).some(c => c.field === 'amount'),
    [conditions],
  )
  const hasProviderCategoryCondition = useMemo(
    () => flattenConditions(conditions).some(c => c.field === 'provider_category'),
    [conditions],
  )
  const hasPayeeCondition = useMemo(
    () => flattenConditions(conditions).some(c => c.field === 'payee_id'),
    [conditions],
  )

  // Suggestions for the provider_category condition: the provider's own
  // labels, which are not translated with the app (#280). Only fetched when a
  // condition actually uses the field.
  const { data: providerCategories = [] } = useQuery({
    queryKey: ['rules', 'provider-categories'],
    queryFn: () => rulesApi.providerCategories(),
    enabled: open && hasProviderCategoryCondition,
    staleTime: 60_000,
  })

  // Fall back to loading workspace rules when the host didn't pass them
  // (e.g. creating a rule from Transactions or Dashboard) so the payee
  // condition picker still hides payees already used by other rules (#1761).
  const { data: fetchedRules = [] } = useQuery({
    queryKey: ['rules'],
    queryFn: rulesApi.list,
    enabled: open && existingRules === undefined && hasPayeeCondition,
  })
  const workspaceRules = existingRules ?? fetchedRules

  const assignedPayeeIds = useMemo(
    () => assignedConditionPayeeIds(workspaceRules, rule),
    [workspaceRules, rule],
  )

  const conditionPayeesFor = (cond: RuleCondition): Payee[] =>
    cond.field === 'payee_id' && !showAllPayees
      ? availableConditionPayees(payees, assignedPayeeIds, String(cond.value ?? ''))
      : payees

  const hasHiddenAssignedPayees = useMemo(
    () =>
      flattenConditions(conditions).some(
        c =>
          c.field === 'payee_id' &&
          availableConditionPayees(payees, assignedPayeeIds, String(c.value ?? '')).length < payees.length,
      ),
    [conditions, payees, assignedPayeeIds],
  )

  const allPayeesAssigned = useMemo(
    () => payees.length > 0 && payees.every(p => assignedPayeeIds.has(p.id)),
    [payees, assignedPayeeIds],
  )

  function updateCondition(i: number, field: keyof RuleCondition, val: string | number) {
    setConditions(prev => prev.map((node, idx) => (
      idx === i && !isConditionGroup(node) ? applyLeafChange(node, field, val) : node
    )))
  }

  function removeCondition(i: number) {
    setConditions(prev => prev.filter((_, idx) => idx !== i))
  }

  function addCondition() {
    setConditions(prev => [...prev, newCondition()])
  }

  // A group starts with two conditions: one alone would carry no AND/OR meaning.
  function addGroup() {
    setConditions(prev => [...prev, { op: 'or', conditions: [newCondition(), newCondition()] }])
  }

  function setGroupOp(i: number, op: 'and' | 'or') {
    setConditions(prev => prev.map((node, idx) => (
      idx === i && isConditionGroup(node) ? { ...node, op } : node
    )))
  }

  function addGroupCondition(i: number) {
    setConditions(prev => prev.map((node, idx) => (
      idx === i && isConditionGroup(node)
        ? { ...node, conditions: [...node.conditions, newCondition()] }
        : node
    )))
  }

  function updateGroupCondition(i: number, j: number, field: keyof RuleCondition, val: string | number) {
    setConditions(prev => prev.map((node, idx) => {
      if (idx !== i || !isConditionGroup(node)) return node
      return {
        ...node,
        conditions: node.conditions.map((c, cIdx) => (cIdx === j ? applyLeafChange(c, field, val) : c)),
      }
    }))
  }

  // Removing a group's last condition removes the group — an empty one never
  // matches anything and the API rejects it.
  function removeGroupCondition(i: number, j: number) {
    setConditions(prev => prev.flatMap((node, idx) => {
      if (idx !== i || !isConditionGroup(node)) return [node]
      const remaining = node.conditions.filter((_, cIdx) => cIdx !== j)
      return remaining.length ? [{ ...node, conditions: remaining }] : []
    }))
  }

  function updateAction(i: number, field: keyof RuleAction, val: RuleAction['value']) {
    setActions(prev => prev.map((a, idx) => {
      if (idx !== i) return a
      const next = { ...a, [field]: val }
      if (field === 'op') {
        next.value = val === 'link_to_asset' ? NEW_ASSET_LINK : ''
      }
      return next
    }))
  }

  function removeAction(i: number) {
    setActions(prev => prev.filter((_, idx) => idx !== i))
    setActionKeys(prev => prev.filter((_, idx) => idx !== i))
  }

  function addAction() {
    setActions(prev => [...prev, { op: 'set_category', value: '' }])
    setActionKeys(prev => [...prev, Math.max(-1, ...prev) + 1])
  }

  // A blank condition value matches every transaction, so the rule would apply
  // its actions to the whole ledger. The API rejects these too.
  const hasBlankCondition = flattenConditions(conditions).some(c => String(c.value ?? '').trim() === '')
  const hasInvalidDescriptionAction = actions.some(isInvalidDescriptionAction)
  const hasInvalidGroupShareAction = actions.some(isInvalidGroupShareAction)
  const hasInvalidAssetLinkAction = actions.some(isInvalidAssetLinkAction)

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    // Dialog renders its content through a portal, but React still bubbles
    // events along the component tree rather than the DOM tree, so without
    // this the submit would also reach the transaction form wrapping this
    // dialog and trigger an unrelated save of it.
    e.stopPropagation()
    if (hasBlankCondition || hasInvalidDescriptionAction || hasInvalidGroupShareAction || hasInvalidAssetLinkAction) return
    onSave({
      name,
      conditions_op: conditionsOp,
      conditions,
      actions,
      priority: parseRulePriority(priority),
      is_active: isActive,
      apply_to_existing: applyToExisting,
      overwrite_existing_categories: applyToExisting && overwriteExistingCategories,
    })
  }

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent
        aria-describedby={undefined}
        className={cn(
          // The preview table needs room to breathe, so the dialog widens while
          // it is expanded — same idiom as the transaction dialog's preview pane.
          // On a phone the dialog keeps the base width (the screen less 1rem a
          // side); the table scrolls inside its own box instead.
          'max-h-[90vh] overflow-y-auto overflow-x-hidden transition-[max-width] duration-300',
          previewOpen ? 'sm:max-w-5xl' : 'sm:max-w-2xl',
        )}
      >
        <DialogHeader>
          <DialogTitle>{rule ? t('rules.editRule') : t('rules.newRule')}</DialogTitle>
        </DialogHeader>
        {/* min-w-0: as a grid item the form would otherwise stretch its column
            to the preview table's full width, pushing every field past the
            screen on a phone. */}
        <form key={rule?.id ?? 'new'} onSubmit={handleSubmit} className="min-w-0 space-y-5">
          {/* Name + Priority */}
          <div className="grid grid-cols-3 gap-3">
            <div className="col-span-2 space-y-1.5">
              <Label>{t('rules.name')}</Label>
              <Input value={name} onChange={(e) => setName(e.target.value)} required placeholder="Ex: Uber" />
            </div>
            <div className="space-y-1.5">
              <Label>{t('rules.priority')}</Label>
              <Input
                type="number"
                step="1"
                value={priority}
                onChange={(e) => setPriority(e.target.value)}
                onBlur={() => {
                  if (priority.trim() === '' || !Number.isFinite(Number(priority))) {
                    setPriority('0')
                  }
                }}
              />
            </div>
          </div>

          {/* Conditions */}
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <Label>{t('rules.conditions')}</Label>
              <OpToggle value={conditionsOp} onChange={setConditionsOp} />
            </div>
            <div className="space-y-2">
              {conditions.map((node, i) => (
                isConditionGroup(node) ? (
                  <div key={i} className="rounded-lg border border-border bg-muted/40 p-2 space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-medium text-muted-foreground">{t('rules.group')}</span>
                      <div className="flex items-center gap-1">
                        <OpToggle value={node.op} onChange={(op) => setGroupOp(i, op)} />
                        <Hint label={t('rules.removeGroup')}>
                          <button
                            aria-label={t('rules.removeGroup')}
                            type="button"
                            className={cn('shrink-0 p-1', iconDanger)}
                            onClick={() => removeCondition(i)}
                          >
                            <X size={13} />
                          </button>
                        </Hint>
                      </div>
                    </div>
                    {node.conditions.map((cond, j) => (
                      <ConditionRow
                        key={j}
                        condition={cond}
                        accounts={sortedAccounts}
                        payees={conditionPayeesFor(cond)}
                        categories={categories}
                        categoryGroups={categoryGroups}
                        currentCategories={currentCategories}
                        currentCategoryGroups={currentCategoryGroups}
                        onChange={(field, val) => updateGroupCondition(i, j, field, val)}
                        onRemove={() => removeGroupCondition(i, j)}
                      />
                    ))}
                    <button
                      type="button"
                      className="text-xs text-primary hover:text-primary/80 font-medium flex items-center gap-1"
                      onClick={() => addGroupCondition(i)}
                    >
                      <Plus size={12} /> {t('rules.addCondition')}
                    </button>
                  </div>
                ) : (
                  <ConditionRow
                    key={i}
                    condition={node}
                    accounts={sortedAccounts}
                    payees={conditionPayeesFor(node)}
                    categories={categories}
                    categoryGroups={categoryGroups}
                    currentCategories={currentCategories}
                    currentCategoryGroups={currentCategoryGroups}
                    onChange={(field, val) => updateCondition(i, field, val)}
                    onRemove={() => removeCondition(i)}
                  />
                )
              ))}
              {hasBlankCondition && (
                <p className="text-xs text-rose-500">{t('rules.blankConditionValue')}</p>
              )}
              {hasPayeeCondition && hasHiddenAssignedPayees && (
                <p className="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
                  <span>
                    {showAllPayees
                      ? t('rules.showingAllPayeesHint')
                      : allPayeesAssigned
                        ? t('rules.allPayeesAssignedHint')
                        : t('rules.assignedPayeesHiddenHint')}
                  </span>
                  <button
                    type="button"
                    className="font-medium text-primary hover:text-primary/80"
                    onClick={() => setShowAllPayees(prev => !prev)}
                  >
                    {showAllPayees ? t('rules.hideAssignedPayees') : t('rules.showAllPayees')}
                  </button>
                </p>
              )}
              {hasProviderCategoryCondition && (
                <p className="text-xs text-muted-foreground">
                  {t('rules.providerCategoryHint')}
                </p>
              )}
              <datalist id="provider-category-suggestions">
                {providerCategories.map(value => (
                  <option key={value} value={value}>{value}</option>
                ))}
              </datalist>
              <div className="flex flex-wrap items-center gap-4">
                <button
                  type="button"
                  className="text-xs text-primary hover:text-primary/80 font-medium flex items-center gap-1"
                  onClick={addCondition}
                >
                  <Plus size={12} /> {t('rules.addCondition')}
                </button>
                <Hint label={t('rules.addGroupHint')}>
                  <button
                    type="button"
                    className="text-xs text-primary hover:text-primary/80 font-medium flex items-center gap-1"
                    onClick={addGroup}
                  >
                    <Plus size={12} /> {t('rules.addGroup')}
                  </button>
                </Hint>
              </div>
              {hasAmountCondition && (
                <p className="text-xs text-muted-foreground">{t('rules.amountSignHint')}</p>
              )}
            </div>
          </div>

          {/* Actions */}
          <div className="space-y-2">
            <Label>{t('rules.actions')}</Label>
            <div className="space-y-2">
              {actions.map((action, i) => {
                const invalidDescription = isInvalidDescriptionAction(action)
                return (
                  <div key={actionKeys[i]} className="space-y-1">
                    <div className={cn(
                      'relative grid min-w-0 gap-2 pe-7 sm:flex sm:pe-0',
                      action.op === 'link_to_asset' ? 'sm:items-start' : 'sm:items-center',
                    )}>
                      <select
                        className={`${SELECT_CLASS} w-full sm:w-40 sm:shrink-0`}
                        value={action.op}
                        onChange={(e) => updateAction(i, 'op', e.target.value)}
                      >
                        <option value="set_category">{t('rules.setCategory')}</option>
                        <option value="set_description">{t('rules.setDescription')}</option>
                        <option value="set_payee">{t('rules.setPayee')}</option>
                        <option value="append_notes">{t('rules.appendNotes')}</option>
                        <option value="ignore">{t('rules.ignoreAction')}</option>
                        <option value="add_to_group">{t('transactions.addToGroup')}</option>
                        {(action.op === 'link_to_asset' ||
                          (hasModule('assets') && !actions.some((a) => a.op === 'link_to_asset'))) && (
                          <option value="link_to_asset">{t('rules.linkToAsset')}</option>
                        )}
                      </select>
                      {action.op === 'ignore' ? (
                        <span className="min-w-0 text-sm italic text-muted-foreground sm:w-0 sm:flex-1">
                          {t('rules.ignoreActionHint')}
                        </span>
                      ) : action.op === 'add_to_group' ? (
                        <GroupShareFields
                          value={groupShareValue(action)}
                          onChange={(val) => updateAction(i, 'value', val)}
                        />
                      ) : action.op === 'link_to_asset' ? (
                        <AssetLinkFields
                          index={i}
                          value={assetLinkValue(action)}
                          onChange={(val) => updateAction(i, 'value', val)}
                        />
                      ) : action.op === 'set_category' ? (
                        <div className="w-full min-w-0 sm:w-0 sm:flex-1">
                          <CategorySelect
                            value={String(action.value)}
                            onChange={(val) => updateAction(i, 'value', val)}
                            categories={categories}
                            groups={categoryGroups}
                            currentCategory={currentCategories.find(
                              (category) => category.id === action.value
                            )}
                            placeholder={t('rules.selectCategory')}
                            creatable
                            className={`${SELECT_CLASS} w-full`}
                          />
                        </div>
                      ) : action.op === 'set_payee' ? (
                        <select
                          className={`${SELECT_CLASS} w-full min-w-0 sm:w-0 sm:flex-1`}
                          value={String(action.value)}
                          onChange={(e) => updateAction(i, 'value', e.target.value)}
                          required
                        >
                          <option value="">{t('rules.selectPayee')}</option>
                          {payees.map(p => (
                            <option key={p.id} value={p.id}>{p.name}</option>
                          ))}
                        </select>
                      ) : (
                        <Input
                          className="h-8 w-full min-w-0 text-sm aria-invalid:border-input aria-invalid:ring-0 dark:aria-invalid:ring-0 sm:w-0 sm:flex-1"
                          value={String(action.value)}
                          onChange={(e) => updateAction(i, 'value', e.target.value)}
                          placeholder={
                            action.op === 'set_description'
                              ? t('rules.descriptionValuePlaceholder')
                              : t('rules.notesValuePlaceholder')
                          }
                          maxLength={action.op === 'set_description' ? 500 : undefined}
                          required={action.op === 'set_description'}
                          aria-invalid={invalidDescription || undefined}
                          aria-describedby={invalidDescription ? `action-${i}-description-error` : undefined}
                        />
                      )}
                      <button
                        type="button"
                        className="absolute end-0 top-1 shrink-0 p-1 text-muted-foreground transition-colors hover:text-rose-500 sm:static"
                        onClick={() => removeAction(i)}
                      >
                        <X size={13} />
                      </button>
                    </div>
                    {invalidDescription && (
                      <p id={`action-${i}-description-error`} className="text-xs text-rose-500">
                        {t('rules.invalidDescriptionValue')}
                      </p>
                    )}
                  </div>
                )
              })}
              <button
                type="button"
                className="text-xs text-primary hover:text-primary/80 font-medium flex items-center gap-1"
                onClick={addAction}
              >
                <Plus size={12} /> {t('rules.addAction')}
              </button>
            </div>
          </div>

          {/* No "rule is active" box here any more. Whether a rule runs
              is a property of the rule as it sits in the list, not of
              the form you edit it in, and having it here meant turning
              one off was: open it, scroll, find a checkbox, save a form
              you did not otherwise want to touch. It is a switch on the
              row now. `isActive` is still carried and sent back
              untouched, so editing a stopped rule does not quietly
              restart it. */}

          <label className="flex items-center gap-2 cursor-pointer">
            <input
              type="checkbox"
              checked={applyToExisting}
              onChange={(e) => setApplyToExisting(e.target.checked)}
              className="h-4 w-4 rounded border-border"
            />
            <span className="text-sm text-foreground">
              {t('rules.applyToExisting', 'Apply matching actions to existing transactions')}
            </span>
          </label>

          {applyToExisting && (
            <label className="flex items-center gap-2 cursor-pointer ps-6">
              <input
                type="checkbox"
                checked={overwriteExistingCategories}
                onChange={(e) => setOverwriteExistingCategories(e.target.checked)}
                className="h-4 w-4 rounded border-border"
              />
              <span className="text-sm text-foreground">
                {t('rules.overwriteExistingCategories', 'Also replace existing categories')}
              </span>
            </label>
          )}

          <RulePreviewPanel
            conditionsOp={conditionsOp}
            conditions={conditions}
            actions={actions}
            isActive={isActive}
            applyToExisting={applyToExisting}
            overwriteExistingCategories={overwriteExistingCategories}
            disabled={hasBlankCondition || conditions.length === 0}
            open={previewOpen}
            onOpenChange={setPreviewOpen}
          />

          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>{t('common.cancel')}</Button>
            <Button type="submit" disabled={loading || hasBlankCondition || hasInvalidGroupShareAction || hasInvalidAssetLinkAction}>
              {loading ? t('common.loading') : t('common.save')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
