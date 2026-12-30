import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { SectionCard } from '@/components/invoice-ui'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { useWorkspace } from '@/contexts/workspace-context'
import { fiscalDocuments } from '@/lib/api'
import { defaultDocument, documentTypes, NO_DOCUMENT } from '@/lib/fiscal-choices'
import type { FiscalChoices, FiscalIssuer, FiscalIssuerSetup, ProductKind } from '@/types'

const AT = 'fiscalDocuments.choices.'
/** One save at a time: an answer that came late would bring back what was changed since. */
const SAVING = { id: 'fiscal-choices' }

/** Whether this workspace issues fiscal documents at all. */
export function FiscalSwitchCard({
  choices,
  canWrite,
  onSaved,
}: {
  choices: FiscalChoices
  canWrite: boolean
  onSaved: (choices: FiscalChoices, workspaceId?: string) => void
}) {
  const { t } = useTranslation()
  const workspaceId = useWorkspace().current?.id
  const save = useMutation({
    scope: SAVING,
    mutationFn: (change: { enabled: boolean; workspaceId?: string }) =>
      fiscalDocuments.saveChoices({ enabled: change.enabled }, change.workspaceId),
    onSuccess: (saved, change) => onSaved(saved, change.workspaceId),
    onError: () => toast.error(t('fiscalDocuments.setup.saveFailed')),
  })
  return (
    <SectionCard>
      <div className="flex items-start justify-between gap-4 px-4 py-4 sm:px-5">
        <div className="min-w-0">
          <h2 id="fiscal-switch" className="text-sm font-semibold">
            {t(`${AT}switch`)}
          </h2>
          <p className="mt-0.5 text-sm text-muted-foreground">
            {t(`${AT}${choices.enabled ? 'onText' : 'offText'}`)}
          </p>
        </div>
        <Switch
          className="mt-0.5"
          checked={save.isPending ? save.variables.enabled : choices.enabled}
          disabled={!canWrite || save.isPending}
          onCheckedChange={(enabled) => save.mutate({ enabled, workspaceId })}
          aria-labelledby="fiscal-switch"
        />
      </div>
    </SectionCard>
  )
}

/**
 * When a document is issued: on a click, or with the invoice.
 *
 * For real and by itself means nobody looks at each one, so that is confirmed
 * with what it means written out, apart from issuing for real.
 */
export function FiscalModeCard({
  issuer,
  setup,
  canWrite,
  onSaved,
}: {
  issuer: FiscalIssuer
  setup: FiscalIssuerSetup
  canWrite: boolean
  onSaved: (setup: FiscalIssuerSetup) => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [confirming, setConfirming] = useState(false)
  const automaticOption = useRef<HTMLInputElement>(null)
  const real = setup.environment === 'production'

  const save = useMutation({
    mutationFn: (automatic: boolean) =>
      fiscalDocuments.saveMode(issuer.key, {
        automatic,
        environment: setup.environment,
        confirmed: automatic && real,
      }),
    onSuccess: (saved) => {
      setConfirming(false)
      onSaved(saved)
    },
    onError: () => {
      setConfirming(false)
      toast.error(t('fiscalDocuments.setup.saveFailed'))
      // Someone may have changed between tests and the real thing meanwhile.
      void queryClient.invalidateQueries({ queryKey: ['fiscal-setup'] })
    },
  })
  const pick = (automatic: boolean) => {
    if (automatic === setup.automatic) return
    if (automatic && real) setConfirming(true)
    else save.mutate(automatic)
  }

  return (
    <SectionCard>
      <fieldset className="space-y-3 px-4 py-4 sm:px-5" disabled={!canWrite || save.isPending}>
        <legend className="float-start mb-3 w-full text-sm font-semibold">{t(`${AT}mode.title`)}</legend>
        {[false, true].map((automatic) => {
          const name = automatic ? 'automatic' : 'manual'
          return (
            <label
              key={name}
              htmlFor={`fiscal-mode-${name}`}
              className="clear-both flex items-start gap-3 text-sm has-enabled:cursor-pointer max-sm:min-h-11"
            >
              <input
                ref={automatic ? automaticOption : undefined}
                id={`fiscal-mode-${name}`}
                type="radio"
                name="fiscal-mode"
                className="mt-0.5 size-4 shrink-0 accent-primary"
                checked={setup.automatic === automatic}
                onChange={() => pick(automatic)}
                aria-labelledby={`fiscal-mode-${name}-name`}
                aria-describedby={`fiscal-mode-${name}-hint`}
              />
              <span className="min-w-0">
                <span id={`fiscal-mode-${name}-name`} className="block font-medium">
                  {t(`${AT}mode.${name}`)}
                </span>
                <span id={`fiscal-mode-${name}-hint`} className="block text-muted-foreground">
                  {t(`${AT}mode.${name}Hint`)}
                </span>
              </span>
            </label>
          )
        })}
      </fieldset>

      <Dialog
        open={confirming}
        onOpenChange={(open) => {
          if (!open && !save.isPending) setConfirming(false)
        }}
      >
        <DialogContent
          className="sm:max-w-md"
          showCloseButton={!save.isPending}
          onCloseAutoFocus={(event) => {
            event.preventDefault()
            automaticOption.current?.focus()
          }}
        >
          <DialogHeader>
            <DialogTitle>{t(`${AT}mode.confirmTitle`)}</DialogTitle>
            <DialogDescription>{t(`${AT}mode.confirmText`)}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              className="max-sm:h-11"
              onClick={() => setConfirming(false)}
              disabled={save.isPending}
            >
              {t('common.cancel')}
            </Button>
            <Button className="max-sm:h-11" onClick={() => save.mutate(true)} disabled={save.isPending}>
              {t(`${AT}mode.confirm`)}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </SectionCard>
  )
}

/** What a service and a product generate when the product itself doesn't say. */
export function FiscalDefaultsCard({
  issuers,
  choices,
  canWrite,
  onSaved,
}: {
  issuers: FiscalIssuer[]
  choices: FiscalChoices
  canWrite: boolean
  onSaved: (choices: FiscalChoices, workspaceId?: string) => void
}) {
  const { t } = useTranslation()
  const workspaceId = useWorkspace().current?.id
  const save = useMutation({
    scope: SAVING,
    mutationFn: (change: { kind: ProductKind; type: string; workspaceId?: string }) =>
      fiscalDocuments.saveChoices(
        { [change.kind === 'product' ? 'product_document' : 'service_document']: change.type },
        change.workspaceId,
      ),
    onSuccess: (saved, change) => onSaved(saved, change.workspaceId),
    onError: () => toast.error(t('fiscalDocuments.setup.saveFailed')),
  })
  return (
    <SectionCard>
      <section aria-labelledby="fiscal-defaults" className="space-y-4 px-4 py-4 sm:px-5">
        <div>
          <h2 id="fiscal-defaults" className="text-sm font-semibold">
            {t(`${AT}defaults.title`)}
          </h2>
          <p className="mt-0.5 text-sm text-muted-foreground">{t(`${AT}defaults.text`)}</p>
        </div>
        <div className="grid gap-4 sm:grid-cols-2">
          {(['service', 'product'] as const).map((kind) => {
            const types = documentTypes(issuers, kind)
            const value = defaultDocument(choices, kind)
            const id = `fiscal-default-${kind}`
            if (types.length === 0 && value === NO_DOCUMENT) {
              return (
                <div key={kind} className="space-y-1.5 text-sm">
                  <p className="font-medium">{t(`${AT}defaults.${kind}`)}</p>
                  <p className="text-muted-foreground">{t(`${AT}defaults.unavailable`)}</p>
                </div>
              )
            }
            // Its issuer is gone: still what it says, until something else is picked.
            const known = types.some((each) => each.type === value) || value === NO_DOCUMENT
            const shown = known ? types : [...types, { type: value, name: value }]
            return (
              <div key={kind} className="space-y-1.5">
                <Label htmlFor={id}>{t(`${AT}defaults.${kind}`)}</Label>
                <Select
                  value={value}
                  onValueChange={(type) => save.mutate({ kind, type, workspaceId })}
                  disabled={!canWrite || save.isPending}
                >
                  <SelectTrigger id={id} className="w-full max-sm:h-11!">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {shown.map((each) => (
                      <SelectItem key={each.type} value={each.type}>
                        {each.name}
                      </SelectItem>
                    ))}
                    <SelectItem value={NO_DOCUMENT}>{t(`${AT}defaults.none`)}</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            )
          })}
        </div>
      </section>
    </SectionCard>
  )
}
