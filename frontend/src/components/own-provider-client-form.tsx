import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { ExternalLink } from 'lucide-react'
import { toast } from 'sonner'

import { DeleteConfirmationDialog } from '@/components/delete-confirmation-dialog'
import { BackTo, ClientForm } from '@/components/provider-client-form'
import { connections, type OwnProviderCredentialStatus } from '@/lib/api'
import { workspaceCredentialsMutation } from '@/lib/workspace-credentials'

/** Where a provider's client comes from. */
const GUIDES: Record<string, string> = {
  pluggy: 'https://docs.usesecuro.com/docs/features/bank-sync/pluggy',
}

// Do not retain Axios errors containing the credential request body.
async function withoutBody(request: Promise<void>) {
  try {
    await request
  } catch (error) {
    const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
    throw new Error(detail === 'provider_account_change' ? 'accountChange' : 'failed')
  }
}

/** A member's own client for one provider, opened from where they connect a bank. */
export function OwnProviderClientForm({
  client,
  onBack,
  onChanged,
}: {
  client: OwnProviderCredentialStatus
  onBack: () => void
  /** Saved or removed. */
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [isRemoving, setIsRemoving] = useState(false)
  const text = (key: string) => t(`providerSettings.workspaces.${client.provider}.yours.${key}`)
  const settle = (hasCredentials: boolean) => ({
    onSuccess: () => {
      // Shown at once, whether or not the refetch below gets through.
      queryClient.setQueryData<OwnProviderCredentialStatus[]>(['connections', 'own-credentials'], (current) =>
        current?.map((item) => item.provider === client.provider ? { ...item, has_credentials: hasCredentials, invalid: false } : item),
      )
      void queryClient.invalidateQueries({ queryKey: ['connections'] })
      void queryClient.invalidateQueries({ queryKey: ['admin', 'workspace-credentials', client.provider] })
      toast.success(t('admin.settings.updated'))
      onChanged()
    },
    onError: (error: Error) => toast.error(error.message === 'accountChange' ? text('clientChanged') : t('common.error')),
  })
  const save = useMutation({
    mutationKey: workspaceCredentialsMutation,
    gcTime: 0,
    mutationFn: (values: Record<string, string>) => withoutBody(connections.setOwnCredentials(client.provider, values)),
    ...settle(true),
  })
  const remove = useMutation({
    mutationKey: workspaceCredentialsMutation,
    mutationFn: () => withoutBody(connections.removeOwnCredentials(client.provider)),
    onSettled: () => setIsRemoving(false),
    ...settle(false),
  })

  return (
    <div className="space-y-3">
      <BackTo name={text('title')} disabled={save.isPending} takesFocus={!client.can_store_secrets} onBack={onBack} />
      <p className="-mt-2 text-sm leading-relaxed text-muted-foreground">{text('formDescription')}</p>
      <a
        href={GUIDES[client.provider]}
        target="_blank"
        rel="noopener noreferrer"
        className="inline-flex w-fit items-center gap-1 text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {t('providerSettings.catalog.setupGuide')}
        <ExternalLink className="size-3" aria-hidden="true" />
      </a>
      <ClientForm
        label={text('title')}
        provider={client.provider}
        fields={client.fields}
        current={client}
        canStoreSecrets={client.can_store_secrets}
        isSaving={save.isPending}
        onSave={save.mutate}
        onRemove={() => setIsRemoving(true)}
      />
      {isRemoving && (
        <DeleteConfirmationDialog
          open
          title={text('removeTitle')}
          description={text(client.shared_available ? 'removeDescription' : 'removeWithoutShared')}
          isPending={remove.isPending}
          confirmLabel={t(`providerSettings.workspaces.${client.provider}.remove`)}
          onClose={() => setIsRemoving(false)}
          onConfirm={() => remove.mutate()}
        />
      )}
    </div>
  )
}
