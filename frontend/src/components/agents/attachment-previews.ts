import { createContext } from 'react'
import type { ChatAttachmentMeta } from '@/lib/chat-attachments'

/**
 * Where a file's preview lives, by the id the browser gave the file when it
 * was picked: a blob URL made from that very file. Files are never stored
 * (ADR 0067), so a message from an earlier session finds none and shows its
 * name only.
 */
export const AttachmentPreviews = createContext<(item: ChatAttachmentMeta) => string | undefined>(() => undefined)
