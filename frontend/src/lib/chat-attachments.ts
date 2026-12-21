/** Files attached to an agent chat message (ADR 0067). */

import { randomUUID } from '@/lib/random-id'

export interface ChatAttachmentFile {
  id: string
  file: File
  kind: 'image' | 'pdf'
}

/** What a stored message keeps of its files: never the files themselves. */
export interface ChatAttachmentMeta {
  /** The browser's id for the file, which keys its preview. Older messages have none. */
  id?: string
  name: string
  kind: 'image' | 'pdf'
  size: number
}

export const CHAT_ATTACHMENT_ACCEPT = '.pdf,.png,.jpg,.jpeg,.webp,application/pdf,image/png,image/jpeg,image/webp'
export const MAX_CHAT_ATTACHMENTS = 3
// The server's cap: the proxy takes 15 MB per request and base64 adds a third.
export const MAX_CHAT_ATTACHMENT_BYTES = 10 * 1024 * 1024

export type AttachmentProblem = 'type' | 'count' | 'size'

export function attachmentKind(file: File): 'image' | 'pdf' | null {
  const name = file.name.toLowerCase()
  if (file.type === 'application/pdf' || name.endsWith('.pdf')) return 'pdf'
  if (/^image\/(png|jpeg|webp)$/.test(file.type) || /\.(png|jpe?g|webp)$/.test(name)) return 'image'
  return null
}

/** Adds files to what is attached, or says why it can't. */
export function addAttachments(
  current: ChatAttachmentFile[],
  incoming: File[],
): { next: ChatAttachmentFile[]; problem: AttachmentProblem | null } {
  const next = [...current]
  for (const file of incoming) {
    const kind = attachmentKind(file)
    if (!kind) return { next: current, problem: 'type' }
    if (next.length >= MAX_CHAT_ATTACHMENTS) return { next: current, problem: 'count' }
    next.push({ id: randomUUID(), file, kind })
  }
  const total = next.reduce((sum, a) => sum + a.file.size, 0)
  if (total > MAX_CHAT_ATTACHMENT_BYTES) return { next: current, problem: 'size' }
  return { next, problem: null }
}

function toBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const result = String(reader.result ?? '')
      resolve(result.slice(result.indexOf(',') + 1))
    }
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(file)
  })
}

/** The request body's `attachments`. */
export async function encodeAttachments(files: ChatAttachmentFile[]) {
  return Promise.all(files.map(async (a) => ({
    id: a.id,
    name: a.file.name,
    media_type: a.file.type || (a.kind === 'pdf' ? 'application/pdf' : 'image/jpeg'),
    data: await toBase64(a.file),
  })))
}

export function formatSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}
