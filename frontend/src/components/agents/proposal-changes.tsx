import { useTranslation } from 'react-i18next'
import type { TFunction } from 'i18next'
import { formatDate } from '@/lib/date-range-format'
import { formatCurrency } from '@/lib/format'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import type { ProposalData } from '@/lib/agent-proposals'
import type { PayeeTaxId } from '@/types'

interface Row {
  label: string
  /** Missing on a creation, where there is nothing to compare with. */
  before?: string
  after: string
}

interface Formats {
  t: TFunction
  dateLocale: string
  displayLocale: string
}

const EMPTY = '∅'

/** What a transaction or payee proposal changes, one field per line. */
export function ProposalChanges({ data }: { data: ProposalData }) {
  const { t } = useTranslation()
  const dateLocale = useDateLocale()
  const displayLocale = useDisplayLocale()
  const rows = proposalRows(data, { t, dateLocale, displayLocale })
  if (rows.length === 0) return null

  const cascades = data.transfer_pair?.cascades ?? []
  return (
    <div className="mt-1.5 space-y-1 text-[12px]">
      <ul className="space-y-0.5 border rounded px-2 py-1.5 bg-background/40">
        {rows.map((row) => (
          <li key={row.label} className="break-words">
            <span className="text-muted-foreground">{row.label}: </span>
            {row.before !== undefined && `${row.before} → `}
            {row.after}
          </li>
        ))}
      </ul>
      {data.derived?.estimated && (
        <p className="text-muted-foreground">{t('agents.proposal.estimatedConversion')}</p>
      )}
      {cascades.length > 0 && (
        <p className="text-muted-foreground">
          {t('agents.proposal.otherTransferSide', {
            fields: cascades.map((field) => transactionLabel(field, data, t)).join(', '),
          })}
        </p>
      )}
    </div>
  )
}

function proposalRows(data: ProposalData, formats: Formats): Row[] {
  const { t, displayLocale } = formats
  switch (data.kind) {
    case 'update_transaction':
      return transactionRows(data, formats)
    case 'create_payee':
      return Object.entries(data.proposed ?? {})
        .filter(([field]) => field !== 'name')
        .map(([field, value]) => ({ label: payeeLabel(field, t), after: payeeValue(field, value, t) }))
    case 'update_payee':
      return Object.entries(data.changes ?? {}).map(([field, value]) => ({
        label: payeeLabel(field, t),
        before: payeeValue(field, data.target?.[field], t),
        after: payeeValue(field, value, t),
      }))
    case 'merge_payees': {
      const deleted = data.documents_deleted ?? []
      return [
        {
          label: t('agents.proposal.transactionsMoved'),
          after: new Intl.NumberFormat(displayLocale).format(data.transactions_to_reassign ?? 0),
        },
        ...(deleted.length > 0
          ? [{ label: t('agents.proposal.documentsDeleted'), after: taxIdList(deleted, t) }]
          : []),
      ]
    }
    default:
      return []
  }
}

function transactionRows(data: ProposalData, formats: Formats): Row[] {
  const target = data.target ?? {}
  // The save derives the conversion, so its outcome is the one to show.
  const { amount_primary, fx_rate_used } = data.derived ?? {}
  const after: Record<string, unknown> = {
    ...data.changes,
    ...(amount_primary !== undefined ? { amount_primary } : {}),
    ...(fx_rate_used !== undefined ? { fx_rate_used } : {}),
  }
  // How far the edit reaches, told below the list, not a field of the row.
  delete after.apply_to_transfer_pair

  return Object.entries(after).map(([field, value]) => {
    const label = transactionLabel(field, data, formats.t)
    const names = data.change_labels?.[field]
    if (names) return { label, before: names.before ?? EMPTY, after: names.after ?? EMPTY }
    const converted = field === 'amount_primary'
    return {
      label,
      before: transactionValue(
        field, target[field], converted ? target.primary_currency : target.currency, formats,
      ),
      after: transactionValue(
        field, value, converted ? data.primary_currency : after.currency ?? target.currency, formats,
      ),
    }
  })
}

function transactionLabel(field: string, data: ProposalData, t: TFunction): string {
  switch (field) {
    case 'account_id':
      return t('transactions.account')
    case 'category_id':
      return t('transactions.category')
    case 'payee_id':
      return t('payees.payee')
    case 'amount_primary': {
      // In a shared workspace the stored conversion may be in the currency of
      // the row's owner, and the save restamps it in the editor's.
      const before = data.target?.amount_primary != null ? data.target.primary_currency : null
      const currencies = new Set([before, data.primary_currency].filter(Boolean))
      return t('transactions.convertedAmount', { currency: [...currencies].join(' → ') }).trim()
    }
    case 'fx_rate_used':
      return t('transactions.exchangeRate')
    case 'is_ignored':
      return t('transactions.ignored')
    case 'exclude_from_pnl':
      return t('transactions.excludeFromReports')
    default:
      // description, amount, date, type, currency, notes and status.
      return t(`transactions.${field}`, { defaultValue: field })
  }
}

function transactionValue(
  field: string,
  value: unknown,
  currency: unknown,
  { t, dateLocale, displayLocale }: Formats,
): string {
  if (value == null || value === '') return EMPTY
  if (typeof value === 'boolean') return yesNo(value, t)
  switch (field) {
    case 'amount':
    case 'amount_primary':
      if (value === 'auto') return t('transactions.autoCalculated')
      return typeof currency === 'string' && currency
        ? formatCurrency(Number(value), currency, displayLocale)
        : new Intl.NumberFormat(displayLocale, { minimumFractionDigits: 2 }).format(Number(value))
    case 'fx_rate_used':
      if (value === 'auto') return t('transactions.autoCalculated')
      return new Intl.NumberFormat(displayLocale, { maximumFractionDigits: 10 }).format(Number(value))
    case 'date':
      return formatDate(String(value), dateLocale)
    case 'type':
      return t(value === 'credit' ? 'transactions.typeIncome' : 'transactions.typeExpense')
    case 'status':
      return t(value === 'pending' ? 'transactions.statusPending' : 'transactions.statusPosted')
    default:
      return String(value)
  }
}

function payeeLabel(field: string, t: TFunction): string {
  if (field === 'tax_ids') return t('payees.taxIds')
  if (field === 'is_favorite') return t('agents.proposal.favorite')
  // name, type, notes, email, phone, address and website.
  return t(`payees.${field}`, { defaultValue: field })
}

function payeeValue(field: string, value: unknown, t: TFunction): string {
  if (field === 'tax_ids') return taxIdList((value ?? []) as PayeeTaxId[], t)
  if (value == null || value === '') return EMPTY
  if (typeof value === 'boolean') return yesNo(value, t)
  if (field === 'type') return t(value === 'company' ? 'payees.typeCompany' : 'payees.typePerson')
  return String(value)
}

function taxIdList(taxIds: PayeeTaxId[], t: TFunction): string {
  return taxIds
    .map(({ kind, value }) => `${t(`fiscal.kind.${kind}`, kind.toUpperCase())} ${value}`)
    .join(', ') || EMPTY
}

function yesNo(value: boolean, t: TFunction): string {
  return t(value ? 'agents.proposal.yes' : 'agents.proposal.no')
}
