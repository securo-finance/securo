import { useState, useMemo, useId } from 'react'
import { getAccountLabel, sortAccountsByDisplayName } from '@/lib/account-utils'
import { useTranslation } from 'react-i18next'
import { localDateString } from '@/lib/date-utils'
import { formatAmountInput, parseAmountInput } from '@/lib/format'
import { useDisplayLocale, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { useHasModule } from '@/contexts/workspace-context'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog'
import { ArrowRight, Info } from 'lucide-react'
import { PocketAllocator } from '@/components/pocket-allocator'
import { pocketAllocationsAreValid } from '@/lib/pocket-allocation-utils'
import type { Account, GoalAllocationInput } from '@/types'
import { toast } from 'sonner'

type AmountReading = { value: number | null; error: 'invalid' | 'notPositive' | null }

/**
 * A transfer amount as typed, read with the display locale's separators like
 * the transaction dialog's amount. A browser number field read it with the
 * browser's own, so "10,25" meant one amount here and another there (#2518).
 * More than two decimals is refused, as the old field's step did.
 */
function readTransferAmount(text: string, locale: string): AmountReading {
  if (text.trim() === '') return { value: null, error: null }
  const value = parseAmountInput(text, locale)
  if (value == null || Math.round(value * 100) / 100 !== value) return { value: null, error: 'invalid' }
  if (value <= 0) return { value: null, error: 'notPositive' }
  return { value, error: null }
}

export function TransferDialog({
  open,
  onClose,
  accounts,
  onSave,
  loading,
  defaultFromAccountId,
}: {
  open: boolean
  onClose: () => void
  accounts: Account[]
  onSave: (data: {
    from_account_id: string
    to_account_id: string
    amount: number
    date: string
    description: string
    notes?: string
    destination_amount?: number
    from_goal_allocations?: GoalAllocationInput[]
    to_goal_allocations?: GoalAllocationInput[]
  }) => void
  loading: boolean
  defaultFromAccountId?: string
}) {
  const { t } = useTranslation()
  const id = useId()
  const hasModule = useHasModule()
  const goalsEnabled = hasModule('goals')
  const locale = useDisplayLocale()
  // Until the number-format setting settles, the locale is only a fallback:
  // "1.000" would read as 1 under en-US and as 1000 once de-DE lands. The
  // amounts stay closed until then so a typed value never changes meaning.
  const localeSettled = useDisplayLocaleSettled()
  const sortedAccounts = useMemo(() => sortAccountsByDisplayName(accounts), [accounts])
  const firstAccountId = sortedAccounts[0]?.id ?? ''
  const [fromAccountId, setFromAccountId] = useState(defaultFromAccountId || firstAccountId)
  const [toAccountId, setToAccountId] = useState('')
  const [amount, setAmount] = useState('')
  const [date, setDate] = useState(localDateString)
  const [description, setDescription] = useState('')
  const [notes, setNotes] = useState('')
  const [destinationAmount, setDestinationAmount] = useState('')
  const [fromGoalAllocations, setFromGoalAllocations] = useState<GoalAllocationInput[]>([])
  const [toGoalAllocations, setToGoalAllocations] = useState<GoalAllocationInput[]>([])

  const [formSource, setFormSource] = useState<{ open: boolean; defaultFromAccountId?: string; firstAccountId: string } | null>(null)
  if (!formSource || formSource.open !== open || formSource.defaultFromAccountId !== defaultFromAccountId || formSource.firstAccountId !== firstAccountId) {
    setFormSource({ open, defaultFromAccountId, firstAccountId })
    if (open) {
      setFromAccountId(defaultFromAccountId || firstAccountId)
      setToAccountId('')
      setAmount('')
      setDate(localDateString())
      setDescription('')
      setNotes('')
      setDestinationAmount('')
      setFromGoalAllocations([])
      setToGoalAllocations([])
    }
  }

  const fromAccount = accounts.find((a) => a.id === fromAccountId)
  const toAccount = accounts.find((a) => a.id === toAccountId)
  const isCrossCurrency = fromAccount && toAccount && fromAccount.currency !== toAccount.currency
  const isSameAccount = fromAccountId && toAccountId && fromAccountId === toAccountId

  const availableToAccounts = sortedAccounts.filter((a) => a.id !== fromAccountId)

  const amountReading = readTransferAmount(amount, locale)
  const destinationReading = isCrossCurrency
    ? readTransferAmount(destinationAmount, locale)
    : { value: null, error: null }
  const amountErrorText = (error: AmountReading['error']) =>
    error === 'notPositive'
      ? t('transactions.amountErrors.notPositive')
      : t('common.invalidAmount', { example: formatAmountInput(1234.56, locale, 2, 2) })

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{t('transactions.transferTitle')}</DialogTitle>
        </DialogHeader>
        <form
          onSubmit={(e) => {
            e.preventDefault()
            if (!localeSettled || amountReading.value == null || destinationReading.error) return
            const parsedAmount = amountReading.value
            const parsedDestination = isCrossCurrency
              ? (destinationReading.value ?? NaN)
              : parsedAmount
            if (
              !pocketAllocationsAreValid(fromGoalAllocations, parsedAmount)
              || (toGoalAllocations.length > 0 && !pocketAllocationsAreValid(toGoalAllocations, parsedDestination))
            ) {
              toast.error(t('goals.allocationExceedsTransaction'))
              return
            }
            onSave({
              from_account_id: fromAccountId,
              to_account_id: toAccountId,
              amount: amountReading.value,
              date,
              description,
              notes: notes.trim() || undefined,
              destination_amount: destinationReading.value ?? undefined,
              from_goal_allocations: fromGoalAllocations,
              to_goal_allocations: toGoalAllocations,
            })
          }}
          className="space-y-4"
        >
          <div className="grid items-end gap-2 sm:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
            <div className="space-y-2">
              <Label htmlFor={`${id}-from-account`}>{t('transactions.transferFromAccount')}</Label>
              <select
                id={`${id}-from-account`}
                className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
                value={fromAccountId}
                onChange={(e) => {
                  setFromAccountId(e.target.value)
                  if (e.target.value === toAccountId) setToAccountId('')
                  setDestinationAmount('')
                  setFromGoalAllocations([])
                }}
                required
              >
                <option value="" disabled>{t('transactions.account')}</option>
                {sortedAccounts.map((acc) => (
                  <option key={acc.id} value={acc.id}>
                    {getAccountLabel(acc)} ({acc.currency})
                  </option>
                ))}
              </select>
            </div>
            <div className="justify-self-center sm:pb-2">
              <ArrowRight aria-hidden="true" className="size-4 rotate-90 text-muted-foreground sm:rotate-none sm:rtl:rotate-180" />
            </div>
            <div className="space-y-2">
              <Label htmlFor={`${id}-to-account`}>{t('transactions.transferToAccount')}</Label>
              <select
                id={`${id}-to-account`}
                className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
                value={toAccountId}
                onChange={(e) => {
                  setToAccountId(e.target.value)
                  setDestinationAmount('')
                  setToGoalAllocations([])
                }}
                required
              >
                <option value="" disabled>{t('transactions.account')}</option>
                {availableToAccounts.map((acc) => (
                  <option key={acc.id} value={acc.id}>
                    {getAccountLabel(acc)} ({acc.currency})
                  </option>
                ))}
              </select>
            </div>
          </div>

          {isSameAccount && (
            <div className="flex items-center gap-2 p-3 text-sm bg-destructive/10 text-destructive rounded-md">
              {t('transactions.transferSameAccount')}
            </div>
          )}

          {isCrossCurrency && (
            <div className="flex items-center gap-2 p-3 text-sm bg-blue-50 dark:bg-blue-950 border border-blue-200 dark:border-blue-800 rounded-md text-blue-700 dark:text-blue-300">
              <Info size={14} className="shrink-0" />
              {t('transactions.transferCrossCurrency')}
            </div>
          )}

          <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)] gap-3 sm:grid-cols-2 sm:gap-4">
            <div className="space-y-2">
              <Label htmlFor={`${id}-amount`}>
                {t('transactions.transferAmount')}
                {fromAccount && <span className="text-muted-foreground ms-1">({fromAccount.currency})</span>}
              </Label>
              <Input
                id={`${id}-amount`}
                type="text"
                inputMode="decimal"
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
                disabled={!localeSettled}
                placeholder={formatAmountInput(0, locale, 2, 2)}
                aria-invalid={amountReading.error ? true : undefined}
                aria-describedby={amountReading.error ? `${id}-amount-error` : undefined}
                required
              />
              {amountReading.error && (
                <p id={`${id}-amount-error`} role="alert" className="text-xs text-destructive">
                  {amountErrorText(amountReading.error)}
                </p>
              )}
            </div>
            <div className="space-y-2">
              <Label htmlFor={`${id}-date`} id={`${id}-date-label`}>{t('transactions.date')}</Label>
              <DatePickerInput
                id={`${id}-date`}
                labelledBy={`${id}-date-label`}
                value={date}
                onChange={setDate}
                className="w-full min-w-0 justify-start max-sm:gap-1.5 max-sm:px-2"
              />
            </div>
          </div>

          {isCrossCurrency && (
            <div className="space-y-2 p-3 bg-muted/50 border border-border rounded-md">
              <Label htmlFor={`${id}-destination-amount`} className="text-xs">
                {t('transactions.convertedAmount', { currency: toAccount?.currency })}
              </Label>
              <Input
                id={`${id}-destination-amount`}
                type="text"
                inputMode="decimal"
                value={destinationAmount}
                onChange={(e) => setDestinationAmount(e.target.value)}
                disabled={!localeSettled}
                placeholder={t('transactions.autoCalculated')}
                aria-invalid={destinationReading.error ? true : undefined}
                aria-describedby={destinationReading.error ? `${id}-destination-amount-error` : undefined}
              />
              {destinationReading.error && (
                <p id={`${id}-destination-amount-error`} role="alert" className="text-xs text-destructive">
                  {amountErrorText(destinationReading.error)}
                </p>
              )}
            </div>
          )}

          {goalsEnabled && (
            <>
              <PocketAllocator
                accountId={fromAccountId}
                transactionType="debit"
                transactionAmount={amountReading.value ?? 0}
                transactionStatus="posted"
                value={fromGoalAllocations}
                onChange={setFromGoalAllocations}
              />

              <PocketAllocator
                accountId={toAccountId}
                transactionType="credit"
                transactionAmount={isCrossCurrency ? (destinationReading.value ?? 0) : (amountReading.value ?? 0)}
                transactionStatus="posted"
                value={toGoalAllocations}
                onChange={setToGoalAllocations}
              />
            </>
          )}

          <div className="space-y-2">
            <Label htmlFor={`${id}-description`}>{t('transactions.transferDescription')}</Label>
            <Input
              id={`${id}-description`}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              required
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor={`${id}-notes`}>
              {t('transactions.transferNotes')}{' '}
              <span className="text-muted-foreground font-normal text-xs">({t('transactions.notesHint')})</span>
            </Label>
            <textarea
              id={`${id}-notes`}
              className="w-full border border-input rounded-md px-3 py-2 text-sm bg-card resize-none focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-0"
              rows={2}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
            />
          </div>

          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              {t('common.cancel')}
            </Button>
            <Button
              type="submit"
              disabled={
                loading || !localeSettled || !fromAccountId || !toAccountId || !!isSameAccount
                || amountReading.value == null || !!destinationReading.error
              }
            >
              {loading ? t('common.loading') : t('common.save')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
