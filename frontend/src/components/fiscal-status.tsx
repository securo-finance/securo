import { useTranslation } from 'react-i18next'
import {
  FileCheck2,
  FileClock,
  FileMinus2,
  FileText,
  FileX2,
  FlaskConical,
  type LucideIcon,
} from 'lucide-react'

import { Hint } from '@/components/ui/tooltip'
import { cn } from '@/lib/utils'
import type { InvoiceFiscalStatus } from '@/types'

type Standing = 'issued' | 'refused' | 'waiting' | 'cancelled' | 'missing'

const LOOKS: Record<Standing, { Icon: LucideIcon; icon: string; badge: string }> = {
  issued: {
    Icon: FileCheck2,
    icon: 'text-emerald-600 dark:text-emerald-400',
    badge:
      'bg-emerald-50 text-emerald-700 border-emerald-100 dark:bg-emerald-500/10 dark:text-emerald-400 dark:border-emerald-500/20',
  },
  refused: {
    Icon: FileX2,
    icon: 'text-rose-600 dark:text-rose-400',
    badge:
      'bg-rose-50 text-rose-700 border-rose-100 dark:bg-rose-500/10 dark:text-rose-400 dark:border-rose-500/20',
  },
  waiting: { Icon: FileClock, icon: 'text-muted-foreground', badge: 'bg-muted text-foreground border-border' },
  cancelled: {
    Icon: FileMinus2,
    icon: 'text-muted-foreground',
    badge: 'bg-muted text-muted-foreground border-border',
  },
  missing: { Icon: FileText, icon: 'text-muted-foreground', badge: '' },
}

/** Pending, processing and unknown are one thing to who waits. */
const standingOf = (status: InvoiceFiscalStatus): Standing =>
  status === 'pending' || status === 'processing' || status === 'unknown' ? 'waiting' : status

const label = (standing: Standing) => `fiscalDocuments.list.status.${standing}`

/** Beside an invoice's client: how its fiscal document stands, quietly. */
export function FiscalStatusIcon({ status }: { status: InvoiceFiscalStatus }) {
  const { t } = useTranslation()
  const standing = standingOf(status)
  const { Icon, icon } = LOOKS[standing]
  return (
    <Hint label={t(label(standing))}>
      <span
        role="img"
        aria-label={t(label(standing))}
        className={cn('mt-0.5 shrink-0', icon)}
        data-testid={`invoice-row-fiscal-${standing}`}
      >
        <Icon className="size-3.5" aria-hidden="true" />
      </span>
    </Hint>
  )
}

/** The same in words, where a phone shows no hint. */
export function FiscalStatusText({ status }: { status: InvoiceFiscalStatus }) {
  const { t } = useTranslation()
  return <>{t(label(standingOf(status)))}</>
}

export function FiscalStatusBadge({ status }: { status: InvoiceFiscalStatus }) {
  const { t } = useTranslation()
  const standing = standingOf(status)
  return (
    <span
      className={cn(
        'inline-block rounded-full border px-2 py-0.5 text-[11px] font-semibold sm:whitespace-nowrap',
        LOOKS[standing].badge,
      )}
      data-testid={`fiscal-status-${standing}`}
    >
      {t(label(standing))}
    </span>
  )
}

/** Said wherever a document issued as a test is shown. */
export function FiscalTestBadge() {
  const { t } = useTranslation()
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300"
      data-testid="fiscal-document-test"
    >
      <FlaskConical className="size-3" aria-hidden="true" />
      {t('fiscalDocuments.document.testBadge')}
    </span>
  )
}
