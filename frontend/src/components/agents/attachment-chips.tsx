import { useContext, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { FileText, Image as ImageIcon, X } from 'lucide-react'
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { formatSize, type ChatAttachmentMeta } from '@/lib/chat-attachments'
import { cn } from '@/lib/utils'
import { AttachmentPreviews } from '@/components/agents/attachment-previews'

/** The files on a chat message. A photo shows as a thumbnail; any file with
 *  a preview opens it larger on click (a PDF in the browser's own viewer).
 *  With `onRemove`, each one can be taken off before sending. */
export function AttachmentChips({ items, onRemove, tone = 'default' }: {
  items: ChatAttachmentMeta[]
  onRemove?: (index: number) => void
  tone?: 'default' | 'onPrimary'
}) {
  const { t } = useTranslation()
  const previewOf = useContext(AttachmentPreviews)
  const [open, setOpen] = useState<{ item: ChatAttachmentMeta; url: string } | null>(null)
  const chip = tone === 'onPrimary'
    ? 'bg-primary-foreground/15 text-primary-foreground'
    : 'bg-muted text-foreground border border-border'

  return (
    <>
      <ul className="flex flex-wrap gap-1.5" aria-label={t('agents.attachments.list')}>
        {items.map((item, i) => {
          const url = previewOf(item)
          const remove = onRemove && (
            <button
              type="button"
              onClick={() => onRemove(i)}
              className={cn(
                'shrink-0 rounded p-0.5 opacity-80 hover:opacity-100',
                url && item.kind === 'image'
                  ? 'absolute -top-1.5 -end-1.5 bg-foreground text-background shadow'
                  : 'hover:bg-foreground/10',
              )}
              aria-label={t('agents.attachments.remove', { name: item.name })}
            >
              <X className="h-3 w-3" />
            </button>
          )

          if (url && item.kind === 'image') {
            return (
              <li key={`${item.name}-${i}`} className="relative">
                <button
                  type="button"
                  onClick={() => setOpen({ item, url })}
                  className="block h-16 w-16 overflow-hidden rounded-md border border-border bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  aria-label={t('agents.attachments.preview', { name: item.name })}
                  title={`${item.name} · ${formatSize(item.size)}`}
                >
                  <img src={url} alt="" className="h-full w-full object-cover" />
                </button>
                {remove}
              </li>
            )
          }

          const Icon = item.kind === 'pdf' ? FileText : ImageIcon
          const label = (
            <>
              <Icon className="h-3.5 w-3.5 shrink-0" />
              <span className="min-w-0 truncate max-w-[14rem]" title={item.name}>{item.name}</span>
              <span className="shrink-0 opacity-70">{formatSize(item.size)}</span>
            </>
          )
          return (
            <li key={`${item.name}-${i}`} className={`inline-flex max-w-full items-center gap-1.5 rounded-md px-2 py-1 text-xs ${chip}`}>
              {url ? (
                <button
                  type="button"
                  onClick={() => setOpen({ item, url })}
                  className="inline-flex min-w-0 items-center gap-1.5 hover:underline"
                  aria-label={t('agents.attachments.preview', { name: item.name })}
                >
                  {label}
                </button>
              ) : label}
              {remove}
            </li>
          )
        })}
      </ul>

      <Dialog open={!!open} onOpenChange={(o) => !o && setOpen(null)}>
        <DialogContent className="sm:max-w-3xl p-3 gap-2">
          <DialogTitle className="text-sm font-medium truncate pe-8">{open?.item.name}</DialogTitle>
          {open && (open.item.kind === 'image' ? (
            <img
              src={open.url}
              alt={open.item.name}
              className="max-h-[75vh] w-full rounded-md object-contain bg-muted"
            />
          ) : (
            // The browser's own PDF viewer: no library, nothing sent anywhere.
            <iframe src={open.url} title={open.item.name} className="h-[75vh] w-full rounded-md border border-border" />
          ))}
        </DialogContent>
      </Dialog>
    </>
  )
}
