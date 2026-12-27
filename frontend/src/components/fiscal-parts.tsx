import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { ChevronDown, TriangleAlert } from 'lucide-react'

import { cn } from '@/lib/utils'

/** What most people never need, one click away. */
export function More({
  forced = false,
  label,
  children,
}: {
  forced?: boolean
  label?: string
  children: React.ReactNode
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const shown = open || forced
  return (
    <div className="space-y-4">
      <button
        type="button"
        aria-expanded={shown}
        onClick={() => setOpen(!shown)}
        className="inline-flex items-center gap-1 rounded-sm text-sm font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring max-sm:min-h-11"
      >
        <ChevronDown
          className={cn('size-4 transition-transform', shown && 'rotate-180')}
          aria-hidden="true"
        />
        {label ?? t('fiscalDocuments.setup.more')}
      </button>
      {shown && children}
    </div>
  )
}

/** Something in the way, said where the person is looking. */
export function Problem({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-300">
      <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <div className="min-w-0">{children}</div>
    </div>
  )
}
