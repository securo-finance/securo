import { useTranslation } from 'react-i18next'
import { FileText, Image as ImageIcon, X } from 'lucide-react'
import { formatSize, type ChatAttachmentMeta } from '@/lib/chat-attachments'

/** The files on a chat message: name, kind and size. With `onRemove`, each
 *  one can be taken off before sending. */
export function AttachmentChips({ items, onRemove, tone = 'default' }: {
  items: ChatAttachmentMeta[]
  onRemove?: (index: number) => void
  tone?: 'default' | 'onPrimary'
}) {
  const { t } = useTranslation()
  const chip = tone === 'onPrimary'
    ? 'bg-primary-foreground/15 text-primary-foreground'
    : 'bg-muted text-foreground border border-border'
  return (
    <ul className="flex flex-wrap gap-1.5" aria-label={t('agents.attachments.list')}>
      {items.map((item, i) => {
        const Icon = item.kind === 'pdf' ? FileText : ImageIcon
        return (
          <li key={`${item.name}-${i}`} className={`inline-flex max-w-full items-center gap-1.5 rounded-md px-2 py-1 text-xs ${chip}`}>
            <Icon className="h-3.5 w-3.5 shrink-0" />
            <span className="min-w-0 truncate max-w-[14rem]" title={item.name}>{item.name}</span>
            <span className="shrink-0 opacity-70">{formatSize(item.size)}</span>
            {onRemove && (
              <button
                type="button"
                onClick={() => onRemove(i)}
                className="shrink-0 rounded p-0.5 opacity-70 hover:opacity-100 hover:bg-foreground/10"
                aria-label={t('agents.attachments.remove', { name: item.name })}
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </li>
        )
      })}
    </ul>
  )
}
