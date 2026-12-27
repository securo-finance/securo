import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import {
  CircleCheck,
  CircleHelp,
  CircleSlash,
  CircleX,
  Clock,
  Copy,
  Download,
  ExternalLink,
  FlaskConical,
  Loader2,
  type LucideIcon,
} from 'lucide-react'
import { toast } from 'sonner'

import { More } from '@/components/fiscal-parts'
import { SectionCard } from '@/components/invoice-ui'
import { Button } from '@/components/ui/button'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { fiscalDocumentsKey } from '@/hooks/use-fiscal-invoice'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { fiscalDocuments, invoices } from '@/lib/api'
import { isHeldUp, isUnsettled, mainDocument, mayIssueAgain, refusalOf } from '@/lib/fiscal-issue'
import { formatCurrency } from '@/lib/format'
import { cn } from '@/lib/utils'
import type { FiscalDocument, FiscalEnvironment } from '@/types'

const GOOD = 'text-emerald-700 dark:text-emerald-400'
const BAD = 'text-destructive'
const QUIET = 'text-muted-foreground'

interface Look {
  Icon: LucideIcon
  tone: string
  spins?: boolean
}

const SENDING: Look = { Icon: Loader2, tone: QUIET, spins: true }

function lookOf(each: FiscalDocument): Look {
  if (each.status === 'issued') return { Icon: CircleCheck, tone: GOOD }
  if (each.status === 'refused') return { Icon: CircleX, tone: BAD }
  if (each.status === 'cancelled') return { Icon: CircleSlash, tone: QUIET }
  if (each.status === 'unknown') return { Icon: CircleHelp, tone: QUIET }
  return isHeldUp(each) ? { Icon: Clock, tone: QUIET } : SENDING
}

/**
 * Where the invoice's fiscal document stands: on its way, issued, refused,
 * cancelled, or not known yet. Nothing at all while there is none.
 */
export function FiscalDocumentCard({
  invoiceId,
  documents,
  sending,
  canWrite,
  environment,
  onIssue,
}: {
  invoiceId: string
  documents: FiscalDocument[]
  /** Asked for from here, with the answer still to come. */
  sending: boolean
  canWrite: boolean
  environment: FiscalEnvironment
  /** Opens the check to issue; absent where this invoice can't have one. */
  onIssue?: () => void
}) {
  const { t } = useTranslation()
  const main = mainDocument(documents)
  if (!main && !sending) return null
  const others = documents.filter((each) => each !== main)
  return (
    <SectionCard className="mb-5">
      <section
        aria-labelledby="fiscal-document"
        className="space-y-4 px-4 py-4 sm:px-5"
        data-testid="fiscal-document-card"
      >
        {sending || !main ? (
          <Heading
            main
            look={SENDING}
            title={t('fiscalDocuments.document.pending')}
            text={t('fiscalDocuments.document.pendingText')}
          />
        ) : (
          <Document
            main
            invoiceId={invoiceId}
            document={main}
            canWrite={canWrite}
            environment={environment}
            onIssue={onIssue}
          />
        )}
        {others.length > 0 && (
          <More label={t('fiscalDocuments.document.others')}>
            <ul className="divide-y divide-border border-t border-border">
              {others.map((each) => (
                <li key={each.id} className="py-4 last:pb-0">
                  <Document invoiceId={invoiceId} document={each} canWrite={canWrite} environment={environment} />
                </li>
              ))}
            </ul>
          </More>
        )}
      </section>
    </SectionCard>
  )
}

function Heading({
  main = false,
  look: { Icon, tone, spins },
  title,
  text,
  isTest = false,
}: {
  main?: boolean
  look: Look
  title: string
  text?: string
  isTest?: boolean
}) {
  const { t } = useTranslation()
  return (
    <div className="flex items-start gap-3">
      <Icon
        className={cn('mt-0.5 size-5 shrink-0', tone, spins && 'motion-safe:animate-spin')}
        aria-hidden="true"
      />
      <div className="min-w-0 flex-1" role={main ? 'status' : undefined}>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <h2
            id={main ? 'fiscal-document' : undefined}
            tabIndex={main ? -1 : undefined}
            className="rounded-sm text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {title}
          </h2>
          {isTest && (
            <span
              className="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[11px] font-semibold text-amber-700 dark:text-amber-300"
              data-testid="fiscal-document-test"
            >
              <FlaskConical className="size-3" aria-hidden="true" />
              {t('fiscalDocuments.document.testBadge')}
            </span>
          )}
        </div>
        {text && <p className="mt-1 text-sm text-muted-foreground">{text}</p>}
      </div>
    </div>
  )
}

function Document({
  main,
  invoiceId,
  document: each,
  canWrite,
  environment,
  onIssue,
}: {
  main?: boolean
  invoiceId: string
  document: FiscalDocument
  canWrite: boolean
  environment: FiscalEnvironment
  onIssue?: () => void
}) {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString(dateLocale) : '')

  const check = useMutation({
    mutationFn: () => fiscalDocuments.refresh(each.id),
    onSuccess: (now) =>
      queryClient.setQueryData<FiscalDocument[]>(fiscalDocumentsKey(invoiceId), (before = []) =>
        before.map((one) => (one.id === now.id ? now : one)),
      ),
    onError: () => toast.error(t('fiscalDocuments.document.checkFailed')),
  })

  const refusal = each.refusals[0]
  const why = refusalOf(refusal?.code ?? '')
  const total =
    each.total !== null && each.currency
      ? mask(formatCurrency(Number(each.total), each.currency, locale))
      : null

  const say = (): { title: string; text?: string } => {
    const at = 'fiscalDocuments.document.'
    if (each.status === 'issued') {
      const date = day(each.issued_at)
      return {
        title: t(`${at}issued`, { number: each.document_number ?? '' }),
        text: [date && t(`${at}issuedAt`, { date }), total].filter(Boolean).join(' · '),
      }
    }
    if (each.status === 'refused') {
      return { title: t(`${at}refusedTitle`), text: t(`fiscalDocuments.refusal.${why.reason}`) }
    }
    if (each.status === 'cancelled') {
      return {
        title: t(`${at}cancelled`, { number: each.document_number ?? '' }),
        text: each.cancelled_at ? t(`${at}cancelledAt`, { date: day(each.cancelled_at) }) : undefined,
      }
    }
    if (each.status === 'unknown') return { title: t(`${at}unknown`), text: t(`${at}unknownText`) }
    return isHeldUp(each)
      ? { title: t(`${at}waiting`), text: t(`${at}waitingText`) }
      : { title: t(`${at}pending`), text: t(`${at}pendingText`) }
  }

  const again = onIssue && canWrite && mayIssueAgain(each, environment)
  const looksForIt = canWrite && isUnsettled(each) && (each.status === 'unknown' || isHeldUp(each))
  return (
    <div className="space-y-3">
      <Heading main={main} look={lookOf(each)} {...say()} isTest={each.environment === 'test'} />
      <div className="space-y-3 sm:ps-8">
        {(each.status === 'issued' || each.status === 'cancelled') && (
          <Issued invoiceId={invoiceId} document={each} />
        )}
        {(again || looksForIt) && (
          <div className="flex flex-wrap gap-2">
            {looksForIt && (
              <Button
                variant="outline"
                size="sm"
                className="max-sm:h-11"
                disabled={check.isPending}
                onClick={() => check.mutate()}
              >
                {check.isPending && <Loader2 className="me-1.5 size-4 motion-safe:animate-spin" />}
                {t('fiscalDocuments.document.checkNow')}
              </Button>
            )}
            {again && each.status === 'refused' && why.fix === 'setup' && (
              <Button
                size="sm"
                className="max-sm:h-11"
                onClick={() => navigate('/invoices/fiscal-setup', { state: { invoice: invoiceId } })}
              >
                {t('fiscalDocuments.issue.openSetup')}
              </Button>
            )}
            {again && (
              <Button
                id="fiscal-issue-action"
                size="sm"
                variant={each.status === 'refused' && why.fix !== 'setup' ? 'default' : 'outline'}
                className="max-sm:h-11"
                onClick={onIssue}
              >
                {t(
                  each.status === 'refused'
                    ? 'fiscalDocuments.document.fixAndIssue'
                    : 'fiscalDocuments.document.issueAnother',
                )}
              </Button>
            )}
          </div>
        )}
        {each.status === 'refused' &&
          each.refusals.length > 0 &&
          // One we have no words for is said in the government's.
          (why.reason === 'other' ? (
            <Original refusals={each.refusals} />
          ) : (
            <More label={t('fiscalDocuments.document.original')}>
              <Original refusals={each.refusals} />
            </More>
          ))}
      </div>
    </div>
  )
}

function Original({ refusals }: { refusals: FiscalDocument['refusals'] }) {
  const { t } = useTranslation()
  return (
    <ul className="space-y-2 text-sm">
      {refusals.map(({ code, message }, index) => (
        <li key={index} className="break-words">
          <span className="font-medium">{code}</span>{' '}
          <span className="text-muted-foreground">{t(message, message)}</span>
        </li>
      ))}
    </ul>
  )
}

/** What the person hands over: the files, the key, and where anyone checks it. */
function Issued({ invoiceId, document: each }: { invoiceId: string; document: FiscalDocument }) {
  const { t } = useTranslation()
  const [copied, setCopied] = useState(false)
  const download = useMutation({
    mutationFn: async (file: FiscalDocument['files'][number]) => {
      const url = await invoices.attachments.blobUrl(invoiceId, file.id)
      const anchor = window.document.createElement('a')
      anchor.href = url
      anchor.download = file.filename
      anchor.click()
      URL.revokeObjectURL(url)
    },
    onError: () => toast.error(t('fiscalDocuments.document.downloadFailed')),
  })
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(each.external_id ?? '')
      setCopied(true)
      setTimeout(() => setCopied(false), 2500)
    } catch {
      // Blocked: the key is on the screen, to be selected.
    }
  }
  return (
    <>
      {each.files.length === 0 && each.status === 'issued' && (
        <p className="text-sm text-muted-foreground">{t('fiscalDocuments.document.filing')}</p>
      )}
      <div className="flex flex-wrap gap-2">
        {[...each.files]
          .sort((a, b) => a.format.localeCompare(b.format))
          .map((file) => (
            <Button
              key={file.id}
              variant="outline"
              size="sm"
              className="max-sm:h-11"
              disabled={download.isPending}
              onClick={() => download.mutate(file)}
            >
              <Download className="me-1.5 size-4" />
              {t(
                file.format === 'pdf'
                  ? 'invoices.action.downloadPdf'
                  : 'fiscalDocuments.document.downloadXml',
              )}
            </Button>
          ))}
        {each.verification_url && (
          <Button asChild variant="outline" size="sm" className="max-sm:h-11">
            <a href={each.verification_url} target="_blank" rel="noopener noreferrer">
              <ExternalLink className="me-1.5 size-4" />
              {t('fiscalDocuments.document.verify')}
            </a>
          </Button>
        )}
      </div>
      {each.external_id && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
          <p className="min-w-0 break-all">
            <span className="text-muted-foreground">{t('fiscalDocuments.document.key')}</span>{' '}
            <span className="tabular-nums">{each.external_id}</span>
          </p>
          <Button variant="ghost" size="sm" className="-ms-3 max-sm:h-11 sm:ms-0" onClick={() => void copy()}>
            <Copy className="me-1.5 size-4" />
            <span aria-live="polite">
              {t(copied ? 'update.copied' : 'fiscalDocuments.document.copyKey')}
            </span>
          </Button>
        </div>
      )}
    </>
  )
}
