import { DialogContent } from '@/components/ui/dialog'
import { Label } from '@/components/ui/label'
import { cn } from '@/lib/utils'

/** The controls of a form are 44px on a phone, whichever component draws them. */
const TOUCH = [
  'max-sm:[&_[data-slot=input]]:h-11',
  'max-sm:[&_[data-slot=select-trigger]]:h-11!',
  'max-sm:[&_[data-slot=popover-trigger]]:min-h-11',
  // A picker whose trigger also has a tooltip carries the tooltip's slot.
  'max-sm:[&_[data-slot=tooltip-trigger]:is(button)]:min-h-11',
  'max-sm:[&_[data-slot=tooltip-trigger]:is(button)]:min-w-11',
  'max-sm:[&_[data-slot=button]]:min-h-11',
  'max-sm:[&_[data-slot=button]]:min-w-11',
].join(' ')

/**
 * A dialog that keeps its size while its form is filled in: the title and the
 * buttons stay where they are and only `FormDialogBody` scrolls. Its width is
 * one class for the life of the form, never one that depends on what is typed.
 */
export function FormDialogContent({
  steady = false,
  plain = false,
  className,
  ...props
}: React.ComponentProps<typeof DialogContent> & {
  /** For a form that grows (items, installments): its full height from the start. */
  steady?: boolean
  /** The dialog as it was, for a form that only takes this shape when it has more to ask. */
  plain?: boolean
}) {
  return (
    <DialogContent
      className={cn(
        'flex flex-col max-h-[calc(100dvh-2rem)]',
        !plain && 'overflow-hidden max-sm:p-4 max-sm:[&_[data-slot=dialog-footer]_button]:min-h-11',
        steady && 'h-[calc(100dvh-2rem)] sm:h-[min(46rem,calc(100dvh-2rem))]',
        className,
      )}
      {...props}
    />
  )
}

/** The only part that scrolls. The room of its scrollbar is kept, so one showing up narrows no field. */
export function FormDialogBody({
  plain = false,
  className,
  ...props
}: React.ComponentProps<'div'> & {
  /** As in `FormDialogContent`. */
  plain?: boolean
}) {
  return (
    <div
      className={cn(
        'flex-1 overflow-y-auto -mx-1 px-1 space-y-4',
        !plain && ['min-h-0 min-w-0 [scrollbar-gutter:stable] pb-1', TOUCH],
        className,
      )}
      {...props}
    />
  )
}

/** A field, as wide as its column, and the line under it that says what it is or what is wrong with it. */
export function FormField({
  id,
  label,
  hint,
  error,
  action,
  className,
  children,
}: {
  /** Of the control. The line under it is `<id>-note`, for `aria-describedby`. */
  id: string
  label: string
  /** An empty one keeps its line, so an error showing up later moves nothing. */
  hint?: string
  error?: string
  /** At the end of the label's line. */
  action?: React.ReactNode
  className?: string
  children: React.ReactNode
}) {
  const name = (
    <Label id={`${id}-label`} htmlFor={id}>
      {label}
    </Label>
  )
  return (
    <div className={cn('min-w-0 space-y-1.5', className)}>
      {action ? (
        <div className="flex min-h-7 items-center justify-between gap-2">
          {name}
          {action}
        </div>
      ) : (
        name
      )}
      {children}
      {(error ?? hint) !== undefined && (
        <p
          id={`${id}-note`}
          role={error ? 'alert' : undefined}
          className={cn(
            'min-h-4 text-[11px] leading-4',
            error ? 'text-rose-700 dark:text-rose-400' : 'text-muted-foreground',
          )}
        >
          {error ?? hint}
        </p>
      )}
    </div>
  )
}
