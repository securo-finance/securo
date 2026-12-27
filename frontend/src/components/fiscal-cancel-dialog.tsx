import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'

import { FieldShell, FiscalField } from '@/components/fiscal-field'
import { Problem } from '@/components/fiscal-parts'
import { FiscalTestBadge } from '@/components/fiscal-status'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { fiscalDocumentsKey } from '@/hooks/use-fiscal-invoice'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { fiscalDocuments } from '@/lib/api'
import {
  CANCEL_REASON,
  cancelReasonText,
  documentName,
  isBeingCancelled,
  isGoodCancelText,
  issueError,
  type IssueError,
} from '@/lib/fiscal-issue'
import { fieldId } from '@/lib/fiscal-setup'
import { formatCurrency } from '@/lib/format'
import type { FiscalDocument } from '@/types'

const TEXT = 'cancel.text'

/**
 * Check what is being cancelled, say why, and cancel. The request goes on by
 * itself if this is closed.
 */
export function FiscalCancelDialog({
  document: each,
  invoiceId,
  open,
  onOpenChange,
  beforeVoid = false,
}: {
  document: FiscalDocument
  invoiceId: string
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Came from voiding the invoice, which this document stops. */
  beforeVoid?: boolean
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [failure, setFailure] = useState<IssueError | null>(null)
  /** Closed by a cancellation that was asked for, not by the person giving up. */
  const asked = useRef(false)

  const reload = () => queryClient.invalidateQueries({ queryKey: fiscalDocumentsKey(invoiceId) })
  const cancel = useMutation({
    mutationFn: (payload: { reason: string; reason_code?: string }) =>
      fiscalDocuments.cancel(each.id, payload),
    onMutate: () => setFailure(null),
    onSuccess: (now) => {
      queryClient.setQueryData<FiscalDocument[]>(fiscalDocumentsKey(invoiceId), (before = []) =>
        before.map((one) => (one.id === now.id ? now : one)),
      )
      for (const key of ['invoices', 'invoice-facets']) {
        void queryClient.invalidateQueries({ queryKey: [key] })
      }
      void queryClient.invalidateQueries({ queryKey: ['invoice', invoiceId] })
      void queryClient.invalidateQueries({ queryKey: ['invoice-attachments', invoiceId] })
      asked.current = true
      onOpenChange(false)
    },
    onError: async (error) => {
      const found = issueError(error)
      // It may have been asked for all the same: the page tells from the document.
      await reload()
      const now = queryClient
        .getQueryData<FiscalDocument[]>(fiscalDocumentsKey(invoiceId))
        ?.find((one) => one.id === each.id)
      if (now && (now.status === 'cancelled' || isBeingCancelled(now))) {
        asked.current = true
        onOpenChange(false)
      } else {
        setFailure(found)
      }
    },
  })

  const change = (next: boolean) => {
    if (!next) {
      setFailure(null)
      if (cancel.isPending) void reload()
    }
    onOpenChange(next)
  }

  return (
    <Dialog open={open} onOpenChange={change}>
      <DialogContent
        className="max-sm:p-4 sm:max-w-lg"
        data-testid="fiscal-cancel-dialog"
        onCloseAutoFocus={(event) => {
          const opener = asked.current ? null : document.getElementById('fiscal-cancel-action')
          asked.current = false
          const target = opener ?? document.getElementById('fiscal-document')
          if (!target) return
          event.preventDefault()
          target.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle>{t('fiscalDocuments.cancel.title')}</DialogTitle>
          <DialogDescription>{t('fiscalDocuments.cancel.intro')}</DialogDescription>
        </DialogHeader>
        <Body
          document={each}
          invoiceId={invoiceId}
          beforeVoid={beforeVoid}
          sending={cancel.isPending}
          failure={failure}
          onSubmit={(payload) => {
            if (!cancel.isPending) cancel.mutate(payload)
          }}
          onClose={() => change(false)}
        />
      </DialogContent>
    </Dialog>
  )
}

/** Mounted only while the dialog is open, so it always starts empty. */
function Body({
  document: each,
  invoiceId,
  beforeVoid,
  sending,
  failure,
  onSubmit,
  onClose,
}: {
  document: FiscalDocument
  invoiceId: string
  beforeVoid: boolean
  sending: boolean
  failure: IssueError | null
  onSubmit: (payload: { reason: string; reason_code?: string }) => void
  onClose: () => void
}) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const choices = CANCEL_REASON[each.issuer]
  const [code, setCode] = useState('')
  const [text, setText] = useState('')
  const [tried, setTried] = useState(false)

  const noCode = !!choices && !code
  const badText = !isGoodCancelText(each.issuer, text)
  const choose = (next: string) => {
    // What the person wrote stays; what we suggested gives way.
    if (!text.trim() || text === cancelReasonText(code)) setText(cancelReasonText(next))
    setCode(next)
  }
  const submit = () => {
    setTried(true)
    if (noCode || badText) {
      const missing = noCode ? 'cancel.reason' : TEXT
      window.document.getElementById(fieldId(missing))?.focus()
      return
    }
    onSubmit({ reason: text.trim(), ...(code && { reason_code: code }) })
  }

  return (
    <form
      className="space-y-5"
      noValidate
      onSubmit={(event) => {
        event.preventDefault()
        submit()
      }}
    >
      {beforeVoid && <Problem>{t('invoices.errors.void_with_fiscal_document')}</Problem>}
      <div
        className="rounded-md border border-border bg-muted/50 px-3 py-2.5 text-sm"
        data-testid="fiscal-cancel-summary"
      >
        <p className="flex flex-wrap items-center gap-x-2 gap-y-1 font-medium">
          {documentName(each.document_type, each.document_number)}
          {each.environment === 'test' && <FiscalTestBadge />}
        </p>
        {each.customer_name && <p className="mt-0.5 break-words">{each.customer_name}</p>}
        {each.total !== null && each.currency && (
          <p className="mt-0.5 tabular-nums">
            {mask(formatCurrency(Number(each.total), each.currency, locale))}
          </p>
        )}
      </div>
      {choices && (
        <FiscalField
          issuer={each.issuer}
          field={{
            key: 'cancel.reason',
            kind: 'select',
            label: 'fiscalDocuments.cancel.reason',
            required: true,
            choices,
          }}
          value={code}
          config={{}}
          error={tried && noCode ? t('fiscalDocuments.setup.checkField') : undefined}
          disabled={sending}
          onChange={(next) => choose(String(next))}
          onPick={() => undefined}
        />
      )}
      {!noCode && (
        <FieldShell
          id={fieldId(TEXT)}
          label={t('fiscalDocuments.cancel.text')}
          hint={t('fiscalDocuments.cancel.textHint')}
          error={tried && badText ? t('fiscalDocuments.cancel.needsReason') : undefined}
        >
          {(aria) => (
            <textarea
              {...aria}
              id={fieldId(TEXT)}
              rows={2}
              maxLength={255}
              value={text}
              disabled={sending}
              onChange={({ target }) => setText(target.value)}
              className="w-full resize-y rounded-md border border-input bg-card px-3 py-2 text-sm shadow-xs outline-none transition-[color,box-shadow] focus-visible:border-ring focus-visible:ring-[2px] focus-visible:ring-ring/30 aria-invalid:border-destructive dark:bg-input/30"
            />
          )}
        </FieldShell>
      )}
      {failure && (
        <div role="alert" className="space-y-2">
          <Problem>
            {failure.message
              ? t(failure.message, t('fiscalDocuments.setup.checkField'))
              : t('fiscalDocuments.cancel.failed')}
          </Problem>
          {failure.code === 'needs_setup' && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="max-sm:h-11"
              onClick={() => navigate('/invoices/fiscal-setup', { state: { invoice: invoiceId } })}
            >
              {t('fiscalDocuments.issue.openSetup')}
            </Button>
          )}
        </div>
      )}
      <DialogFooter>
        <Button type="button" variant="outline" className="max-sm:h-11" onClick={onClose}>
          {t('fiscalDocuments.cancel.keep')}
        </Button>
        <Button
          type="submit"
          variant="destructive"
          className="max-sm:h-11"
          disabled={sending}
          data-testid="fiscal-cancel-submit"
        >
          {sending && <Loader2 className="size-4 motion-safe:animate-spin" />}
          {t('fiscalDocuments.cancel.action')}
        </Button>
      </DialogFooter>
    </form>
  )
}
