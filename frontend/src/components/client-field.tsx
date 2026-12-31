import { useContext, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Pencil, Plus, TriangleAlert } from 'lucide-react'

import { FormField } from '@/components/form-dialog'
import { PayeeFormDialog } from '@/components/payee-form-dialog'
import { PayeeSelect } from '@/components/payee-select'
import { Button } from '@/components/ui/button'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { useFiscalChoices } from '@/hooks/use-fiscal-choices'
import { useFiscalClient } from '@/hooks/use-fiscal-client'
import { payees as payeesApi } from '@/lib/api'
import { defaultDocument, NO_DOCUMENT } from '@/lib/fiscal-choices'
import type { Payee } from '@/types'

const CLIENTS = ['payees', 'for-invoice']

/**
 * Who an invoice is charged to: chosen, created or edited without leaving it.
 *
 * Where the invoice will need a fiscal document, a client whose record lacks
 * something for it says so beside the label. It never holds the invoice.
 */
export function ClientField({
  id,
  label,
  placeholder,
  testId,
  value,
  onChange,
  documentType,
}: {
  id: string
  label: string
  placeholder: string
  testId: string
  value: string
  onChange: (payeeId: string) => void
  /** The document it will need, null for the usual one. Left out for none. */
  documentType?: string | null
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const canWrite = useContext(WorkspaceContext)?.canWrite ?? false
  const { data: clients = [] } = useQuery({
    queryKey: CLIENTS,
    queryFn: () => payeesApi.list({}),
  })
  const { enabled, choices } = useFiscalChoices()
  const type = documentType === null && choices ? defaultDocument(choices, 'service') : documentType
  const needed = enabled && !!type && type !== NO_DOCUMENT
  const check = useFiscalClient(value, type ?? null, needed)
  const incomplete = !!value && needed && !!check.data?.missing.length

  const [open, setOpen] = useState(false)
  const [target, setTarget] = useState<Payee | null>(null)
  const show = (payee: Payee | null) => {
    setTarget(payee)
    setOpen(true)
  }
  const selected = clients.find((each) => each.id === value)

  return (
    <FormField
      id={id}
      label={label}
      action={
        canWrite && (
          <div className="flex items-center gap-1">
            {selected && (
              <Button
                type="button"
                variant="ghost"
                size={incomplete ? 'sm' : 'icon'}
                className={
                  incomplete
                    ? 'h-7 px-2 text-xs text-amber-700 hover:text-amber-800 dark:text-amber-400 dark:hover:text-amber-300'
                    : 'size-7'
                }
                aria-label={incomplete ? undefined : t('payees.edit')}
                title={incomplete ? undefined : t('payees.edit')}
                data-testid={`${id}-edit`}
                onClick={() => show(selected)}
              >
                {incomplete ? <TriangleAlert className="size-3.5" /> : <Pencil className="size-3.5" />}
                {incomplete && t('fiscalDocuments.client.incomplete')}
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label={t('payees.add')}
              title={t('payees.add')}
              data-testid={`${id}-add`}
              onClick={() => show(null)}
            >
              <Plus className="size-3.5" />
            </Button>
          </div>
        )
      }
    >
      <PayeeSelect
        id={id}
        labelledBy={`${id}-label`}
        testId={testId}
        value={value}
        onChange={onChange}
        payees={clients}
        placeholder={placeholder}
      />
      <PayeeFormDialog
        open={open}
        onOpenChange={setOpen}
        payee={target}
        documentType={needed ? type : undefined}
        onSaved={(saved) => {
          // Shown at once: the list being asked for again takes a moment.
          queryClient.setQueryData<Payee[]>(CLIENTS, (before = []) => [
            ...before.filter((each) => each.id !== saved.id),
            saved,
          ])
          onChange(saved.id)
        }}
      />
    </FormField>
  )
}
