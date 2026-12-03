import { createContext } from 'react'
import type { ChatAttachmentMeta } from '@/lib/chat-attachments'

/**
 * Where a file's preview lives, by name and size: a blob URL made in this
 * browser from the file the person picked. Files are never stored (ADR 0067),
 * so a message from an earlier session finds none and shows its name only.
 */
export const AttachmentPreviews = createContext<(item: ChatAttachmentMeta) => string | undefined>(() => undefined)

export function previewKey(item: { name: string; size: number }): string {
  return `${item.name}:${item.size}`
}
