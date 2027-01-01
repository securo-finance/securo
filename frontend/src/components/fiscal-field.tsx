import { useTranslation } from 'react-i18next'

import { FiscalLookup } from '@/components/fiscal-lookup'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { fieldId } from '@/lib/fiscal-setup'
import { cn } from '@/lib/utils'
import type { FiscalConfig, FiscalConfigField, FiscalOption } from '@/types'

/** Few enough choices to show at once, each with what it means. */
const SHOWN_AT_ONCE = 3

const describedBy = (id: string, hint?: string, error?: string) =>
  [hint && `${id}-hint`, error && `${id}-error`].filter(Boolean).join(' ') || undefined

/** Label, control, hint and error, tied together for a screen reader. */
export function FieldShell({
  id,
  label,
  hint,
  error,
  children,
}: {
  id: string
  label: string
  hint?: string
  error?: string
  children: (aria: { 'aria-describedby'?: string; 'aria-invalid'?: boolean }) => React.ReactNode
}) {
  return (
    <div className="space-y-1.5">
      <Label id={`${id}-label`} htmlFor={id}>
        {label}
      </Label>
      {children({
        'aria-describedby': describedBy(id, hint, error),
        'aria-invalid': error ? true : undefined,
      })}
      {hint && (
        <p id={`${id}-hint`} className="text-xs text-muted-foreground">
          {hint}
        </p>
      )}
      {error && (
        <p id={`${id}-error`} role="alert" className="text-xs text-rose-700 dark:text-rose-400">
          {error}
        </p>
      )}
    </div>
  )
}

/** One setting an issuer asks for, by its kind. */
export function FiscalField({
  issuer,
  field,
  value,
  config,
  hint: ownHint,
  error,
  disabled,
  lookup = field.key,
  onChange,
  onPick,
}: {
  issuer: string
  field: FiscalConfigField
  value: string | boolean | undefined
  config: FiscalConfig
  /** Instead of the usual one, where it would mislead. */
  hint?: string
  error?: string
  disabled?: boolean
  /** The setting whose choices are searched, when the field is another one. */
  lookup?: string
  onChange: (value: string | boolean) => void
  /** A choice found by search, which may settle other settings too. */
  onPick: (option: FiscalOption) => void
}) {
  const { t } = useTranslation()
  const id = fieldId(field.key)
  // An issuer of its own may bring plain text instead of a key.
  const label = t(field.label, field.label)
  const hint = ownHint ?? t(`${field.label}_hint`, '')
  const nameOf = (choice: string) => t(`${field.label}_${choice}`, choice)
  const written = typeof value === 'string' ? value : ''

  if (field.kind === 'boolean') {
    return (
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0">
          <Label id={`${id}-label`} htmlFor={id}>
            {label}
          </Label>
          {hint && (
            <p id={`${id}-hint`} className="mt-1 text-xs text-muted-foreground">
              {hint}
            </p>
          )}
          {error && (
            <p id={`${id}-error`} role="alert" className="mt-1 text-xs text-rose-700 dark:text-rose-400">
              {error}
            </p>
          )}
        </div>
        <span className="flex shrink-0 items-center max-sm:min-h-11">
          <Switch
            id={id}
            checked={value === true}
            disabled={disabled}
            aria-describedby={describedBy(id, hint, error)}
            aria-invalid={error ? true : undefined}
            onCheckedChange={onChange}
          />
        </span>
      </div>
    )
  }

  if (field.kind === 'select' && field.required && field.choices.length <= SHOWN_AT_ONCE) {
    return (
      <fieldset
        className="space-y-1.5"
        aria-describedby={error ? `${id}-error` : undefined}
        disabled={disabled}
      >
        <legend className="mb-1.5 text-sm font-medium">{label}</legend>
        {field.choices.map((choice, index) => {
          const chosen = written === choice
          const means = t(`${field.label}_${choice}_hint`, '')
          return (
            <label
              key={choice}
              className={cn(
                'flex min-h-11 cursor-pointer items-start gap-2.5 rounded-md border px-3 py-2 transition-colors has-focus-visible:ring-2 has-focus-visible:ring-ring',
                chosen ? 'border-primary' : 'border-input hover:bg-muted',
                disabled && 'cursor-not-allowed opacity-50',
              )}
            >
              <input
                // The first one takes the focus when this is what is missing.
                id={index === 0 ? id : `${id}-${choice}`}
                type="radio"
                name={id}
                value={choice}
                checked={chosen}
                onChange={() => onChange(choice)}
                className="mt-0.5 size-4 shrink-0 accent-primary focus-visible:outline-none"
              />
              <span className="min-w-0">
                <span className="block text-sm font-medium">{nameOf(choice)}</span>
                {means && <span className="block text-xs text-muted-foreground">{means}</span>}
              </span>
            </label>
          )
        })}
        {error && (
          <p id={`${id}-error`} role="alert" className="text-xs text-rose-700 dark:text-rose-400">
            {error}
          </p>
        )}
      </fieldset>
    )
  }

  return (
    <FieldShell id={id} label={label} hint={hint} error={error}>
      {(aria) => {
        if (field.kind === 'lookup') {
          return (
            <FiscalLookup
              {...aria}
              id={id}
              issuer={issuer}
              field={lookup}
              name={label}
              value={written}
              config={config}
              disabled={disabled}
              onChange={onPick}
            />
          )
        }
        if (field.kind === 'select') {
          return (
            <Select value={written || undefined} onValueChange={onChange} disabled={disabled}>
              <SelectTrigger {...aria} id={id} className="w-full max-sm:h-11!">
                <SelectValue placeholder={t('fiscalDocuments.setup.choose')} />
              </SelectTrigger>
              <SelectContent>
                {field.choices.map((choice) => (
                  <SelectItem key={choice} value={choice}>
                    {nameOf(choice)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )
        }
        return (
          <Input
            {...aria}
            id={id}
            value={written}
            disabled={disabled}
            inputMode={field.kind === 'percentage' ? 'decimal' : undefined}
            autoComplete="off"
            className="max-sm:h-11"
            onChange={(event) => onChange(event.target.value)}
          />
        )
      }}
    </FieldShell>
  )
}
