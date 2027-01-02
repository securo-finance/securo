import { useMutation } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { invoices } from '@/lib/api'
import type { FiscalFile } from '@/lib/fiscal-files'

/** Saves one of a fiscal document's files, under the name it was filed with. */
export function useFiscalFileDownload(invoiceId: string) {
  const { t } = useTranslation()
  return useMutation({
    mutationFn: async (file: FiscalFile) => {
      const url = await invoices.attachments.blobUrl(invoiceId, file.id)
      const anchor = window.document.createElement('a')
      anchor.href = url
      anchor.download = file.filename
      anchor.click()
      URL.revokeObjectURL(url)
    },
    onError: () => toast.error(t('fiscalDocuments.document.downloadFailed')),
  })
}
