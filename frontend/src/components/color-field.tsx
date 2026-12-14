import { useEffect, useId, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Input } from '@/components/ui/input'
import { parseColor } from '@/lib/color'

interface ColorFieldProps {
  /** The current color, as `#rrggbb`. */
  value: string
  onChange: (color: string) => void
  /** Told whether the typed text is a color, so the form can hold its save. */
  onValidityChange?: (valid: boolean) => void
  /** Form field name of the native picker, which always holds a valid color. */
  name?: string
}

/**
 * The native color picker with a text box next to it, for typing a hex or RGB
 * value. The two follow each other; the text box shows an error while what it
 * holds is not a color.
 */
export function ColorField({ value, onChange, onValidityChange, name }: ColorFieldProps) {
  const { t } = useTranslation()
  const errorId = useId()
  const [text, setText] = useState(value)
  const [shownValue, setShownValue] = useState(value)

  // The color changed from outside (the picker, or the form): the text box
  // follows unless it already spells that same color some other way.
  if (value !== shownValue) {
    setShownValue(value)
    if (parseColor(text) !== value) setText(value)
  }

  const valid = parseColor(text) !== null
  useEffect(() => {
    onValidityChange?.(valid)
  }, [valid, onValidityChange])

  return (
    <div className="space-y-1">
      <div className="flex items-center gap-2">
        <Input
          name={name}
          type="color"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          required
          aria-label={t('groups.colorPicker')}
          className="h-9 w-14 shrink-0 px-2 py-1"
        />
        <Input
          type="text"
          value={text}
          onChange={(e) => {
            setText(e.target.value)
            // Reported even when it equals the current color: typing it is
            // still an explicit choice the form may want to know about.
            const color = parseColor(e.target.value)
            if (color) onChange(color)
          }}
          onBlur={() => {
            const color = parseColor(text)
            if (color) setText(color)
          }}
          aria-label={t('groups.colorText')}
          aria-invalid={!valid}
          aria-describedby={valid ? undefined : errorId}
          placeholder="#E1B99D"
          spellCheck={false}
          autoComplete="off"
          className="h-9 font-mono"
        />
      </div>
      {!valid && (
        <p id={errorId} role="alert" className="text-xs text-destructive">
          {t('groups.colorInvalid')}
        </p>
      )}
    </div>
  )
}
