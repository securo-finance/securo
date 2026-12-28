import { useTranslation } from 'react-i18next'

import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { defaultDocument, documentTypes, NO_DOCUMENT } from '@/lib/fiscal-choices'
import type { ProductKind } from '@/types'

/** No option may be an empty text. */
const USUAL = 'usual'

/**
 * Which fiscal document something generates: the usual one, one of those there
 * is an issuer for, or none. Nothing where the workspace issues none.
 */
export function FiscalDocumentSelect({
  id,
  kind,
  value,
  onChange,
}: {
  id: string
  /** Of a product. Left out for a whole invoice. */
  kind?: ProductKind
  value: string | null
  onChange: (value: string | null) => void
}) {
  const { t } = useTranslation()
  const { enabled, choices, issuers } = useFiscalChoices()
  if (!enabled || !choices) return null
  const types = documentTypes(issuers, kind)
  // Chosen when there was an issuer for it: still what it is.
  if (value && value !== NO_DOCUMENT && !types.some((each) => each.type === value)) {
    types.push({
      type: value,
      name: documentTypes(issuers).find((each) => each.type === value)?.name ?? value,
    })
  }
  const usual = kind && defaultDocument(choices, kind)
  return (
    <div className="min-w-0 space-y-1.5">
      <Label htmlFor={id}>{t('invoices.documents.kind.fiscal')}</Label>
      <Select
        value={value ?? USUAL}
        onValueChange={(next) => onChange(next === USUAL ? null : next)}
      >
        <SelectTrigger id={id} className="w-full max-sm:h-11!" data-testid={id}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={USUAL}>
            {usual
              ? t('fiscalDocuments.choices.pick.workspace', {
                  what:
                    usual === NO_DOCUMENT
                      ? t('fiscalDocuments.choices.defaults.none')
                      : (documentTypes(issuers).find((each) => each.type === usual)?.name ?? usual),
                })
              : t('fiscalDocuments.choices.pick.items')}
          </SelectItem>
          {types.map((each) => (
            <SelectItem key={each.type} value={each.type}>
              {each.name}
            </SelectItem>
          ))}
          <SelectItem value={NO_DOCUMENT}>{t('fiscalDocuments.choices.pick.none')}</SelectItem>
        </SelectContent>
      </Select>
    </div>
  )
}
