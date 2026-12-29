import { ScrollText } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { PluginReleases } from '@/components/plugin-releases'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from '@/components/ui/dialog'
import { cn } from '@/lib/utils'
import type { PluginReleaseNotes } from '@/types'

/**
 * A quiet button to what an install or update brings, and the dialog it opens.
 * Not there when the releases say nothing.
 */
export function PluginWhatsNew({
  name,
  releases,
  repository,
  commit,
  className,
}: {
  name: string
  releases: PluginReleaseNotes[]
  repository: string
  commit: string
  className?: string
}) {
  const { t } = useTranslation()
  if (!releases.length) return null
  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button type="button" variant="ghost" className={cn('text-muted-foreground max-sm:h-11', className)}>
          <ScrollText size={14} />
          {t('plugins.detail.whatsNew')}
        </Button>
      </DialogTrigger>
      <DialogContent className="flex max-h-[85dvh] flex-col gap-0 overflow-hidden p-0 sm:max-w-xl">
        <DialogHeader className="border-b px-6 py-5 text-start">
          <DialogTitle>{t('plugins.detail.whatsNew')}</DialogTitle>
          <DialogDescription>{name}</DialogDescription>
        </DialogHeader>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-4 sm:p-6">
          <PluginReleases releases={releases} repository={repository} commit={commit} cards />
        </div>
      </DialogContent>
    </Dialog>
  )
}
