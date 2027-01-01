import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'
import { useIsMutating, useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft, Check, ChevronDown, TriangleAlert } from 'lucide-react'
import { toast } from 'sonner'

import { DeleteConfirmationDialog } from '@/components/delete-confirmation-dialog'
import { CertificateCard, SealedFields, type SealedDraft } from '@/components/fiscal-certificate'
import { FiscalDefaultsCard, FiscalModeCard, FiscalSwitchCard } from '@/components/fiscal-choices'
import { FiscalEnvironmentCard } from '@/components/fiscal-environment'
import { FieldShell, FiscalField } from '@/components/fiscal-field'
import { More } from '@/components/fiscal-parts'
import { SectionCard } from '@/components/invoice-ui'
import { PageHeader } from '@/components/page-header'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { useWorkspace } from '@/contexts/workspace-context'
import { useAmountNotation } from '@/hooks/use-amount-reader'
import { useDateLocale } from '@/hooks/use-display-locale'
import { useFiscalCheck } from '@/hooks/use-fiscal-check'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { fiscalOptionKey, useFiscalOptionLabel } from '@/hooks/use-fiscal-option-label'
import { fiscal as fiscalApi, fiscalDocuments, invoices as invoicesApi } from '@/lib/api'
import {
  certificateOf,
  certificateState,
  fieldId,
  fiscalError,
  fiscalSteps,
  isSealed,
  isStepDone,
  leftOpen,
  nextStep,
  outdatedBy,
  percentageText,
  percentageValue,
  savingSetup,
  settledConfig,
  usualAnswer,
  type FiscalStep,
  type FiscalStepId,
} from '@/lib/fiscal-setup'
import { formatTaxId } from '@/lib/tax-id'
import { cn } from '@/lib/utils'
import type {
  FiscalConfig,
  FiscalIssuer,
  FiscalIssuerSetup,
  IssuerProfile,
  TaxIdKindOption,
} from '@/types'

const setupKey = (issuer: string) => ['fiscal-setup', issuer]

/**
 * From nothing to ready to issue, a step at a time.
 *
 * Every step saves by itself, so leaving in the middle loses nothing: the page
 * opens at the first step still missing. What is asked depends on the issuer
 * (`lib/fiscal-setup.ts`).
 */
export default function FiscalSetupPage() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  // The invoice that was being issued, to go back to it and carry on.
  const from = (useLocation().state as { invoice?: string } | null)?.invoice
  const goBack = () =>
    from ? navigate(`/invoices/${from}`, { state: { issue: true } }) : navigate('/invoices')
  const { issuers, available, choices, enabled, isLoading, isError, refetch, keep } =
    useFiscalChoices()
  const { canWrite } = useWorkspace()
  const [picked, setPicked] = useState<string | null>(null)

  const setups = useQueries({
    queries: issuers.map((each) => ({
      queryKey: setupKey(each.key),
      queryFn: () => fiscalDocuments.setup(each.key),
    })),
  })
  const profile = useQuery({
    queryKey: ['invoice-issuer'],
    queryFn: invoicesApi.issuer,
    enabled: available,
  })
  const kinds = useQuery({
    queryKey: ['tax-id-kinds'],
    queryFn: fiscalApi.taxIdKinds,
    enabled: available,
  })

  if (!isLoading && !isError && !available) return <Navigate to="/invoices" replace />

  const inUse = setups.findIndex((each) => each.data?.is_active)
  const index = picked ? issuers.findIndex((each) => each.key === picked) : Math.max(inUse, 0)
  const issuer = issuers[index]
  const setup = setups[index]?.data
  const failed =
    isError ||
    (!setup && setups[index]?.isError) ||
    (!profile.data && profile.isError) ||
    (!kinds.data && kinds.isError)
  const retry = () => {
    if (isError) void refetch()
    for (const query of [...setups, profile, kinds]) if (query.isError) void query.refetch()
  }

  return (
    <div>
      <button
        type="button"
        onClick={goBack}
        className="mb-3 inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground max-sm:min-h-11"
      >
        <ArrowLeft className="h-3.5 w-3.5 rtl:rotate-180" aria-hidden="true" />
        {t(from ? 'fiscalDocuments.issue.backToInvoice' : 'invoices.backToList')}
      </button>
      <PageHeader section={t('invoices.title')} title={t('fiscalDocuments.setup.title')} />

      <div className="max-w-2xl space-y-4">
        {failed ? (
          <SectionCard className="space-y-3 px-5 py-10 text-center">
            <p role="alert" className="text-sm text-muted-foreground">
              {t('fiscalDocuments.setup.loadFailed')}
            </p>
            <Button variant="outline" size="sm" onClick={retry}>
              {t('common.retry')}
            </Button>
          </SectionCard>
        ) : choices && issuer && setup && profile.data && kinds.data ? (
          <>
            <FiscalSwitchCard choices={choices} canWrite={canWrite} onSaved={keep} />
            {enabled && issuers.length > 1 && (
              <div className="space-y-1.5">
                <Label htmlFor="fiscal-issuer">{t('fiscalDocuments.setup.issuer')}</Label>
                <Select value={issuer.key} onValueChange={setPicked}>
                  <SelectTrigger id="fiscal-issuer" className="w-full max-sm:h-11!">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {issuers.map((each) => (
                      <SelectItem key={each.key} value={each.key}>
                        {t(each.name, each.name)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
            {enabled && (
              <Steps
                key={issuer.key}
                issuer={issuer}
                setup={setup}
                profile={profile.data}
                kinds={kinds.data.kinds}
                onContinue={from ? goBack : undefined}
              >
                <FiscalDefaultsCard
                  issuers={issuers}
                  choices={choices}
                  canWrite={canWrite}
                  onSaved={keep}
                />
              </Steps>
            )}
          </>
        ) : (
          <div className="space-y-4" aria-busy="true">
            {[0, 1, 2, 3].map((row) => (
              <Skeleton key={row} className="h-16 w-full rounded-xl" />
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

function Steps({
  issuer,
  setup,
  profile,
  kinds,
  onContinue,
  children,
}: {
  issuer: FiscalIssuer
  setup: FiscalIssuerSetup
  profile: IssuerProfile
  kinds: TaxIdKindOption[]
  /** Back to the invoice that was waiting for this. */
  onContinue?: () => void
  /** What isn't about one issuer, after what is. */
  children?: React.ReactNode
}) {
  const { t } = useTranslation()
  const { canWrite } = useWorkspace()
  const queryClient = useQueryClient()
  const { locale, read } = useAmountNotation()
  const check = useFiscalCheck(issuer.key)

  const fieldOf = (key: string) => issuer.config_fields.find((each) => each.key === key)
  const isPercentage = (key: string) => fieldOf(key)?.kind === 'percentage'
  const kindOf = (kind: string) => kinds.find((each) => each.kind === kind)
  const sealed = issuer.config_fields.filter(isSealed)
  // Not every issuer signs with a certificate: one may ask only for its key.
  const signs = sealed.some((each) => each.kind === 'certificate')
  const stepName = (id: FiscalStepId) => (id === 'certificate' && !signs ? 'access' : id)
  const taxIds = Object.fromEntries(profile.tax_ids.map((each) => [each.kind, each.value]))

  /** What was typed and not saved yet. Percentages as typed. */
  const [draft, setDraft] = useState<FiscalConfig>({})
  const [taxDraft, setTaxDraft] = useState<Record<string, string>>({})
  const [sealedDraft, setSealedDraft] = useState<SealedDraft>({})
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [asked, setAsked] = useState(() => leftOpen(setup.config))
  const [replacing, setReplacing] = useState(false)
  const [removing, setRemoving] = useState(false)

  const config: FiscalConfig = { ...setup.config, ...draft }
  const steps = fiscalSteps(issuer, config, asked)
  const savedSteps = fiscalSteps(issuer, setup.config, leftOpen(setup.config))
  const doneIn = (state: FiscalIssuerSetup, ids: Record<string, string>) => (each: FiscalStep) =>
    isStepDone(each, issuer, state, ids)
  const isDone = doneIn(setup, taxIds)
  const doneIds = new Set(savedSteps.filter(isDone).map((each) => each.id))
  const ready = savedSteps.every((each) => each.optional || doneIds.has(each.id))

  const [open, setOpen] = useState<FiscalStepId | null>(() =>
    canWrite ? nextStep(savedSteps, isDone) : null,
  )
  const headings = useRef<Partial<Record<FiscalStepId, HTMLButtonElement | null>>>({})
  const focusNext = useRef<string | null>(null)
  // After the step or the error it points to is on the page.
  useEffect(() => {
    const target = focusNext.current
    if (!target) return
    const found = headings.current[target as FiscalStepId] ?? document.getElementById(target)
    if (!found) return
    focusNext.current = null
    found.focus()
  })
  const goTo = (id: FiscalStepId | null) => {
    setOpen(id)
    focusNext.current = id
  }

  const fail = (found: Record<string, string>) => {
    setErrors(found)
    const first = Object.keys(found)[0]
    if (first) focusNext.current = fieldId(first)
  }
  const clearError = (key: string) =>
    setErrors((before) => {
      const rest = { ...before }
      delete rest[key]
      return rest
    })
  const keep = (saved: FiscalIssuerSetup) => {
    queryClient.setQueryData(setupKey(issuer.key), saved)
    void queryClient.invalidateQueries({ queryKey: ['fiscal-setup'] })
  }
  const onError = (error: unknown) => {
    const found = fiscalError(error)
    const known =
      found.field &&
      (found.field.startsWith('tax:') || issuer.config_fields.some((each) => each.key === found.field))
    if (known && found.field) {
      const key = isPercentage(found.field) ? 'fiscalDocuments.setup.percentage' : found.key
      fail({ [found.field]: t(key) })
    } else {
      toast.error(t(found.key))
    }
  }
  const advance = (after: FiscalStepId, saved: FiscalIssuerSetup, ids: Record<string, string>) => {
    goTo(nextStep(fiscalSteps(issuer, saved.config, leftOpen(saved.config)), doneIn(saved, ids), after))
  }

  const saveStep = useMutation({
    mutationKey: savingSetup(issuer.key),
    mutationFn: async ({ step, values }: { step: FiscalStep; values: FiscalConfig }) => {
      let ids = taxIds
      const changed = step.taxIds.filter((kind) => taxDraft[kind] !== undefined)
      if (changed.length > 0) {
        const updated = await invoicesApi.updateIssuer({
          tax_ids: [
            ...profile.tax_ids.filter((each) => !changed.includes(each.kind)),
            ...changed.map((kind) => ({ kind, value: taxDraft[kind].trim() })),
          ],
        })
        queryClient.setQueryData(['invoice-issuer'], updated)
        ids = Object.fromEntries(updated.tax_ids.map((each) => [each.kind, each.value]))
      }
      const saved = await fiscalDocuments.saveSetup(issuer.key, {
        environment: setup.environment,
        config: values,
      })
      return { saved, ids }
    },
    onSuccess: ({ saved, ids }, { step }) => {
      keep(saved)
      // What this step asked for is saved; another step's draft stays.
      setDraft((before) =>
        Object.fromEntries(Object.entries(before).filter(([key]) => isHidden(key) || !belongs(step, key))),
      )
      setTaxDraft((before) =>
        Object.fromEntries(Object.entries(before).filter(([kind]) => !step.taxIds.includes(kind))),
      )
      setErrors({})
      check.reset()
      advance(step.id, saved, ids)
    },
    onError,
  })

  /** A choice may settle settings no step shows: they go with the step that made it. */
  const belongs = (step: FiscalStep, key: string) => {
    const owner = steps.find((each) => each.fields.includes(key) || each.more.includes(key))
    return owner ? owner.id === step.id : step.id === 'service'
  }

  /** Typed under an answer changed since, as the rate of a regime no longer chosen. */
  const isHidden = (key: string) =>
    isPercentage(key) && !steps.some((each) => each.fields.includes(key) || each.more.includes(key))

  const submitStep = (step: FiscalStep) => {
    const found: Record<string, string> = {}
    for (const kind of step.taxIds) {
      if (!(taxDraft[kind] ?? taxIds[kind] ?? '').trim()) {
        found[`tax:${kind}`] = t('fiscalDocuments.setup.needed')
      }
    }
    const values: FiscalConfig = { ...setup.config }
    for (const key of Object.keys(draft)) if (belongs(step, key) && !isHidden(key)) values[key] = draft[key]
    for (const key of [...step.fields, ...step.more]) {
      if (isPercentage(key) && typeof draft[key] === 'string') {
        const value = percentageValue(draft[key], read)
        if (value === null) found[key] = t('fiscalDocuments.setup.percentage')
        else values[key] = value
      }
      if (step.required.includes(key) && (values[key] === undefined || values[key] === '')) {
        found[key] = found[key] ?? t('fiscalDocuments.setup.needed')
      }
    }
    if (Object.keys(found).length > 0) return fail(inOrder(step, found))
    const outdated = outdatedBy(issuer, setup.config, values)
    for (const key of outdated) values[key] = ''
    if (outdated.length > 0) setAsked((before) => [...new Set([...before, ...outdated])])
    saveStep.mutate({ step, values: settledConfig(issuer, values) })
  }

  /** Issue through this one from now on, set up as it already is. */
  const putInUse = useMutation({
    mutationKey: savingSetup(issuer.key),
    mutationFn: () =>
      fiscalDocuments.saveSetup(issuer.key, {
        environment: setup.environment,
        config: setup.config,
      }),
    onSuccess: (saved) => {
      keep(saved)
      // The button is gone: what it is set to do now is said in its place.
      focusNext.current = 'fiscal-environment'
    },
    onError,
  })

  const saveSealed = useMutation({
    mutationKey: savingSetup(issuer.key),
    mutationFn: () => fiscalDocuments.saveSealed(issuer.key, sealedDraft),
    onSuccess: (saved) => {
      keep(saved)
      setSealedDraft({})
      setReplacing(false)
      setErrors({})
      const next = fiscalSteps(issuer, saved.config, leftOpen(saved.config))
      const complete = next.every((each) => each.optional || doneIn(saved, taxIds)(each))
      if (complete && issuer.can_check) check.mutate(saved.environment)
      setOpen(complete ? 'certificate' : nextStep(next, doneIn(saved, taxIds)))
      focusNext.current = 'certificate'
    },
    onError,
  })
  const submitSealed = () => {
    const found = Object.fromEntries(
      sealed
        .filter((field) => field.required && !sealedDraft[field.key])
        .map((field) => [field.key, t('fiscalDocuments.setup.needed')]),
    )
    if (Object.keys(found).length > 0) return fail(found)
    saveSealed.mutate()
  }
  const removeSealed = useMutation({
    mutationKey: savingSetup(issuer.key),
    mutationFn: () => fiscalDocuments.removeSealed(issuer.key),
    onSuccess: () => {
      keep({ ...setup, credentials: [] })
      setRemoving(false)
      setReplacing(false)
      check.reset()
      focusNext.current = 'certificate'
      toast.success(t(`fiscalDocuments.certificate.${signs ? 'removed' : 'removedAccess'}`))
    },
    onError: () => toast.error(t('fiscalDocuments.setup.saveFailed')),
  })

  const certificate = certificateOf(setup)
  const cnpjMask = kindOf('cnpj')?.mask ?? null
  const cityLabel = useFiscalOptionLabel(
    issuer.key,
    'municipality',
    String(setup.config.municipality ?? ''),
    setup.config,
  )
  const serviceLabel = useFiscalOptionLabel(
    issuer.key,
    'service_code',
    String(setup.config.service_code ?? ''),
    setup.config,
  )
  const dateLocale = useDateLocale()
  /** What a closed step holds, so nobody opens it just to check. */
  const summary = (step: FiscalStep): string => {
    if (step.id === 'company') {
      return [taxIds.cnpj && formatTaxId(taxIds.cnpj, cnpjMask), cityLabel].filter(Boolean).join(' · ')
    }
    if (step.id === 'taxes' && setup.config.tax_regime) {
      const label = fieldOf('tax_regime')?.label
      return label ? t(`${label}_${setup.config.tax_regime}`, String(setup.config.tax_regime)) : ''
    }
    if (step.id === 'service') return serviceLabel
    if (step.id === 'certificate') return certificate?.holder ?? ''
    return ''
  }

  const change = (key: string, value: string | boolean) => {
    setDraft((before) => ({ ...before, [key]: value }))
    clearError(key)
  }
  const shown = (key: string) => {
    if (draft[key] !== undefined) return draft[key]
    if (isPercentage(key)) return percentageText(setup.config[key], locale)
    return setup.config[key] || usualAnswer(issuer, key)
  }
  const renderField = (key: string) => {
    const field = fieldOf(key)
    if (!field) return null
    return (
      <FiscalField
        key={key}
        issuer={issuer.key}
        field={field}
        value={shown(key)}
        config={config}
        error={errors[key]}
        disabled={!canWrite}
        onChange={(value) => change(key, value)}
        onPick={(option) => {
          const answered: FiscalConfig = { ...draft, ...option.sets, [key]: option.value }
          queryClient.setQueryData(fiscalOptionKey(issuer.key, key, option.value), option.label)
          setDraft(answered)
          if (key === 'service_code') {
            setAsked([...leftOpen({ ...setup.config, ...answered }), ...option.review])
          }
          setErrors({})
        }}
      />
    )
  }
  const renderTaxId = (kind: string) => {
    const option = kindOf(kind)
    const key = `tax:${kind}`
    return (
      <FieldShell
        key={kind}
        id={fieldId(key)}
        label={t(option?.label_key ?? '', kind.toUpperCase())}
        error={errors[key]}
      >
        {(aria) => (
          <Input
            {...aria}
            id={fieldId(key)}
            disabled={!canWrite}
            autoComplete="off"
            inputMode={option?.mask ? 'numeric' : undefined}
            className="max-sm:h-11 sm:max-w-80"
            value={formatTaxId(taxDraft[kind] ?? taxIds[kind] ?? '', option?.mask ?? null)}
            onChange={(event) => {
              const { value } = event.target
              setTaxDraft((before) => ({ ...before, [kind]: value }))
              clearError(key)
            }}
          />
        )}
      </FieldShell>
    )
  }

  const saving = saveStep.isPending || saveSealed.isPending
  const busy = useIsMutating({ mutationKey: savingSetup(issuer.key) }) > 0
  return (
    <>
      <p className="text-sm text-muted-foreground">
        {t(canWrite ? 'fiscalDocuments.setup.intro' : 'fiscalDocuments.setup.readOnly')}
      </p>
      {steps.length > 0 && (
        <SectionCard>
          <p
            role="status"
            className="border-b border-border px-4 py-2.5 text-xs font-medium text-muted-foreground sm:px-5"
          >
            {t('fiscalDocuments.setup.progress', { done: doneIds.size, total: steps.length })}
          </p>
          <ol className="divide-y divide-border">
            {steps.map((step, position) => {
              const isOpen = open === step.id
              const done = doneIds.has(step.id)
              const held = summary(step)
              const warning =
                step.id === 'certificate' &&
                certificate?.valid_until &&
                certificateState(certificate.valid_until) !== 'valid' &&
                t(`fiscalDocuments.certificate.${certificateState(certificate.valid_until)}`, {
                  date: new Date(certificate.valid_until).toLocaleDateString(dateLocale),
                })
              const showsCard = step.id === 'certificate' && !!certificate && !replacing
              return (
                <li key={step.id}>
                  <h2>
                    <button
                      ref={(node) => {
                        headings.current[step.id] = node
                      }}
                      type="button"
                      aria-expanded={isOpen}
                      aria-controls={isOpen ? `fiscal-step-${step.id}` : undefined}
                      onClick={() => setOpen(isOpen ? null : step.id)}
                      className="flex w-full items-center gap-3 px-4 py-3.5 text-start transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring sm:px-5"
                      data-testid={`fiscal-step-button-${step.id}`}
                    >
                      <span
                        className={cn(
                          'flex size-7 shrink-0 items-center justify-center rounded-full border text-xs font-semibold',
                          done
                            ? 'border-emerald-700 bg-emerald-700 text-white'
                            : 'border-muted-foreground text-foreground',
                        )}
                      >
                        {done ? <Check className="size-4" aria-hidden="true" /> : position + 1}
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="flex flex-wrap items-center gap-x-2 text-sm font-semibold">
                          {t(`fiscalDocuments.step.${stepName(step.id)}`)}
                          {done ? (
                            <span className="sr-only">{t('fiscalDocuments.setup.done')}</span>
                          ) : (
                            step.optional && (
                              <span className="text-xs font-normal text-muted-foreground">
                                {t('fiscalDocuments.setup.optional')}
                              </span>
                            )
                          )}
                        </span>
                        {held && !isOpen && (
                          <span className="mt-0.5 line-clamp-2 block break-words text-xs font-normal text-muted-foreground">
                            {held}
                          </span>
                        )}
                        {warning && !isOpen && (
                          <span className="mt-1 flex items-start gap-1.5 text-xs font-normal text-amber-800 dark:text-amber-300">
                            <TriangleAlert className="mt-px size-3.5 shrink-0" aria-hidden="true" />
                            {warning}
                          </span>
                        )}
                      </span>
                      <ChevronDown
                        className={cn(
                          'size-4 shrink-0 text-muted-foreground transition-transform',
                          isOpen && 'rotate-180',
                        )}
                        aria-hidden="true"
                      />
                    </button>
                  </h2>
                  {isOpen && (
                    <form
                      id={`fiscal-step-${step.id}`}
                      noValidate
                      className="space-y-4 px-4 pb-5 pt-1 sm:ps-15 sm:pe-5"
                      onSubmit={(event) => {
                        event.preventDefault()
                        if (busy) return
                        if (step.id === 'certificate') submitSealed()
                        else submitStep(step)
                      }}
                    >
                      <p className="text-sm text-muted-foreground">
                        {t(`fiscalDocuments.step.${stepName(step.id)}Hint`)}
                      </p>
                      {step.id !== 'taxes' && step.taxIds.map(renderTaxId)}
                      {step.fields.map(renderField)}
                      {step.more.length > 0 && (
                        <More
                          // Open when it holds the field to fix.
                          forced={[...step.more, 'tax:im'].some((key) => errors[key])}
                        >
                          {step.more.map(renderField)}
                          {step.id === 'taxes' && step.taxIds.map(renderTaxId)}
                        </More>
                      )}
                      {step.id === 'certificate' &&
                        (showsCard ? (
                          <CertificateCard
                            certificate={certificate}
                            name={t(`fiscalDocuments.step.${stepName('certificate')}`)}
                            taxId={certificate.tax_id && formatTaxId(certificate.tax_id, cnpjMask)}
                            canWrite={canWrite}
                            onReplace={() => {
                              setReplacing(true)
                              focusNext.current = sealed[0] ? fieldId(sealed[0].key) : null
                            }}
                            onRemove={() => setRemoving(true)}
                          />
                        ) : (
                          canWrite && (
                            <SealedFields
                              fields={sealed}
                              draft={sealedDraft}
                              errors={errors}
                              onChange={(key, value) => {
                                setSealedDraft((before) => ({ ...before, [key]: value }))
                                clearError(key)
                              }}
                            />
                          )
                        ))}
                      {canWrite && !showsCard && (
                        <div className="flex flex-wrap gap-2 pt-1">
                          <Button type="submit" className="max-sm:h-11" disabled={busy}>
                            {t(saving ? 'common.saving' : 'fiscalDocuments.setup.saveNext')}
                          </Button>
                          {step.optional && !done && (
                            <Button
                              type="button"
                              variant="ghost"
                              className="max-sm:h-11"
                              disabled={busy}
                              onClick={() => advance(step.id, setup, taxIds)}
                            >
                              {t('fiscalDocuments.setup.skip')}
                            </Button>
                          )}
                          {replacing && step.id === 'certificate' && (
                            <Button
                              type="button"
                              variant="ghost"
                              className="max-sm:h-11"
                              disabled={busy}
                              onClick={() => {
                                setReplacing(false)
                                setSealedDraft({})
                                setErrors({})
                                focusNext.current = 'certificate'
                              }}
                            >
                              {t('common.cancel')}
                            </Button>
                          )}
                        </div>
                      )}
                    </form>
                  )}
                </li>
              )
            })}
          </ol>
        </SectionCard>
      )}

      {ready && !setup.is_active ? (
        <SectionCard>
          <section aria-labelledby="fiscal-not-in-use" className="space-y-4 px-4 py-4 sm:px-5">
            <div>
              <h2 id="fiscal-not-in-use" className="text-sm font-semibold">
                {t('fiscalDocuments.setup.notInUse')}
              </h2>
              <p className="mt-0.5 text-sm text-muted-foreground">
                {t('fiscalDocuments.setup.notInUseText')}
              </p>
              {setup.environment === 'production' && (
                <p className="mt-0.5 text-sm text-muted-foreground">
                  {t('fiscalDocuments.environment.productionText')}
                </p>
              )}
            </div>
            {canWrite && (
              <Button
                type="button"
                size="sm"
                className="max-sm:h-11"
                disabled={busy}
                onClick={() => putInUse.mutate()}
              >
                {t('fiscalDocuments.setup.use')}
              </Button>
            )}
          </section>
        </SectionCard>
      ) : (
        <FiscalEnvironmentCard
          issuer={issuer}
          setup={setup}
          steps={steps}
          ready={ready}
          canWrite={canWrite}
          check={check}
          onSaved={keep}
          onOpenStep={goTo}
        />
      )}

      {ready && setup.is_active && (
        <FiscalModeCard issuer={issuer} setup={setup} canWrite={canWrite} onSaved={keep} />
      )}
      {children}

      {onContinue && ready && setup.is_active && (
        <Button className="max-sm:h-11 max-sm:w-full" onClick={onContinue}>
          {t('fiscalDocuments.issue.continue')}
        </Button>
      )}

      <DeleteConfirmationDialog
        open={removing}
        title={t(`fiscalDocuments.certificate.${signs ? 'removeTitle' : 'removeAccessTitle'}`)}
        description={t(`fiscalDocuments.certificate.${signs ? 'removeText' : 'removeAccessText'}`)}
        confirmLabel={t('common.remove')}
        isPending={busy}
        onClose={() => setRemoving(false)}
        onConfirm={() => removeSealed.mutate()}
      />
    </>
  )
}

/** Errors in the order the person reads the fields, so the focus goes to the first. */
function inOrder(step: FiscalStep, found: Record<string, string>): Record<string, string> {
  const documents = step.taxIds.map((kind) => `tax:${kind}`)
  const order =
    step.id === 'taxes'
      ? [...step.fields, ...step.more, ...documents]
      : [...documents, ...step.fields, ...step.more]
  return Object.fromEntries(order.filter((key) => found[key]).map((key) => [key, found[key]]))
}
