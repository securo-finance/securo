/** The rules matching follows, shown and editable.
 *
 *  Sits under the categorization rules because it is the same promise made
 *  twice: the software decides things about your money, and you get to see
 *  the decision and disagree with it. Matching used to be numbers buried in
 *  a module; this is those numbers, with a name and a switch.
 *
 *  Two things this screen deliberately is not. It is not an open-ended
 *  condition builder like the rules above it: matching runs on a fixed set
 *  of signals, and offering fields the engine cannot read would be a lie
 *  told in a nice font. And it is not a list stored in the database: what
 *  you see is what we ship with whatever you changed applied over it, so a
 *  rule you never touched keeps improving when we improve it.
 */
import { useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import {
  reconciliation as reconciliationApi,
  accounts as accountsApi,
  payees as payeesApi,
} from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { unreadableAmount, type AmountBounds } from '@/lib/amount-bounds'
import { MAX_STORED_AMOUNT } from '@/lib/amount-field'
import { formatAmountInput, localeSeparators } from '@/lib/format'
import { useAmountNotation } from '@/hooks/use-amount-reader'
import { useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { Hint } from '@/components/ui/tooltip'
import { iconAction, iconDanger } from '@/lib/icon-action'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import type {
  Account,
  Payee,
  Trigger,
  ReconciliationConditions,
  ReconciliationNode,
  ReconciliationPolicyFile,
  ReconciliationRule,
} from '@/types'
import { Plus, RotateCcw, Trash2, Zap, HelpCircle, ChevronUp, ChevronDown, Download, Upload } from 'lucide-react'
import { cn } from '@/lib/utils'
import { ACCOUNT_TYPE_CONFIG } from '@/lib/account-type-config'
import { getAccountName } from '@/lib/account-utils'
import { DeleteConfirmationDialog } from '@/components/delete-confirmation-dialog'

/** Names for the rules we ship. Kept here rather than sent by the API so
 *  they follow the reader's language, and so a rule someone edited does not
 *  freeze its label in whatever language it was edited in. */
const SHIPPED_NAME: Record<string, string> = {
  same_client_exact: 'reconciliation.rule.sameClientExact',
  same_client_net_of_withholding: 'reconciliation.rule.netOfWithholding',
  exact_amount_any_client: 'reconciliation.rule.exactAmountAnyClient',
  same_client_part_payment: 'reconciliation.rule.partPayment',
  same_client_several_invoices: 'reconciliation.rule.severalInvoices',
  similar_description: 'reconciliation.rule.similarDescription',
  same_account_exact: 'reconciliation.rule.sameAccountExact',
  destination_named_in_description: 'reconciliation.rule.destinationNamed',
  exact_amount_nearby: 'reconciliation.rule.exactAmountNearby',
  close_amount_wider_window: 'reconciliation.rule.closeAmountWiderWindow',
}

/** What the file says it is. A categorization export dropped into the
 *  matching importer would otherwise arrive as a file with no rules in
 *  it and look like it worked. */
const POLICY_FORMAT = 'securo-reconciliation-rules'

const NODE_TITLE: Record<string, string> = {
  'reconciliation.match_transfer': 'reconciliation.node.transfers',
  'reconciliation.match_invoice': 'reconciliation.node.invoices',
  'reconciliation.match_recurring': 'reconciliation.node.recurring',
}

const NODE_HINT: Record<string, string> = {
  'reconciliation.match_transfer': 'reconciliation.node.transfersHint',
  'reconciliation.match_invoice': 'reconciliation.node.invoicesHint',
  'reconciliation.match_recurring': 'reconciliation.node.recurringHint',
}

/** What each set is called when it is a card of its own, rather than a
 *  strip inside one. A strip could lean on the heading above it for the
 *  word *rules*; a card has to carry its own name, and it has to say
 *  what it decides rather than which machinery decides it. */
const CARD_TITLE: Record<string, string> = {
  'reconciliation.match_transfer': 'reconciliation.card.transfers',
  'reconciliation.match_invoice': 'reconciliation.card.invoices',
  'reconciliation.match_recurring': 'reconciliation.card.recurring',
}

const CARD_HINT: Record<string, string> = {
  'reconciliation.match_transfer': 'reconciliation.card.transfersHint',
  'reconciliation.match_invoice': 'reconciliation.card.invoicesHint',
  'reconciliation.match_recurring': 'reconciliation.card.recurringHint',
}

/** The whole order with two entries exchanged.
 *
 *  Returns every id, not the pair that moved, because that is what the
 *  API takes, and for a good reason: an order where some rules are
 *  placed and the rest fall back to wherever we shipped them reads fine
 *  today and quietly rearranges the day a new default is inserted. */
function swap(rules: ReconciliationRule[], from: number, to: number): string[] {
  const ids = rules.map((rule) => rule.id)
  const moved = ids.splice(from, 1)[0]
  ids.splice(to, 0, moved)
  return ids
}


function SectionCard({ children }: { children: React.ReactNode }) {
  return (
    <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
      {children}
    </div>
  )
}

/** One rule in a sentence, built from the signals it actually consults.
 *
 *  Written out rather than shown as a form on the row because the question
 *  a reader arrives with is "why did this match", and a sentence answers it
 *  where a grid of numbers does not. */
/** Several words mean *any of them*, so they read as a list and are typed
 *  as one. Commas rather than a repeater: somebody adding a fourth
 *  acquirer types four more characters instead of finding a button. */
function joinWords(value: string | string[] | undefined): string {
  if (!value) return ''
  return Array.isArray(value) ? value.join(', ') : value
}

/** A text field whose value is a list.
 *
 *  It holds what is being typed, not the split result read back. Splitting
 *  on every keystroke and re-joining ate the separator: a word followed by
 *  a comma became one word, which rendered back without the comma, so the
 *  next letter landed against it and three names arrived as one.
 */
/** The currency list, held as text while it is being typed.

 *  Same problem `WordsInput` solves, and the same shape of answer. A code
 *  is only a code at three letters, so deriving the field's value from
 *  the rule meant the first two keystrokes filtered away to nothing and
 *  the input emptied itself: `BRL` could not be typed at all. What is
 *  shown is what was typed; what is stored is what parses.
 */
function CodesInput({
  className,
  placeholder,
  value,
  onChange,
}: {
  className: string
  placeholder: string
  value: string[] | undefined
  onChange: (next: string[] | undefined) => void
}) {
  const settled = (value ?? []).join(', ')
  const [text, setText] = useState(settled)
  const [seed, setSeed] = useState(settled)

  const parse = (raw: string) => {
    const codes = raw
      .split(',')
      .map((code) => code.trim().toUpperCase())
      .filter((code) => code.length === 3)
    return codes.length ? codes : undefined
  }

  // Reseeded only when the rule changed underneath, never from our own
  // keystrokes.
  if (seed !== settled) {
    setSeed(settled)
    if ((parse(text) ?? []).join(', ') !== settled) setText(settled)
  }

  return (
    <input
      className={className}
      placeholder={placeholder}
      value={text}
      onChange={(event) => {
        setText(event.target.value)
        onChange(parse(event.target.value))
      }}
    />
  )
}

function WordsInput({
  className,
  placeholder,
  value,
  onChange,
}: {
  className: string
  placeholder: string
  value: string | string[] | undefined
  onChange: (next: string | string[] | undefined) => void
}) {
  const settled = joinWords(value)
  const [text, setText] = useState(settled)
  const [seed, setSeed] = useState(settled)

  // Reseeded only when the rule changed underneath, never from our own
  // keystrokes: what distinguishes the two is whether the text still
  // splits to what the rule holds.
  if (seed !== settled) {
    setSeed(settled)
    if (joinWords(splitWords(text)) !== settled) setText(settled)
  }

  return (
    <input
      className={className}
      placeholder={placeholder}
      value={text}
      onChange={(event) => {
        setText(event.target.value)
        onChange(splitWords(event.target.value))
      }}
    />
  )
}

function splitWords(raw: string): string | string[] | undefined {
  const words = raw
    .split(',')
    .map((word) => word.trim())
    .filter(Boolean)
  if (words.length === 0) return undefined
  // One word stays a string, so a rule nobody meant to change does not
  // arrive at the server looking different from what we ship.
  return words.length === 1 ? words[0] : words
}

function conditionSummary(
  when: ReconciliationConditions & { trigger?: Trigger },
  t: (key: string, opts?: Record<string, unknown>) => string,
  names: { accounts: Account[]; payees: Payee[] },
): string {
  const parts: string[] = []

  // The moment first, because it is the question the old summary could
  // not answer: does this fire when money lands, or when the document is
  // written? "Both" says nothing worth a word, so it says nothing.
  if (when.trigger === 'invoice_issued') parts.push(t('reconciliation.cond.onIssue'))
  else if (when.trigger === 'money_arrives') parts.push(t('reconciliation.cond.onArrival'))

  // Then the scope filters, which answer "does this even apply?" before
  // the question of how closely the pair has to fit.
  if (when.accounts?.in?.length) {
    parts.push(
      t('reconciliation.cond.accounts', {
        names: when.accounts.in
          .map((id) => {
            const account = names.accounts.find((a) => a.id === id)
            return account ? getAccountName(account) : '?'
          })
          .join(', '),
      }),
    )
  }
  if (when.payees?.in?.length) {
    parts.push(
      t('reconciliation.cond.payees', {
        names: when.payees.in
          .map((id) => names.payees.find((p) => p.id === id)?.name ?? '?')
          .join(', '),
      }),
    )
  }
  if (when.direction && when.direction !== 'any') {
    parts.push(
      t(when.direction === 'credit'
        ? 'reconciliation.cond.moneyIn'
        : 'reconciliation.cond.moneyOut'),
    )
  }
  if (when.currency?.foreign) parts.push(t('reconciliation.cond.foreign'))
  if (when.currency?.in?.length)
    parts.push(t('reconciliation.cond.currencyIn', { codes: when.currency.in.join(', ') }))
  if (when.amount?.min) parts.push(t('reconciliation.cond.atLeast', { value: when.amount.min }))
  if (when.amount?.max) parts.push(t('reconciliation.cond.atMost', { value: when.amount.max }))
  if (when.text?.contains)
    parts.push(t('reconciliation.cond.textContains', { text: joinWords(when.text.contains) }))
  if (when.text?.not_contains)
    parts.push(t('reconciliation.cond.textExcludes', { text: joinWords(when.text.not_contains) }))

  if (when.counterparty === 'same_payee') parts.push(t('reconciliation.cond.samePayee'))
  if (when.same_account) parts.push(t('reconciliation.cond.sameAccount'))
  if (when.different_account) parts.push(t('reconciliation.cond.differentAccount'))
  if (when.account_types?.length)
    parts.push(
      t('reconciliation.cond.accountTypes', {
        kinds: when.account_types
          .map((kind) => t(ACCOUNT_TYPE_CONFIG[kind]?.label ?? kind))
          .join(', '),
      }),
    )
  if (when.account_name_in_description)
    parts.push(t('reconciliation.cond.accountNamed'))

  if (when.amount?.match === 'exact') parts.push(t('reconciliation.cond.amountExact'))
  else if (when.amount?.match === 'tolerance')
    parts.push(t('reconciliation.cond.amountTolerance', { percent: when.amount.percent }))
  else if (when.amount?.match === 'ratio')
    parts.push(t('reconciliation.cond.amountRatio'))
  else if (when.amount?.match === 'partial')
    parts.push(t('reconciliation.cond.amountPartial'))
  else if (when.amount?.match === 'set')
    parts.push(
      t('reconciliation.cond.amountSet', { count: when.amount.max_invoices ?? 6 }),
    )

  if (when.date)
    parts.push(
      t('reconciliation.cond.window', {
        before: when.date.before_days,
        after: when.date.after_days,
      }),
    )

  if (when.description_similarity)
    parts.push(
      t('reconciliation.cond.similarity', { min: when.description_similarity.min }),
    )

  // Last, because both answer the same question and it is the one asked
  // after everything else has already fitted: several candidates got
  // this far, now what?
  if (when.tie_break === 'closest_date') parts.push(t('reconciliation.cond.closestDate'))
  if (when.unique_candidate) parts.push(t('reconciliation.cond.uniqueCandidate'))

  return parts.join(' · ') || t('reconciliation.cond.none')
}

function OutcomeBadge({ outcome }: { outcome: 'link' | 'suggest' }) {
  const { t } = useTranslation()
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1 text-[10px] font-semibold px-1.5 py-0.5 rounded-full',
        outcome === 'link'
          ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300'
          : 'bg-amber-50 text-amber-700 dark:bg-amber-950 dark:text-amber-300',
      )}
    >
      {outcome === 'link' ? <Zap size={10} /> : <HelpCircle size={10} />}
      {t(outcome === 'link' ? 'reconciliation.outcome.link' : 'reconciliation.outcome.suggest')}
    </span>
  )
}

/** One of the three questions a rule answers, with its heading.
 *
 *  The form used to be a flat list, and two of its fields were both called
 *  "Amount": one asking how close the payment must be to the invoice, the
 *  other asking which payments the rule looks at. Same word, different
 *  question, twenty pixels apart. Splitting them under headings is not
 *  decoration: it is the difference between a form you can read and one
 *  you have to already understand. */
function Step({
  index,
  title,
  hint,
  children,
}: {
  index: number
  title: string
  hint?: string
  children: React.ReactNode
}) {
  return (
    <section className="rounded-lg border border-border">
      <header className="px-3 py-2 bg-muted/40 border-b border-border rounded-t-lg">
        <p className="text-sm font-semibold text-foreground">
          <span className="text-muted-foreground me-1.5">{index}.</span>
          {title}
        </p>
        {hint && <p className="text-xs text-muted-foreground mt-0.5">{hint}</p>}
      </header>
      <div className="p-3 space-y-3">{children}</div>
    </section>
  )
}


/** Pick none, one, or several: accounts or clients.
 *
 *  Checkboxes rather than a multi-select control because the list is short
 *  and the state that matters is "nothing chosen", which a native
 *  multi-select renders as an empty box that reads like a mistake. Here it
 *  reads as a sentence: *any account*. */
function MultiPicker({
  options,
  selected,
  onChange,
  empty,
}: {
  options: { id: string; label: string }[]
  selected: string[]
  onChange: (ids: string[]) => void
  empty: string
}) {
  if (options.length === 0) return null
  return (
    <div className="mt-0.5 max-h-32 overflow-y-auto rounded-md border border-input divide-y divide-border">
      {selected.length === 0 && (
        <p className="px-3 py-1.5 text-xs text-muted-foreground italic">{empty}</p>
      )}
      {options.map((option) => (
        <label
          key={option.id}
          className="flex items-center gap-2 px-3 py-1.5 text-sm cursor-pointer hover:bg-muted"
        >
          <input
            type="checkbox"
            checked={selected.includes(option.id)}
            onChange={(e) =>
              onChange(
                e.target.checked
                  ? [...selected, option.id]
                  : selected.filter((id) => id !== option.id),
              )
            }
          />
          <span className="truncate">{option.label}</span>
        </label>
      ))}
    </div>
  )
}


interface EditorProps {
  open: boolean
  node: string
  rule: ReconciliationRule | null
  onClose: () => void
}

const EMPTY: ReconciliationConditions = {
  counterparty: 'any',
  amount: { match: 'exact' },
  date: { before_days: 5, after_days: 30 },
}

const TRANSFER_NODE = 'reconciliation.match_transfer'

type NumberField = 'min' | 'max' | 'percent' | 'similarity'

const NUMBER_BOUNDS: Record<NumberField, AmountBounds> = {
  min: { min: 0, max: MAX_STORED_AMOUNT },
  max: { min: 0, max: MAX_STORED_AMOUNT },
  percent: { places: 6, min: 0 },
  similarity: { places: 6, min: 0 },
}

const NUMBER_EXAMPLE: Record<NumberField, number> = { min: 1234.56, max: 1234.56, percent: 2.5, similarity: 0.85 }

/** What a brand new rule starts as, which is not the same in every set.
 *
 *  A transfer is by definition money crossing between two accounts, so a
 *  rule written here without `different_account` is not a loose transfer
 *  rule: it is one that would pair a debit and a credit sitting on the
 *  *same* account, which is never a transfer and is sometimes a
 *  correction. The window starts at the two days the shipped rules use
 *  rather than the month an invoice is allowed, because a transfer that
 *  takes a month did not happen. */
function blankFor(node: string): ReconciliationConditions {
  if (node !== TRANSFER_NODE) return EMPTY
  return {
    different_account: true,
    amount: { match: 'exact' },
    date: { before_days: 2, after_days: 2 },
    tie_break: 'closest_date',
    unique_candidate: true,
  }
}

function RuleEditor({ open, node, rule, onClose }: EditorProps) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const creating = rule === null

  const { data: accountList = [] } = useQuery<Account[]>({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
  })
  const { data: payeeList = [] } = useQuery<Payee[]>({
    queryKey: ['payees'],
    queryFn: () => payeesApi.list(),
  })

  const [name, setName] = useState(rule?.name ?? '')
  const [outcome, setOutcome] = useState<'link' | 'suggest'>(rule?.outcome ?? 'suggest')
  // A transfer rule runs at any moment, because both its legs are money
  // moving. Seeding a new one with 'both' keeps the field it cannot show
  // from sending a value that would quietly narrow it.
  const [trigger, setTrigger] = useState<Trigger>(
    rule?.trigger ?? (node === TRANSFER_NODE ? 'both' : 'money_arrives'),
  )
  const [when, setWhen] = useState<ReconciliationConditions>(rule?.when ?? blankFor(node))

  // Typed and read in the workspace number format: "2,5" in pt-BR.
  const id = useId()
  const notation = useAmountNotation()
  const separators = localeSeparators(notation.locale)
  const [typed, setTyped] = useState<Partial<Record<NumberField, string>>>({})

  // The dialog is mounted once and reused, so it has to be re-seeded
  // whenever it opens, and the seed has to be *forgotten* when it closes.
  // Without the second half, reopening the same rule after cancelling
  // shows the abandoned edits as though they had been saved, which is a
  // worse lie than losing them: the screen would claim a threshold the
  // engine is not running.
  const [seeded, setSeeded] = useState<string | null>(null)
  const key = `${node}:${rule?.id ?? 'new'}`
  if (!open && seeded !== null) setSeeded(null)
  if (open && seeded !== key) {
    setSeeded(key)
    setName(rule?.name ?? '')
    setOutcome(rule?.outcome ?? 'suggest')
    setTrigger(rule?.trigger ?? (node === TRANSFER_NODE ? 'both' : 'money_arrives'))
    setWhen(rule?.when ?? blankFor(node))
    setTyped({})
  }

  const save = useMutation({
    mutationFn: async () => {
      if (creating) {
        return reconciliationApi.createRule({ node, name, outcome, trigger, when })
      }
      return reconciliationApi.updateRule(node, rule.id, { outcome, trigger, when })
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['reconciliation-rules'] })
      toast.success(t('reconciliation.saved'))
      onClose()
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const amountMatch = when.amount?.match ?? 'exact'

  /** One labelled control inside a step. Keeps the two amount questions
   *  visually distinct even though both are about money. */
  const field = (label: string, hint: string | null, control: React.ReactNode) => (
    <div>
      <Label>{label}</Label>
      {hint && <p className="text-xs text-muted-foreground mt-0.5 mb-1.5">{hint}</p>}
      <div className={hint ? '' : 'mt-1'}>{control}</div>
    </div>
  )

  const inputClass =
    'w-full px-3 py-2 text-sm border border-input rounded-md bg-background'

  /** Null when the text does not read as a number. */
  const readNumber = (key: NumberField, text: string): string | null => {
    if (text.trim() === '') return ''
    const bounds = NUMBER_BOUNDS[key]
    const decimals = text.trim().split(separators.decimal)[1]?.replace(/0+$/, '') ?? ''
    if (decimals.length > (bounds.places ?? 2) || unreadableAmount(text, notation.locale, bounds)) return null
    const value = notation.read(text)
    return value === null ? null : String(value)
  }
  const unreadable = (key: NumberField) => readNumber(key, typed[key] ?? '') === null
  const anyUnreadable = (Object.keys(typed) as NumberField[]).some(unreadable)

  const numberInput = (
    key: NumberField,
    saved: string | undefined,
    onRead: (next: string) => void,
    props: { className: string; placeholder?: string; 'aria-label'?: string },
  ) => (
    <input
      inputMode="decimal"
      {...props}
      value={typed[key] ?? saved?.replace('.', separators.decimal) ?? ''}
      onChange={(e) => {
        setTyped({ ...typed, [key]: e.target.value })
        const next = readNumber(key, e.target.value)
        if (next !== null) onRead(next)
      }}
      aria-invalid={unreadable(key) || undefined}
      aria-describedby={unreadable(key) ? `${id}-${key}-error` : undefined}
    />
  )

  const numberError = (key: NumberField) =>
    unreadable(key) && (
      <p id={`${id}-${key}-error`} role="alert" className="text-xs text-destructive mt-1">
        {t('common.invalidAmount', { example: formatAmountInput(NUMBER_EXAMPLE[key], notation.locale) })}
      </p>
    )

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      {/* Capped and scrolled, with the actions outside the scrolling part.
          A rule with every section open is taller than a laptop viewport,
          and a dialog whose Save button is below the fold with nothing to
          scroll is a dialog you cannot save from. */}
      <DialogContent className="max-w-lg max-h-[85vh] flex flex-col">
        <DialogHeader>
          <DialogTitle>
            {creating
              ? t('reconciliation.newRule')
              : rule?.name || t(SHIPPED_NAME[rule?.id ?? ''] ?? 'reconciliation.rule.unknown')}
          </DialogTitle>
        </DialogHeader>

        {/* Three questions, in the order a person asks them: when does this
            run, which money does it look at, and what counts as a match.
            The old flat list had two fields called "Amount" twenty pixels
            apart: one about how close the payment must be to the invoice,
            one about which payments the rule looks at. Same word, different
            question. */}
        <div className="space-y-4 flex-1 overflow-y-auto -mx-1 px-1">
          <Step index={1} title={t('reconciliation.step.what')}>
            {creating &&
              field(
                t('reconciliation.field.name'),
                null,
                <input
                  className={inputClass}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder={t('reconciliation.field.namePlaceholder')}
                />,
              )}

            {/* Not for transfers. The two moments are *money arrived* and
                *a document was written*, and a transfer has only the
                first: both its legs are money moving, and there is no
                document to look back from. Offering the choice would be
                offering a radio button whose second option can never be
                the right answer. */}
            {node !== TRANSFER_NODE &&
              field(
              t('reconciliation.field.trigger'),
              t('reconciliation.field.triggerHint'),
              <div className="space-y-1.5">
                {(['money_arrives', 'invoice_issued', 'both'] as const).map((value) => (
                  <label
                    key={value}
                    className={cn(
                      'flex items-start gap-2 px-3 py-2 rounded-md border cursor-pointer transition-colors',
                      trigger === value
                        ? 'border-primary bg-primary/5'
                        : 'border-input hover:bg-muted',
                    )}
                  >
                    <input
                      type="radio"
                      className="mt-1"
                      checked={trigger === value}
                      onChange={() => setTrigger(value)}
                    />
                    <span>
                      <span className="text-sm font-medium block">
                        {t(`reconciliation.trigger.${value}`)}
                      </span>
                      <span className="text-xs text-muted-foreground">
                        {t(`reconciliation.trigger.${value}Hint`)}
                      </span>
                    </span>
                  </label>
                ))}
              </div>,
            )}

            {field(
              t('reconciliation.field.outcome'),
              t('reconciliation.field.outcomeHint'),
              <div className="flex gap-2">
                {(['link', 'suggest'] as const).map((value) => (
                  <button
                    key={value}
                    type="button"
                    onClick={() => setOutcome(value)}
                    className={cn(
                      'flex-1 px-3 py-2 rounded-md text-sm font-medium border transition-colors',
                      outcome === value
                        ? 'bg-primary text-primary-foreground border-primary'
                        : 'bg-background border-input text-muted-foreground hover:text-foreground',
                    )}
                  >
                    {t(
                      value === 'link'
                        ? 'reconciliation.outcome.link'
                        : 'reconciliation.outcome.suggest',
                    )}
                  </button>
                ))}
              </div>,
            )}
          </Step>

          <Step
            index={2}
            title={t('reconciliation.step.which')}
            hint={t('reconciliation.step.whichHint')}
          >
            {field(
              t('reconciliation.field.accounts'),
              null,
              <MultiPicker
                options={accountList.map((a) => ({ id: a.id, label: getAccountName(a) }))}
                selected={when.accounts?.in ?? []}
                onChange={(ids) =>
                  setWhen({ ...when, accounts: ids.length ? { in: ids } : undefined })
                }
                empty={t('reconciliation.field.anyAccount')}
              />,
            )}

            {field(
              t('reconciliation.field.payees'),
              null,
              <MultiPicker
                options={payeeList.map((p) => ({ id: p.id, label: p.name }))}
                selected={when.payees?.in ?? []}
                onChange={(ids) =>
                  setWhen({ ...when, payees: ids.length ? { in: ids } : undefined })
                }
                empty={t('reconciliation.field.anyPayee')}
              />,
            )}

            {field(
              t('reconciliation.field.direction'),
              null,
              <select
                className={inputClass}
                value={when.direction ?? 'any'}
                onChange={(e) =>
                  setWhen({
                    ...when,
                    direction: e.target.value as 'any' | 'credit' | 'debit',
                  })
                }
              >
                <option value="any">{t('reconciliation.direction.any')}</option>
                <option value="credit">{t('reconciliation.direction.in')}</option>
                <option value="debit">{t('reconciliation.direction.out')}</option>
              </select>,
            )}

            {field(
              t('reconciliation.field.currencyScope'),
              null,
              <>
                <CodesInput
                  // Only what was typed is shouted. Uppercasing the
                  // placeholder too turns a hint into an instruction.
                  className={`${inputClass} [&:not(:placeholder-shown)]:uppercase`}
                  placeholder={t('reconciliation.field.currencyPlaceholder')}
                  value={when.currency?.in}
                  onChange={(codes) =>
                    setWhen({
                      ...when,
                      currency: {
                        ...(when.currency ?? { conversion: 'reject' }),
                        in: codes,
                      },
                    })
                  }
                />
                <label className="flex items-center gap-2 mt-1.5 text-xs text-muted-foreground cursor-pointer">
                  <input
                    type="checkbox"
                    checked={!!when.currency?.foreign}
                    onChange={(e) =>
                      setWhen({
                        ...when,
                        currency: {
                          ...(when.currency ?? { conversion: 'reject' }),
                          foreign: e.target.checked || undefined,
                        },
                      })
                    }
                  />
                  {t('reconciliation.field.foreignOnly')}
                </label>
              </>,
            )}

            {field(
              t('reconciliation.field.amountBand'),
              t('reconciliation.field.amountBandHint'),
              <div className="flex gap-2">
                <div className="flex-1">
                  {numberInput(
                    'min',
                    when.amount?.min,
                    (next) =>
                      setWhen({
                        ...when,
                        amount: {
                          ...(when.amount ?? { match: 'exact' }),
                          min: next || undefined,
                        },
                      }),
                    { className: inputClass, placeholder: t('reconciliation.field.noMinimum') },
                  )}
                  {numberError('min')}
                </div>
                <div className="flex-1">
                  {numberInput(
                    'max',
                    when.amount?.max,
                    (next) =>
                      setWhen({
                        ...when,
                        amount: {
                          ...(when.amount ?? { match: 'exact' }),
                          max: next || undefined,
                        },
                      }),
                    { className: inputClass, placeholder: t('reconciliation.field.noMaximum') },
                  )}
                  {numberError('max')}
                </div>
              </div>,
            )}

            {field(
              t('reconciliation.field.text'),
              null,
              <>
                <WordsInput
                  className={inputClass}
                  placeholder={t('reconciliation.field.textContains')}
                  value={when.text?.contains}
                  onChange={(next) =>
                    setWhen({ ...when, text: { ...when.text, contains: next } })
                  }
                />
                <WordsInput
                  className={`${inputClass} mt-1.5`}
                  placeholder={t('reconciliation.field.textExcludes')}
                  value={when.text?.not_contains}
                  onChange={(next) =>
                    setWhen({ ...when, text: { ...when.text, not_contains: next } })
                  }
                />
                <p className="text-[11px] text-muted-foreground mt-1">
                  {t('reconciliation.field.textHint')}
                </p>
              </>,
            )}
          </Step>

          <Step
            index={3}
            title={t('reconciliation.step.match')}
            hint={t(node === TRANSFER_NODE ? 'reconciliation.step.matchHintTransfer' : 'reconciliation.step.matchHint')}
          >
            {/* The signals only a transfer has. Shown for this set alone
                because they are meaningless anywhere else: an invoice has
                no second account to be named by, and asking about credit
                cards in the invoice editor would be a field that can
                never do anything. */}
            {node === TRANSFER_NODE &&
              field(
                t('reconciliation.field.transferSignals'),
                t('reconciliation.field.transferSignalsHint'),
                <div className="space-y-1.5">
                  <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                    <input
                      type="checkbox"
                      checked={!!when.account_name_in_description}
                      onChange={(e) =>
                        setWhen({
                          ...when,
                          account_name_in_description: e.target.checked || undefined,
                        })
                      }
                    />
                    {t('reconciliation.cond.accountNamed')}
                  </label>
                  <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                    <input
                      type="checkbox"
                      checked={when.tie_break === 'closest_date'}
                      onChange={(e) =>
                        setWhen({
                          ...when,
                          tie_break: e.target.checked ? 'closest_date' : undefined,
                        })
                      }
                    />
                    {t('reconciliation.cond.closestDate')}
                  </label>
                  <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                    <input
                      type="checkbox"
                      checked={!!when.unique_candidate}
                      onChange={(e) =>
                        setWhen({
                          ...when,
                          unique_candidate: e.target.checked || undefined,
                        })
                      }
                    />
                    {t('reconciliation.cond.uniqueCandidate')}
                  </label>
                  <div className="pt-1">
                    <p className="text-xs text-muted-foreground mb-1">
                      {t('reconciliation.field.accountTypes')}
                    </p>
                    <div className="flex flex-wrap gap-x-3 gap-y-1">
                      {(Object.keys(ACCOUNT_TYPE_CONFIG) as (keyof typeof ACCOUNT_TYPE_CONFIG)[]).map(
                        (kind) => (
                          <label
                            key={kind}
                            className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer"
                          >
                            <input
                              type="checkbox"
                              checked={!!when.account_types?.includes(kind as never)}
                              onChange={(e) => {
                                const current = when.account_types ?? []
                                const next = e.target.checked
                                  ? [...current, kind as never]
                                  : current.filter((item) => item !== kind)
                                setWhen({
                                  ...when,
                                  account_types: next.length ? next : undefined,
                                })
                              }}
                            />
                            {t(ACCOUNT_TYPE_CONFIG[kind].label)}
                          </label>
                        ),
                      )}
                    </div>
                  </div>
                </div>,
              )}

            {node !== TRANSFER_NODE &&
              field(
              t('reconciliation.field.counterparty'),
              null,
              <select
                className={inputClass}
                value={when.counterparty ?? 'any'}
                onChange={(e) =>
                  setWhen({ ...when, counterparty: e.target.value as 'any' | 'same_payee' })
                }
              >
                <option value="any">{t('reconciliation.counterparty.any')}</option>
                <option value="same_payee">{t('reconciliation.counterparty.samePayee')}</option>
              </select>,
            )}

            {field(
              t('reconciliation.field.amountMatch'),
              t(node === TRANSFER_NODE ? 'reconciliation.field.amountMatchHintTransfer' : 'reconciliation.field.amountMatchHint'),
              <>
                <div className="flex gap-2">
                  <select
                    className={inputClass}
                    value={amountMatch}
                    onChange={(e) => {
                      const match = e.target.value as
                        | 'exact'
                        | 'tolerance'
                        | 'ratio'
                        | 'partial'
                        | 'set'
                      const kept = { min: when.amount?.min, max: when.amount?.max }
                      setTyped({ ...typed, percent: undefined })
                      setWhen({
                        ...when,
                        amount:
                          match === 'tolerance'
                            ? { match, percent: when.amount?.percent || '2', ...kept }
                            : match === 'partial'
                              ? {
                                  match,
                                  min_ratio: when.amount?.min_ratio ?? '0.05',
                                  max_ratio: when.amount?.max_ratio ?? '0.95',
                                  ...kept,
                                }
                              : match === 'set'
                                ? {
                                    match,
                                    max_invoices: when.amount?.max_invoices ?? 6,
                                    percent: when.amount?.percent || '0',
                                    ...kept,
                                  }
                                : { match, ...kept },
                      })
                    }}
                  >
                    <option value="exact">{t('reconciliation.amount.exact')}</option>
                    <option value="partial">{t('reconciliation.amount.partial')}</option>
                    <option value="set">{t('reconciliation.amount.set')}</option>
                    <option value="tolerance">{t('reconciliation.amount.tolerance')}</option>
                    <option value="ratio">{t('reconciliation.amount.ratio')}</option>
                  </select>
                  {amountMatch === 'tolerance' && (
                    <div className="flex items-center gap-1 shrink-0">
                      {numberInput(
                        'percent',
                        when.amount?.percent ?? '2',
                        (next) =>
                          setWhen({
                            ...when,
                            amount: {
                              ...(when.amount ?? { match: 'tolerance' }),
                              match: 'tolerance',
                              percent: next,
                            },
                          }),
                        {
                          className: 'w-20 px-3 py-2 text-sm border border-input rounded-md bg-background',
                          'aria-label': t('reconciliation.amount.tolerance'),
                        },
                      )}
                      <span className="text-sm text-muted-foreground">%</span>
                    </div>
                  )}
                </div>
                {amountMatch === 'tolerance' && numberError('percent')}
                {amountMatch === 'partial' && (
                  <p className="text-xs text-muted-foreground mt-1">
                    {t('reconciliation.amount.partialHint')}
                  </p>
                )}
                {amountMatch === 'set' && (
                  <div className="mt-1.5 space-y-1.5">
                    <p className="text-xs text-muted-foreground">
                      {t('reconciliation.amount.setHint')}
                    </p>
                    <div className="flex gap-2 items-end">
                      <label className="flex-1">
                        <span className="text-xs text-muted-foreground">
                          {t('reconciliation.amount.setMax')}
                        </span>
                        <input
                          type="number"
                          min={2}
                          max={6}
                          className={`${inputClass} mt-0.5`}
                          value={when.amount?.max_invoices ?? 6}
                          onChange={(e) =>
                            setWhen({
                              ...when,
                              amount: {
                                ...(when.amount ?? { match: 'set' }),
                                match: 'set',
                                max_invoices: Number(e.target.value),
                              },
                            })
                          }
                        />
                      </label>
                      <label className="flex-1">
                        <span className="text-xs text-muted-foreground">
                          {t('reconciliation.amount.setFee')}
                        </span>
                        <div className="flex items-center gap-1 mt-0.5">
                          {numberInput(
                            'percent',
                            when.amount?.percent ?? '0',
                            (next) =>
                              setWhen({
                                ...when,
                                amount: {
                                  ...(when.amount ?? { match: 'set' }),
                                  match: 'set',
                                  percent: next,
                                },
                              }),
                            { className: inputClass },
                          )}
                          <span className="text-sm text-muted-foreground">%</span>
                        </div>
                      </label>
                    </div>
                    {numberError('percent')}
                    <p className="text-xs text-muted-foreground">
                      {t('reconciliation.amount.setFeeHint')}
                    </p>
                  </div>
                )}
                {amountMatch === 'ratio' && (
                  <p className="text-xs text-muted-foreground mt-1">
                    {t('reconciliation.amount.ratioHint')}
                  </p>
                )}
              </>,
            )}

            {field(
              t('reconciliation.field.window'),
              t(node === TRANSFER_NODE ? 'reconciliation.field.windowHintTransfer' : 'reconciliation.field.windowHint'),
              <div className="flex gap-2">
                <div className="flex-1">
                  <span className="text-xs text-muted-foreground">
                    {t('reconciliation.field.beforeDays')}
                  </span>
                  <input
                    type="number"
                    min={0}
                    max={365}
                    className={`${inputClass} mt-0.5`}
                    value={when.date?.before_days ?? 0}
                    onChange={(e) =>
                      setWhen({
                        ...when,
                        date: {
                          before_days: Number(e.target.value),
                          after_days: when.date?.after_days ?? 0,
                        },
                      })
                    }
                  />
                </div>
                <div className="flex-1">
                  <span className="text-xs text-muted-foreground">
                    {t('reconciliation.field.afterDays')}
                  </span>
                  <input
                    type="number"
                    min={0}
                    max={365}
                    className={`${inputClass} mt-0.5`}
                    value={when.date?.after_days ?? 0}
                    onChange={(e) =>
                      setWhen({
                        ...when,
                        date: {
                          before_days: when.date?.before_days ?? 0,
                          after_days: Number(e.target.value),
                        },
                      })
                    }
                  />
                </div>
              </div>,
            )}

            {field(
              t('reconciliation.field.similarity'),
              t('reconciliation.field.similarityHint'),
              <>
                {numberInput(
                  'similarity',
                  when.description_similarity?.min,
                  (next) =>
                    setWhen({
                      ...when,
                      description_similarity: next ? { min: next } : undefined,
                    }),
                  {
                    className: 'w-28 px-3 py-2 text-sm border border-input rounded-md bg-background',
                    placeholder: t('reconciliation.field.similarityOff'),
                    'aria-label': t('reconciliation.field.similarity'),
                  },
                )}
                {numberError('similarity')}
              </>,
            )}
          </Step>
        </div>

        <div className="flex justify-end gap-2 pt-2 shrink-0 border-t border-border mt-2">
          <Button variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button onClick={() => save.mutate()} disabled={save.isPending || anyUnreadable}>
            {t('common.save')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}

export function ReconciliationRules({ canWrite }: { canWrite: boolean }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [editing, setEditing] = useState<{ node: string; rule: ReconciliationRule | null } | null>(
    null,
  )
  const [deleting, setDeleting] = useState<{
    node: string
    rule: ReconciliationRule
  } | null>(null)
  const [pending, setPending] = useState<{
    file: ReconciliationPolicyFile
    name: string
    /** Which card the file was dropped on. The import is scoped to it,
     *  so a file carrying every set cannot rewrite the invoice rules
     *  from a button sitting under *Transfers*. */
    node: string
  } | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const importTarget = useRef<string | null>(null)

  const { data: nodes } = useQuery<ReconciliationNode[]>({
    queryKey: ['reconciliation-rules'],
    queryFn: reconciliationApi.rules,
  })
  // Loaded once for the whole list rather than per row: a rule naming
  // three accounts should read as their names, not their ids.
  const { data: accountList = [] } = useQuery<Account[]>({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
  })
  const { data: payeeList = [] } = useQuery<Payee[]>({
    queryKey: ['payees'],
    queryFn: () => payeesApi.list(),
  })
  const names = { accounts: accountList, payees: payeeList }
  // The editor keeps the notation it mounts with, so it waits for the setting.
  const formatSettled = useDisplayLocaleSettled()

  // The switch moves at once and holds while the save runs; only the rule
  // being saved ignores clicks, the others stay usable. A custom rule's id
  // comes from its name, so two sets can share one: the key carries the set.
  const pendingKey = (node: string, id: string) => `${node}/${id}`
  const [toggling, setToggling] = useState<Record<string, boolean>>({})
  const toggle = useMutation({
    mutationFn: ({ node, rule }: { node: string; rule: ReconciliationRule }) =>
      reconciliationApi.updateRule(node, rule.id, { enabled: !rule.enabled }),
    onMutate: ({ node, rule }) => setToggling((prev) => ({ ...prev, [pendingKey(node, rule.id)]: !rule.enabled })),
    onSuccess: async (updated, { node, rule }) => {
      // Keep the saved state even if the refetch below fails.
      queryClient.setQueryData<ReconciliationNode[]>(['reconciliation-rules'], (old) =>
        old?.map((group) =>
          group.node !== node
            ? group
            : { ...group, rules: group.rules.map((r) => (r.id === rule.id ? { ...r, enabled: updated.enabled } : r)) },
        ),
      )
      await queryClient.invalidateQueries({ queryKey: ['reconciliation-rules'] })
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
    onSettled: (_result, _error, { node, rule }) =>
      setToggling((prev) => { const next = { ...prev }; delete next[pendingKey(node, rule.id)]; return next }),
  })

  // Moving one rule sends the whole order, because that is what the API
  // takes: an order where some rules are placed and others fall back to
  // where we shipped them reads correctly today and rearranges itself the
  // day a default is inserted.
  const move = useMutation({
    mutationFn: ({ node, ids }: { node: string; ids: string[] }) =>
      reconciliationApi.reorderRules(node, ids),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['reconciliation-rules'] }),
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const reset = useMutation({
    mutationFn: ({ node, id }: { node: string; id: string }) =>
      reconciliationApi.resetRule(node, id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['reconciliation-rules'] })
      toast.success(t('reconciliation.reset'))
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const remove = useMutation({
    mutationFn: ({ node, id }: { node: string; id: string }) =>
      reconciliationApi.deleteRule(node, id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['reconciliation-rules'] })
      setDeleting(null)
      toast.success(t('rules.deleted'))
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const exporting = useMutation({
    mutationFn: (node: string) => reconciliationApi.exportRules(node),
    onSuccess: () => toast.success(t('reconciliation.exported')),
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const importing = useMutation({
    mutationFn: ({ file, node }: { file: ReconciliationPolicyFile; node: string }) =>
      reconciliationApi.importRules(file, true, node),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ['reconciliation-rules'] })
      setPending(null)
      toast.success(t('reconciliation.imported', result))
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  async function readFile(file: File) {
    try {
      const parsed = JSON.parse(await file.text()) as ReconciliationPolicyFile
      if (parsed.format !== POLICY_FORMAT || !Array.isArray(parsed.nodes)) {
        // A categorization export dropped in here would otherwise arrive
        // as a file with no rules and look like it worked.
        toast.error(t('reconciliation.invalidImportFile'))
        return
      }
      setPending({
        file: parsed,
        name: file.name,
        node: importTarget.current ?? '',
      })
    } catch {
      toast.error(t('reconciliation.invalidImportFile'))
    }
  }

  if (!nodes) return null

  // Nothing here is live for this workspace.
  if (!nodes.some((group) => group.active)) return null

  return (
    <>
      {/* **One card per set, not one card for matching.**
       *
       *  This was one card with the sets as muted strips inside it, under
       *  a heading that said *reconciliation*. It failed the first time
       *  somebody went looking: they scanned the page for transfer rules,
       *  found a card about reconciliation, and stopped. The question
       *  they asked next is the one that settles it: *is a transfer a
       *  reconciliation?* Nobody should have to decide that to find a
       *  switch.
       *
       *  So each set is named for what it decides and carries its own
       *  frame, its own button and its own file. Transfers first, because
       *  it is the set every workspace has. */}
      {nodes.map((group) => (
        <SectionCard key={group.node}>
          <div className="px-4 sm:px-5 py-4 border-b border-border flex flex-wrap items-start justify-between gap-2">
            <div>
              <p className="text-sm font-semibold text-foreground flex items-center gap-2">
                {t(CARD_TITLE[group.node] ?? NODE_TITLE[group.node] ?? group.node)}
                {!group.active && (
                  <span className="text-[10px] font-semibold bg-muted text-muted-foreground px-1.5 py-0.5 rounded-full">
                    {t('reconciliation.node.inactive')}
                  </span>
                )}
              </p>
              <p className="text-xs text-muted-foreground mt-0.5">
                {t(CARD_HINT[group.node] ?? NODE_HINT[group.node] ?? '')}
              </p>
            </div>
            {/* A policy is worth more than one workspace. Somebody who has
                worked out how their banks actually behave should be able
                to hand that to the next machine without retyping eleven
                thresholds. Scoped to this set, so the file says what the
                heading above it says. */}
            <div className="flex items-center gap-1.5 shrink-0">
              <Hint label={t('rules.export')}>
                <Button
                  size="sm"
                  variant="outline"
                  className="gap-1.5 h-8"
                  onClick={() => exporting.mutate(group.node)}
                  disabled={exporting.isPending}
                  aria-label={t('rules.export')}
                >
                  <Download size={12} />
                  <span className="hidden sm:inline">{t('rules.export')}</span>
                </Button>
              </Hint>
              {canWrite && (
                <Hint label={t('rules.import')}>
                  <Button
                    size="sm"
                    variant="outline"
                    className="gap-1.5 h-8"
                    onClick={() => {
                      importTarget.current = group.node
                      fileInput.current?.click()
                    }}
                    disabled={importing.isPending}
                    aria-label={t('rules.import')}
                  >
                    <Upload size={12} />
                    <span className="hidden sm:inline">{t('rules.import')}</span>
                  </Button>
                </Hint>
              )}
              {canWrite && (
                // Last and solid, the same place, shape and word as on
                // the categorization card above.
                <Hint label={t('rules.add')}>
                  <Button
                    size="sm"
                    className="gap-1.5 h-8"
                    onClick={() => setEditing({ node: group.node, rule: null })}
                    aria-label={t('rules.add')}
                  >
                    <Plus size={13} />
                    <span className="hidden sm:inline">{t('rules.add')}</span>
                  </Button>
                </Hint>
              )}
            </div>
          </div>

          <div className="divide-y divide-border">
            {group.rules.map((rule, index) => (
              <div
                key={rule.id}
                className={cn(
                  'px-4 sm:px-5 py-3 hover:bg-muted transition-colors',
                  canWrite && 'cursor-pointer',
                  !(toggling[pendingKey(group.node, rule.id)] ?? rule.enabled) && 'opacity-55',
                )}
                onClick={() => { if (canWrite) setEditing({ node: group.node, rule }) }}
              >
                <div className="flex items-start justify-between gap-4">
                  {/* The position, shown because it *is* the mechanism: the
                      first rule that matches wins, so a band like "link
                      under 2%, ask between 2 and 5" is one rule placed
                      above another with no lower bound written anywhere.
                      An order you cannot see is a rule you cannot reason
                      about. */}
                  <div className="flex flex-col items-center shrink-0 pt-0.5">
                    <span className="text-xs font-semibold text-muted-foreground tabular-nums w-5 text-center">
                      {index + 1}
                    </span>
                    {canWrite && group.rules.length > 1 && (
                      <div
                        className="flex flex-col -space-y-1 mt-0.5"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <Hint label={t('reconciliation.moveUp')}>
                          <button
                            aria-label={t('reconciliation.moveUp')}
                            className={cn('p-0.5', iconAction)}
                            disabled={index === 0 || move.isPending}
                            onClick={() =>
                              move.mutate({ node: group.node, ids: swap(group.rules, index, index - 1) })
                            }
                          >
                            <ChevronUp size={13} />
                          </button>
                        </Hint>
                        <Hint label={t('reconciliation.moveDown')}>
                          <button
                            aria-label={t('reconciliation.moveDown')}
                            className={cn('p-0.5', iconAction)}
                            disabled={index === group.rules.length - 1 || move.isPending}
                            onClick={() =>
                              move.mutate({ node: group.node, ids: swap(group.rules, index, index + 1) })
                            }
                          >
                            <ChevronDown size={13} />
                          </button>
                        </Hint>
                      </div>
                    )}
                  </div>

                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2 mb-1 flex-wrap">
                      <p className="text-sm font-semibold text-foreground">
                        {rule.name || t(SHIPPED_NAME[rule.id] ?? 'reconciliation.rule.unknown')}
                      </p>
                      <OutcomeBadge outcome={rule.outcome} />
                      {rule.customised && (
                        <span className="text-[10px] font-semibold bg-sky-50 text-sky-700 dark:bg-sky-950 dark:text-sky-300 px-1.5 py-0.5 rounded-full">
                          {t(
                            rule.origin === 'custom'
                              ? 'reconciliation.yours'
                              : 'reconciliation.changed',
                          )}
                        </span>
                      )}
                      {!(toggling[pendingKey(group.node, rule.id)] ?? rule.enabled) && (
                        <span className="text-[10px] font-semibold bg-muted text-muted-foreground px-1.5 py-0.5 rounded-full">
                          {t('rules.inactive')}
                        </span>
                      )}
                    </div>
                    <p className="text-xs text-muted-foreground font-mono truncate">
                      {conditionSummary({ ...rule.when, trigger: rule.trigger }, t, names)}
                    </p>
                  </div>

                  {canWrite && (
                    <div
                      className="flex items-center gap-1 shrink-0"
                      onClick={(e) => e.stopPropagation()}
                    >
                      {/* Two slots, in this order, on every rule in both
                          lists: stop it, then get rid of it. The same
                          icons in the same places, because a
                          categorization rule and a matching rule are the
                          same promise made twice and reading as two
                          unrelated features was the whole complaint. */}
                      <Hint label={t((toggling[pendingKey(group.node, rule.id)] ?? rule.enabled) ? 'rules.activeHint' : 'rules.inactiveHint')}>
                        <span className="inline-flex px-1">
                          <Switch
                            size="sm"
                            tone="success"
                            checked={toggling[pendingKey(group.node, rule.id)] ?? rule.enabled}
                            onCheckedChange={() => { if (!(pendingKey(group.node, rule.id) in toggling)) toggle.mutate({ node: group.node, rule }) }}
                            aria-label={t((toggling[pendingKey(group.node, rule.id)] ?? rule.enabled) ? 'rules.turnOff' : 'rules.turnOn')}
                          />
                        </span>
                      </Hint>
                      {/* Only where there is something to undo. Putting
                          a rule back the way we ship it and getting rid
                          of it are different wishes, and one icon for
                          both meant a workspace could restore our
                          version of a rule or keep it, and nothing
                          else. */}
                      {rule.customised && rule.origin === 'default' && (
                        <Hint label={t('reconciliation.restore')}>
                          <button
                            aria-label={t('reconciliation.restore')}
                            className={cn('p-1.5', iconAction)}
                            onClick={() => reset.mutate({ node: group.node, id: rule.id })}
                            disabled={reset.isPending}
                          >
                            <RotateCcw size={13} />
                          </button>
                        </Hint>
                      )}
                      {/* No rule we refuse to remove, ours included. A
                          matching policy decides what happens to
                          somebody's money, and a default we happen to
                          believe in is not a reason to make them keep
                          it. What we keep is the name, so the list below
                          can offer it back. */}
                      <Hint label={t('common.delete')}>
                        <button
                          aria-label={t('common.delete')}
                          className={cn('p-1.5', iconDanger)}
                          onClick={() => setDeleting({ node: group.node, rule })}
                          disabled={remove.isPending}
                        >
                          <Trash2 size={13} />
                        </button>
                      </Hint>
                    </div>
                  )}
                </div>
              </div>
            ))}

            {group.rules.length === 0 && (
              <p className="px-4 sm:px-5 py-6 text-xs text-muted-foreground text-center">
                {t('reconciliation.noneLeft')}
              </p>
            )}
          </div>

          {/* What was thrown away, and the way back. Deleting a shipped
              rule leaves a tombstone rather than a hole, so we still know
              its name, and without somewhere to show it, deleting one
              would be a trap: the row is gone from the page and there is
              nothing left to click. */}
          {group.discarded.length > 0 && (
            <div className="px-4 sm:px-5 py-2.5 bg-muted/30 border-t border-border flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="text-[11px] text-muted-foreground">
                {t('reconciliation.discarded')}
              </span>
              {group.discarded.map((gone) => (
                <Hint key={gone.id} label={t('reconciliation.restore')}>
                  <button
                    className="text-[11px] font-medium text-muted-foreground hover:text-foreground underline decoration-dotted underline-offset-2 disabled:opacity-50"
                    disabled={!canWrite || reset.isPending}
                    onClick={() => reset.mutate({ node: group.node, id: gone.id })}
                  >
                    {t(SHIPPED_NAME[gone.id] ?? 'reconciliation.rule.unknown')}
                  </button>
                </Hint>
              ))}
            </div>
          )}
        </SectionCard>
      ))}

      {/* One input for every card. Which card asked is held on a ref set
          just before the click, because the file dialog is the browser's
          and carries nothing of ours back. */}
      <input
        ref={fileInput}
        type="file"
        accept="application/json,.json"
        className="hidden"
        data-testid="reconciliation-import-input"
        onChange={(event) => {
          const file = event.target.files?.[0]
          if (file) void readFile(file)
          event.target.value = ''
        }}
      />

      <DeleteConfirmationDialog
        open={deleting !== null}
        title={t('reconciliation.confirmDeleteTitle')}
        description={t('reconciliation.confirmDeleteDescription', {
          name:
            deleting?.rule.name ||
            t(SHIPPED_NAME[deleting?.rule.id ?? ''] ?? 'reconciliation.rule.unknown'),
        })}
        isPending={remove.isPending}
        onClose={() => setDeleting(null)}
        onConfirm={() =>
          deleting && remove.mutate({ node: deleting.node, id: deleting.rule.id })
        }
      />

      {/* Asked rather than assumed. Importing replaces the matching rules
          this workspace has now (order is the mechanism here, and there
          is no correct way to interleave two orderings), so a policy
          somebody tuned is not something to overwrite on a mis-click. */}
      <Dialog open={pending !== null} onOpenChange={(open) => { if (!open) setPending(null) }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('reconciliation.importConfirmTitle')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3 text-sm text-muted-foreground">
            <p>
              {t('reconciliation.importConfirmDescription', {
                count: (pending?.file.nodes ?? []).reduce(
                  (sum, node) => sum + node.rules.length,
                  0,
                ),
                file: pending?.name ?? '',
              })}
            </p>
            <p className="font-medium text-amber-600 dark:text-amber-400">
              {t('reconciliation.importOverwriteWarning')}
            </p>
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <Button
              type="button"
              variant="outline"
              onClick={() => setPending(null)}
              disabled={importing.isPending}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() => {
                if (pending) importing.mutate({ file: pending.file, node: pending.node })
              }}
              disabled={!pending || importing.isPending}
            >
              {t('rules.confirmOverwriteImport')}
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {formatSettled && (
        <RuleEditor
          open={editing !== null}
          node={editing?.node ?? ''}
          rule={editing?.rule ?? null}
          onClose={() => setEditing(null)}
        />
      )}
    </>
  )
}
