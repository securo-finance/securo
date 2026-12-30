import type { FiscalDocument, InvoiceAttachment } from '@/types'
import { ISSUED_BY_US } from '@/lib/invoice-utils'

export type FiscalFile = FiscalDocument['files'][number]

/** In the order people need them. A format we don't know goes last, as an XML. */
const FORMATS = ['pdf', 'xml', 'cancellation']
const place = (format: string) => (FORMATS.indexOf(format) + 1 || 99) - 1

const DOWNLOADS: Record<string, string> = {
  pdf: 'invoices.action.downloadPdf',
  xml: 'fiscalDocuments.document.downloadXml',
  cancellation: 'fiscalDocuments.cancel.download',
}
const TITLES: Record<string, string> = {
  pdf: 'fiscalDocuments.files.note',
  xml: 'fiscalDocuments.files.xml',
  cancellation: 'fiscalDocuments.files.cancellation',
}
export const downloadKey = (format: string) => DOWNLOADS[format] ?? DOWNLOADS.xml
export const titleKey = (format: string) => TITLES[format] ?? TITLES.xml

export const filesOf = (document: FiscalDocument): FiscalFile[] =>
  [...document.files].sort((a, b) => place(a.format) - place(b.format))

/** The page people read, once there is one. */
export const pageOf = (document: FiscalDocument | undefined): FiscalFile | undefined =>
  document?.files.find((file) => file.format === 'pdf')

export interface FiscalEntry {
  attachment: InvoiceAttachment
  /** What it is of, when it is a fiscal document's. */
  of?: { document: FiscalDocument; file: FiscalFile }
}

/**
 * An invoice's files as the shelf shows them: the invoice itself, its fiscal
 * documents with each one's files together, then the rest as they came.
 */
export function shelve(attachments: InvoiceAttachment[], documents: FiscalDocument[]): FiscalEntry[] {
  const byId = new Map(attachments.map((each) => [each.id, each]))
  const fiscal = documents.flatMap((document) =>
    filesOf(document).flatMap((file): FiscalEntry[] => {
      const attachment = byId.get(file.id)
      return attachment ? [{ attachment, of: { document, file } }] : []
    }),
  )
  const taken = new Set(fiscal.map((entry) => entry.attachment.id))
  const others = attachments.filter((each) => !taken.has(each.id)).map((attachment) => ({ attachment }))
  if (fiscal.length === 0) return others
  const isInvoice = ({ attachment }: FiscalEntry) =>
    attachment.is_primary || attachment.source === ISSUED_BY_US
  return [
    ...others.filter(isInvoice),
    ...fiscal,
    ...others.filter((entry) => !isInvoice(entry)),
  ]
}
