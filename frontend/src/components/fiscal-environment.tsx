import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation } from '@tanstack/react-query'
import { CircleCheck, FlaskConical, Stamp, TriangleAlert } from 'lucide-react'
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
import type { useFiscalCheck } from '@/hooks/use-fiscal-check'
import { fiscalDocuments } from '@/lib/api'
import { fiscalError, stepOfProblem, type FiscalStep, type FiscalStepId } from '@/lib/fiscal-setup'
import type { FiscalEnvironment, FiscalIssuer, FiscalIssuerSetup } from '@/types'

type FiscalCheckMutation = ReturnType<typeof useFiscalCheck>

/**
 * Tests or the real thing, and whether it works.
 *
 * Everything starts as a test. Issuing for real is an act of its own: checked
 * with the government first, then confirmed with what it means written out.
 */
export function FiscalEnvironmentCard({
  issuer,
  setup,
  steps,
  ready,
  canWrite,
  onSaved,
  onOpenStep,
  check,
}: {
  issuer: FiscalIssuer
  setup: FiscalIssuerSetup
  steps: FiscalStep[]
  /** Every step that can't be left out is done. */
  ready: boolean
  canWrite: boolean
  onSaved: (setup: FiscalIssuerSetup) => void
  onOpenStep: (id: FiscalStepId) => void
  check: FiscalCheckMutation
}) {
  const { t } = useTranslation()
  const [confirming, setConfirming] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const real = setup.environment === 'production'

  const save = useMutation({
    mutationFn: (environment: FiscalEnvironment) =>
      fiscalDocuments.saveSetup(issuer.key, { environment, config: setup.config }),
    onSuccess: (saved) => {
      setConfirming(false)
      check.reset()
      onSaved(saved)
      // The button is gone with the old environment: the new one is said instead.
      heading.current?.focus()
    },
    onError: () => toast.error(t('fiscalDocuments.setup.saveFailed')),
  })

  const goLive = () => {
    if (!issuer.can_check) return setConfirming(true)
    check.mutate('production', {
      onSuccess: (result) => {
        if (result.problems.length === 0) setConfirming(true)
      },
    })
  }

  const busy = check.isPending || save.isPending
  const Icon = real ? Stamp : FlaskConical
  return (
    <SectionCard>
      <section aria-labelledby="fiscal-environment" className="space-y-4 px-4 py-4 sm:px-5">
        <div className="flex items-start gap-3">
          <Icon className="mt-0.5 size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <div className="min-w-0">
            <h2 ref={heading} tabIndex={-1} id="fiscal-environment" className="text-sm font-semibold outline-none">
              {t(
                real
                  ? 'fiscalDocuments.environment.production'
                  : ready
                    ? 'fiscalDocuments.environment.testReady'
                    : 'fiscalDocuments.environment.test',
              )}
            </h2>
            <p className="mt-0.5 text-sm text-muted-foreground">
              {t(
                real
                  ? 'fiscalDocuments.environment.productionText'
                  : 'fiscalDocuments.environment.testText',
              )}
            </p>
          </div>
        </div>

        <CheckResult check={check} steps={steps} ready={ready} onOpenStep={onOpenStep} />

        {canWrite && (
          <div className="flex flex-wrap gap-2">
            {issuer.can_check && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="max-sm:h-11"
                disabled={!ready || busy}
                onClick={() => check.mutate(setup.environment)}
              >
                {t('fiscalDocuments.check.action')}
              </Button>
            )}
            {real ? (
              issuer.environments.includes('test') && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="max-sm:h-11"
                  disabled={busy}
                  onClick={() => save.mutate('test')}
                >
                  {t('fiscalDocuments.environment.backToTest')}
                </Button>
              )
            ) : (
              issuer.environments.includes('production') && (
                <Button
                  ref={trigger}
                  type="button"
                  size="sm"
                  className="max-sm:h-11"
                  disabled={!ready || busy}
                  onClick={goLive}
                >
                  {t('fiscalDocuments.environment.goLive')}
                </Button>
              )
            )}
          </div>
        )}
      </section>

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
            // Opened by an answer and not by a click, so there is nothing to go back to by itself.
            event.preventDefault()
            ;(trigger.current ?? heading.current)?.focus()
          }}
        >
          <DialogHeader>
            <DialogTitle>{t('fiscalDocuments.environment.confirmTitle')}</DialogTitle>
            <DialogDescription>{t('fiscalDocuments.environment.confirmText')}</DialogDescription>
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
            <Button
              className="max-sm:h-11"
              onClick={() => save.mutate('production')}
              disabled={save.isPending}
            >
              {t('fiscalDocuments.environment.confirm')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </SectionCard>
  )
}

function CheckResult({
  check,
  steps,
  ready,
  onOpenStep,
}: {
  check: FiscalCheckMutation
  steps: FiscalStep[]
  ready: boolean
  onOpenStep: (id: FiscalStepId) => void
}) {
  const { t } = useTranslation()
  let content: React.ReactNode = null
  if (!ready) {
    content = <p className="text-sm text-muted-foreground">{t('fiscalDocuments.check.waiting')}</p>
  } else if (check.isPending) {
    content = <p className="text-sm text-muted-foreground">{t('fiscalDocuments.check.running')}</p>
  } else if (check.isError) {
    const { key, status } = fiscalError(check.error)
    const said = key.startsWith('fiscalDocuments.certificate')
      ? key
      : status === 503
        ? 'fiscalDocuments.check.unavailable'
        : 'fiscalDocuments.check.failed'
    content = <Problem>{t(said)}</Problem>
  } else if (check.data && check.data.problems.length > 0) {
    content = check.data.problems.map((problem) => {
      const step = stepOfProblem(steps, problem)
      return (
        <Problem key={`${problem.field}:${problem.message}`}>
          {t(problem.message, problem.message)}{' '}
          {step && (
            <button
              type="button"
              className="font-medium underline underline-offset-2 hover:no-underline"
              onClick={() => onOpenStep(step)}
            >
              {t('fiscalDocuments.check.fix')}
            </button>
          )}
        </Problem>
      )
    })
  } else if (check.data) {
    content = (
      <p className="flex items-start gap-2 text-sm text-emerald-700 dark:text-emerald-400">
        <CircleCheck className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
        {t('fiscalDocuments.check.ok')}
      </p>
    )
  }
  return (
    <div role="status" className="space-y-2 empty:hidden">
      {content}
    </div>
  )
}

function Problem({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-700 dark:text-amber-300">
      <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <p className="min-w-0">{children}</p>
    </div>
  )
}
