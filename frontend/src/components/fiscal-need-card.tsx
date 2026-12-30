import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import { CircleSlash, Loader2, Split, TriangleAlert, type LucideIcon } from 'lucide-react'

import { Problem } from '@/components/fiscal-parts'
import { PayeeFormDialog } from '@/components/payee-form-dialog'
import { SectionCard } from '@/components/invoice-ui'
import { Button } from '@/components/ui/button'
import { payees as payeesApi } from '@/lib/api'
import { NO_DOCUMENT, type FiscalDocumentType } from '@/lib/fiscal-choices'
import { issuerSays } from '@/lib/fiscal-setup'
import { cn } from '@/lib/utils'
import type { FiscalNeed } from '@/types'

const AT = 'fiscalDocuments.choices.need.'
/** Refusals with words of their own, the same the issue dialog says. */
const EXPLAINED = ['not_set_up', 'missing_data', 'invalid_credential']

/**
 * An invoice with no document yet, when there is something to say about it: one
 * on its way, what stopped it, why it can't have one, or that it needs none.
 */
export function FiscalNeedCard({
  need,
  types,
  saving,
  onIssue,
  payeeId,
  onChange,
}: {
  need: FiscalNeed
  types: FiscalDocumentType[]
  saving: boolean
  /** Left out for who can't issue. */
  onIssue?: () => void
  /** The client, whose record is completed first when that is all it needs. */
  payeeId: string | null
  /** Left out for who can't change it. */
  onChange?: (documentType: string) => void
}) {
  const { t } = useTranslation()
  const [clientOpen, setClientOpen] = useState(false)
  const { data: client, isFetching, isError, refetch } = useQuery({
    queryKey: ['payees', payeeId],
    queryFn: () => payeesApi.get(payeeId ?? ''),
    enabled: clientOpen && !!payeeId,
    retry: false,
  })
  const completeClient = () => {
    setClientOpen(true)
    if (isError) void refetch()
  }

  if (need.automatic?.status === 'queued') {
    return (
      <Shell Icon={Loader2} spins title={t(`${AT}queued`)} text={t(`${AT}queuedText`)} />
    )
  }
  if (need.automatic) {
    const { code, missing } = need.automatic
    const reasons = [...new Set(missing.map((each) => issuerSays(t, each.message)))]
    const isTheClient =
      !!payeeId && missing.length > 0 && missing.every((each) => each.field.startsWith('counterparty.'))
    return (
      <Shell
        Icon={TriangleAlert}
        tone="text-amber-700 dark:text-amber-400"
        title={t(`${AT}blocked`)}
        text={t(`${AT}${code && EXPLAINED.includes(code) ? 'blockedMissing' : 'blockedText'}`)}
      >
        {reasons.length > 0 && (
          <Problem>
            {reasons.map((each) => (
              <p key={each}>{each}</p>
            ))}
          </Problem>
        )}
        {onIssue && (
          <Button
            id="fiscal-issue-action"
            size="sm"
            className="max-sm:h-11"
            disabled={isTheClient && clientOpen && isFetching && !client}
            onClick={isTheClient ? completeClient : onIssue}
          >
            {t(isTheClient ? 'fiscalDocuments.client.complete' : `${AT}complete`)}
          </Button>
        )}
        {isTheClient && isError && !client && !isFetching && (
          <p role="alert" className="text-sm text-rose-700 dark:text-rose-400">
            {t('fiscalDocuments.client.loadFailed')}
          </p>
        )}
        {onIssue && isTheClient && client && (
          <PayeeFormDialog
            open={clientOpen}
            onOpenChange={setClientOpen}
            payee={client}
            documentType={need.document_type}
            onSaved={onIssue}
          />
        )}
      </Shell>
    )
  }
  if (need.mixed) {
    return (
      <Shell Icon={Split} title={t(`${AT}mixed`)} text={t(`${AT}mixedText`)}>
        {onChange && (
          <Button
            size="sm"
            variant="outline"
            className="max-sm:h-11"
            disabled={saving}
            onClick={() => onChange(NO_DOCUMENT)}
          >
            {t('fiscalDocuments.choices.pick.none')}
          </Button>
        )}
      </Shell>
    )
  }
  if (need.chosen !== NO_DOCUMENT) return null
  return (
    <Shell Icon={CircleSlash} title={t(`${AT}notNeeded`)}>
      {onChange && (
        <div className="flex flex-wrap gap-2">
          {types.map((each) => (
            <Button
              key={each.type}
              size="sm"
              variant="outline"
              className="max-sm:h-11"
              disabled={saving}
              onClick={() => onChange(each.type)}
            >
              {t(`${AT}needsOne`, { document: each.name })}
            </Button>
          ))}
        </div>
      )}
    </Shell>
  )
}

/** In the place of what the invoice needs, while who issues can't be told. */
export function FiscalSettingsFailedCard({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation()
  return (
    <Shell
      Icon={TriangleAlert}
      tone="text-amber-700 dark:text-amber-400"
      title={t('fiscalDocuments.setup.title')}
      text={t('fiscalDocuments.setup.loadFailed')}
    >
      <Button size="sm" variant="outline" className="max-sm:h-11" onClick={onRetry}>
        {t('common.retry')}
      </Button>
    </Shell>
  )
}

function Shell({
  Icon,
  title,
  text,
  tone = 'text-muted-foreground',
  spins = false,
  children,
}: {
  Icon: LucideIcon
  title: string
  text?: string
  tone?: string
  spins?: boolean
  children?: React.ReactNode
}) {
  return (
    <SectionCard className="mb-5">
      <section
        id="fiscal-document"
        tabIndex={-1}
        aria-label={title}
        className="flex items-start gap-3 px-4 py-4 outline-none sm:px-5"
        data-testid="fiscal-need"
      >
        <Icon
          className={cn('mt-0.5 size-5 shrink-0', tone, spins && 'animate-spin motion-reduce:animate-none')}
          aria-hidden="true"
        />
        <div className="min-w-0 flex-1 space-y-3">
          <div role="status">
            <h2 className="text-sm font-semibold">{title}</h2>
            {text && <p className="mt-0.5 text-sm text-muted-foreground">{text}</p>}
          </div>
          {children}
        </div>
      </section>
    </SectionCard>
  )
}
