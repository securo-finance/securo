import { useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { AlertCircle, ArrowLeft, Check, ChevronRight, Loader2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'

/** One line of the lists: a name, whose account it connects under, and the whole of it opens what is behind. */
export function Row({
  name,
  detail,
  status,
  invalid,
  disabled,
  onOpen,
  takesFocus = false,
}: {
  name: string
  detail?: ReactNode
  status: string | null
  invalid: boolean
  disabled: boolean
  onOpen: () => void
  /** The row someone comes back to. */
  takesFocus?: boolean
}) {
  return (
    <li>
      <button
        type="button"
        autoFocus={takesFocus}
        disabled={disabled}
        onClick={onOpen}
        className="flex min-h-14 w-full items-center gap-3 px-4 py-2.5 text-start transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
      >
        <span className="min-w-0 flex-1">
          <span className="block break-words text-sm font-medium text-foreground">{name}</span>
          {detail && <span className="mt-0.5 block break-words text-xs text-muted-foreground">{detail}</span>}
        </span>
        {status && <span className={`flex max-w-[45%] items-center gap-1.5 text-end text-xs ${invalid ? 'text-destructive' : 'text-muted-foreground'}`}>
          {invalid && <AlertCircle className="size-3.5 shrink-0" aria-hidden="true" />}
          {status}
        </span>}
        <ChevronRight className="size-4 shrink-0 text-muted-foreground rtl:rotate-180" aria-hidden="true" />
      </button>
    </li>
  )
}

/** The title of what was opened, and the way back. */
export function BackTo({ name, disabled = false, takesFocus = false, onBack }: { name: string; disabled?: boolean; takesFocus?: boolean; onBack: () => void }) {
  const { t } = useTranslation()
  return (
    <button
      type="button"
      autoFocus={takesFocus}
      disabled={disabled}
      aria-label={`${t('common.back')}: ${name}`}
      onClick={onBack}
      className="-ms-2 -mt-3 flex min-h-11 max-w-full items-center gap-2 rounded-md px-2 text-start text-sm font-semibold transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
    >
      <ArrowLeft className="size-4 shrink-0 text-muted-foreground rtl:rotate-180" aria-hidden="true" />
      <span className="min-w-0 break-words">{name}</span>
    </button>
  )
}

/** The fields of one provider client, saved together. What is stored is never shown. */
export function ClientForm({
  label,
  provider,
  fields,
  current,
  canStoreSecrets,
  isSaving,
  onSave,
  onRemove,
}: {
  label: string
  provider: string
  fields: string[]
  current: { has_credentials: boolean; invalid: boolean }
  canStoreSecrets: boolean
  isSaving: boolean
  onSave: (values: Record<string, string>) => void
  onRemove: () => void
}) {
  const { t } = useTranslation()
  const [values, setValues] = useState<Record<string, string>>(() => Object.fromEntries(fields.map((field) => [field, ''])))
  const canSave = canStoreSecrets && fields.every((field) => values[field].trim()) && !isSaving

  return (
    <form
      aria-label={label}
      className="space-y-4 pt-1"
      onSubmit={(event) => { event.preventDefault(); if (canSave) onSave(values) }}
    >
      {fields.map((field, index) => (
        <div key={field} className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Label htmlFor={`client-${field}`}>{t(`providerSettings.fields.${field}`)}</Label>
            <span
              id={`client-${field}-state`}
              className={`inline-flex items-center gap-1.5 text-xs ${current.invalid ? 'text-destructive' : 'text-muted-foreground'}`}
            >
              {current.invalid ? <AlertCircle className="size-3" aria-hidden="true" /> : current.has_credentials && <Check className="size-3" aria-hidden="true" />}
              {current.invalid
                ? t(`providerSettings.workspaces.${provider}.invalid`)
                : t(`providerSettings.catalog.${current.has_credentials ? 'savedValue' : 'notSet'}`)}
            </span>
          </div>
          <Input
            id={`client-${field}`}
            aria-describedby={`client-${field}-state`}
            aria-invalid={current.invalid && !values[field]}
            type="password"
            autoComplete="new-password"
            spellCheck={false}
            autoFocus={index === 0}
            disabled={isSaving || !canStoreSecrets}
            value={values[field]}
            placeholder={t(`providerSettings.catalog.${current.has_credentials ? 'replacementPlaceholder' : 'valuePlaceholder'}`)}
            onChange={(event) => setValues((typed) => ({ ...typed, [field]: event.target.value }))}
          />
        </div>
      ))}
      <div className="flex items-center justify-between gap-3 pt-1">
        {current.has_credentials ? (
          <Button
            type="button"
            variant="ghost"
            className="-ms-4 text-destructive hover:text-destructive"
            disabled={isSaving}
            onClick={onRemove}
          >
            {t(`providerSettings.workspaces.${provider}.remove`)}
          </Button>
        ) : <span />}
        <Button type="submit" disabled={!canSave}>
          {isSaving && <Loader2 className="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
          {t(`providerSettings.catalog.${isSaving ? 'saving' : 'saveChanges'}`)}
        </Button>
      </div>
    </form>
  )
}
