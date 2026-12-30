import { useState, useEffect, useCallback, useId, useMemo, useRef, useContext, type RefObject } from 'react'
import { getAccountLabel, getAccountName, sortAccountsByDisplayName } from '@/lib/account-utils'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { formatAmountInput, formatCurrency, parseAmountInput } from '@/lib/format'
import { relocaleAmount } from '@/lib/amount-bounds'
import { amountToCents } from '@/lib/mortgage-split'
import { useMutation, useQuery, useQueries, useQueryClient } from '@tanstack/react-query'
import { useAuth } from '@/contexts/auth-context'
import { WorkspaceContext, useHasModule } from '@/contexts/workspace-context'
import { CollectionFilterContext } from '@/contexts/collection-filter-context'
import { accounts as accountsApi, assets as assetsApi, currencies as currenciesApi, transactions as transactionsApi, settings as settingsApi, payees as payeesApi, rules as rulesApi, categories as categoriesApi, categoryGroups as categoryGroupsApi, mortgagePayments as mortgagePaymentsApi } from '@/lib/api'
import { localDateString } from '@/lib/date-utils'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { extractApiError } from '@/lib/api-errors'
import { normalizeRuleMatchValue } from '@/lib/rule-match-utils'
import { findCategoryReference, getRuleCategoryId } from '@/lib/category-reference-utils'
import { flattenConditions, hasConditionGroups } from '@/lib/rule-conditions'
import { cn, normalizeText } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { AccountIcon } from '@/components/account-icon'
import { Input } from '@/components/ui/input'
import { DescriptionInput } from '@/components/description-input'
import { Label } from '@/components/ui/label'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { flagDuePresets } from '@/lib/transaction-flag'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Command, CommandInput, CommandList, CommandEmpty, CommandGroup, CommandItem } from '@/components/ui/command'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog'
import { AlertTriangle, ArrowRight, ChevronDown, ChevronLeft, Download, Eye, EyeClosed, Flag, Paperclip, Upload, X, FileText, Plus, Unlink, SlidersHorizontal, ListPlus, Check, CircleCheck, Pencil, Trash2, ScanText, Mail } from 'lucide-react'
import { documentAi } from '@/lib/api'
import { documentErrorMessage, errorFromResponse, isDocumentFile, isImageFile, useDocumentAiStatus } from '@/hooks/use-document-extraction'
import type { DocumentExtraction } from '@/types'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { CategorySelect } from '@/components/category-select'
import { PayeeSelect } from '@/components/payee-select'
import { PayeeFormDialog } from '@/components/payee-form-dialog'
import { RuleDialog, type RuleDialogInitialData } from '@/components/rule-dialog'
import { TransactionAttachments } from '@/components/transaction-attachments'
import type { AttachmentPreview } from '@/components/transaction-attachments'
import { TransactionSplitsSection, type TransactionSettleInput } from '@/components/transaction-splits-section'
import { TransactionReimbursementsSection } from '@/components/transaction-reimbursements-section'
import { TransactionAssetIncomeSection } from '@/components/asset-income'
import { canLinkAsPayout } from '@/lib/asset-payout'
import {
  buildInstallmentSeriesInput,
  hasNonStatusChange,
  isManualInstallmentSeriesRow,
} from '@/lib/installment-series'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import type { Account, Transaction, RecurringTransaction, TransactionSplitsInput, TransactionEditPayload, InstallmentSeriesInput, TransactionApplyScope, CategoryGroup, Category, CategoryLineShareType, Rule, RuleCondition, RuleConditionNode, Payee, LoanInstallment } from '@/types'
import { TransactionCategoryLinesSection } from '@/components/transaction-category-lines-section'
import {
  buildLinesPayload,
  checkLines,
  emptyRow,
  rowCents,
  rowsFromLines,
  type CategoryLineRow,
} from '@/lib/category-lines'
import { toast } from 'sonner'

export type SaveAction = 'save' | 'saveAndNew' | 'saveAndDuplicate' | 'saveAndNext'

export type TransactionSavePayload = TransactionEditPayload & {
  apply_to?: TransactionApplyScope
}

type TransactionAccount = Pick<Account, 'id' | 'name'> & Partial<Pick<Account,
  'display_name' | 'masked_number' | 'institution_name' | 'institution_logo_url' | 'type' | 'currency' | 'secured_asset_id' | 'loan_kind' | 'connection_id'
>>

const originBadgeClass = 'max-w-full justify-start whitespace-normal bg-background ps-1 pe-2 text-[11px] font-normal'

type PendingInstallmentEdit = {
  data: TransactionEditPayload
  recurringData?: { frequency: string; end_date?: string }
  installmentData?: InstallmentSeriesInput
  pendingFiles?: File[]
  action?: SaveAction
}

function isImageType(contentType: string): boolean {
  return contentType.startsWith('image/')
}

/** Whether two rows of the payee list are the same record, field by field.
 *
 * A payee carries no revision of its own, so a refetched row is told apart
 * from the copy a save replaced by comparing what the record holds. Every
 * field a member can change counts: a differing phone is a newer row, even
 * when the name still reads the same. */
function samePayee(a: Payee, b: Payee): boolean {
  const fields = (p: Payee) => [
    p.id,
    p.name,
    p.type,
    p.notes,
    p.email,
    p.phone,
    p.address,
    p.website,
    p.is_favorite,
    p.transaction_count,
    p.tax_ids.map((taxId) => `${taxId.kind}:${taxId.value}`).join('|'),
  ]
  const left = fields(a)
  const right = fields(b)
  return left.every((value, index) => value === right[index])
}

function canExtendRuleFromTransaction(rule: Rule): boolean {
  // Rules that mix AND and OR are left out: appending a top-level condition —
  // and possibly flipping the rule to OR — would silently change what the
  // grouped rule matches. Those are edited from the rules page instead.
  if (hasConditionGroups(rule.conditions)) return false
  return rule.is_active && !!getRuleCategoryId(rule) && (rule.conditions_op === 'or' || rule.conditions.length <= 1)
}

/** Appends a "description contains" condition for this transaction, unless the
 * rule already has an equivalent one. Also flips a single-condition rule to OR
 * so the new condition extends the match instead of narrowing it. */
function buildExtendedRuleConditions(
  rule: Rule,
  description: string,
): { conditions: RuleConditionNode[]; conditionsOp: 'and' | 'or'; isDuplicate: boolean } {
  const newCondition: RuleCondition = { field: 'description', op: 'contains', value: description }
  const isDuplicate = flattenConditions(rule.conditions).some(existing =>
    existing.field === newCondition.field &&
    existing.op === newCondition.op &&
    normalizeRuleMatchValue(existing.value) === normalizeRuleMatchValue(newCondition.value)
  )
  return {
    conditions: isDuplicate ? rule.conditions : [...rule.conditions, newCondition],
    conditionsOp: rule.conditions.length <= 1 ? 'or' : rule.conditions_op,
    isDuplicate,
  }
}

export function TransactionDialog({
  open,
  onClose,
  returnFocusRef,
  transaction,
  categories,
  categoryGroups,
  accounts,
  recurringMatch,
  onSave,
  onDelete,
  onUnlinkTransfer,
  onIgnoreChanged,
  onCreateRule,
  onMarkUnread,
  markUnreadDisabled = false,
  loading,
  error,
  isSynced = false,
  duplicateDraft = null,
  formResetKey = 0,
  defaultAccountId,
  hasNext = false,
}: {
  open: boolean
  onClose: () => void
  returnFocusRef?: RefObject<HTMLButtonElement | null>
  transaction: Transaction | null
  categories: Category[]
  categoryGroups: CategoryGroup[]
  accounts: TransactionAccount[]
  recurringMatch?: RecurringTransaction
  onSave: (data: TransactionSavePayload, recurringData?: { frequency: string; end_date?: string }, installmentData?: InstallmentSeriesInput, pendingFiles?: File[], action?: SaveAction) => void
  onDelete?: (applyTo: TransactionApplyScope) => void
  onUnlinkTransfer?: (pairId: string) => void
  onIgnoreChanged?: () => void
  onCreateRule?: (tx: Transaction) => void
  /** Put the "new" marker back on the open row (issue #2039); hidden when absent. */
  onMarkUnread?: () => void
  markUnreadDisabled?: boolean
  loading: boolean
  error: string | null
  isSynced?: boolean
  duplicateDraft?: TransactionEditPayload | null
  formResetKey?: number
  /** Account preselected when creating a new transaction. */
  defaultAccountId?: string
  /** Offer "Save & next" (the `saveAndNext` action) when the host has another row queued. */
  hasNext?: boolean
}) {
  const { t } = useTranslation()
  const [preview, setPreview] = useState<AttachmentPreview | null>(null)
  const [pendingInstallmentEdit, setPendingInstallmentEdit] =
    useState<PendingInstallmentEdit | null>(null)
  const [pendingInstallmentDelete, setPendingInstallmentDelete] = useState(false)

  const handlePreviewChange = useCallback((newPreview: AttachmentPreview | null) => {
    setPreview(newPreview)
  }, [])

  if (!open) {
    if (preview) setPreview(null)
    if (pendingInstallmentEdit) setPendingInstallmentEdit(null)
    if (pendingInstallmentDelete) setPendingInstallmentDelete(false)
  }
  // "Save & next" swaps the transaction under an open dialog; drop the last one's preview.
  const [previewTxId, setPreviewTxId] = useState(transaction?.id)
  if (transaction?.id !== previewTxId) {
    setPreviewTxId(transaction?.id)
    if (preview) setPreview(null)
    if (pendingInstallmentEdit) setPendingInstallmentEdit(null)
    if (pendingInstallmentDelete) setPendingInstallmentDelete(false)
  }
  useEffect(() => () => {
    if (preview?.url) URL.revokeObjectURL(preview.url)
  }, [preview])

  const handleDownloadPreview = async () => {
    if (!preview || !transaction) return
    try {
      const url = await transactionsApi.attachments.downloadUrl(transaction.id, preview.attachmentId)
      const a = document.createElement('a')
      a.href = url
      a.download = preview.filename
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(url)
    } catch {
      toast.error(t('common.error'))
    }
  }

  const isEditing = !!transaction
  const hasPreview = isEditing && !!preview

  const handleClose = () => {
    setPendingInstallmentEdit(null)
    setPendingInstallmentDelete(false)
    onClose()
  }

  const handleSave = (
    data: TransactionEditPayload,
    recurringData?: { frequency: string; end_date?: string },
    installmentData?: InstallmentSeriesInput,
    pendingFiles?: File[],
    action?: SaveAction,
  ) => {
    if (
      transaction &&
      isManualInstallmentSeriesRow(transaction) &&
      hasNonStatusChange(data, transaction)
    ) {
      setPendingInstallmentEdit({ data, recurringData, installmentData, pendingFiles, action })
      return
    }
    onSave(data, recurringData, installmentData, pendingFiles, action)
  }

  const submitInstallmentEdit = (scope: TransactionApplyScope) => {
    if (!pendingInstallmentEdit) return
    const { data, recurringData, installmentData, pendingFiles, action } = pendingInstallmentEdit
    onSave({ ...data, apply_to: scope }, recurringData, installmentData, pendingFiles, action)
    setPendingInstallmentEdit(null)
  }

  const handleDelete = onDelete
    ? () => {
      if (transaction && isManualInstallmentSeriesRow(transaction)) {
        setPendingInstallmentDelete(true)
        return
      }
      onDelete('this')
    }
    : undefined

  const submitInstallmentDelete = (scope: TransactionApplyScope) => {
    if (!onDelete) return
    onDelete(scope)
    setPendingInstallmentDelete(false)
  }

  return (
    <>
      <Dialog open={open} onOpenChange={handleClose}>
        <DialogContent onCloseAutoFocus={(event) => {
          if (!returnFocusRef) return
          const target = returnFocusRef.current
          returnFocusRef.current = null
          if (!target?.isConnected) return
          event.preventDefault()
          target.focus({ preventScroll: true })
        }} className={cn(
          // Bound the dialog to the viewport (dvh accounts for mobile browser
          // chrome) and make it a flex column so the inner scroll region works
          // on small screens, not just at the sm: breakpoint (issue #286).
          'flex max-h-[calc(100dvh-1rem)] max-w-[calc(100%-1rem)] flex-col overflow-hidden p-4 transition-[max-width] duration-300 sm:max-h-[calc(100dvh-2rem)] sm:p-6',
          hasPreview ? 'sm:max-w-5xl' : 'sm:max-w-2xl'
        )}>
          <div className={isEditing
            ? 'flex flex-col min-h-0 flex-1 sm:flex-row sm:flex-none sm:gap-0 sm:h-[80vh]'
            : 'flex flex-col min-h-0 flex-1'}>
            {/* Left column: form */}
            <div className={isEditing
              ? cn('flex flex-col min-w-0 min-h-0 flex-1', hasPreview && 'overflow-hidden sm:pe-6')
              : 'flex flex-col min-h-0 flex-1'}>
              <DialogHeader className="mb-4 pe-8 text-start sm:pe-0">
                <DialogTitle>
                  {transaction ? t('common.edit') : t('transactions.addManual')}
                </DialogTitle>
              </DialogHeader>
              <TransactionForm
                key={transaction?.id ?? `new-${formResetKey}`}
                transaction={transaction}
                duplicateDraft={duplicateDraft}
                defaultAccountId={defaultAccountId}
                categories={categories}
                categoryGroups={categoryGroups}
                accounts={accounts}
                recurringMatch={recurringMatch}
                onSave={handleSave}
                onDelete={handleDelete}
                onUnlinkTransfer={onUnlinkTransfer}
                onIgnoreChanged={onIgnoreChanged}
                onCreateRule={onCreateRule}
                onMarkUnread={onMarkUnread}
                markUnreadDisabled={markUnreadDisabled}
                onCancel={handleClose}
                loading={loading}
                error={error}
                isSynced={isSynced}
                onPreviewChange={handlePreviewChange}
                activePreviewId={preview?.attachmentId ?? null}
                hasPreview={hasPreview}
                hasNext={hasNext}
              />
            </div>

            {/* Desktop: side panel */}
            <div
              className={cn(
                'hidden sm:flex shrink-0 border-s flex-col overflow-hidden transition-[width] duration-300 ease-in-out',
                hasPreview ? 'w-[420px]' : 'w-0 border-s-0'
              )}
            >
              {preview && (
                <>
                  <div className="flex-1 overflow-hidden">
                    {preview.contentType === 'application/pdf' ? (
                      <iframe
                        src={`${preview.url}#toolbar=0&navpanes=0`}
                        title={preview.filename}
                        className="w-full h-full border-0 bg-white"
                      />
                    ) : isImageType(preview.contentType) ? (
                      <div className="flex items-center justify-center h-full p-4 bg-muted/30">
                        <img
                          src={preview.url}
                          alt={preview.filename}
                          className="max-h-full max-w-full rounded object-contain"
                        />
                      </div>
                    ) : (
                      <p className="flex h-full items-center justify-center p-6 text-center text-sm text-muted-foreground">
                        {t('transactions.attachmentNoPreview')}
                      </p>
                    )}
                  </div>
                  <div className="flex items-center gap-2 px-4 py-3 border-t text-sm shrink-0">
                    <button
                      type="button"
                      className="p-1 rounded hover:bg-accent text-muted-foreground hover:text-foreground cursor-pointer"
                      onClick={() => handlePreviewChange(null)}
                      title={t('common.closePreview')}
                    >
                      <ChevronLeft size={16} />
                    </button>
                    <span className="flex-1 truncate font-medium">{preview.filename}</span>
                    <button
                      type="button"
                      className="p-1 rounded hover:bg-accent text-muted-foreground hover:text-foreground cursor-pointer"
                      onClick={handleDownloadPreview}
                      title={t('common.download')}
                    >
                      <Download size={14} />
                    </button>
                  </div>
                </>
              )}
            </div>
          </div>

          {/* Mobile: full-screen overlay */}
          {hasPreview && (
            <div className="sm:hidden fixed inset-0 z-[100] bg-background flex flex-col animate-in slide-in-from-right rtl:slide-in-from-left duration-200">
              <div className="flex-1 overflow-hidden">
                {preview.contentType === 'application/pdf' ? (
                  <iframe
                    src={`${preview.url}#toolbar=0&navpanes=0`}
                    title={preview.filename}
                    className="w-full h-full border-0 bg-white"
                  />
                ) : isImageType(preview.contentType) ? (
                  <div className="flex items-center justify-center h-full p-4 bg-muted/30">
                    <img
                      src={preview.url}
                      alt={preview.filename}
                      className="max-h-full max-w-full rounded object-contain"
                    />
                  </div>
                ) : (
                  <p className="flex h-full items-center justify-center p-6 text-center text-sm text-muted-foreground">
                    {t('transactions.attachmentNoPreview')}
                  </p>
                )}
              </div>
              <div className="flex items-center gap-2 px-4 py-3 border-t text-sm shrink-0">
                <button
                  type="button"
                  className="p-1 rounded hover:bg-accent text-muted-foreground hover:text-foreground cursor-pointer"
                  onClick={() => handlePreviewChange(null)}
                  title={t('common.closePreview')}
                >
                  <ChevronLeft size={18} />
                </button>
                <span className="flex-1 truncate font-medium">{preview.filename}</span>
                <button
                  type="button"
                  className="p-1 rounded hover:bg-accent text-muted-foreground hover:text-foreground cursor-pointer"
                  onClick={handleDownloadPreview}
                  title={t('common.download')}
                >
                  <Download size={16} />
                </button>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>

      <Dialog
        open={!!pendingInstallmentEdit}
        onOpenChange={(scopeOpen) => {
          if (!scopeOpen) setPendingInstallmentEdit(null)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('transactions.installmentScopeTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            {t('transactions.installmentScopeEditDesc')}
          </p>
          <DialogFooter className="flex-col sm:flex-row sm:justify-end gap-2">
            <Button
              autoFocus
              onClick={() => submitInstallmentEdit('this')}
              disabled={loading}
              className="justify-center"
            >
              {loading ? t('common.loading') : t('transactions.installmentScopeThis')}
            </Button>
            <Button
              variant="outline"
              onClick={() => submitInstallmentEdit('future')}
              disabled={loading}
              className="justify-center"
            >
              {t('transactions.installmentScopeFuture')}
            </Button>
            <Button
              variant="outline"
              onClick={() => submitInstallmentEdit('all')}
              disabled={loading}
              className="justify-center"
            >
              {t('transactions.installmentScopeAll')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={pendingInstallmentDelete}
        onOpenChange={(scopeOpen) => {
          if (!scopeOpen) setPendingInstallmentDelete(false)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('transactions.installmentScopeTitle')}</DialogTitle>
            <DialogDescription>
              {t('transactions.installmentScopeDeleteDesc')}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="flex-col sm:flex-row sm:justify-end gap-2">
            <Button
              autoFocus
              onClick={() => submitInstallmentDelete('this')}
              disabled={loading}
              className="justify-center"
            >
              {loading ? t('common.loading') : t('transactions.installmentScopeThis')}
            </Button>
            <Button
              variant="outline"
              onClick={() => submitInstallmentDelete('future')}
              disabled={loading}
              className="justify-center"
            >
              {t('transactions.installmentScopeFuture')}
            </Button>
            <Button
              variant="outline"
              onClick={() => submitInstallmentDelete('all')}
              disabled={loading}
              className="justify-center"
            >
              {t('transactions.installmentScopeAll')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}

/**
 * Width a scroll region's vertical scrollbar takes from its content: 0 where
 * scrollbars overlay the content (phones, macOS with a trackpad) or when
 * nothing overflows. The observer fires when a classic bar appears or goes,
 * since that changes the content box.
 */
function useScrollbarWidth() {
  const ref = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(0)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const measure = () => setWidth(Math.max(0, el.offsetWidth - el.clientWidth))
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(el)
    return () => observer.disconnect()
  }, [])
  return [ref, width] as const
}

/**
 * Icon-only footer action. The label names the action for screen readers and
 * shows on hover; it already changes with the state ("Mark as unpaid"), so the
 * button carries no aria-pressed, which would read as "Mark as unpaid, pressed".
 */
function FooterIconAction({
  label,
  hint,
  active,
  onClick,
  disabled,
  className,
  children,
}: {
  label: string
  hint?: string
  active: boolean
  onClick: () => void
  disabled?: boolean
  className?: string
  children: React.ReactNode
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={label}
          onClick={onClick}
          disabled={disabled}
          className={cn(
            'size-9 text-muted-foreground hover:text-foreground [&_svg]:size-[18px]',
            active && 'bg-muted text-foreground',
            className,
          )}
        >
          {children}
        </Button>
      </TooltipTrigger>
      <TooltipContent>
        <span className="font-medium">{label}</span>
        {hint && <span className="block opacity-80">{hint}</span>}
      </TooltipContent>
    </Tooltip>
  )
}

function TransactionForm({
  transaction,
  duplicateDraft,
  defaultAccountId,
  categories,
  categoryGroups,
  accounts,
  recurringMatch,
  onSave,
  onDelete,
  onUnlinkTransfer,
  onIgnoreChanged,
  onCreateRule: onCreateRuleProp,
  onMarkUnread,
  markUnreadDisabled,
  onCancel,
  loading,
  error,
  isSynced,
  onPreviewChange,
  activePreviewId,
  hasPreview,
  hasNext,
}: {
  transaction: Transaction | null
  duplicateDraft: TransactionEditPayload | null
  defaultAccountId?: string
  categories: Category[]
  categoryGroups: CategoryGroup[]
  accounts: TransactionAccount[]
  recurringMatch?: RecurringTransaction
  onSave: (data: TransactionEditPayload, recurringData?: { frequency: string; end_date?: string }, installmentData?: InstallmentSeriesInput, pendingFiles?: File[], action?: SaveAction) => void
  onDelete?: () => void
  onUnlinkTransfer?: (pairId: string) => void
  onIgnoreChanged?: () => void
  onCreateRule?: (tx: Transaction) => void
  onMarkUnread?: () => void
  markUnreadDisabled?: boolean
  onCancel: () => void
  loading: boolean
  error: string | null
  isSynced: boolean
  onPreviewChange: (preview: AttachmentPreview | null) => void
  activePreviewId: string | null
  hasPreview: boolean
  hasNext: boolean
}) {
  const { t } = useTranslation()
  const id = useId()
  const [scrollRef, scrollbarWidth] = useScrollbarWidth()
  const queryClient = useQueryClient()
  const { user } = useAuth()
  const { privacyMode, MASK } = usePrivacyMode()
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const dateLocale = useDateLocale()
  const displayLocale = useDisplayLocale()
  const sortedAccounts = useMemo(() => sortAccountsByDisplayName(accounts), [accounts])
  const hasModule = useHasModule()
  // Off the workspace's module list the payee routes answer 404, so the
  // field is left out instead of offering a picker that cannot load or save.
  const showPayees = hasModule('payees')
  // Same for rules: with the module off the rule actions are not offered.
  const onCreateRule = hasModule('rules') ? onCreateRuleProp : undefined
  // And for recurring: with the module off its routes answer 404, so the
  // form neither offers "Make recurring" nor sends a recurring entry.
  const recurringOn = hasModule('recurring')
  const { data: supportedCurrencies } = useQuery({
    queryKey: ['currencies'],
    queryFn: currenciesApi.list,
    staleTime: Infinity,
  })
  const { data: payeesList } = useQuery({
    queryKey: ['payees'],
    queryFn: payeesApi.list,
    enabled: showPayees,
  })
  const seed = transaction ?? duplicateDraft
  const canWrite = useContext(WorkspaceContext)?.canWrite ?? false
  // The payee form opened from here, and the record it just saved: the
  // refetched list takes a moment to carry a payee created or edited here.
  // The row the save replaced is kept too, to tell a refetched row apart from
  // the stale copy the save already superseded.
  const [payeeId, setPayeeId] = useState(seed?.payee_id ?? '')
  const [payeeFormOpen, setPayeeFormOpen] = useState(false)
  const [payeeFormTarget, setPayeeFormTarget] = useState<Payee | null>(null)
  const [savedPayee, setSavedPayee] = useState<{ payee: Payee; replaced: Payee | null } | null>(null)
  // The saved record stands in for the list only while the list's row is the
  // copy the save replaced: an identical row is the stale one, so the
  // refetch has not landed. Once the list carries anything else it is the
  // server's answer — our own save, or another member's later change (a
  // phone, say) — and substituting the saved copy forever would show their
  // change as never made and write the old value back on the next edit. A
  // payee the list does not carry yet stays appended, so a create whose
  // refetch has not landed never flickers the selection to "no payee".
  const selectablePayees = useMemo(() => {
    const list = payeesList ?? []
    if (!savedPayee) return list
    const { payee, replaced } = savedPayee
    const row = list.find((p) => p.id === payee.id)
    if (!row) return [...list, payee]
    return replaced && samePayee(row, replaced)
      ? list.map((p) => (p.id === payee.id ? payee : p))
      : list
  }, [payeesList, savedPayee])
  const selectedPayee = selectablePayees.find((p) => p.id === payeeId) ?? null
  const { data: linkedCards = [] } = useQuery({
    queryKey: ['accounts', transaction?.account_id, 'linked-cards'],
    queryFn: () => accountsApi.linkedCards(transaction?.account_id ?? ''),
    enabled: !!transaction?.account_id && !!transaction.card_masked_number,
  })
  const linkedCardLabel = linkedCards.find(
    (card) => card.masked_number === transaction?.card_masked_number,
  )?.label
  const [description, setDescription] = useState(seed?.description ?? '')
  // Amount fields hold display-locale strings (comma decimals on dot_comma),
  // so seeds from stored numbers go through formatAmountInput — a raw
  // toString() would read back through parseAmountInput with the dot taken
  // for a thousands separator.
  const [amount, setAmount] = useState(
    seed?.amount != null ? formatAmountInput(seed.amount, displayLocale, 8) : ''
  )
  // A typed amount that doesn't read under the workspace format was rejected
  // with a bare "Error" toast (issue #1072). Point at the field instead.
  const parsedAmount = parseAmountInput(amount, displayLocale)
  const amountInvalid = !isSynced && amount !== '' && parsedAmount == null
  const [date, setDate] = useState(seed?.date ?? localDateString())
  const [type, setType] = useState<'debit' | 'credit'>(seed?.type ?? 'debit')
  const [status, setStatus] = useState<'posted' | 'pending'>(seed?.status ?? 'posted')
  // Opened from an account page, start in that account's currency.
  const [currency, setCurrency] = useState(
    seed?.currency
    ?? (defaultAccountId ? accounts.find(a => a.id === defaultAccountId)?.currency : undefined)
    ?? userCurrency
  )
  const [categoryId, setCategoryId] = useState(seed?.category_id ?? '')
  const [accountId, setAccountId] = useState(seed?.account_id ?? defaultAccountId ?? '')
  const [notes, setNotes] = useState(seed?.notes ?? '')
  // Manual CC bucketing override (issue #92). Empty = auto. Visible only
  // when the selected account is a credit card.
  const [effectiveBillDate, setEffectiveBillDate] = useState(seed?.effective_bill_date ?? '')
  const [reportingDateOverride, setReportingDateOverride] = useState(
    seed?.reporting_date_override ?? '',
  )
  const [convertedAmount, setConvertedAmount] = useState(
    seed?.amount_primary != null ? formatAmountInput(seed.amount_primary, displayLocale, 8) : ''
  )
  const [fxRate, setFxRate] = useState(
    seed?.fx_rate_used != null ? formatAmountInput(seed.fx_rate_used, displayLocale, 8) : ''
  )
  const [hadInitialFx] = useState(
    !!transaction && (seed?.amount_primary != null || seed?.fx_rate_used != null)
  )
  // Whether the user edited the conversion fields themselves. The fields are
  // also filled from the row, and following the amount and the rate, so
  // sending them back as they stand would freeze a derived figure as typed:
  // a date move left the conversion on the old day's rate (#481), and an
  // untouched echo rewrote the owner's stamp (#440). Only an edit counts.
  const [conversionEdited, setConversionEdited] = useState(false)
  // The amount and currency the dialog opened with. Changing either makes the
  // shown conversion a new figure (the amount at the shown rate), so the save
  // sends it: what is saved is what the dialog showed (#482).
  const [initialMoney] = useState(() => ({ amount, currency, date }))
  const [isRecurring, setIsRecurring] = useState(false)
  const [frequency, setFrequency] = useState<RecurringTransaction['frequency']>('monthly')
  const [endDate, setEndDate] = useState('')
  // Manual installment series: when checked, the save handler
  // builds an InstallmentSeriesInput payload that repeats the transaction
  // as N parcels. Only count and frequency are asked for: each parcel uses
  // the transaction's own amount and status.
  const [isInstallment, setIsInstallment] = useState(false)
  const [installmentCount, setInstallmentCount] = useState('2')
  const [installmentFrequency, setInstallmentFrequency] = useState<NonNullable<InstallmentSeriesInput['frequency']>>('monthly')
  const [postAllInstallments, setPostAllInstallments] = useState(false)
  // Optional split-with-group payload. `null` = leave splits as-is on
  // update, or no splits on create. The dedicated section component
  // owns its own UI state and surfaces a normalized payload here.
  // Seeded from the transaction's existing splits so the edit dialog
  // round-trips them rather than appearing empty.
  const [splitsValid, setSplitsValid] = useState(true)
  // A payback recorded from an incoming transaction (see TransactionSplitsSection).
  // Undefined until the section reports one, so a section that never showed
  // leaves the transaction's payback alone.
  const [settle, setSettle] = useState<TransactionSettleInput | null | undefined>(undefined)
  const singleGroupPayback = new Set((transaction?.settled_by ?? []).map((s) => s.group_id)).size <= 1
  const [splits, setSplits] = useState<TransactionSplitsInput | null>(() => {
    const existing = (seed as Transaction | null | undefined)?.splits
    if (!existing || existing.length === 0) return null
    return {
      share_type: (existing[0].share_type as TransactionSplitsInput['share_type']) ?? 'equal',
      splits: existing.map((s) => ({
        group_member_id: s.group_member_id,
        share_amount: s.share_amount,
        share_pct: s.share_pct,
      })),
    }
  })
  // Captured once at mount so we know whether to send an explicit clear
  // payload when the user toggles split off on a previously-split tx.
  const [hadInitialSplits] = useState<boolean>(() => {
    const existing = (seed as Transaction | null | undefined)?.splits
    return !!(existing && existing.length > 0)
  })
  // Split across several categories (#425). `null` = one category (or none).
  // Seeded from the transaction's lines, so editing round-trips them and
  // duplicating a split row copies its parts.
  const [lineRows, setLineRows] = useState<CategoryLineRow[] | null>(() => {
    const source = seed as Transaction | null | undefined
    if (!source?.has_category_lines || !source.category_lines?.length) return null
    return rowsFromLines(source.category_lines, (v) => formatAmountInput(v, displayLocale))
  })
  const [lineShareType, setLineShareType] = useState<CategoryLineShareType>(
    () => (seed as Transaction | null | undefined)?.category_lines?.[0]?.share_type ?? 'exact',
  )
  // Editing a row that was split: undoing it must be sent explicitly.
  const [hadInitialLines] = useState<boolean>(
    () => !!transaction?.has_category_lines && !!transaction.category_lines?.length,
  )
  const splitByCategory = lineRows !== null
  // The parts as the dialog opened, to tell an edited split from a resend.
  const initialLinesJson = useRef<string | null>(
    lineRows ? JSON.stringify(buildLinesPayload(lineRows, lineShareType, displayLocale)) : null,
  )
  const isCreating = !transaction
  const selectedAccount = accounts.find(a => a.id === accountId)
  const collections = useContext(CollectionFilterContext)?.collections
  const accountCollections = transaction && accountId
    ? collections?.filter((collection) => collection.account_ids.includes(accountId)) ?? []
    : []
  const sourceAccountId = isSynced ? transaction?.account_id : null
  // The account list excludes closed accounts, but their transactions retain the link.
  const { data: historicalAccount, isFetching: fetchingSourceAccount } = useQuery({
    queryKey: ['accounts', sourceAccountId],
    queryFn: () => accountsApi.get(sourceAccountId ?? ''),
    enabled: !!sourceAccountId && !selectedAccount,
  })
  const sourceAccount = selectedAccount ?? historicalAccount
  const isCreditCardSelected = selectedAccount?.type === 'credit_card'
  const showReportingDateOverride =
    isSynced && selectedAccount != null && !isCreditCardSelected
  const showConversion = currency !== userCurrency && !isSynced
  // A row whose conversion came from a rate follows its date and amount: the
  // server works it out again, so the dialog never sends it back, and after
  // a new date or currency the old day's rate is not shown as if it held
  // (#483). Editing the fields makes the figure the user's own.
  const followsRate = !!transaction && !transaction.fx_typed && !conversionEdited
  const conversionStale =
    followsRate && (date !== initialMoney.date || currency !== initialMoney.currency)
  // Privacy mode hides monetary values across the app, but the edit modal
  // surfaced the raw amount anyway (issue #323). Only existing transactions
  // carry a value worth hiding — when creating, the user must see what they
  // type. A reveal toggle keeps the field editable when needed.
  const [revealAmounts, setRevealAmounts] = useState(false)
  const canHideAmounts = privacyMode && !isCreating
  const hideAmounts = canHideAmounts && !revealAmounts
  const [pendingFiles, setPendingFiles] = useState<File[]>([])
  const [pendingDragOver, setPendingDragOver] = useState(false)
  const pendingFileInputRef = useRef<HTMLInputElement>(null)
  const pendingActionRef = useRef<SaveAction>('save')

  // Document reading (when an admin turned it on): a receipt or a PDF added while
  // creating fills in the fields that are still empty. What the person typed
  // is never replaced, and the temporary read is deleted once applied; the
  // file itself is attached on save like any other.
  const { enabled: documentAiEnabled, status: documentAiStatus } = useDocumentAiStatus()
  const [readingFile, setReadingFile] = useState(false)
  const formNow = useRef({ description, amount, date, categoryId })
  formNow.current = { description, amount, date, categoryId }
  const readCancelled = useRef(false)
  useEffect(() => {
    // Re-armed on every mount: StrictMode mounts twice, and a flag left set by
    // the first cleanup would stop every read before it starts.
    readCancelled.current = false
    return () => { readCancelled.current = true }
  }, [])
  const canReadFile = (file: File) =>
    documentAiEnabled && isCreating && !!documentAiStatus?.configured && isDocumentFile(file.name)
    && !(isImageFile(file.name) && documentAiStatus?.vision === 'no')

  const applyReadFile = (extraction: DocumentExtraction) => {
    const receipt = extraction.receipt
    if (!receipt) return
    const now = formNow.current
    const filled: string[] = []
    if (!now.description.trim() && receipt.merchant) {
      setDescription(receipt.merchant)
      filled.push(t('transactions.description'))
    }
    if (!now.amount && receipt.total) {
      // Money as printed on a receipt: always two decimals (35.70, not 35.7).
      setAmount(formatAmountInput(Number(receipt.total), displayLocale, 2, 2))
      setType(receipt.kind === 'refund' ? 'credit' : 'debit')
      if (receipt.currency) setCurrency(receipt.currency)
      filled.push(t('transactions.amount'))
    }
    // Today is the form's default, not a choice; another date someone picked is.
    if (receipt.date && now.date === localDateString() && receipt.date !== now.date) {
      setDate(receipt.date)
      filled.push(t('transactions.date'))
    }
    if (!now.categoryId && extraction.suggested_category_id) {
      setCategoryId(extraction.suggested_category_id)
      filled.push(t('transactions.category'))
    }
    if (filled.length) toast.success(t('documentAi.fill.filled', { fields: filled.join(', ') }))
    else toast.info(t('documentAi.fill.nothingNew'))
  }

  const readFile = async (file: File) => {
    if (readingFile) return
    setReadingFile(true)
    try {
      let extraction = await documentAi.upload(file, 'receipt')
      for (let i = 0; i < 150 && (extraction.status === 'pending' || extraction.status === 'processing'); i++) {
        await new Promise(resolve => setTimeout(resolve, 2000))
        if (readCancelled.current) break
        extraction = await documentAi.get(extraction.id)
      }
      if (!readCancelled.current) {
        if (extraction.status === 'done') applyReadFile(extraction)
        else if (extraction.status === 'failed') toast.error(documentErrorMessage(t, extraction.error_code, extraction.error))
      }
      // The file is attached on save; the read was only for the fields.
      documentAi.remove(extraction.id).catch(() => { })
    } catch (error) {
      if (!readCancelled.current) toast.error(errorFromResponse(t, error))
    } finally {
      if (!readCancelled.current) setReadingFile(false)
    }
  }

  // A form still empty means the person started from the file: read it right
  // away. Otherwise the button on the file does it, so attaching a proof never
  // spends a paid model's tokens unasked.
  const addPendingFilesAndRead = (files: FileList | File[]) => {
    const list = Array.from(files)
    addPendingFiles(list)
    const first = list.find(canReadFile)
    if (first && !formNow.current.description.trim() && !formNow.current.amount) void readFile(first)
  }
  const formRef = useRef<HTMLFormElement>(null)
  const descriptionRef = useRef<HTMLTextAreaElement>(null)

  // Bank-synced descriptions can be long; auto-grow the textarea so the full
  // text is always visible (issue #256).
  useEffect(() => {
    const el = descriptionRef.current
    if (!el) return
    el.style.height = 'auto'
    // border-box: add the border so scrollHeight content isn't clipped
    const border = el.offsetHeight - el.clientHeight
    el.style.height = `${el.scrollHeight + border}px`
  }, [description, isSynced])
  const [isIgnored, setIsIgnored] = useState(seed?.is_ignored ?? false)
  const linesValid = !lineRows || checkLines(
    lineRows, lineShareType, parseAmountInput(amount, displayLocale) ?? 0, displayLocale,
  ).valid
  // The backend refuses these anyway; hiding the action keeps the user from
  // building a split that cannot be saved. A split among people and a split
  // across categories are exclusive.
  const canSplitByCategory =
    !splits &&
    !isIgnored &&
    !transaction?.transfer_pair_id &&
    !['settlement', 'opening_balance'].includes(seed?.source ?? '') &&
    !seed?.external_id?.startsWith('bill_charge:')
  const startCategorySplit = () => {
    // The chosen category becomes the first part. Shares start empty, so the
    // editor shows the whole amount as left to allocate. A recurring entry or
    // an installment series carries the same parts to every occurrence.
    const first = emptyRow()
    first.categoryId = categoryId
    setLineShareType('exact')
    setLineRows([first, emptyRow()])
    setCategoryId('')
  }
  const undoCategorySplit = () => {
    // Same rule as the backend: the largest part's category stays.
    let best: CategoryLineRow | null = null
    for (const row of lineRows ?? []) {
      if (!row.categoryId) continue
      const value = lineShareType === 'exact'
        ? rowCents(row.amount, displayLocale) ?? 0
        : Number(row.percent.replace(',', '.')) || 0
      const bestValue = !best ? -1 : lineShareType === 'exact'
        ? rowCents(best.amount, displayLocale) ?? 0
        : Number(best.percent.replace(',', '.')) || 0
      if (value > bestValue) best = row
    }
    setCategoryId(best?.categoryId ?? '')
    setLineRows(null)
  }
  const [excludeFromReports, setExcludeFromReports] = useState(
    seed?.exclude_from_pnl ?? false,
  )
  // Follows the row until the person clicks it, and is sent only then: a rule
  // saved from this dialog, or a refetch, may change the flag while it is open.
  const [hideFromDashboardEdit, setHideFromDashboardEdit] = useState<boolean | null>(null)
  const hideFromDashboard = hideFromDashboardEdit ?? seed?.hide_from_dashboard ?? false
  const [togglingIgnore, setTogglingIgnore] = useState(false)
  const [isFlagged, setIsFlagged] = useState(seed?.is_flagged ?? false)
  const [togglingFlag, setTogglingFlag] = useState(false)
  const [isPaid, setIsPaid] = useState(seed?.is_paid ?? false)
  const [togglingPaid, setTogglingPaid] = useState(false)
  const [flagDueDate, setFlagDueDate] = useState(seed?.flag_due_date ?? '')
  const [flagNote, setFlagNote] = useState(seed?.flag_note ?? '')
  const [savedFlagNote, setSavedFlagNote] = useState(seed?.flag_note ?? '')
  const flagReminderRef = useRef<HTMLDivElement>(null)
  // Flag and reminder saves can overlap (a note saved on blur as Unflag is
  // clicked); only the latest one's answer is applied.
  const flagRequestRef = useRef(0)
  const [recurringLinked, setRecurringLinked] = useState(seed?.recurring_transaction_id != null)
  const [unlinkingRecurring, setUnlinkingRecurring] = useState(false)
  const [addToRuleOpen, setAddToRuleOpen] = useState(false)
  const [extendRuleTarget, setExtendRuleTarget] = useState<Rule | null>(null)
  // Unlinking re-reports the other leg, so the pair link is removed only
  // after an explicit confirmation (issue #1160).
  const [unlinkConfirmOpen, setUnlinkConfirmOpen] = useState(false)

  const { data: rulesList, isLoading: rulesLoading } = useQuery({
    queryKey: ['rules'],
    queryFn: rulesApi.list,
    enabled: !!transaction && !!onCreateRule,
  })
  // Hidden categories can still be the target of an existing rule; the picker's
  // grouping and the rule editor's "current category" lookup both need them.
  const { data: allCategoriesList } = useQuery({
    queryKey: ['categories', 'management'],
    queryFn: categoriesApi.listIncludingHidden,
    enabled: !!transaction && !!onCreateRule,
  })
  const { data: allCategoryGroupsList } = useQuery({
    queryKey: ['categoryGroups', 'management'],
    queryFn: categoryGroupsApi.listIncludingHidden,
    enabled: !!transaction && !!onCreateRule,
  })
  const displayCategories = allCategoriesList ?? categories
  const displayCategoryGroups = allCategoryGroupsList ?? categoryGroups

  // Counterpart leg of a transfer. Fetched lazily so only transfer dialogs
  // pay for it — the list response carries just the shared pair id.
  const { data: transferPair } = useQuery({
    queryKey: ['transactions', transaction?.id, 'transfer-pair'],
    queryFn: () => transactionsApi.transferPair(transaction!.id),
    enabled: !!transaction?.id && !!transaction?.transfer_pair_id,
  })
  const extendableRules = useMemo(
    () => (rulesList ?? []).filter(canExtendRuleFromTransaction),
    [rulesList],
  )

  // Picking an existing rule opens the same rich editor used for creating a
  // rule (RuleDialog), pre-filled with that rule's data plus the extra
  // "description contains" condition — instead of a separate, cut-down form.
  const extendRuleDialogProps = useMemo(() => {
    if (!extendRuleTarget || !transaction) return null
    const { conditions, conditionsOp } = buildExtendedRuleConditions(extendRuleTarget, transaction.description)
    return {
      rule: { ...extendRuleTarget, conditions_op: conditionsOp },
      // The user is extending this rule specifically so it covers the
      // transaction they're editing right now, so default to applying the
      // rule's category to matching existing transactions (including this
      // one) instead of leaving it stuck on its old category.
      initialData: {
        conditions,
        applyToExisting: true,
        overwriteExistingCategories: true,
      } as RuleDialogInitialData,
    }
  }, [extendRuleTarget, transaction])

  function handlePickRuleToExtend(rule: Rule) {
    if (transaction && buildExtendedRuleConditions(rule, transaction.description).isDuplicate) {
      toast.info(t('transactions.duplicateRuleCondition'))
    }
    setExtendRuleTarget(rule)
    setAddToRuleOpen(false)
  }

  const updateRuleMutation = useMutation({
    mutationFn: (data: Partial<Rule>) => rulesApi.update(extendRuleTarget!.id, data),
    onSuccess: (updatedRule) => {
      const targetCategoryId = getRuleCategoryId(updatedRule)
      // Rules never overwrite a split, so the form keeps its parts too.
      if (targetCategoryId && !splitByCategory) setCategoryId(targetCategoryId)
      queryClient.invalidateQueries({ queryKey: ['rules'] })
      const applied = updatedRule.applied_count ?? 0
      if (applied > 0) {
        invalidateFinancialQueries(queryClient)
      }
      setExtendRuleTarget(null)
      toast.success(
        applied > 0
          ? t('rules.updatedAndApplied', { count: applied })
          : t('transactions.addedToExistingRule'),
      )
    },
    onError: () => {
      toast.error(t('common.error'))
    },
  })

  const handleToggleIgnore = async () => {
    if (!seed?.id || togglingIgnore) return
    setTogglingIgnore(true)
    try {
      const updated = await transactionsApi.toggleIgnore(seed.id)
      setIsIgnored(updated.is_ignored)
      toast.success(updated.is_ignored
        ? t('transactions.ignoreSuccess')
        : t('transactions.unignoreSuccess'))
      onIgnoreChanged?.()
    } catch {
      toast.error(t('common.error'))
    } finally {
      setTogglingIgnore(false)
    }
  }

  // Like ignore, a flag acts at once and touches no other field, so it never
  // saves a half-edited form along with it.
  const handleToggleFlag = async () => {
    if (!seed?.id || togglingFlag) return
    setTogglingFlag(true)
    try {
      const request = ++flagRequestRef.current
      const updated = await transactionsApi.update(seed.id, { is_flagged: !isFlagged })
      if (request !== flagRequestRef.current) return
      applyFlagResponse(updated)
      // Bring the reminder fields into view: the footer is far from them.
      if (updated.is_flagged) {
        requestAnimationFrame(() => flagReminderRef.current?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' }))
      }
      toast.success(updated.is_flagged
        ? t('transactions.flagSuccess')
        : t('transactions.unflagSuccess'))
      // Not every opener passes onIgnoreChanged (Dashboard, Account Detail),
      // so refresh the lists the row comes from here; the flag moves no money.
      queryClient.invalidateQueries({ queryKey: ['transactions'] })
      queryClient.invalidateQueries({ queryKey: ['drill-down'] })
      onIgnoreChanged?.()
    } catch {
      toast.error(t('common.error'))
    } finally {
      setTogglingFlag(false)
    }
  }

  // Paid or not is the user's mark and never waits for the form to be saved,
  // so it goes out on its own like the flag (issue #15).
  const handleTogglePaid = async () => {
    if (!seed?.id || togglingPaid) return
    setTogglingPaid(true)
    try {
      const updated = await transactionsApi.update(seed.id, { is_paid: !isPaid })
      setIsPaid(updated.is_paid ?? false)
      toast.success(updated.is_paid
        ? t('transactions.paidSuccess')
        : t('transactions.unpaidSuccess'))
      queryClient.invalidateQueries({ queryKey: ['transactions'] })
      queryClient.invalidateQueries({ queryKey: ['drill-down'] })
    } catch {
      toast.error(t('common.error'))
    } finally {
      setTogglingPaid(false)
    }
  }

  function applyFlagResponse(updated: Transaction) {
    setIsFlagged(updated.is_flagged ?? false)
    setFlagDueDate(updated.flag_due_date ?? '')
    setFlagNote(updated.flag_note ?? '')
    setSavedFlagNote(updated.flag_note ?? '')
  }

  // The reminder saves on its own, like the flag, so it never carries a
  // half-edited form along with it.
  const saveFlagReminder = async (patch: { flag_due_date?: string | null; flag_note?: string | null }) => {
    if (!seed?.id) return
    try {
      const request = ++flagRequestRef.current
      const updated = await transactionsApi.update(seed.id, patch)
      if (request === flagRequestRef.current) applyFlagResponse(updated)
      queryClient.invalidateQueries({ queryKey: ['transactions'] })
      queryClient.invalidateQueries({ queryKey: ['drill-down'] })
    } catch {
      toast.error(t('common.error'))
    }
  }

  const handleUnlinkRecurring = async () => {
    if (!seed?.id || unlinkingRecurring) return
    setUnlinkingRecurring(true)
    try {
      await transactionsApi.unlinkRecurring(seed.id)
      setRecurringLinked(false)
      toast.success(t('transactions.recurringUnlinkSuccess'))
      onIgnoreChanged?.()
    } catch {
      toast.error(t('common.error'))
    } finally {
      setUnlinkingRecurring(false)
    }
  }

  const triggerSubmit = (action: SaveAction) => {
    pendingActionRef.current = action
    try {
      // The submit handler runs synchronously inside requestSubmit() and reads
      // the action first. If validation blocks the submit, the handler never
      // runs, so reset here or a later plain Save would reuse this action.
      formRef.current?.requestSubmit()
    } finally {
      pendingActionRef.current = 'save'
    }
  }
  const showSaveVariants = isCreating && !isSynced

  const { data: attachmentSettings } = useQuery({
    queryKey: ['settings', 'attachments'],
    queryFn: () => settingsApi.attachments(),
    staleTime: 5 * 60 * 1000,
    enabled: isCreating,
  })
  const allowedExtensions = useMemo(() => attachmentSettings?.allowed_extensions ?? ['jpg', 'jpeg', 'png', 'webp', 'gif', 'heic', 'pdf', 'xml', 'csv'], [attachmentSettings?.allowed_extensions])
  const maxFileSize = (attachmentSettings?.max_file_size_mb ?? 10) * 1024 * 1024
  const maxAttachments = attachmentSettings?.max_attachments_per_transaction ?? 10

  const addPendingFiles = useCallback((files: FileList | File[]) => {
    const fileArray = Array.from(files)
    setPendingFiles(prev => {
      let current = prev.length
      const next = [...prev]
      for (const file of fileArray) {
        if (current >= maxAttachments) {
          toast.error(t('transactions.attachmentMaxReached'))
          break
        }
        const ext = file.name.includes('.') ? file.name.split('.').pop()!.toLowerCase() : ''
        if (!allowedExtensions.includes(ext)) {
          toast.error(t('transactions.attachmentTypeNotAllowed', { types: allowedExtensions.join(', ') }))
          continue
        }
        if (file.size > maxFileSize) {
          toast.error(t('transactions.attachmentTooLarge'))
          continue
        }
        next.push(file)
        current++
      }
      return next
    })
  }, [maxAttachments, allowedExtensions, maxFileSize, t])

  const removePendingFile = (index: number) => {
    setPendingFiles(prev => prev.filter((_, i) => i !== index))
  }

  const handleConvertedAmountChange = (val: string) => {
    setConversionEdited(true)
    setConvertedAmount(val)
    const numVal = parseAmountInput(val, displayLocale)
    const numAmount = parseAmountInput(amount, displayLocale)
    // Zero is a valid converted amount; only the divisor must be non-zero.
    if (numVal != null && numAmount) {
      setFxRate(formatAmountInput(numVal / numAmount, displayLocale, 6))
    } else if (!val) {
      setFxRate('')
    }
  }

  const handleFxRateChange = (val: string) => {
    setConversionEdited(true)
    setFxRate(val)
    const numRate = parseAmountInput(val, displayLocale)
    const numAmount = parseAmountInput(amount, displayLocale)
    if (numRate != null && numAmount != null) {
      setConvertedAmount(formatAmountInput(numAmount * numRate, displayLocale))
    } else if (!val) {
      setConvertedAmount('')
    }
  }

  const handleAmountChange = (val: string) => {
    setAmount(val)
    const numAmount = parseAmountInput(val, displayLocale)
    const numRate = parseAmountInput(fxRate, displayLocale)
    if (numRate != null && numAmount != null) {
      setConvertedAmount(formatAmountInput(numAmount * numRate, displayLocale))
    }
  }

  const handleCurrencyChange = (val: string) => {
    setCurrency(val)
    if (val === userCurrency) {
      setConvertedAmount('')
      setFxRate('')
    }
  }

  return (
    <form
      ref={formRef}
      onSubmit={(e) => {
        e.preventDefault()
        const action = pendingActionRef.current
        pendingActionRef.current = 'save'
        // Enter in a text field submits even while Save is disabled.
        if (loading || !splitsValid || !linesValid) return
        // Amounts are typed under the display locale's separators (comma
        // decimals on dot_comma), so they must be read back the same way —
        // parseFloat would stop at the first comma and silently save the
        // wrong value. An unreadable amount already shows under the field
        // (`amountInvalid`), so it blocks the save without a toast.
        if (!isSynced && parsedAmount == null) return
        const fxFields: Partial<Transaction> = {}
        const parsedConverted = parseAmountInput(convertedAmount, displayLocale)
        const parsedFxRate = parseAmountInput(fxRate, displayLocale)
        // A conversion field left empty is optional, but a non-empty one
        // that doesn't parse must block the save like the amount does —
        // silently dropping it would persist a transaction missing the
        // conversion the user typed.
        if (
          showConversion &&
          ((convertedAmount && parsedConverted == null) || (fxRate && parsedFxRate == null))
        ) {
          toast.error(t('common.error'))
          return
        }
        // The fields carry the row's own conversion and follow the amount,
        // so sending them untouched is not a statement about the rate: a
        // date move must let the server derive it again (#481), and an echo
        // must not rewrite the owner's stamp (#440). A new amount or currency
        // on a typed conversion is a new figure, shown at the shown rate, so
        // it is sent (#482); a derived one is left to the server (#483). A
        // new row is different too: a duplicate opens seeded from the
        // previous payload, and the figures shown are the ones the user
        // chose to copy.
        const sendConversion =
          isCreating ||
          conversionEdited ||
          (!followsRate &&
            (parsedAmount !== parseAmountInput(initialMoney.amount, displayLocale) ||
              currency !== initialMoney.currency))
        if (showConversion && sendConversion && parsedConverted != null) {
          fxFields.amount_primary = parsedConverted
        }
        if (showConversion && sendConversion && parsedFxRate != null) {
          fxFields.fx_rate_used = parsedFxRate
        }
        if (showConversion && hadInitialFx && !convertedAmount && !fxRate) {
          fxFields.amount_primary = null
          fxFields.fx_rate_used = null
        }
        // Credit-card bill assignment and general period attribution are
        // distinct controls. Synchronized non-card rows can move between
        // report periods without changing their immutable bank date.
        const overridePayload: Partial<Transaction> = isCreditCardSelected
          ? { effective_bill_date: effectiveBillDate || null }
          : showReportingDateOverride
            ? { reporting_date_override: reportingDateOverride || null }
            : {}
        // Splits ride along on the same payload — the backend treats a
        // missing `splits` field as untouched and a present payload as
        // full replacement. To clear existing splits when the user
        // toggles off, send an explicit empty payload.
        const splitsPayload: { splits?: TransactionSplitsInput } = splits
          ? { splits }
          : hadInitialSplits
            ? { splits: { share_type: 'equal', splits: [] } }
            : {}
        // Category parts follow the same rule as `splits`: absent keeps them,
        // a list replaces them, an empty list undoes the split. While split,
        // the row has no category of its own.
        // Parts are sent only when they changed (or the amount did): an edit
        // to "this and future" installments would otherwise copy this row's
        // split over siblings that have their own.
        const builtLines = lineRows ? buildLinesPayload(lineRows, lineShareType, displayLocale) : null
        const linesEdited =
          !hadInitialLines ||
          JSON.stringify(builtLines) !== initialLinesJson.current ||
          (transaction != null && parsedAmount != null && Number(transaction.amount) !== parsedAmount)
        const categoryLinesPayload: Pick<TransactionEditPayload, 'category_lines' | 'category_id'> = builtLines
          ? linesEdited
            ? { category_lines: builtLines, category_id: null }
            : { category_id: null }
          : hadInitialLines
            ? { category_lines: { share_type: 'exact', lines: [] } }
            : {}
        // The payback goes with the save, like splits, and only when its group,
        // payers or their amounts changed, so what is already recorded is kept.
        // A new amount re-splits a payback that covered the whole transaction.
        const before = transaction?.settled_by ?? []
        // Per member, so two settlements from one payer read as their sum.
        const paybackKey = (groupId: string | undefined, parts: { member_id: string; amount: number | string }[]) => {
          const byMember = new Map<string, number>()
          for (const p of parts) byMember.set(p.member_id, (byMember.get(p.member_id) ?? 0) + Number(p.amount))
          return `${groupId}:${[...byMember].map(([id, a]) => `${id}=${a.toFixed(2)}`).sort().join()}`
        }
        const coveredWhole = Math.abs(before.reduce((sum, s) => sum + Number(s.amount), 0) - Number(transaction?.amount)) < 0.005
        const paybackPayload: Pick<TransactionEditPayload, 'payback'> = settle !== undefined && !splitByCategory
          && (paybackKey(before[0]?.group_id, before.map((s) => ({ member_id: s.from_member_id, amount: s.amount })))
            !== paybackKey(settle?.group_id, settle?.payers ?? [])
            || (!!settle && coveredWhole && parsedAmount != null && Number(transaction?.amount) !== parsedAmount))
          ? { payback: settle ? { group_id: settle.group_id, to_member_id: settle.to_member_id, payers: settle.payers } : { payers: [] } }
          : {}
        const pnlExclusionPayload = transaction
          ? {
            exclude_from_pnl: excludeFromReports,
            ...(hideFromDashboardEdit !== null ? { hide_from_dashboard: hideFromDashboardEdit } : {}),
          }
          : {}
        const txData = isSynced
          ? {
            ...(description !== transaction?.description ? { description } : {}),
            category_id: categoryId || null,
            payee_id: payeeId || null,
            notes: notes.trim() || null,
            is_ignored: isIgnored,
            ...pnlExclusionPayload,
            ...overridePayload,
            ...splitsPayload,
            ...paybackPayload,
            ...categoryLinesPayload,
          } as TransactionEditPayload
          : {
            description,
            amount: parsedAmount ?? undefined,
            date,
            type,
            currency,
            category_id: categoryId || null,
            payee_id: payeeId || null,
            account_id: accountId || undefined,
            notes: notes.trim() || null,
            is_ignored: isIgnored,
            ...pnlExclusionPayload,
            // Creation defaults to "posted" server-side; the user can
            // override to "pending" right in the form (date & status row).
            status,
            ...fxFields,
            ...overridePayload,
            ...splitsPayload,
            ...paybackPayload,
            ...categoryLinesPayload,
          } as TransactionEditPayload
        const recurringData = isCreating && isRecurring && recurringOn
          ? { frequency, end_date: endDate || undefined }
          : undefined
        const installmentData = isCreating && isInstallment && !isSynced && parsedAmount != null
          ? buildInstallmentSeriesInput({
            accountId,
            categoryId,
            payeeId,
            description,
            amount: parsedAmount,
            date,
            type,
            currency,
            notes,
            fxFields,
            splits,
            categoryLines: lineRows ? buildLinesPayload(lineRows, lineShareType, displayLocale) : null,
            installmentCount,
            installmentFrequency,
            status,
            installmentsStatus: postAllInstallments && !selectedAccount?.connection_id ? 'posted' : 'pending',
          })
          : undefined
        onSave(txData, recurringData, installmentData, isCreating && pendingFiles.length > 0 ? pendingFiles : undefined, action)
      }}
      className={cn(
        // Always a bounded flex column; the DialogContent caps the overall
        // height and this lets the body below scroll within it (issue #286).
        'flex flex-col flex-1 min-h-0',
        hasPreview && 'mt-4'
      )}
    >
      {/* The scroll region reaches into the dialog's 24px end padding and gives
          back whatever the scrollbar does not take, so the fields end on the
          footer's line with a classic bar and with an overlay one (0px). */}
      <div
        ref={scrollRef}
        data-testid="transaction-form-scroll"
        style={{ '--scrollbar-w': `${scrollbarWidth}px` } as React.CSSProperties}
        className="-me-4 min-h-0 flex-1 space-y-4 overflow-y-auto pb-2 pe-[max(0px,calc(1rem_-_var(--scrollbar-w)))] [scrollbar-width:thin] sm:-me-6 sm:pe-[max(0px,calc(1.5rem_-_var(--scrollbar-w)))]"
      >
        {error && (
          <div className="p-3 text-sm text-destructive bg-destructive/10 rounded-md">
            {error}
          </div>
        )}
        {isSynced && (
          <div className="flex items-center gap-2 p-3 text-sm bg-amber-50 border border-amber-200 rounded-md text-amber-700">
            {t('transactions.syncedInfo')}
          </div>
        )}
        {!!transaction?.transfer_pair_id && (
          <div className="p-3 text-sm bg-blue-50 dark:bg-blue-950 border border-blue-200 dark:border-blue-800 rounded-md text-blue-700 dark:text-blue-300 space-y-2">
            <div className="flex flex-col items-start justify-between gap-3 sm:flex-row">
              <div className="space-y-1 min-w-0 w-full sm:w-auto">
                <p>{t('transactions.transferInfo')}</p>
                {transferPair && (() => {
                  const pairAccount = accounts.find(a => a.id === transferPair.account_id)
                  const sign = transferPair.type === 'debit' ? '−' : '+'
                  return (
                    <p className="text-xs text-blue-600 dark:text-blue-300 truncate">
                      <span className="font-medium">{t('transactions.transferLinkedTo')}</span>{' '}
                      {pairAccount ? (
                        <Link
                          to={`/accounts/${pairAccount.id}`}
                          onClick={(e) => {
                            // A modified click opens a new tab; keep the dialog and its edits.
                            if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
                            onCancel()
                          }}
                          title={t('transactions.transferOpenAccount', { account: getAccountName(pairAccount) })}
                          className="underline underline-offset-2 hover:text-blue-800 dark:hover:text-blue-100"
                        >
                          {getAccountName(pairAccount)}
                        </Link>
                      ) : '—'}
                      {' · '}
                      {new Date(transferPair.date + 'T00:00:00').toLocaleDateString(dateLocale)}
                      {' · '}
                      <span dir="ltr">
                        {sign}
                        {formatCurrency(
                          Math.abs(Number(transferPair.amount)),
                          transferPair.currency ?? undefined,
                          displayLocale,
                        )}
                      </span>
                    </p>
                  )
                })()}
                <p className="text-xs text-blue-500 dark:text-blue-400">{t('transactions.transferTooltip')}</p>
              </div>
              {onUnlinkTransfer && transaction?.transfer_pair_id && (
                <>
                  <button
                    type="button"
                    disabled={loading}
                    onClick={() => setUnlinkConfirmOpen(true)}
                    className="shrink-0 inline-flex items-center gap-1.5 rounded-md border border-blue-200 dark:border-blue-800 bg-white/60 dark:bg-blue-900/40 px-2.5 py-1.5 text-xs font-medium text-blue-700 dark:text-blue-200 hover:bg-white dark:hover:bg-blue-900/70 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  >
                    <Unlink size={12} />
                    {t('transactions.unlinkTransfer')}
                  </button>
                  {/* Confirms the unlink: dropping the pair link re-reports the
                    other leg, which changes reported totals (issue #1160). */}
                  <Dialog open={unlinkConfirmOpen} onOpenChange={setUnlinkConfirmOpen}>
                    <DialogContent
                      className="sm:max-w-md"
                      aria-describedby="unlink-transfer-confirm unlink-transfer-report-warning"
                    >
                      <DialogHeader>
                        <DialogTitle>{t('transactions.unlinkTransfer')}</DialogTitle>
                        <DialogDescription id="unlink-transfer-confirm">
                          {t('transactions.unlinkTransferConfirm')}
                        </DialogDescription>
                      </DialogHeader>
                      <div
                        id="unlink-transfer-report-warning"
                        className="flex items-start gap-2 p-2 rounded-md bg-amber-50 dark:bg-amber-950/30 text-amber-700 dark:text-amber-400"
                      >
                        <AlertTriangle size={14} className="mt-0.5 shrink-0" />
                        <span className="text-xs">{t('transactions.unlinkTransferReportWarning')}</span>
                      </div>
                      <DialogFooter>
                        <Button type="button" variant="outline" onClick={() => setUnlinkConfirmOpen(false)}>
                          {t('common.cancel')}
                        </Button>
                        <Button
                          type="button"
                          variant="destructive"
                          onClick={() => {
                            setUnlinkConfirmOpen(false)
                            if (transaction?.transfer_pair_id) {
                              onUnlinkTransfer(transaction.transfer_pair_id)
                            }
                          }}
                        >
                          {t('transactions.unlinkTransfer')}
                        </Button>
                      </DialogFooter>
                    </DialogContent>
                  </Dialog>
                </>
              )}
            </div>
          </div>
        )}
        {recurringMatch && (
          <div className="flex items-center gap-2 p-3 text-sm bg-blue-50 dark:bg-blue-950 border border-blue-200 dark:border-blue-800 rounded-md">
            <span>{t('transactions.recurringInfo', {
              frequency: t(`recurring.${recurringMatch.frequency}`),
              next: new Date((recurringMatch.next_due_date ?? recurringMatch.next_occurrence) + 'T00:00:00').toLocaleDateString(dateLocale),
            })}</span>
          </div>
        )}
        {recurringLinked && !isCreating && (
          <div className="flex items-center justify-between gap-2 p-3 text-sm bg-muted/50 border border-border rounded-md">
            <span className="text-muted-foreground">{t('transactions.recurringLinkedInfo')}</span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="gap-1.5 shrink-0"
              onClick={handleUnlinkRecurring}
              disabled={unlinkingRecurring}
            >
              <Unlink size={14} />
              {t('transactions.recurringUnlinkAction')}
            </Button>
          </div>
        )}
        {(accountCollections.length > 0 || isSynced) && (
          <dl className="space-y-2">
            {accountCollections.length > 0 && (
              <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1">
                <dt className="text-xs text-muted-foreground">{t('collections.title')}</dt>
                <dd className="flex min-w-0 max-w-full flex-wrap gap-1.5">
                  {accountCollections.map((collection) => (
                    <Badge key={collection.id} variant="outline" className={originBadgeClass}>
                      <span aria-hidden="true" className="size-2.5 shrink-0 rounded-full" style={{ backgroundColor: collection.color }} />
                      <span className="min-w-0 wrap-anywhere">{collection.name}</span>
                    </Badge>
                  ))}
                </dd>
              </div>
            )}
            {isSynced && (
              <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1">
                <dt className="text-xs text-muted-foreground">{t('transactions.account')}</dt>
                <Badge asChild variant="outline" className={originBadgeClass}>
                  <dd>
                    {sourceAccount ? (
                      <>
                        <AccountIcon
                          account={{ type: sourceAccount.type ?? 'other', institution_logo_url: sourceAccount.institution_logo_url }}
                          size="xs"
                          className="size-4 rounded-md"
                        />
                        <span className="min-w-0 wrap-anywhere">
                          <span>{getAccountLabel(sourceAccount)}</span>
                          {sourceAccount.institution_name && sourceAccount.institution_name !== getAccountName(sourceAccount) && (
                            <>
                              <span aria-hidden="true" className="text-muted-foreground"> · </span>
                              <span className="text-muted-foreground">{sourceAccount.institution_name}</span>
                            </>
                          )}
                        </span>
                      </>
                    ) : (
                      <span className="ms-1 text-muted-foreground">
                        {t(fetchingSourceAccount ? 'common.loading' : 'accounts.notFound')}
                      </span>
                    )}
                  </dd>
                </Badge>
              </div>
            )}
          </dl>
        )}
        <div className="space-y-2">
          <Label htmlFor={`${id}-description`}>{t('transactions.description')}</Label>
          {isSynced ? (
            <textarea
              id={`${id}-description`}
              ref={descriptionRef}
              className="w-full border border-input rounded-md px-3 py-2 text-sm bg-card dark:bg-input/30 shadow-xs resize-none overflow-hidden outline-none transition-[color,box-shadow] focus-visible:border-ring focus-visible:ring-ring/30 focus-visible:ring-[2px]"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              // Descriptions are single-line; Enter saves like the Input does.
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  e.preventDefault()
                  formRef.current?.requestSubmit()
                }
              }}
              required
              rows={1}
            />
          ) : (
            <DescriptionInput
              id={`${id}-description`}
              value={description}
              onChange={setDescription}
              // Prefill what was last filed under this description, without
              // overwriting anything the user already chose (issue #1127).
              onPick={(suggestion) => {
                if (!categoryId && !splitByCategory && suggestion.category_id) setCategoryId(suggestion.category_id)
                if (!payeeId && suggestion.payee_id) setPayeeId(suggestion.payee_id)
              }}
              required
              className="bg-card"
            />
          )}
          {transaction?.original_description &&
            transaction.original_description !== description && (
              <div className="flex items-start justify-between gap-3 text-xs text-muted-foreground">
                <p>
                  {t('transactions.originalDescription')}: {transaction.original_description}
                </p>
                <button
                  type="button"
                  onClick={() => setDescription(transaction.original_description ?? '')}
                  className="shrink-0 underline underline-offset-2 hover:text-foreground transition-colors cursor-pointer"
                >
                  {t('transactions.restoreOriginalDescription')}
                </button>
              </div>
            )}
          {/* Rows that pre-date the original_description column have no
            provenance to show, so the raw payee stays the only hint at what
            the bank actually sent. */}
          {isSynced && transaction?.payee && transaction.payee !== transaction.description && (
            <p className="text-xs text-muted-foreground">{transaction.payee}</p>
          )}
          {/* The bank's own category label, untranslated. Rules match this exact
            text, so the row shows it where the user edits the transaction. */}
          {transaction?.provider_category && (
            <p className="text-xs text-muted-foreground">
              {t('transactions.providerCategory')}: {transaction.provider_category}
            </p>
          )}
        </div>
        <div className="grid grid-cols-2 gap-3 sm:gap-4">
          <div className="space-y-2">
            <div className="flex items-center justify-between min-h-5">
              <Label htmlFor={`${id}-amount`}>{t('transactions.amount')}</Label>
              {canHideAmounts && (
                <button
                  type="button"
                  onClick={() => setRevealAmounts((v) => !v)}
                  className="text-muted-foreground hover:text-foreground transition-colors cursor-pointer"
                  title={revealAmounts ? t('privacy.hide') : t('privacy.show')}
                  aria-label={revealAmounts ? t('privacy.hide') : t('privacy.show')}
                >
                  {revealAmounts ? <EyeClosed size={14} /> : <Eye size={14} />}
                </button>
              )}
            </div>
            {hideAmounts ? (
              <Input
                id={`${id}-amount`}
                type="text"
                value={MASK}
                readOnly
                tabIndex={-1}
                className="bg-muted/40 text-muted-foreground cursor-default select-none"
              />
            ) : (
              <>
                <Input
                  id={`${id}-amount`}
                  type="text"
                  inputMode="decimal"
                  value={amount}
                  onChange={(e) => handleAmountChange(e.target.value)}
                  required
                  disabled={isSynced}
                  aria-invalid={amountInvalid}
                  aria-describedby={amountInvalid ? 'transaction-amount-error' : undefined}
                  className="bg-card"
                />
                {amountInvalid && (
                  <p id="transaction-amount-error" role="alert" className="text-xs text-destructive">
                    {t('common.invalidAmount', { example: formatAmountInput(1234.56, displayLocale) })}
                  </p>
                )}
              </>
            )}
          </div>
          <div className="space-y-2">
            <Label htmlFor={`${id}-currency`}>{t('transactions.currency')}</Label>
            <select
              id={`${id}-currency`}
              className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card h-9 disabled:opacity-50 disabled:cursor-not-allowed focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
              value={currency}
              onChange={(e) => handleCurrencyChange(e.target.value)}
              disabled={isSynced}
            >
              {(supportedCurrencies ?? [{ code: userCurrency, symbol: userCurrency, name: userCurrency, flag: '' }]).map((c) => (
                <option key={c.code} value={c.code}>{c.flag} {c.name}</option>
              ))}
            </select>
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3 sm:gap-4">
          <div className="space-y-2">
            <Label htmlFor={`${id}-date`} id={`${id}-date-label`}>{isSynced ? t('transactions.bankDate') : t('transactions.date')}</Label>
            <DatePickerInput
              id={`${id}-date`}
              labelledBy={`${id}-date-label`}
              value={date}
              onChange={setDate}
              disabled={isSynced}
              className="w-full justify-start"
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="transaction-status">{t('transactions.colStatus')}</Label>
            <select
              id="transaction-status"
              className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card h-9 disabled:opacity-50 disabled:cursor-not-allowed focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
              value={status}
              onChange={(e) => setStatus(e.target.value as 'posted' | 'pending')}
              disabled={isSynced}
            >
              <option value="posted">{t('transactions.statusPosted')}</option>
              <option value="pending">{t('transactions.statusPending')}</option>
            </select>
          </div>
        </div>
        {showReportingDateOverride && (
          <div className="space-y-2">
            <Label htmlFor={`${id}-reporting-date`} id={`${id}-reporting-date-label`}>{t('transactions.reportingDate')}</Label>
            <div className="flex items-center gap-1">
              <DatePickerInput
                id={`${id}-reporting-date`}
                labelledBy={`${id}-reporting-date-label`}
                value={reportingDateOverride}
                onChange={setReportingDateOverride}
                placeholder={t('transactions.reportingDatePlaceholder')}
                className="w-full justify-start"
              />
              {reportingDateOverride && (
                <button
                  type="button"
                  className="h-9 w-9 inline-flex items-center justify-center rounded-md text-muted-foreground hover:text-foreground hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-colors shrink-0"
                  onClick={() => setReportingDateOverride('')}
                  title={t('transactions.clearReportingDate')}
                  aria-label={t('transactions.clearReportingDate')}
                >
                  <X className="h-4 w-4" />
                </button>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              {t('transactions.reportingDateHint')}
            </p>
          </div>
        )}
        {showConversion && (
          <div className="border border-border rounded-md p-3 space-y-2">
            {transaction?.fx_fallback && (
              <div className="flex items-start gap-2 p-2 rounded-md bg-amber-50 dark:bg-amber-950/30 text-amber-700 dark:text-amber-400">
                <AlertTriangle size={14} className="mt-0.5 shrink-0" />
                <span className="text-xs">{t('transactions.fxFallbackBanner')}</span>
              </div>
            )}
            <div>
              <span className="text-sm font-medium">{t('transactions.conversion')}</span>
              <span className="text-xs text-muted-foreground ms-2">({t('transactions.conversionHint')})</span>
            </div>
            <div className="grid grid-cols-2 gap-4">
              <div className="space-y-1">
                <Label htmlFor={`${id}-converted-amount`} className="text-xs">{t('transactions.convertedAmount', { currency: userCurrency })}</Label>
                {hideAmounts ? (
                  <Input
                    id={`${id}-converted-amount`}
                    type="text"
                    value={MASK}
                    readOnly
                    tabIndex={-1}
                    className="bg-muted/40 text-muted-foreground cursor-default select-none"
                  />
                ) : (
                  <Input
                    id={`${id}-converted-amount`}
                    type="text"
                    inputMode="decimal"
                    value={conversionStale ? '' : convertedAmount}
                    onChange={(e) => handleConvertedAmountChange(e.target.value)}
                    placeholder={t('transactions.autoCalculated')}
                    className="bg-card"
                  />
                )}
              </div>
              <div className="space-y-1">
                <Label htmlFor={`${id}-exchange-rate`} className="text-xs">{t('transactions.exchangeRate')}</Label>
                <Input
                  id={`${id}-exchange-rate`}
                  type="text"
                  inputMode="decimal"
                  value={conversionStale ? '' : fxRate}
                  onChange={(e) => handleFxRateChange(e.target.value)}
                  placeholder={t('transactions.autoCalculated')}
                  className="bg-card"
                />
              </div>
            </div>
          </div>
        )}
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div className="space-y-2">
            <Label htmlFor={`${id}-type`}>{t('transactions.type')}</Label>
            <select
              id={`${id}-type`}
              className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card disabled:opacity-50 disabled:cursor-not-allowed focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
              value={type}
              onChange={(e) => setType(e.target.value as 'debit' | 'credit')}
              disabled={isSynced}
            >
              <option value="debit">{t('transactions.expense')}</option>
              <option value="credit">{t('transactions.income')}</option>
            </select>
          </div>
          <div className="space-y-2">
            <div className="flex min-h-5 flex-wrap items-center justify-between gap-x-2">
              <Label htmlFor={`${id}-category`} id={`${id}-category-label`}>{t('transactions.category')}</Label>
              {canSplitByCategory && !splitByCategory && (
                <button
                  type="button"
                  onClick={startCategorySplit}
                  className="min-h-8 text-xs font-medium text-primary hover:underline sm:min-h-0"
                >
                  {t('categoryLines.start')}
                </button>
              )}
            </div>
            {splitByCategory ? (
              <div className="h-9 flex items-center px-3 rounded-md border border-dashed border-violet-300 dark:border-violet-800 text-sm text-violet-700 dark:text-violet-300">
                {t('categoryLines.badge', { count: lineRows.length })}
              </div>
            ) : (
              <CategorySelect
                id={`${id}-category`}
                labelledBy={`${id}-category-label`}
                value={categoryId}
                onChange={setCategoryId}
                categories={displayCategories}
                groups={displayCategoryGroups}
                currentCategory={seed?.category}
                allowNone={true}
                creatable
                className="bg-card max-sm:min-h-10"
              />
            )}
          </div>
        </div>
        {transaction?.card_masked_number && (
          <div className="space-y-2">
            {/* Not a <label>: the value below is text, there is no field to name. */}
            <span className="text-sm font-medium">{t('transactions.card')}</span>
            {/* Read-only text rather than a disabled input, so a long label
              wraps and never pushes the ending out of view. */}
            <div className="flex min-h-9 items-center gap-2 rounded-md border border-input bg-muted/40 px-3 py-1.5 text-sm text-muted-foreground">
              {linkedCardLabel && <span className="min-w-0 break-words">{linkedCardLabel}</span>}
              {linkedCardLabel && <span aria-hidden="true">·</span>}
              <span className="shrink-0 tabular-nums">•••• {transaction.card_masked_number}</span>
            </div>
          </div>
        )}
        {splitByCategory && (
          <TransactionCategoryLinesSection
            amount={parseAmountInput(amount, displayLocale) ?? 0}
            currency={currency}
            rows={lineRows}
            shareType={lineShareType}
            onChange={(rows, shareType) => {
              setLineRows(rows)
              setLineShareType(shareType)
            }}
            onUndo={undoCategorySplit}
            categories={displayCategories}
            groups={displayCategoryGroups}
            hideAmounts={hideAmounts}
          />
        )}
        <div className={cn("grid grid-cols-1 gap-4", !isSynced && showPayees && "sm:grid-cols-2")}>
          {showPayees && (
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <Label htmlFor={`${id}-payee`} id={`${id}-payee-label`}>{t('payees.payee')}</Label>
                {/* Creating and editing the record without leaving the form
                  (#1069): the payees page owns the full form, so it is the
                  same one, opened on this transaction's payee. */}
                {canWrite && (
                  <div className="flex items-center gap-0.5">
                    {selectedPayee && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="size-9 sm:size-7"
                        aria-label={t('payees.edit')}
                        title={t('payees.edit')}
                        onClick={() => {
                          setPayeeFormTarget(selectedPayee)
                          setPayeeFormOpen(true)
                        }}
                      >
                        <Pencil size={13} />
                      </Button>
                    )}
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-9 sm:size-7"
                      aria-label={t('payees.add')}
                      title={t('payees.add')}
                      onClick={() => {
                        setPayeeFormTarget(null)
                        setPayeeFormOpen(true)
                      }}
                    >
                      <Plus size={13} />
                    </Button>
                  </div>
                )}
              </div>
              <PayeeSelect
                id={`${id}-payee`}
                labelledBy={`${id}-payee-label`}
                value={payeeId}
                onChange={setPayeeId}
                payees={selectablePayees}
                creatable
              />
              {isSynced && transaction?.payee && (
                <p className="text-xs text-muted-foreground">{t('payees.rawPayee')}: {transaction.payee}</p>
              )}
            </div>
          )}
          {!isSynced && (
            <div className="space-y-2">
              <Label htmlFor={`${id}-account`}>{t('transactions.account')}</Label>
              <select
                id={`${id}-account`}
                className="w-full rounded-md border border-border bg-card px-3 py-2 text-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/30 max-sm:min-h-10"
                value={accountId}
                onChange={(e) => setAccountId(e.target.value)}
                required
              >
                {!accountId && <option value="" disabled hidden>{t('transactions.createCounterpartSelectAccount')}</option>}
                {sortedAccounts.map((acc) => (
                  <option key={acc.id} value={acc.id}>{getAccountLabel(acc)}</option>
                ))}
              </select>
            </div>
          )}
        </div>

        {seed?.id && isFlagged && (
          <div
            ref={flagReminderRef}
            className="space-y-3 rounded-lg border border-amber-500/30 bg-amber-500/[0.04] p-3"
            data-testid="flag-reminder"
          >
            <div className="flex items-center gap-2 text-sm font-medium">
              <Flag size={14} className="fill-current text-amber-600 dark:text-amber-400" />
              {t('transactions.flagReminder')}
              <span className="text-xs font-normal text-muted-foreground">{t('transactions.flagReminderHint')}</span>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor={`${id}-flag-due-date`} id={`${id}-flag-due-date-label`} className="text-xs">{t('transactions.flagRemindOn')}</Label>
              <div className="flex flex-wrap items-center gap-1.5">
                {flagDuePresets().map((preset) => (
                  <Button
                    key={preset.key}
                    type="button"
                    size="sm"
                    variant={flagDueDate === preset.date ? 'secondary' : 'outline'}
                    className="h-8 text-xs"
                    onClick={() => saveFlagReminder({ flag_due_date: preset.date })}
                  >
                    {t(`transactions.flagPreset.${preset.key}`)}
                  </Button>
                ))}
                <div className="flex min-w-[150px] flex-1 items-center gap-1">
                  <DatePickerInput
                    id={`${id}-flag-due-date`}
                    labelledBy={`${id}-flag-due-date-label`}
                    value={flagDueDate}
                    onChange={(value) => saveFlagReminder({ flag_due_date: value || null })}
                    placeholder={t('transactions.flagPickDate')}
                    className="h-8 w-full justify-start text-xs"
                  />
                  {flagDueDate && (
                    <button
                      type="button"
                      className="h-8 w-8 inline-flex shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      onClick={() => saveFlagReminder({ flag_due_date: null })}
                      title={t('transactions.flagClearDate')}
                      aria-label={t('transactions.flagClearDate')}
                    >
                      <X className="h-4 w-4" />
                    </button>
                  )}
                </div>
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="flag-note" className="text-xs">{t('transactions.flagNote')}</Label>
              <Input
                id="flag-note"
                value={flagNote}
                maxLength={500}
                onChange={(e) => setFlagNote(e.target.value)}
                onBlur={() => {
                  if (flagNote.trim() !== savedFlagNote.trim()) saveFlagReminder({ flag_note: flagNote })
                }}
                onKeyDown={(e) => {
                  // Enter saves the note instead of submitting the whole form.
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    e.currentTarget.blur()
                  }
                }}
                placeholder={t('transactions.flagNotePlaceholder')}
                className="h-8 text-sm"
              />
            </div>
          </div>
        )}

        <div className="space-y-2">
          <Label htmlFor={`${id}-notes`}>{t('transactions.notes')} <span className="text-muted-foreground font-normal text-xs">({t('transactions.notesHint')})</span></Label>
          <textarea
            id={`${id}-notes`}
            className="w-full border border-input rounded-md px-3 py-2 text-sm bg-card resize-none focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-0"
            rows={2}
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder={t('transactions.notesPlaceholder')}
          />
        </div>

        {transaction && (
          <label htmlFor={`${id}-exclude-from-reports`} className="flex cursor-pointer items-start gap-3 rounded-lg border border-border p-3">
            <input
              id={`${id}-exclude-from-reports`}
              type="checkbox"
              className="mt-0.5 h-4 w-4 rounded border-border accent-primary"
              checked={excludeFromReports}
              onChange={(event) => setExcludeFromReports(event.target.checked)}
            />
            <span>
              <span className="block text-sm font-medium">
                {t('transactions.excludeFromReports')}
              </span>
              <span className="block text-xs text-muted-foreground">
                {t('transactions.excludeFromReportsHint')}
              </span>
            </span>
          </label>
        )}

        {transaction && (
          <label htmlFor={`${id}-hide-from-dashboard`} className="flex cursor-pointer items-start gap-3 rounded-lg border border-border p-3">
            <input
              id={`${id}-hide-from-dashboard`}
              type="checkbox"
              className="mt-0.5 h-4 w-4 rounded border-border accent-primary"
              checked={hideFromDashboard}
              onChange={(event) => setHideFromDashboardEdit(event.target.checked)}
            />
            <span>
              <span className="block text-sm font-medium">
                {t('transactions.hideFromDashboard')}
              </span>
              <span className="block text-xs text-muted-foreground">
                {t('transactions.hideFromDashboardHint')}
              </span>
            </span>
          </label>
        )}

        {/* Manual bill-cycle override (issue #92). CC accounts only. Empty
          input = use auto bucketing (Pluggy bill_id when available, cycle
          math otherwise). Setting the date forces this tx into the bill
          whose due_date matches. */}
        {isCreditCardSelected && (
          <div className="space-y-2">
            <Label htmlFor={`${id}-effective-bill-date`} id={`${id}-effective-bill-date-label`}>
              {t('transactions.effectiveBillDate', 'Effective bill date')}{' '}
              <span className="text-muted-foreground font-normal text-xs">
                ({t('transactions.effectiveBillDateHint', 'manual, overrides the automatic cycle')})
              </span>
            </Label>
            <div className="inline-flex items-center gap-1">
              <DatePickerInput
                id={`${id}-effective-bill-date`}
                labelledBy={`${id}-effective-bill-date-label`}
                value={effectiveBillDate}
                onChange={setEffectiveBillDate}
                placeholder={t('transactions.effectiveBillDatePlaceholder', 'Bill due date (optional)')}
              />
              {effectiveBillDate && (
                <button
                  type="button"
                  className="h-9 w-9 inline-flex items-center justify-center rounded-md text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors shrink-0"
                  onClick={() => setEffectiveBillDate('')}
                  title={t('transactions.clearOverride', 'Remover sobrescrição')}
                >
                  <X className="h-4 w-4" />
                </button>
              )}
            </div>
          </div>
        )}

        {/* A settlement-sourced transaction *is* the movement clearing a
          group debt; splitting it would create circular accounting
          (the share would settle a debt that this debit is already
          settling). Hide the section entirely in that case. */}
        {/* The split reads and saves groups, so it needs that module. */}
        {transaction?.source !== 'settlement' && !splitByCategory && hasModule('split_groups') && (
          <TransactionSplitsSection
            amount={parseAmountInput(amount, displayLocale) ?? 0}
            currency={currency}
            value={splits}
            onChange={setSplits}
            onValidityChange={setSplitsValid}
            // A payback spread over several groups is managed from the group pages.
            settledBy={singleGroupPayback ? transaction?.settled_by : undefined}
            onSettle={transaction?.type === 'credit' && singleGroupPayback ? setSettle : undefined}
          />
        )}

        {!isCreating && !splitByCategory && !transaction?.has_category_lines && transaction?.type === 'debit' && transaction.status === 'posted' && !transaction.is_ignored && !transaction.transfer_pair_id && !transaction.category?.is_ignored && Number(transaction.amount) > 0 && accounts.find(a => a.id === transaction.account_id)?.type !== 'loan' && accounts.some(a => a.type === 'loan' && Boolean(transaction.currency) && a.currency?.toUpperCase() === transaction.currency.toUpperCase()) && (
          <MortgagePaymentEditor
            transaction={transaction}
            accounts={accounts}
            isSynced={isSynced}
            onPaymentAmountUpdated={(newAmount) => setAmount(formatAmountInput(newAmount, displayLocale, 8))}
          />
        )}

        {/* Rows reports already leave out, or net another way (settlements,
          splits among people), cannot be linked. Nor can a transfer, which
          the section says itself. */}
        {!isCreating && transaction && !transaction.is_shared
          && !transaction.is_ignored && !transaction.exclude_from_pnl
          && transaction.source !== 'settlement' && transaction.source !== 'opening_balance'
          && !splits?.splits.length && (
            <TransactionReimbursementsSection transaction={transaction} accounts={accounts} hideAmounts={hideAmounts} />
          )}

        {/* A payout comes in as a credit the server would accept (#2457);
          existing links stay visible so they can be edited or removed. */}
        {!isCreating && transaction && hasModule('assets')
          && (canLinkAsPayout(transaction) || (transaction.asset_links?.length ?? 0) > 0) && (
            <TransactionAssetIncomeSection transaction={transaction} />
          )}

        {!isCreating && transaction ? (
          <TransactionAttachments
            transactionId={transaction.id}
            onPreviewChange={onPreviewChange}
            activePreviewId={activePreviewId}
          />
        ) : isCreating && (
          <PendingAttachmentsSection
            files={pendingFiles}
            dragOver={pendingDragOver}
            maxAttachments={maxAttachments}
            allowedExtensions={allowedExtensions}
            fileInputRef={pendingFileInputRef}
            onDragOver={() => setPendingDragOver(true)}
            onDragLeave={() => setPendingDragOver(false)}
            onDrop={(e) => { e.preventDefault(); setPendingDragOver(false); if (e.dataTransfer.files?.length) addPendingFilesAndRead(e.dataTransfer.files) }}
            onFileChange={(e) => { if (e.target.files?.length) { addPendingFilesAndRead(e.target.files); e.target.value = '' } }}
            onRemove={removePendingFile}
            canRead={canReadFile}
            onRead={(file) => void readFile(file)}
            reading={readingFile}
          />
        )}

        {/* Create options — recurring and installment toggles share one row
          when creating non-synced transactions. "Repeat as installments"
          mirrors the transaction N times for debits and receivables. */}
        {isCreating && !isSynced && (
          <div className="space-y-3 border rounded-md p-3">
            <div className="flex items-center gap-6">
              {recurringOn && (
                <label htmlFor={`${id}-recurring`} className="flex items-center gap-2 cursor-pointer">
                  <input
                    id={`${id}-recurring`}
                    type="checkbox"
                    checked={isRecurring}
                    onChange={(e) => {
                      setIsRecurring(e.target.checked)
                      if (e.target.checked) setIsInstallment(false)
                    }}
                    className="rounded border-gray-300"
                  />
                  <span className="text-sm font-medium">{t('transactions.makeRecurring')}</span>
                </label>
              )}
              <label htmlFor={`${id}-installment`} className="flex items-center gap-2 cursor-pointer">
                <input
                  id={`${id}-installment`}
                  type="checkbox"
                  checked={isInstallment}
                  onChange={(e) => {
                    setIsInstallment(e.target.checked)
                    if (e.target.checked) setIsRecurring(false)
                  }}
                  className="rounded border-gray-300"
                />
                <span className="text-sm font-medium">{t('transactions.makeInstallment')}</span>
              </label>
            </div>
            {isRecurring && recurringOn && (
              <div className="grid grid-cols-2 gap-4 pt-1">
                <div className="space-y-2">
                  <Label htmlFor={`${id}-frequency`}>{t('recurring.frequency')}</Label>
                  <select
                    id={`${id}-frequency`}
                    className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
                    value={frequency}
                    onChange={(e) => setFrequency(e.target.value as RecurringTransaction['frequency'])}
                  >
                    <option value="monthly">{t('recurring.monthly')}</option>
                    <option value="quarterly">{t('recurring.quarterly')}</option>
                    <option value="semiannual">{t('recurring.semiannual')}</option>
                    <option value="weekly">{t('recurring.weekly')}</option>
                    <option value="biweekly">{t('recurring.biweekly')}</option>
                    <option value="fourweekly">{t('recurring.fourweekly')}</option>
                    <option value="yearly">{t('recurring.yearly')}</option>
                    <option value="biennial">{t('recurring.biennial')}</option>
                    <option value="triennial">{t('recurring.triennial')}</option>
                  </select>
                </div>
                <div className="space-y-2">
                  <Label htmlFor={`${id}-end-date`} id={`${id}-end-date-label`}>{t('recurring.endDate')}</Label>
                  <DatePickerInput
                    id={`${id}-end-date`}
                    labelledBy={`${id}-end-date-label`}
                    value={endDate}
                    onChange={setEndDate}
                    placeholder={t('recurring.endDate')}
                    className="w-full justify-start"
                  />
                </div>
              </div>
            )}
            {isInstallment && (
              <div className="grid grid-cols-2 gap-4 pt-1">
                <div className="space-y-2">
                  <Label htmlFor={`${id}-installment-frequency`}>{t('transactions.installmentFrequency')}</Label>
                  <select
                    id={`${id}-installment-frequency`}
                    className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
                    value={installmentFrequency}
                    onChange={(e) => setInstallmentFrequency(e.target.value as NonNullable<InstallmentSeriesInput['frequency']>)}
                  >
                    <option value="monthly">{t('recurring.monthly')}</option>
                    <option value="quarterly">{t('recurring.quarterly')}</option>
                    <option value="semiannual">{t('recurring.semiannual')}</option>
                    <option value="weekly">{t('recurring.weekly')}</option>
                    <option value="biweekly">{t('recurring.biweekly')}</option>
                    <option value="yearly">{t('recurring.yearly')}</option>
                  </select>
                </div>
                <div className="space-y-2">
                  <Label htmlFor={`${id}-installment-count`}>{t('transactions.installmentCount')}</Label>
                  <input
                    id={`${id}-installment-count`}
                    type="number"
                    min={2}
                    max={360}
                    className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
                    value={installmentCount}
                    onChange={(e) => setInstallmentCount(e.target.value)}
                  />
                </div>
                {!selectedAccount?.connection_id && (
                  <label htmlFor={`${id}-installment-post-all`} className="col-span-2 flex items-start gap-2 cursor-pointer">
                    <input
                      id={`${id}-installment-post-all`}
                      type="checkbox"
                      checked={postAllInstallments}
                      onChange={(e) => setPostAllInstallments(e.target.checked)}
                      className="mt-0.5 rounded border-gray-300"
                    />
                    <span className="text-sm">
                      {t('transactions.installmentPostAll')}
                      <span className="block text-xs text-muted-foreground">{t('transactions.installmentPostAllHint')}</span>
                    </span>
                  </label>
                )}
              </div>
            )}
          </div>
        )}

      </div>

      <DialogFooter className={cn(
        'shrink-0 border-t pt-4 mt-2 flex flex-row flex-wrap items-center justify-between gap-3',
        !(onDelete || seed?.id) ? 'justify-end' : ''
      )}>
        <TooltipProvider>
          <div className="flex min-w-0 flex-wrap items-center gap-1">
            {seed?.id && (
              <>
                <FooterIconAction
                  label={isIgnored ? t('transactions.unignoreAction') : t('transactions.ignoreAction')}
                  hint={t('transactions.ignoreTransferHint')}
                  active={isIgnored}
                  onClick={handleToggleIgnore}
                  disabled={loading || togglingIgnore}
                >
                  {isIgnored ? <Eye /> : <EyeClosed />}
                </FooterIconAction>
                <FooterIconAction
                  label={isFlagged ? t('transactions.unflagAction') : t('transactions.flagAction')}
                  active={isFlagged}
                  onClick={handleToggleFlag}
                  disabled={loading || togglingFlag}
                >
                  <Flag className={isFlagged ? 'fill-current text-amber-600 dark:text-amber-400' : undefined} />
                </FooterIconAction>
                <FooterIconAction
                  label={isPaid ? t('transactions.markUnpaid') : t('transactions.markPaid')}
                  hint={isPaid ? t('transactions.markUnpaidHint') : t('transactions.markPaidHint')}
                  active={isPaid}
                  onClick={handleTogglePaid}
                  disabled={loading || togglingPaid}
                >
                  <CircleCheck className={isPaid ? 'text-emerald-600 dark:text-emerald-400' : undefined} />
                </FooterIconAction>
                {onMarkUnread && (
                  <FooterIconAction
                    label={t('transactions.markUnread')}
                    active={false}
                    onClick={onMarkUnread}
                    disabled={loading || markUnreadDisabled}
                  >
                    <Mail />
                  </FooterIconAction>
                )}
              </>
            )}
            {transaction && onCreateRule && (
              <div className="inline-flex items-center">
                <FooterIconAction
                  label={t('transactions.createRule')}
                  active={false}
                  onClick={() => onCreateRule(transaction)}
                  className="rounded-e-none"
                >
                  <SlidersHorizontal />
                </FooterIconAction>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      aria-label={t('transactions.ruleActions')}
                      className="h-9 w-5 rounded-s-none px-0 text-muted-foreground hover:text-foreground"
                      disabled={updateRuleMutation.isPending}
                    >
                      <ChevronDown size={14} />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="start" side="top" className="w-60">
                    <DropdownMenuItem onSelect={() => onCreateRule(transaction)}>
                      <SlidersHorizontal size={16} />
                      {t('transactions.createRule')}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => setAddToRuleOpen(true)}>
                      <ListPlus size={16} />
                      {t('transactions.addToExistingRule')}
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            )}
            {onDelete && (
              <>
                <div aria-hidden="true" className="mx-1 h-5 w-px bg-border" />
                <FooterIconAction
                  label={t('common.delete')}
                  active={false}
                  onClick={onDelete}
                  disabled={loading}
                  className="hover:bg-destructive/10 hover:text-destructive"
                >
                  <Trash2 />
                </FooterIconAction>
              </>
            )}
          </div>
        </TooltipProvider>
        <div className="flex flex-wrap gap-2 justify-end ms-auto">
          <Button type="button" variant="outline" onClick={onCancel} className="whitespace-nowrap text-xs sm:text-sm h-8 sm:h-9">
            {t('common.cancel')}
          </Button>
          {showSaveVariants ? (
            <div className="inline-flex">
              <Button
                type="submit"
                disabled={loading || !splitsValid || !linesValid}
                className="rounded-e-none whitespace-nowrap text-xs sm:text-sm h-8 sm:h-9"
              >
                {loading ? t('common.loading') : t('common.save')}
              </Button>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    type="button"
                    disabled={loading || !splitsValid || !linesValid}
                    aria-label={t('transactions.moreSaveOptions')}
                    className="rounded-s-none border-s border-s-primary-foreground/20 px-1.5 sm:px-2 has-[>svg]:px-1.5 sm:has-[>svg]:px-2 h-8 sm:h-9"
                  >
                    <ChevronDown size={14} />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuItem onSelect={() => triggerSubmit('saveAndNew')}>
                    {t('transactions.saveAndNew')}
                  </DropdownMenuItem>
                  <DropdownMenuItem onSelect={() => triggerSubmit('saveAndDuplicate')}>
                    {t('transactions.saveAndDuplicate')}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          ) : !isCreating && hasNext ? (
            <>
              <Button type="submit" variant="outline" disabled={loading || !splitsValid || !linesValid} className="whitespace-nowrap text-xs sm:text-sm h-8 sm:h-9">
                {loading ? t('common.loading') : t('common.save')}
              </Button>
              <Button
                type="button"
                onClick={() => triggerSubmit('saveAndNext')}
                disabled={loading || !splitsValid || !linesValid}
                className="gap-1.5 whitespace-nowrap text-xs sm:text-sm h-8 sm:h-9"
              >
                {t('transactions.saveAndNext')}
                <ArrowRight size={14} className="rtl-mirror" aria-hidden="true" />
              </Button>
            </>
          ) : (
            <Button type="submit" disabled={loading || !splitsValid || !linesValid} className="whitespace-nowrap text-xs sm:text-sm h-8 sm:h-9">
              {loading ? t('common.loading') : t('common.save')}
            </Button>
          )}
        </div>
      </DialogFooter>
      {transaction && addToRuleOpen && (
        <AddTransactionToRuleDialog
          open={true}
          onOpenChange={setAddToRuleOpen}
          rules={extendableRules}
          categories={displayCategories}
          categoryGroups={displayCategoryGroups}
          loadingRules={rulesLoading}
          onSubmit={handlePickRuleToExtend}
        />
      )}
      {extendRuleDialogProps && (
        <RuleDialog
          open={true}
          onClose={() => setExtendRuleTarget(null)}
          rule={extendRuleDialogProps.rule}
          existingRules={rulesList}
          categories={categories}
          categoryGroups={categoryGroups}
          currentCategories={displayCategories}
          currentCategoryGroups={displayCategoryGroups}
          accounts={sortedAccounts}
          payees={payeesList ?? []}
          onSave={(data) => updateRuleMutation.mutate(data)}
          loading={updateRuleMutation.isPending}
          initialData={extendRuleDialogProps.initialData}
        />
      )}
      <PayeeFormDialog
        open={payeeFormOpen}
        onOpenChange={setPayeeFormOpen}
        payee={payeeFormTarget}
        onSaved={(saved) => {
          // The row the list held when the save went through is what the save
          // replaces. The form's own record can be an earlier save's copy,
          // which the list never carried: using it as the baseline would make
          // the row still waiting to refresh look like someone else's change,
          // and the picker would go back to the record before the earlier save.
          const replaced = payeesList?.find((p) => p.id === saved.id) ?? payeeFormTarget
          setSavedPayee({ payee: saved, replaced })
          setPayeeId(saved.id)
        }}
      />
    </form>
  )
}

const KNOWN_LOAN_KINDS = new Set(['mortgage', 'auto', 'personal', 'student', 'other'])

function findMatchingInstallment(
  installments: LoanInstallment[] | undefined | null,
  txDate: string | null | undefined,
): LoanInstallment | null {
  if (!installments?.length || !txDate) return null

  const exact = installments.find(inst => inst.due_date === txDate)
  if (exact) return exact

  const txYearMonth = txDate.slice(0, 7)
  const sameMonth = installments.find(inst => inst.due_date.slice(0, 7) === txYearMonth)
  if (sameMonth) return sameMonth

  const txTime = new Date(txDate).getTime()
  if (isNaN(txTime)) return null

  let closest = installments[0]
  let minDiff = Math.abs(new Date(closest.due_date).getTime() - txTime)

  for (let i = 1; i < installments.length; i++) {
    const diff = Math.abs(new Date(installments[i].due_date).getTime() - txTime)
    if (diff < minDiff) {
      minDiff = diff
      closest = installments[i]
    }
  }

  const MAX_DIFF_MS = 45 * 24 * 60 * 60 * 1000
  return minDiff <= MAX_DIFF_MS ? closest : null
}

function parseBreakdownCents(value: string, locale: string): number | null {
  const trimmed = value.trim()
  if (trimmed === '') return 0
  const parsed = parseAmountInput(trimmed, locale)
  if (parsed === null || parsed < 0) return null
  if (Number(parsed.toFixed(2)) !== parsed) return null
  return Math.round(parsed * 100)
}

function MortgagePaymentEditor({
  transaction,
  accounts,
  isSynced = false,
  onPaymentAmountUpdated,
}: {
  transaction: Transaction
  accounts: { id: string; name: string; display_name?: string | null; type?: string; currency?: string; secured_asset_id?: string | null; loan_kind?: string | null; connection_id?: string | null }[]
  isSynced?: boolean
  onPaymentAmountUpdated?: (newAmount: number) => void
}) {
  const { t } = useTranslation()
  const displayLocale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const id = useId()
  const queryClient = useQueryClient()
  const loans = useMemo(
    () => accounts.filter(account => account.type === 'loan' && Boolean(transaction.currency) && account.currency?.toUpperCase() === transaction.currency.toUpperCase()),
    [accounts, transaction.currency],
  )
  const account = accounts.find(item => item.id === transaction.account_id)
  const isFixedPaymentAmount = Boolean(isSynced || account?.connection_id || transaction.source === 'sync')
  const canAdjustPaymentAmount = !isFixedPaymentAmount && !transaction.is_shared
  const hasModule = useHasModule()
  const { data } = useQuery({
    queryKey: ['mortgage-payment', transaction.id],
    queryFn: () => mortgagePaymentsApi.get(transaction.id),
  })
  const paymentAmount = data?.payment_amount ?? Number(transaction.amount)
  const paymentCents = amountToCents(paymentAmount)
  const allocatedLoanIds = useMemo(() => {
    const rows = data?.allocations ?? []
    const nonZero = rows.filter(
      row => Number(row.principal_amount) + Number(row.interest_amount) + Number(row.fees_amount ?? 0) > 0,
    )
    const active = nonZero.length > 0 ? nonZero : rows
    return new Set(active.map(row => row.loan_account_id))
  }, [data?.allocations])
  const visibleLoans = useMemo(
    () => (allocatedLoanIds.size > 0 ? loans.filter(loan => allocatedLoanIds.has(loan.id)) : loans),
    [loans, allocatedLoanIds],
  )

  const scheduleQueries = useQueries({
    queries: visibleLoans.map(loan => ({
      queryKey: ['accounts', loan.id, 'loan-schedule'],
      queryFn: () => accountsApi.loanSchedule(loan.id),
      enabled: data !== undefined,
      staleTime: 60_000,
    })),
  })

  const [draftAmounts, setDraftAmounts] = useState<Record<string, { principal: string; interest: string; fees?: string }> | null>(null)
  const [draftLocale, setDraftLocale] = useState(displayLocale)
  if (draftLocale !== displayLocale) {
    setDraftLocale(displayLocale)
    if (draftAmounts) {
      const next: Record<string, { principal: string; interest: string; fees?: string }> = {}
      for (const [loanId, val] of Object.entries(draftAmounts)) {
        next[loanId] = {
          principal: relocaleAmount(val.principal, draftLocale, displayLocale, 2),
          interest: relocaleAmount(val.interest, draftLocale, displayLocale, 2),
          fees: val.fees ? relocaleAmount(val.fees, draftLocale, displayLocale, 2) : '',
        }
      }
      setDraftAmounts(next)
    }
  }
  const [expandedOverride, setExpandedOverride] = useState<boolean | null>(null)
  const isExpanded = expandedOverride ?? !!data?.allocations.length

  const defaultAmounts = useMemo(() => {
    const result: Record<string, { principal: string; interest: string; fees?: string }> = {}
    const canAutoPopulateFromSchedule = allocatedLoanIds.size === 0 && visibleLoans.length === 1

    visibleLoans.forEach((loan, idx) => {
      const saved = data?.allocations.find(row => row.loan_account_id === loan.id)
      if (saved) {
        result[loan.id] = {
          principal: formatAmountInput(Number(saved.principal_amount), displayLocale, 2, 2),
          interest: formatAmountInput(Number(saved.interest_amount), displayLocale, 2, 2),
          fees: saved.fees_amount ? formatAmountInput(Number(saved.fees_amount), displayLocale, 2, 2) : '',
        }
        return
      }

      if (canAutoPopulateFromSchedule) {
        const schedule = scheduleQueries[idx]?.data
        if (schedule?.configured && schedule.installments?.length) {
          const inst = findMatchingInstallment(schedule.installments, transaction.date)
          if (inst) {
            const instPrincipalCents = amountToCents(Number(inst.principal))
            const instInterestCents = amountToCents(Number(inst.interest))
            const instTotalCents = instPrincipalCents + instInterestCents

            if (paymentCents >= instTotalCents) {
              const excessCents = paymentCents - instTotalCents
              result[loan.id] = {
                principal: formatAmountInput(Number(inst.principal), displayLocale, 2, 2),
                interest: formatAmountInput(Number(inst.interest), displayLocale, 2, 2),
                fees: excessCents > 0 ? formatAmountInput(excessCents / 100, displayLocale, 2, 2) : '',
              }
              return
            } else {
              const pCents = Math.min(instPrincipalCents, paymentCents)
              const iCents = Math.min(instInterestCents, Math.max(0, paymentCents - pCents))
              result[loan.id] = {
                principal: formatAmountInput(pCents / 100, displayLocale, 2, 2),
                interest: formatAmountInput(iCents / 100, displayLocale, 2, 2),
                fees: '',
              }
              return
            }
          }
        }
      }

      result[loan.id] = { principal: '', interest: '', fees: '' }
    })

    return result
  }, [visibleLoans, allocatedLoanIds.size, data?.allocations, scheduleQueries, paymentCents, transaction.date, displayLocale])

  const amounts = draftAmounts ?? defaultAmounts

  const matchedInstallments = useMemo(() => {
    const map: Record<string, LoanInstallment> = {}
    visibleLoans.forEach((loan, idx) => {
      const schedule = scheduleQueries[idx]?.data
      if (schedule?.configured && schedule.installments?.length) {
        const inst = findMatchingInstallment(schedule.installments, transaction.date)
        if (inst) map[loan.id] = inst
      }
    })
    return map
  }, [visibleLoans, scheduleQueries, transaction.date])

  const autoDeriveFees = isFixedPaymentAmount && visibleLoans.length === 1

  const handleAmountFieldChange = (loanId: string, field: 'principal' | 'interest', val: string) => {
    const current = amounts[loanId] ?? { principal: '', interest: '', fees: '' }
    const nextPrincipal = field === 'principal' ? val : current.principal
    const nextInterest = field === 'interest' ? val : current.interest
    let nextFees = current.fees ?? ''
    if (autoDeriveFees) {
      const pCents = parseBreakdownCents(nextPrincipal, displayLocale)
      const iCents = parseBreakdownCents(nextInterest, displayLocale)
      nextFees = ''
      if (nextPrincipal.trim() !== '' && nextInterest.trim() !== '' && pCents !== null && iCents !== null && pCents >= 0 && iCents >= 0) {
        const excessCents = paymentCents - (pCents + iCents)
        if (excessCents > 0) {
          nextFees = formatAmountInput(excessCents / 100, displayLocale, 2, 2)
        }
      }
    }
    setDraftAmounts(prev => ({
      ...(prev ?? amounts),
      [loanId]: {
        ...current,
        [field]: val,
        fees: nextFees,
      },
    }))
  }

  const handleFeesChange = (loanId: string, val: string) => {
    const current = amounts[loanId] ?? { principal: '', interest: '', fees: '' }
    setDraftAmounts(prev => ({
      ...(prev ?? amounts),
      [loanId]: {
        ...current,
        fees: val,
      },
    }))
  }

  const { data: propertyAssets } = useQuery({
    queryKey: ['assets'],
    queryFn: () => assetsApi.list(),
    enabled: hasModule('assets') && visibleLoans.some(loan => Boolean(loan.secured_asset_id)),
  })
  const refreshMortgageData = async () => {
    invalidateFinancialQueries(queryClient)
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['mortgage-payment', transaction.id] }),
      queryClient.invalidateQueries({ queryKey: ['accounts'] }),
      queryClient.invalidateQueries({ queryKey: ['mortgage-balance-history'] }),
      queryClient.invalidateQueries({ queryKey: ['transactions'] }),
      queryClient.invalidateQueries({ queryKey: ['reports'] }),
    ])
  }
  // Compare whole cents: the backend requires two decimals and an exact total.
  const parts = visibleLoans.flatMap(item => {
    const value = amounts[item.id]
    return value
      ? [
        parseBreakdownCents(value.principal, displayLocale),
        parseBreakdownCents(value.interest, displayLocale),
        parseBreakdownCents(value.fees ?? '', displayLocale),
      ]
      : []
  })
  const partsValid = parts.every(cents => cents !== null)
  const totalCents = parts.reduce<number>((sum, cents) => sum + (cents ?? 0), 0)
  const total = totalCents / 100
  const willUpdatePaymentAmount = canAdjustPaymentAmount && totalCents !== paymentCents
  const save = useMutation({
    mutationFn: () => {
      const payload = visibleLoans
        .map(item => {
          const val = amounts[item.id]
          if (!val) return null
          const principalCents = parseBreakdownCents(val.principal, displayLocale) ?? 0
          const interestCents = parseBreakdownCents(val.interest, displayLocale) ?? 0
          const feesCents = parseBreakdownCents(val.fees ?? '', displayLocale) ?? 0
          if (principalCents + interestCents + feesCents <= 0) return null
          return {
            loan_account_id: item.id,
            principal_amount: principalCents / 100,
            interest_amount: interestCents / 100,
            ...(feesCents > 0 && { fees_amount: feesCents / 100 }),
          }
        })
        .filter((item): item is NonNullable<typeof item> => item !== null)
      return willUpdatePaymentAmount
        ? mortgagePaymentsApi.replace(transaction.id, payload, { updatePaymentAmount: true })
        : mortgagePaymentsApi.replace(transaction.id, payload)
    },
    onSuccess: async (saved) => {
      if (saved && typeof saved === 'object' && 'payment_amount' in saved) {
        queryClient.setQueryData(['mortgage-payment', transaction.id], saved)
        if (typeof saved.payment_amount === 'number' && amountToCents(saved.payment_amount) !== paymentCents) {
          onPaymentAmountUpdated?.(saved.payment_amount)
        }
      }
      setDraftAmounts(null)
      await refreshMortgageData()
      toast.success(t('transactions.mortgageSaved'))
    },
    onError: (error) => toast.error(extractApiError(error, t('transactions.mortgageSaveError'))),
  })
  const remove = useMutation({
    mutationFn: () => mortgagePaymentsApi.remove(transaction.id),
    onSuccess: async () => {
      setDraftAmounts(null)
      await refreshMortgageData()
      toast.success(t('transactions.mortgageRemoved'))
    },
    onError: (error) => toast.error(extractApiError(error, t('transactions.mortgageSaveError'))),
  })
  if (account?.type === 'loan' || loans.length === 0) return null
  // Share of the payment, not of the parts entered so far: the label says
  // "payment split", and while the parts are still short of the payment a
  // denominator of their own sum reads as 100% of a payment half allocated.
  const effectivePaymentAmount = willUpdatePaymentAmount && totalCents > 0 ? total : paymentAmount
  const formatMoney = (value: number) =>
    new Intl.NumberFormat(displayLocale, { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value)
  const formatPct = (value: number) =>
    new Intl.NumberFormat(displayLocale, { minimumFractionDigits: 1, maximumFractionDigits: 1 }).format(value)
  const formatDueDate = (isoDate: string) => {
    const parsed = new Date(`${isoDate}T00:00:00`)
    return Number.isNaN(parsed.getTime()) ? isoDate : parsed.toLocaleDateString(dateLocale)
  }
  const percentage = (value: string, totalAmount: number) => {
    const cents = parseBreakdownCents(value, displayLocale) ?? 0
    return formatPct(totalAmount ? (cents / 100) / totalAmount * 100 : 0)
  }
  return (
    <section className="rounded-lg border border-border p-3 space-y-3">
      <button type="button" className="w-full text-start text-sm font-medium" onClick={() => setExpandedOverride(!isExpanded)}>
        {t('transactions.mortgageAllocation')}
        {data?.allocations.length ? ' · ' + data.allocations.length : ''}
      </button>
      {isExpanded && <>
      <p className="text-xs text-muted-foreground">{t('transactions.mortgageCurrencyHint', { currency: transaction.currency })}</p>
      {visibleLoans.map(loan => {
        const value = amounts[loan.id] ?? { principal: '', interest: '', fees: '' }
        const propertyName = propertyAssets?.find(asset => asset.id === loan.secured_asset_id)?.name
        const loanKindLabel =
          !loan.secured_asset_id && loan.loan_kind && KNOWN_LOAN_KINDS.has(loan.loan_kind)
            ? t(`accounts.loanKinds.${loan.loan_kind}`)
            : null
        const installmentInfo = matchedInstallments[loan.id]
        return (
          <div key={loan.id} className="min-w-0 rounded-md bg-muted/40 p-3 space-y-2">
            <div className="flex min-w-0 flex-wrap items-center gap-1.5 text-sm font-medium">
              <span className="min-w-0 truncate">{getAccountName(loan)}</span>
              {propertyName ? (
                <span className="min-w-0 truncate text-xs font-normal text-muted-foreground">· {propertyName}</span>
              ) : loanKindLabel ? (
                <Badge variant="secondary" className="shrink-0 font-normal">
                  {loanKindLabel}
                </Badge>
              ) : null}
              {installmentInfo ? (
                <span className="shrink-0 text-xs font-normal text-muted-foreground">
                  · #{installmentInfo.number} ({formatDueDate(installmentInfo.due_date)})
                </span>
              ) : null}
            </div>
            <div className="grid grid-cols-1 gap-3 min-[370px]:grid-cols-3">
              <label htmlFor={`${id}-${loan.id}-principal`} className="text-xs text-muted-foreground">{t('transactions.mortgagePrincipal')}
              <Input id={`${id}-${loan.id}-principal`} type="text" inputMode="decimal" value={value.principal} onKeyDown={e => { if (e.key === 'Enter') e.preventDefault() }} onChange={e => handleAmountFieldChange(loan.id, 'principal', e.target.value)} />
              </label>
              <label htmlFor={`${id}-${loan.id}-interest`} className="text-xs text-muted-foreground">{t('transactions.mortgageInterest')}
              <Input id={`${id}-${loan.id}-interest`} type="text" inputMode="decimal" value={value.interest} onKeyDown={e => { if (e.key === 'Enter') e.preventDefault() }} onChange={e => handleAmountFieldChange(loan.id, 'interest', e.target.value)} />
              </label>
              <label htmlFor={`${id}-${loan.id}-fees`} className="text-xs text-muted-foreground">{t('transactions.mortgageFees')}
              <Input
                id={`${id}-${loan.id}-fees`}
                type="text"
                inputMode="decimal"
                placeholder={formatAmountInput(0, displayLocale, 2, 2)}
                value={value.fees ?? ''}
                readOnly={autoDeriveFees}
                tabIndex={autoDeriveFees ? -1 : undefined}
                className={autoDeriveFees ? 'bg-muted text-muted-foreground cursor-default' : undefined}
                onKeyDown={e => { if (e.key === 'Enter') e.preventDefault() }}
                onChange={autoDeriveFees ? undefined : (e => handleFeesChange(loan.id, e.target.value))}
              />
              </label>
            </div>
            <p className="text-xs text-muted-foreground">
              {(parseBreakdownCents(value.fees ?? '', displayLocale) ?? 0) > 0
                ? t('transactions.mortgageSplitPercentagesWithFees', {
                    principal: percentage(value.principal, effectivePaymentAmount),
                    interest: percentage(value.interest, effectivePaymentAmount),
                    fees: percentage(value.fees ?? '', effectivePaymentAmount),
                  })
                  : t('transactions.mortgageSplitPercentages', {
                    principal: percentage(value.principal, effectivePaymentAmount),
                    interest: percentage(value.interest, effectivePaymentAmount),
                  })}
              </p>
            </div>
          )
        })}
        <p className="text-xs text-muted-foreground">
          {willUpdatePaymentAmount && totalCents > 0
            ? t('transactions.mortgagePaymentTotalWillUpdate', { total: formatMoney(total), payment: formatMoney(paymentAmount), currency: transaction.currency })
            : t('transactions.mortgagePaymentTotal', { total: formatMoney(total), payment: formatMoney(paymentAmount), currency: transaction.currency })}
        </p>
        <Button type="button" size="sm" variant="outline" disabled={save.isPending || !partsValid || totalCents <= 0 || (!canAdjustPaymentAmount && totalCents !== paymentCents)} onClick={() => save.mutate()}>
          {save.isPending ? t('common.saving') : t('transactions.saveMortgageAllocation')}
        </Button>
        {data?.allocations.length ? <Button type="button" size="sm" variant="ghost" disabled={remove.isPending} onClick={() => remove.mutate()}>{t('transactions.removeMortgageAllocation')}</Button> : null}
        {data?.allocations.length ? (
          <p className="text-xs text-muted-foreground">
            {(data.fees_total ?? 0) > 0
              ? t('transactions.mortgageSavedSummaryWithFees', {
                principal: formatMoney(data.principal_total),
                interest: formatMoney(data.interest_total),
                fees: formatMoney(data.fees_total ?? 0),
                currency: data.currency,
                principalPercentage: formatPct(data.principal_percentage),
                interestPercentage: formatPct(data.interest_percentage),
                feesPercentage: formatPct(data.fees_percentage ?? 0),
              })
              : t('transactions.mortgageSavedSummary', {
                principal: formatMoney(data.principal_total),
                interest: formatMoney(data.interest_total),
                currency: data.currency,
                principalPercentage: formatPct(data.principal_percentage),
                interestPercentage: formatPct(data.interest_percentage),
              })}
          </p>
        ) : null}
        {data?.allocations.some(row => row.historical) && <p className="text-xs text-muted-foreground">{t('transactions.mortgageHistoricalNote')}</p>}
        {data?.allocations.some(row => row.bank_managed) && <p className="text-xs text-muted-foreground">{t('transactions.mortgageBankManagedNote')}</p>}
      </>}
    </section>
  )
}

function AddTransactionToRuleDialog({
  open,
  onOpenChange,
  rules,
  categories: displayCategories,
  categoryGroups: displayCategoryGroups,
  loadingRules,
  onSubmit,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  rules: Rule[]
  categories: Category[]
  categoryGroups: CategoryGroup[]
  loadingRules: boolean
  onSubmit: (rule: Rule) => void
}) {
  const { t } = useTranslation()
  const id = useId()
  const [ruleId, setRuleId] = useState('')
  const [openCombobox, setOpenCombobox] = useState(false)

  const effectiveRuleId = ruleId && rules.some(rule => rule.id === ruleId)
    ? ruleId
    : rules[0]?.id ?? ''
  const selectedRule = rules.find(rule => rule.id === effectiveRuleId) ?? null

  const groupedRules = useMemo(() => {
    const groupsMap: { [categoryId: string]: { categoryName: string; rules: Rule[] } } = {}

    for (const rule of rules) {
      const categoryId = getRuleCategoryId(rule) ?? 'uncategorized'
      let categoryName = t('transactions.uncategorized')

      if (categoryId !== 'uncategorized') {
        const category = findCategoryReference(displayCategories, categoryId)
        if (category) {
          categoryName = category.name
          if (category.group_id) {
            const group = displayCategoryGroups.find(g => g.id === category.group_id)
            if (group) {
              categoryName = `${group.name} > ${category.name}`
            }
          }
        } else {
          categoryName = t('transactions.category')
        }
      }

      if (!groupsMap[categoryId]) {
        groupsMap[categoryId] = {
          categoryName,
          rules: [],
        }
      }
      groupsMap[categoryId].rules.push(rule)
    }

    return Object.entries(groupsMap).map(([categoryId, data]) => ({
      categoryId,
      ...data,
    }))
  }, [rules, displayCategories, displayCategoryGroups, t])

  function handleSubmit(event: React.FormEvent) {
    event.preventDefault()
    // This dialog renders inside the transaction's <form>; without stopping
    // propagation the submit event bubbles up the React tree (portals preserve
    // it) and also triggers the parent transaction save.
    event.stopPropagation()
    if (!selectedRule) return
    onSubmit(selectedRule)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t('transactions.addToExistingRuleTitle')}</DialogTitle>
          <DialogDescription>
            {t('transactions.addToExistingRuleDescription')}
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="space-y-2">
            <Label
              htmlFor={`${id}-existing-rule`}
              id={`${id}-existing-rule-label`}
            >
              {t('transactions.existingRule')}
            </Label>
            <Popover open={openCombobox} onOpenChange={setOpenCombobox}>
              <PopoverTrigger asChild>
                <button
                  id={`${id}-existing-rule`}
                  type="button"
                  // The label names a <button>, which the label association does
                  // not name: it is joined with the value here, like the other
                  // pickers, so focus announces "Existing rule" and the rule.
                  aria-labelledby={`${id}-existing-rule-label ${id}-existing-rule-value`}
                  disabled={loadingRules || rules.length === 0}
                  className="flex w-full items-center justify-between gap-2 rounded-md border border-input bg-card px-3 py-2 text-sm text-start shadow-xs transition-[color,box-shadow] outline-hidden focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-input/30 dark:hover:bg-input/50 h-9 cursor-pointer"
                >
                  <span id={`${id}-existing-rule-value`} className="flex-1 truncate text-start">
                    {loadingRules ? (
                      t('common.loading')
                    ) : selectedRule ? (
                      selectedRule.name
                    ) : (
                      t('transactions.noExistingRules')
                    )}
                  </span>
                  <ChevronDown className="size-4 shrink-0 opacity-50" />
                </button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                className="w-[var(--radix-popover-trigger-width)] p-0 overflow-hidden"
              >
                <Command
                  filter={(itemValue, search) => {
                    return normalizeText(itemValue).includes(normalizeText(search)) ? 1 : 0
                  }}
                >
                  <CommandInput placeholder={t('transactions.searchRule', 'Search rule...')} />
                  <CommandList className="max-h-[300px] overflow-y-auto">
                    <CommandEmpty>{t('transactions.noRulesFound', 'No rules found.')}</CommandEmpty>
                    {groupedRules.map((group) => (
                      <CommandGroup key={group.categoryId}>
                        <div className="px-2 py-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/70">
                          {group.categoryName}
                        </div>
                        {group.rules.map((rule) => (
                          <CommandItem
                            key={rule.id}
                            value={`${group.categoryName} ${rule.name}`}
                            onSelect={() => {
                              setRuleId(rule.id)
                              setOpenCombobox(false)
                            }}
                            className="flex items-center justify-between gap-2 cursor-pointer"
                          >
                            <span className="flex-1 truncate">{rule.name}</span>
                            {effectiveRuleId === rule.id && <Check className="size-4 shrink-0" />}
                          </CommandItem>
                        ))}
                      </CommandGroup>
                    ))}
                  </CommandList>
                </Command>
              </PopoverContent>
            </Popover>
            {!loadingRules && rules.length === 0 && (
              <p className="text-xs text-muted-foreground">{t('transactions.noExistingRules')}</p>
            )}
          </div>

          <DialogFooter className="pt-2">
            <Button
              type="button"
              variant="outline"
              onClick={() => onOpenChange(false)}
            >
              {t('common.cancel')}
            </Button>
            <Button type="submit" disabled={!selectedRule}>
              {t('transactions.assignRule')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function PendingAttachmentsSection({
  files,
  dragOver,
  maxAttachments,
  allowedExtensions,
  fileInputRef,
  onDragOver,
  onDragLeave,
  onDrop,
  onFileChange,
  onRemove,
  canRead,
  onRead,
  reading = false,
}: {
  files: File[]
  dragOver: boolean
  maxAttachments: number
  allowedExtensions: string[]
  fileInputRef: React.RefObject<HTMLInputElement | null>
  onDragOver: () => void
  onDragLeave: () => void
  onDrop: (e: React.DragEvent) => void
  onFileChange: (e: React.ChangeEvent<HTMLInputElement>) => void
  onRemove: (index: number) => void
  /** Whether a file can be read to fill in the form (document reading on). */
  canRead?: (file: File) => boolean
  onRead?: (file: File) => void
  reading?: boolean
}) {
  const { t } = useTranslation()
  const hasFiles = files.length > 0
  const atMax = files.length >= maxAttachments

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2 text-sm font-medium">
        <Paperclip size={14} />
        {t('transactions.attachments')}
        {hasFiles && (
          <span className="text-xs text-muted-foreground font-normal">({files.length})</span>
        )}
      </div>

      {reading && (
        <div className="flex items-center gap-2 rounded-lg border border-primary/20 bg-primary/5 px-3 py-2 text-xs text-foreground" data-testid="reading-attachment">
          <ScanText size={14} className="animate-pulse text-primary" />
          {t('documentAi.fill.reading')}
        </div>
      )}

      {hasFiles ? (
        <>
          <div className="grid grid-cols-3 gap-2">
            {files.map((file, index) => {
              const isImg = file.type.startsWith('image/')
              const isPdf = file.type === 'application/pdf'
              const ext = file.name.includes('.') ? file.name.split('.').pop()!.toUpperCase() : 'FILE'

              return (
                <div
                  key={`${file.name}-${index}`}
                  className="group relative rounded-xl overflow-hidden ring-1 ring-border hover:ring-border/80 hover:shadow-md hover:shadow-black/5"
                >
                  <div className="aspect-square bg-muted/50 flex items-center justify-center overflow-hidden relative">
                    {isImg ? (
                      <img
                        src={URL.createObjectURL(file)}
                        alt={file.name}
                        className="w-full h-full object-cover"
                        onLoad={(e) => URL.revokeObjectURL((e.target as HTMLImageElement).src)}
                      />
                    ) : (
                      <div className="flex flex-col items-center gap-2">
                        <div className={`w-12 h-14 rounded-lg flex items-center justify-center ${isPdf ? 'bg-red-500/10' : 'bg-muted'
                          }`}>
                          <FileText size={24} className={isPdf ? 'text-red-500' : 'text-muted-foreground'} />
                        </div>
                        <span className="text-[10px] font-semibold tracking-widest text-muted-foreground/70 uppercase">
                          {ext}
                        </span>
                      </div>
                    )}
                  </div>

                  {/* Remove button */}
                  <div className="absolute start-0 end-0 bottom-[44px] flex items-center justify-center gap-1 px-2 py-1.5 opacity-0 translate-y-1 group-hover:opacity-100 group-hover:translate-y-0 transition-all duration-200">
                    <div className="flex items-center gap-1 bg-background/90 dark:bg-card/90 backdrop-blur-sm rounded-lg ring-1 ring-border/50 shadow-lg shadow-black/10 px-1 py-0.5">
                      {onRead && canRead?.(file) && (
                        <button
                          type="button"
                          className="p-1.5 rounded-md text-muted-foreground hover:text-primary hover:bg-primary/10 cursor-pointer transition-colors disabled:opacity-50"
                          onClick={() => onRead(file)}
                          disabled={reading}
                          title={t('documentAi.fill.read')}
                          aria-label={t('documentAi.fill.read')}
                        >
                          <ScanText size={14} />
                        </button>
                      )}
                      <button
                        type="button"
                        className="p-1.5 rounded-md text-muted-foreground hover:text-destructive hover:bg-destructive/10 cursor-pointer transition-colors"
                        onClick={() => onRemove(index)}
                        title={t('common.delete')}
                      >
                        <X size={14} />
                      </button>
                    </div>
                  </div>

                  <div className="px-3 py-2.5 bg-card">
                    <p className="text-[12px] font-medium truncate leading-tight" title={file.name}>
                      {file.name}
                    </p>
                    <p className="text-[10px] text-muted-foreground mt-1 leading-tight">
                      {formatFileSize(file.size)}
                    </p>
                  </div>
                </div>
              )
            })}
          </div>

          {!atMax && (
            <button
              type="button"
              className={`w-full mt-2 rounded-lg border-2 border-dashed py-3 flex items-center justify-center gap-2 cursor-pointer transition-all duration-200 ${dragOver
                  ? 'border-primary bg-primary/5'
                  : 'border-border hover:border-muted-foreground/40 hover:bg-muted/30'
                }`}
              onDragOver={(e) => { e.preventDefault(); onDragOver() }}
              onDragLeave={onDragLeave}
              onDrop={onDrop}
              onClick={() => fileInputRef.current?.click()}
            >
              <Plus size={14} className="text-muted-foreground" />
              <span className="text-xs text-muted-foreground">{t('transactions.attachmentsUpload')}</span>
            </button>
          )}
        </>
      ) : (
        <div
          className={`rounded-xl border-2 border-dashed py-6 px-4 text-center transition-all cursor-pointer ${dragOver ? 'border-primary bg-primary/5' : 'border-border hover:border-muted-foreground/40'
            }`}
          onDragOver={(e) => { e.preventDefault(); onDragOver() }}
          onDragLeave={onDragLeave}
          onDrop={onDrop}
          onClick={() => fileInputRef.current?.click()}
        >
          <div className="flex flex-col items-center gap-2">
            <div className="w-8 h-8 rounded-full bg-muted flex items-center justify-center">
              <Upload size={14} className="text-muted-foreground" />
            </div>
            <span className="text-xs text-muted-foreground">{t('transactions.attachmentsUpload')}</span>
          </div>
        </div>
      )}

      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={allowedExtensions.map(ext => `.${ext}`).join(',')}
        onChange={onFileChange}
        className="hidden"
      />
    </div>
  )
}
