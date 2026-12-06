import { cn } from '@/lib/utils'

interface SwitchProps {
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  disabled?: boolean
  id?: string
  'aria-labelledby'?: string
  'aria-label'?: string
  /** `sm` for a switch on a list row, next to small icon buttons. */
  size?: 'default' | 'sm'
  /** `success` draws on in green and off as an outline, for a list where on means running. */
  tone?: 'primary' | 'success'
  className?: string
}

export function Switch({
  checked,
  onCheckedChange,
  disabled,
  id,
  size = 'default',
  tone = 'primary',
  className,
  ...rest
}: SwitchProps) {
  return (
    <button
      type="button"
      role="switch"
      id={id}
      aria-checked={checked}
      aria-labelledby={rest['aria-labelledby']}
      aria-label={rest['aria-label']}
      disabled={disabled}
      onClick={() => onCheckedChange(!checked)}
      className={cn(
        'relative inline-flex shrink-0 items-center rounded-full transition-colors',
        // The small one has no border, so the knob keeps 2px all round as the default does.
        size === 'sm' ? 'h-4 w-7' : 'h-5 w-9 border border-transparent',
        'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
        'disabled:cursor-not-allowed disabled:opacity-50',
        // Off, the track is muted-foreground: `--input` gave 1.2:1 against the
        // card and the knob, under the 3:1 a control needs (WCAG 1.4.11). Hover
        // moves it a step, apart from the on state.
        checked
          ? tone === 'success'
            ? 'bg-emerald-600 enabled:hover:bg-emerald-700'
            : 'bg-primary enabled:hover:bg-primary/85'
          : tone === 'success'
            // Off reads as an empty outline, not an alarm: the border and knob hold 4.8:1.
            ? 'bg-transparent inset-ring inset-ring-muted-foreground enabled:hover:bg-muted'
            : 'bg-muted-foreground enabled:hover:bg-foreground/70 dark:enabled:hover:bg-foreground/45',
        className,
      )}
    >
      <span
        aria-hidden="true"
        className={cn(
          'pointer-events-none inline-block rounded-full shadow-sm ring-0 transition-transform',
          tone === 'success' && !checked ? 'bg-muted-foreground' : 'bg-background',
          size === 'sm' ? 'h-3 w-3' : 'h-4 w-4',
          checked
            ? size === 'sm' ? 'translate-x-[14px] rtl:-translate-x-[14px]' : 'translate-x-[18px] rtl:-translate-x-[18px]'
            : 'translate-x-0.5 rtl:-translate-x-0.5',
        )}
      />
    </button>
  )
}
