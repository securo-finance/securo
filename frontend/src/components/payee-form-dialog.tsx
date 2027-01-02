import { Fragment, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Plus, Trash2, X } from 'lucide-react'

import { fiscal as fiscalApi, payees as payeesApi, type PayeeWritePayload } from '@/lib/api'
import { applyMask, formatTaxId } from '@/lib/tax-id'
import { payeeErrorMessage } from '@/lib/payee-error-message'
import { FiscalClientFields } from '@/components/fiscal-client-fields'
import { FormDialogBody, FormDialogContent } from '@/components/form-dialog'
import { More } from '@/components/fiscal-parts'
import { TaxIdKindPicker } from '@/components/tax-id-kind-picker'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Dialog,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { useFiscalClient } from '@/hooks/use-fiscal-client'
import { CLIENT_DETAILS, isNfse } from '@/lib/fiscal-issue'
import { fieldId, issuerSays } from '@/lib/fiscal-setup'
import { cn } from '@/lib/utils'
import type { FiscalConfig, Payee } from '@/types'

type FormType = '' | 'person' | 'company'

/** The tax ids a client here has; any other kind is of a client abroad. */
const LOCAL_TAX_IDS = ['cpf', 'cnpj', 'im', 'ie']
const NOTHING: FiscalConfig = {}

type TaxIdRow = { kind: string; value: string }

export type PayeeFormDialogProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** The payee to edit; null creates a new one. */
  payee: Payee | null
  /** What a new payee starts with, e.g. the name already typed in a search. */
  initialName?: string
  /** Receives the payee that was just created or updated. */
  onSaved: (payee: Payee) => void
  /**
   * When given, the dialog offers Delete for the payee being edited and
   * leaves the confirmation to the caller. Without it there is no Delete:
   * a form opened mid-transaction must not remove a payee.
   */
  onDelete?: (payee: Payee) => void
  /**
   * The fiscal document the record is opened for, null for the usual one: what
   * it needs is shown at once, with what is missing pointed at.
   */
  documentType?: string | null
}

/**
 * Create or edit a payee's whole record: name, legal nature, notes, contact
 * details and fiscal documents. Shared by the payees page and the transaction
 * dialog, so a payee created while booking a transaction is the same record
 * the payees page would have made (issue #1069).
 */
export function PayeeFormDialog({
  open,
  onOpenChange,
  payee,
  initialName = '',
  onSaved,
  onDelete,
  documentType,
}: PayeeFormDialogProps) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()

  // '' means the legal nature was not stated, which is the resting state for
  // anything sync created and a legitimate answer, not a missing one.
  const [formName, setFormName] = useState('')
  const [formType, setFormType] = useState<FormType>('')
  const [formNotes, setFormNotes] = useState('')
  const [formEmail, setFormEmail] = useState('')
  const [formPhone, setFormPhone] = useState('')
  const [formAddress, setFormAddress] = useState('')
  const [formWebsite, setFormWebsite] = useState('')
  // Documents this payee has, as ordered rows. A list rather than a slot per
  // possible kind: most cadastros need one document, and a column of empty
  // boxes labelled with documents the user has never heard of reads as a
  // form to fill rather than a fact to record.
  // Null until one is changed: what the record has, or a first row to type into.
  const [changedTaxIds, setChangedTaxIds] = useState<TaxIdRow[] | null>(null)

  // Only what was changed: the rest is the record's, which may still be on its
  // way when the form opens.
  const [fiscalChanges, setFiscalChanges] = useState<FiscalConfig>(NOTHING)
  const [abroadChoice, setAbroadChoice] = useState<boolean | null>(null)
  const [wantsCountry, setWantsCountry] = useState(false)
  const { enabled: issuesDocuments, issuers } = useFiscalChoices()
  const issuer = issuesDocuments ? (issuers.find(isNfse) ?? issuers[0]) : undefined
  const check = useFiscalClient(payee?.id ?? '', documentType ?? null, open && !!issuer)
  // A client from before the record kept it starts from its last document.
  const savedFiscal = payee ? (payee.fiscal_details ?? check.data?.details ?? NOTHING) : NOTHING
  const fiscalDetails = { ...savedFiscal, ...fiscalChanges }
  const country = fiscalDetails.country
  const isAbroad = abroadChoice ?? (!!country && country !== 'BR')
  const fiscalChanged = Object.keys(fiscalChanges).length > 0
  // Saved before it is known, a change would take away what the record had.
  const lacksSaved = !!payee && !payee.fiscal_details && !check.data
  const forDocument = !!issuer && documentType !== undefined

  // Labels, masks and ordering come from the server: the jurisdiction that
  // decides them lives on the workspace, and a second copy of the rule here
  // would drift from it.
  const { data: taxIdMeta } = useQuery({
    queryKey: ['tax-id-kinds'],
    queryFn: () => fiscalApi.taxIdKinds(),
    staleTime: 1000 * 60 * 60,
    // Mounted from the transaction dialog too, where it waits closed on most
    // renders: a workspace's document kinds are only worth asking for once
    // someone opens the form.
    enabled: open,
  })
  const allKinds = taxIdMeta?.kinds ?? []
  const kindOption = (kind: string) => allKinds.find((k) => k.kind === kind)
  // What this jurisdiction asks for, in pack order. Drives which document a
  // new row starts on; the picker itself groups every country.
  const localKinds = allKinds.filter((k) => k.offered)

  // Every stored document becomes a row, including kinds this jurisdiction does
  // not ask for: a German VAT number on a Brazilian workspace is a normal state,
  // and hiding it would be worse than showing it.
  const savedTaxIdRows = (): TaxIdRow[] => {
    const existing = (payee?.tax_ids ?? []).map((taxId) => ({
      kind: taxId.kind,
      value: formatTaxId(taxId.value, kindOption(taxId.kind)?.mask ?? null),
    }))
    if (existing.length > 0) return existing
    // A workspace that files somewhere gets its primary document ready to
    // type into. Only when a jurisdiction is set: with none, the only offered
    // kind is the generic one, and a permanently empty "Other document" box
    // is the confusing thing this replaced. A client abroad has none of ours.
    const primary = taxIdMeta?.jurisdiction && !isAbroad ? localKinds[0] : undefined
    return primary ? [{ kind: primary.kind, value: '' }] : []
  }
  const taxIdRows = changedTaxIds ?? savedTaxIdRows()
  const setTaxIdRows = (change: (rows: TaxIdRow[]) => TaxIdRow[]) =>
    setChangedTaxIds((rows) => change(rows ?? savedTaxIdRows()))
  const usedKinds = new Set(taxIdRows.map((r) => r.kind))

  // Opening reseeds the form from the payee it was opened on. Adjusted during
  // render rather than in an effect: that is React's own answer for state
  // derived from a changing prop, and it means the first frame already shows
  // the record instead of blank fields.
  const seedKey = open ? (payee?.id ?? `new:${initialName}`) : null
  // One session per opening, not per record: two openings can carry the same
  // seed key — Add is reopened on the name already typed, or the same payee is
  // opened twice — so the key alone cannot tell a save's completion which form
  // it belongs to.
  const [seeded, setSeeded] = useState<{ key: string | null; session: number }>({
    key: null,
    session: 0,
  })
  if (seedKey !== seeded.key) {
    setSeeded({ key: seedKey, session: seeded.session + 1 })
    if (open) {
      setFormName(payee?.name ?? initialName)
      setFormType(payee?.type ?? '')
      setFormNotes(payee?.notes ?? '')
      setFormEmail(payee?.email ?? '')
      setFormPhone(payee?.phone ?? '')
      setFormAddress(payee?.address ?? '')
      setFormWebsite(payee?.website ?? '')
      setChangedTaxIds(null)
      setFiscalChanges(NOTHING)
      setAbroadChoice(null)
      setWantsCountry(false)
    }
  }

  // The session the form was in when Save was pressed. A save can outlive it:
  // the user cancels and opens another payee, or reopens Add on the same name,
  // and its completion must not close that newer form or select the older
  // record. What a save writes down belongs to this record; only the part of
  // the completion that talks to the form is skipped when the form moved on,
  // which includes a form that is no longer open.
  const savedSession = useRef<number | null>(null)
  const stillTheSameForm = () =>
    savedSession.current === null || savedSession.current === seeded.session

  const createMutation = useMutation({
    mutationFn: (data: PayeeWritePayload & { name: string }) => payeesApi.create(data),
    onSuccess: (created) => {
      queryClient.invalidateQueries({ queryKey: ['payees'] })
      if (!stillTheSameForm()) return
      onOpenChange(false)
      toast.success(t('payees.created'))
      onSaved(created)
    },
    onError: (e: unknown) => toast.error(payeeErrorMessage(e, t) ?? t('common.error')),
  })

  const updateMutation = useMutation({
    mutationFn: ({ id, ...data }: PayeeWritePayload & { id: string }) => payeesApi.update(id, data),
    onSuccess: (updated) => {
      queryClient.invalidateQueries({ queryKey: ['payees'] })
      if (!stillTheSameForm()) return
      onOpenChange(false)
      toast.success(t('payees.updated'))
      onSaved(updated)
    },
    onError: (e: unknown) => toast.error(payeeErrorMessage(e, t) ?? t('common.error')),
  })

  const typedTaxIds = taxIdRows.filter((row) => row.value.trim() !== '')
  const hasTheSavedTaxIds =
    typedTaxIds.length === (payee?.tax_ids.length ?? 0) &&
    typedTaxIds.every((row) =>
      payee?.tax_ids.some(
        (each) =>
          each.kind === row.kind &&
          each.value.replace(/\W/g, '') === row.value.replace(/\W/g, ''),
      ),
    )
  /** What a document still lacks, until the person changes it here. */
  const errorOf = (key: string) => {
    if (key === `${CLIENT_DETAILS}country` && wantsCountry && !country) {
      return t('fiscalDocuments.nfse.missing.country')
    }
    const problem = check.data?.missing.find((each) => each.field === key)
    if (!problem) return undefined
    const untouched = key.startsWith(CLIENT_DETAILS)
      ? !(key.slice(CLIENT_DETAILS.length) in fiscalChanges)
      : key === 'counterparty.name'
        ? formName === payee?.name
        : hasTheSavedTaxIds && !fiscalChanges.foreign_tax_id && !fiscalChanges.no_tax_id_reason
    return untouched ? issuerSays(t, problem.message) : undefined
  }
  const nameError = errorOf('counterparty.name')
  const taxIdsError = isAbroad ? undefined : errorOf('counterparty.tax_ids')

  const handleSave = () => {
    if (isAbroad && !country && (fiscalChanged || abroadChoice)) {
      setWantsCountry(true)
      document.getElementById(fieldId(`${CLIENT_DETAILS}country`))?.focus()
      return
    }
    const payload: PayeeWritePayload & { name: string } = {
      name: formName,
      // Empty means the legal nature was not stated, which is a value, not a
      // blank to be coerced into one.
      type: formType || null,
      notes: formNotes || undefined,
      email: formEmail.trim() || null,
      phone: formPhone.trim() || null,
      address: formAddress.trim() || null,
      website: formWebsite.trim() || null,
      // An emptied field means "drop this document", so blanks are sent and
      // the server treats them as removals.
      tax_ids: typedTaxIds.map((row) => ({ kind: row.kind, value: row.value })),
      ...(fiscalChanged && { fiscal_details: fiscalDetails }),
    }
    savedSession.current = seeded.session
    if (payee) {
      updateMutation.mutate({ id: payee.id, ...payload })
    } else {
      createMutation.mutate(payload)
    }
  }

  const contact = (
    <Fragment key="contact">
      <div className="space-y-2">
        <Label htmlFor="payee-form-type">{t('payees.type')}</Label>
        <select
          id="payee-form-type"
          className="w-full border border-border rounded-md px-3 py-2 text-sm bg-card focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
          value={formType}
          onChange={(e) => setFormType(e.target.value as FormType)}
        >
          {/* Unset first, and it is the default: the legal nature
              only matters once a document is attached, and the
              document settles it anyway. */}
          <option value="">{t('payees.typeUnset', 'Not specified')}</option>
          <option value="person">{t('payees.typePerson')}</option>
          <option value="company">{t('payees.typeCompany')}</option>
        </select>
      </div>
      <div className="space-y-2">
        <Label htmlFor="payee-form-notes">{t('payees.notes')}</Label>
        <textarea
          id="payee-form-notes"
          className="w-full border border-input rounded-md px-3 py-2 text-sm bg-card resize-none focus:outline-none focus:ring-2 focus:ring-ring"
          rows={2}
          value={formNotes}
          onChange={(e) => setFormNotes(e.target.value)}
        />
      </div>

      {/* Contact and billing. Every field optional: most rows here were
          created by sync for a card merchant and will never need any. */}
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-2">
          <Label htmlFor="payee-form-email">{t('payees.email', 'Email')}</Label>
          <Input
            id="payee-form-email"
            type="email"
            value={formEmail}
            onChange={(e) => setFormEmail(e.target.value)}
            placeholder="fin@cliente.com"
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="payee-form-phone">{t('payees.phone', 'Phone')}</Label>
          <Input
            id="payee-form-phone"
            value={formPhone}
            onChange={(e) => setFormPhone(e.target.value)}
          />
        </div>
      </div>
      {/* Opened for a document, its own address is right above: one
          address to fill in, not two. What is already here stays. */}
      {(!forDocument || !!payee?.address) && <div className="space-y-2">
        <Label htmlFor="payee-form-address">{t('payees.address', 'Address')}</Label>
        <Input
          id="payee-form-address"
          value={formAddress}
          onChange={(e) => setFormAddress(e.target.value)}
        />
      </div>}
      <div className="space-y-2">
        <Label htmlFor="payee-form-website">{t('payees.website', 'Website')}</Label>
        <Input
          id="payee-form-website"
          value={formWebsite}
          onChange={(e) => setFormWebsite(e.target.value)}
          placeholder="acme.com"
        />
      </div>
    </Fragment>
  )
  const documents = (
    <Fragment key="documents">
      {/* Fiscal documents. Which ones appear comes from the workspace's
          jurisdiction; the rest stay reachable through "other", since a
          counterparty abroad has documents this jurisdiction never
          asks for. */}
      {allKinds.length > 0 && (
        <div className="space-y-2">
          <Label>{t('payees.taxIds', 'Tax IDs')}</Label>
          {taxIdRows.length === 0 && (
            <p className="text-[11px] text-muted-foreground leading-relaxed">
              {t('payees.taxIdsEmpty', 'None yet. Add one if you need it for tax purposes.')}
            </p>
          )}
          {taxIdRows.map((row, index) => {
            const option = kindOption(row.kind)
            return (
              <div
                key={index}
                className={cn(
                  'flex items-center gap-2',
                  // A whole number doesn't fit beside its kind on a phone.
                  issuer &&
                    'max-sm:flex-wrap max-sm:[&>[role=combobox]]:flex-1 max-sm:[&>input]:order-last max-sm:[&>input]:basis-full',
                )}
              >
                <TaxIdKindPicker
                  kinds={allKinds}
                  jurisdictions={taxIdMeta?.jurisdictions ?? []}
                  activeJurisdiction={taxIdMeta?.jurisdiction ?? null}
                  value={row.kind}
                  documentValue={row.value}
                  used={usedKinds}
                  onChange={(kind) =>
                    setTaxIdRows((prev) =>
                      prev.map((r, i) =>
                        i === index
                          ? // Re-mask under the new kind: what the user typed
                            // for a CNPJ is not formatted like a VAT id.
                            { kind, value: applyMask(r.value, kindOption(kind)?.mask ?? null) }
                          : r,
                      ),
                    )
                  }
                />
                <Input
                  value={row.value}
                  onChange={(e) =>
                    setTaxIdRows((prev) =>
                      prev.map((r, i) =>
                        i === index
                          ? { ...r, value: applyMask(e.target.value, option?.mask ?? null) }
                          : r,
                      ),
                    )
                  }
                  placeholder={option?.mask ?? ''}
                  aria-label={t('payees.taxIds')}
                />
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={t('common.remove')}
                  onClick={() => setTaxIdRows((prev) => prev.filter((_, i) => i !== index))}
                >
                  <X size={14} className="text-muted-foreground" />
                </Button>
              </div>
            )
          })}
          {usedKinds.size < allKinds.length && (
            <Button
              variant="outline"
              size="sm"
              className="w-full"
              onClick={() => {
                // Default to the jurisdiction's primary document, which is
                // the one the overwhelming majority of rows will use.
                const next =
                  localKinds.find((k) => !usedKinds.has(k.kind)) ??
                  allKinds.find((k) => !usedKinds.has(k.kind))
                if (next) setTaxIdRows((prev) => [...prev, { kind: next.kind, value: '' }])
              }}
            >
              <Plus size={14} className="me-1" />
              {t('payees.addTaxId', 'Add')}
            </Button>
          )}
          {taxIdsError && <FieldError>{taxIdsError}</FieldError>}
        </div>
      )}
      {issuer && (
        <More
          key={seeded.session}
          forced={forDocument || Object.values(savedFiscal).some(Boolean)}
          label={t('fiscalDocuments.client.title')}
        >
          {check.isError && lacksSaved && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <FieldError>{t('fiscalDocuments.client.loadFailed')}</FieldError>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="max-sm:h-11"
                disabled={check.isFetching}
                onClick={() => void check.refetch()}
              >
                {t('common.retry')}
              </Button>
            </div>
          )}
          <FiscalClientFields
            issuer={issuer}
            details={fiscalDetails}
            abroad={isAbroad}
            hasOtherTaxId={typedTaxIds.some((row) => !LOCAL_TAX_IDS.includes(row.kind))}
            isCompany={typedTaxIds.some((row) => row.kind === 'cnpj')}
            missing={(check.data?.missing ?? [])
              .filter((each) => each.field.startsWith(CLIENT_DETAILS))
              .map((each) => each.field.slice(CLIENT_DETAILS.length))}
            errorOf={errorOf}
            onAbroad={setAbroadChoice}
            onChange={(values) => setFiscalChanges((before) => ({ ...before, ...values }))}
          />
        </More>
      )}
    </Fragment>
  )

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* The body scrolls, the footer does not: with contact details plus a
          jurisdiction's worth of document fields this form is taller than a
          laptop viewport, and a Save button below the fold is a Save button
          nobody can reach. Mirrors transaction-dialog. */}
      <FormDialogContent
        plain={!issuer}
        steady={!!issuer}
        className={issuer ? 'sm:max-w-xl' : 'sm:max-w-md'}
      >
        <DialogHeader>
          <DialogTitle>{payee ? t('payees.edit') : t('payees.add')}</DialogTitle>
        </DialogHeader>
        <FormDialogBody plain={!issuer}>
          <div className="space-y-2">
            <Label htmlFor="payee-form-name">{t('payees.name')}</Label>
            <Input
              id="payee-form-name"
              value={formName}
              onChange={(e) => setFormName(e.target.value)}
              required
              aria-invalid={nameError ? true : undefined}
              aria-describedby={nameError ? 'payee-form-name-error' : undefined}
            />
            {nameError && <FieldError id="payee-form-name-error">{nameError}</FieldError>}
          </div>
          {/* Opened for a document, what it needs comes first. */}
          {forDocument ? [documents, contact] : [contact, documents]}
        </FormDialogBody>
        <DialogFooter className={payee && onDelete ? 'flex justify-between sm:justify-between' : ''}>
          {payee && onDelete && (
            <Button variant="destructive" onClick={() => onDelete(payee)}>
              <Trash2 size={14} className="me-1" />
              {t('common.delete')}
            </Button>
          )}
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => onOpenChange(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              onClick={handleSave}
              disabled={
                !formName.trim() ||
                createMutation.isPending ||
                updateMutation.isPending ||
                (fiscalChanged && lacksSaved)
              }
            >
              {t('common.save')}
            </Button>
          </div>
        </DialogFooter>
      </FormDialogContent>
    </Dialog>
  )
}

function FieldError({ id, children }: { id?: string; children: React.ReactNode }) {
  return (
    <p id={id} role="alert" className="text-xs text-rose-700 dark:text-rose-400">
      {children}
    </p>
  )
}
