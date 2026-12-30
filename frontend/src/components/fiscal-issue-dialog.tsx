import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { FlaskConical, Stamp } from 'lucide-react'

import { FormDialogBody, FormDialogContent } from '@/components/form-dialog'
import { FiscalIssueForm } from '@/components/fiscal-issue-form'
import { Problem } from '@/components/fiscal-parts'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Skeleton } from '@/components/ui/skeleton'
import { fiscalDocumentsKey, fiscalNeedKey } from '@/hooks/use-fiscal-invoice'
import { fiscalDocuments } from '@/lib/api'
import { fieldOfMissing, issueError, type IssueError } from '@/lib/fiscal-issue'
import { issuerSays } from '@/lib/fiscal-setup'
import type {
  FiscalDocument,
  FiscalEnvironment,
  FiscalIssuePayload,
  FiscalIssuer,
  FiscalIssuerSetup,
  FiscalPreview,
} from '@/types'

/** What of an invoice's page changes once a document is asked for. */
const TOUCHED = ['fiscal-setup', 'products', 'payees', 'invoices']

/** What the invoice generates isn't what this page was told any more. */
const CHANGED: IssueError['code'][] = ['turned_off', 'mixed_invoice', 'not_needed']

/**
 * Check and issue, on one screen.
 *
 * Opening it says at once whether anything is missing. What is, is filled in
 * right here and kept on the client or the product, so the next one is two
 * clicks. The request goes on by itself if this is closed.
 */
export function FiscalIssueDialog({
  open,
  onOpenChange,
  invoiceId,
  issuer,
  setup,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  invoiceId: string
  issuer: FiscalIssuer
  setup: FiscalIssuerSetup
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [failure, setFailure] = useState<IssueError | null>(null)
  /** Goes up when the server finds something missing, for the form to point at it. */
  const [refusals, setRefusals] = useState(0)
  /** Closed by a document that was asked for, not by the person giving up. */
  const asked = useRef(false)

  const reload = () => queryClient.invalidateQueries({ queryKey: fiscalDocumentsKey(invoiceId) })
  const issue = useMutation({
    mutationKey: ['fiscal-issue', invoiceId],
    mutationFn: (payload: FiscalIssuePayload & { environment: FiscalEnvironment }) =>
      fiscalDocuments.issue(payload),
    onMutate: () => setFailure(null),
    onSuccess: (made) => {
      queryClient.setQueryData<FiscalDocument[]>(fiscalDocumentsKey(invoiceId), (before = []) => [
        made,
        ...before.filter((each) => each.id !== made.id),
      ])
      for (const key of TOUCHED) void queryClient.invalidateQueries({ queryKey: [key] })
      void queryClient.invalidateQueries({ queryKey: ['invoice', invoiceId] })
      void queryClient.invalidateQueries({ queryKey: fiscalNeedKey(invoiceId) })
      void queryClient.invalidateQueries({ queryKey: ['invoice-attachments', invoiceId] })
      asked.current = true
      onOpenChange(false)
    },
    onError: async (error) => {
      const found = issueError(error)
      if (found.code === 'missing_data' || found.code === 'environment_changed') {
        await queryClient.invalidateQueries({ queryKey: ['fiscal-preview', invoiceId] })
        void queryClient.invalidateQueries({ queryKey: ['fiscal-setup'] })
      }
      if (CHANGED.includes(found.code)) {
        void queryClient.invalidateQueries({ queryKey: ['fiscal-choices'] })
        void queryClient.invalidateQueries({ queryKey: fiscalNeedKey(invoiceId) })
      }
      if (found.code === 'missing_data') setRefusals((count) => count + 1)
      else setFailure(found)
      // Whatever came of it, the request may be there: the page tells from it.
      if (found.code !== 'missing_data') await reload()
      if (found.code === 'already_requested') {
        asked.current = true
        onOpenChange(false)
      }
    },
  })

  const change = (next: boolean) => {
    if (!next) {
      setFailure(null)
      // Closed while it was being sent: the page picks it up from here.
      if (issue.isPending) void reload()
    }
    onOpenChange(next)
  }

  return (
    <Dialog open={open} onOpenChange={change}>
      <FormDialogContent
        steady
        // A sentence and a button don't need the height of the form.
        className="sm:max-w-xl has-[[data-brief]]:h-auto!"
        data-testid="fiscal-issue-dialog"
        onCloseAutoFocus={(event) => {
          const opener = asked.current ? null : document.getElementById('fiscal-issue-action')
          asked.current = false
          const target = opener ?? document.getElementById('fiscal-document')
          if (!target) return
          event.preventDefault()
          target.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle>{t('fiscalDocuments.issue.action')}</DialogTitle>
          <DialogDescription>{t('fiscalDocuments.issue.intro')}</DialogDescription>
        </DialogHeader>
        <Body
          invoiceId={invoiceId}
          issuer={issuer}
          setup={setup}
          sending={issue.isPending}
          failure={failure}
          refusals={refusals}
          onSubmit={(payload, environment) => {
            if (!issue.isPending) issue.mutate({ ...payload, environment })
          }}
          onClose={() => change(false)}
        />
      </FormDialogContent>
    </Dialog>
  )
}

/** Mounted only while the dialog is open, so it always starts from what is saved. */
function Body({
  invoiceId,
  issuer,
  setup,
  sending,
  failure,
  refusals,
  onSubmit,
  onClose,
}: {
  invoiceId: string
  issuer: FiscalIssuer
  setup: FiscalIssuerSetup
  sending: boolean
  failure: IssueError | null
  refusals: number
  onSubmit: (payload: FiscalIssuePayload, environment: FiscalEnvironment) => void
  onClose: () => void
}) {
  const { t } = useTranslation()
  const start = useQuery({
    queryKey: ['fiscal-preview', invoiceId, null],
    queryFn: () => fiscalDocuments.preview({ invoice_id: invoiceId }),
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
    retry: false,
  })

  const refused = failure ?? (start.isError ? issueError(start.error) : null)
  if (refused?.code === 'needs_setup') {
    return <NeedsSetup invoiceId={invoiceId} reasons={refused.message ? [refused.message] : []} />
  }
  if (start.isError && !start.data) {
    return (
      <div className="space-y-3 py-6 text-center" data-brief>
        <p role="alert" className="text-sm text-muted-foreground">
          {t('fiscalDocuments.issue.loadFailed')}
        </p>
        <Button variant="outline" size="sm" className="max-sm:h-11" onClick={() => void start.refetch()}>
          {t('common.retry')}
        </Button>
      </div>
    )
  }
  if (!start.data) {
    return (
      <FormDialogBody aria-busy="true">
        {['h-10', 'h-16', 'h-28', 'h-16'].map((height, row) => (
          <Skeleton key={row} className={`${height} w-full rounded-md`} />
        ))}
      </FormDialogBody>
    )
  }
  const ofTheCompany = start.data.missing.filter((each) => fieldOfMissing(issuer, each.field) === 'setup')
  if (ofTheCompany.length > 0) {
    return (
      <NeedsSetup
        invoiceId={invoiceId}
        reasons={
          // One never set up lacks everything: the list would say nothing.
          setup.is_active && setup.missing.length === 0
            ? ofTheCompany.map((each) => each.message)
            : []
        }
      />
    )
  }
  return (
    <FiscalIssueForm
      lead={<EnvironmentLine preview={start.data} />}
      invoiceId={invoiceId}
      issuer={issuer}
      regime={String(setup.config.tax_regime ?? '')}
      simplesRegime={String(setup.config.simples_regime ?? '')}
      start={start.data}
      sending={sending}
      refusals={refusals}
      notice={refused && t(`fiscalDocuments.issue.error.${refused.code}`)}
      onSubmit={onSubmit}
      onClose={onClose}
    />
  )
}

function EnvironmentLine({ preview }: { preview: FiscalPreview }) {
  const { t } = useTranslation()
  const real = preview.environment === 'production'
  const Icon = real ? Stamp : FlaskConical
  return (
    <div
      className="flex items-start gap-2 rounded-md border border-border bg-muted/50 px-3 py-2 text-sm"
      data-testid="fiscal-issue-environment"
    >
      <Icon className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
      <p className="min-w-0">
        <span className="font-medium">
          {t(real ? 'fiscalDocuments.environment.production' : 'fiscalDocuments.environment.test')}
        </span>
        <span className="block text-xs text-foreground/80">
          {t(
            real
              ? 'fiscalDocuments.environment.productionText'
              : 'fiscalDocuments.environment.testText',
          )}
        </span>
      </p>
    </div>
  )
}

/** The company isn't ready to issue: said before anything is filled in here. */
function NeedsSetup({ invoiceId, reasons }: { invoiceId: string; reasons: string[] }) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  // It shows up after the dialog took the focus, so it asks for it.
  const action = useRef<HTMLButtonElement>(null)
  useEffect(() => action.current?.focus(), [])
  const known = [...new Set(reasons)]
  return (
    <>
      <div className="space-y-3 text-sm" data-brief>
        <p className="font-medium">
          {t(
            known.length > 0
              ? 'fiscalDocuments.issue.setupIncomplete'
              : 'fiscalDocuments.issue.setupNeeded',
          )}
        </p>
        {known.map((reason) => (
          <Problem key={reason}>{issuerSays(t, reason)}</Problem>
        ))}
        <p className="text-muted-foreground">{t('fiscalDocuments.issue.setupReturn')}</p>
      </div>
      <DialogFooter>
        <Button
          ref={action}
          className="max-sm:h-11"
          onClick={() => navigate('/invoices/fiscal-setup', { state: { invoice: invoiceId } })}
        >
          {t('fiscalDocuments.issue.openSetup')}
        </Button>
      </DialogFooter>
    </>
  )
}
