import type { FiscalChoices, FiscalIssuer, ProductKind } from '@/types'

/** Said in place of a document type: no document. */
export const NO_DOCUMENT = 'none'

export interface FiscalDocumentType {
  type: string
  name: string
}

/** The documents this workspace could issue, from who issues them. */
export function documentTypes(issuers: FiscalIssuer[], kind?: ProductKind): FiscalDocumentType[] {
  const found = new Map<string, string>()
  for (const each of issuers) {
    if (kind && !each.kinds.includes(kind)) continue
    if (!found.has(each.document_type)) found.set(each.document_type, each.document_name)
  }
  return [...found].map(([type, name]) => ({ type, name }))
}

/** What a sale of this kind generates when the product doesn't say. */
export const defaultDocument = (choices: FiscalChoices, kind: ProductKind) =>
  kind === 'product' ? choices.product_document : choices.service_document
