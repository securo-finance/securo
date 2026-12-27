import { useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { FileKey2, ShieldCheck, TriangleAlert } from 'lucide-react'

import { FieldShell } from '@/components/fiscal-field'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useDateLocale } from '@/hooks/use-display-locale'
import { certificateState, fieldId } from '@/lib/fiscal-setup'
import { cn } from '@/lib/utils'
import type { FiscalConfigField, FiscalCredential } from '@/types'

export type SealedDraft = Record<string, File | string>

/** What an issuer signs with, asked for together: a file and its password. */
export function SealedFields({
  fields,
  draft,
  errors,
  onChange,
}: {
  fields: FiscalConfigField[]
  draft: SealedDraft
  errors: Record<string, string>
  onChange: (key: string, value: File | string) => void
}) {
  const { t } = useTranslation()
  return (
    <>
      {fields.map((field) => {
        const id = fieldId(field.key)
        const value = draft[field.key]
        return (
          <FieldShell key={field.key} id={id} label={t(field.label, field.label)} error={errors[field.key]}>
            {(aria) =>
              field.kind === 'certificate' ? (
                <FilePicker
                  id={id}
                  aria={aria}
                  file={value instanceof File ? value : null}
                  onChange={(file) => onChange(field.key, file)}
                />
              ) : (
                <Input
                  {...aria}
                  id={id}
                  type="password"
                  // Not this site's password: a browser shouldn't offer one, nor keep it.
                  autoComplete="new-password"
                  value={typeof value === 'string' ? value : ''}
                  className="max-sm:h-11 sm:max-w-80"
                  onChange={(event) => onChange(field.key, event.target.value)}
                />
              )
            }
          </FieldShell>
        )
      })}
      <p className="flex items-start gap-1.5 text-xs text-muted-foreground">
        <ShieldCheck className="size-4 shrink-0" aria-hidden="true" />
        {t('fiscalDocuments.certificate.sealed')}
      </p>
    </>
  )
}

function FilePicker({
  id,
  aria,
  file,
  onChange,
}: {
  id: string
  aria: { 'aria-describedby'?: string; 'aria-invalid'?: boolean }
  file: File | null
  onChange: (file: File) => void
}) {
  const { t } = useTranslation()
  const input = useRef<HTMLInputElement>(null)
  return (
    <div className="flex flex-wrap items-center gap-3">
      <Button
        {...aria}
        id={id}
        type="button"
        variant="outline"
        className="max-sm:h-11"
        aria-labelledby={`${id}-label ${id} ${id}-name`}
        onClick={() => input.current?.click()}
      >
        <FileKey2 aria-hidden="true" />
        {t(file ? 'fiscalDocuments.certificate.change' : 'fiscalDocuments.certificate.choose')}
      </Button>
      <span id={`${id}-name`} className="min-w-0 break-all text-sm text-muted-foreground">
        {file?.name ?? t('fiscalDocuments.certificate.none')}
      </span>
      <input
        ref={input}
        type="file"
        accept=".pfx,.p12,application/x-pkcs12"
        className="hidden"
        tabIndex={-1}
        data-testid="fiscal-certificate-file"
        onChange={(event) => {
          const chosen = event.target.files?.[0]
          if (chosen) onChange(chosen)
          event.target.value = ''
        }}
      />
    </div>
  )
}

/** Whose certificate is saved and until when, with what can be done about it. */
export function CertificateCard({
  certificate,
  name,
  taxId,
  canWrite,
  onReplace,
  onRemove,
}: {
  certificate: FiscalCredential
  /** What it is called when nobody's name came with it. */
  name: string
  /** Its document, already written the way people read it. */
  taxId: string | null
  canWrite: boolean
  onReplace: () => void
  onRemove: () => void
}) {
  const { t } = useTranslation()
  const dateLocale = useDateLocale()
  const state = certificateState(certificate.valid_until)
  const date = certificate.valid_until
    ? new Date(certificate.valid_until).toLocaleDateString(dateLocale)
    : null
  return (
    <div className="space-y-3">
      <div className="rounded-lg border border-border px-3 py-3" data-testid="fiscal-certificate">
        <p className="break-words text-sm font-medium">
          {certificate.holder ?? name}
        </p>
        {taxId && <p className="mt-0.5 text-sm tabular-nums text-muted-foreground">{taxId}</p>}
        {date && state === 'valid' && (
          <p className="mt-0.5 text-sm text-muted-foreground">
            {t('fiscalDocuments.certificate.validUntil', { date })}
          </p>
        )}
        {date && state !== 'valid' && (
          <p
            role="status"
            className={cn(
              'mt-2 flex items-start gap-2 rounded-md border px-3 py-2 text-sm',
              state === 'expired'
                ? 'border-destructive/40 bg-destructive/10 text-rose-700 dark:text-rose-400'
                : 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-300',
            )}
          >
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            {t(`fiscalDocuments.certificate.${state}`, { date })}
          </p>
        )}
      </div>
      {canWrite && (
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" size="sm" className="max-sm:h-11" onClick={onReplace}>
            {t('fiscalDocuments.certificate.replace')}
          </Button>
          <Button type="button" variant="ghost" size="sm" className="max-sm:h-11" onClick={onRemove}>
            {t('common.remove')}
          </Button>
        </div>
      )}
    </div>
  )
}
