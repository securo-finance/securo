import { useState, useEffect, useEffectEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { useQueryClient } from '@tanstack/react-query'
import { PluggyConnect } from 'react-pluggy-connect'
import { connections } from '@/lib/api'
import { useQuotaNotice } from '@/hooks/use-quota'
import { invalidateSyncedRecords } from '@/lib/invalidate-queries'
import { isSyncGatewayTimeout } from '@/lib/sync-failure'
import type { BankConnection } from '@/types'
import { toast } from 'sonner'

interface BankConnectDialogProps {
  open: boolean
  onClose: () => void
  reconnectConnectionId?: string
  updateItemId?: string
  provider?: string
  supportsAssetSync?: boolean
}

export function BankConnectDialog({
  open,
  onClose,
  reconnectConnectionId,
  updateItemId,
  provider = 'pluggy',
  supportsAssetSync = false,
}: BankConnectDialogProps) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const quotaNotice = useQuotaNotice()
  const [connectToken, setConnectToken] = useState<string | null>(null)

  const onTokenError = useEffectEvent((error: unknown) => {
    // Reconnecting can't work here, and saying only that it failed would invite another try.
    const detail = (error as { response?: { data?: { detail?: { code?: string } } } })?.response?.data?.detail
    toast.error(t(detail?.code === 'connection_account_lost' ? 'accounts.connectionAccountLost' : 'accounts.connectError'))
    onClose()
  })

  useEffect(() => {
    if (!open) {
      setConnectToken(null)
      return
    }

    let cancelled = false
    const fetchToken = async () => {
      try {
        const token = reconnectConnectionId
          ? await connections.getReconnectToken(reconnectConnectionId)
          : await connections.getConnectToken(provider)
        if (!cancelled) setConnectToken(token)
      } catch (error) {
        if (!cancelled) {
          onTokenError(error)
        }
      }
    }
    fetchToken()

    return () => { cancelled = true }
  }, [open, reconnectConnectionId, provider])

  const handleSuccess = async (data: { item: { id: string } }) => {
    let syncing = false
    try {
      let connection: BankConnection | null = null
      if (reconnectConnectionId) {
        // The callback stores the item again and marks the connection active,
        // which a connection that was disconnected needs before it can sync.
        await connections.handleCallback(data.item.id, provider, undefined, undefined, reconnectConnectionId)
        syncing = true
        await connections.sync(reconnectConnectionId)
      } else {
        const knownConnectionIds = new Set(
          (queryClient.getQueryData<BankConnection[]>(['connections']) ?? []).map((c) => c.id),
        )
        connection = await connections.handleCallback(
          data.item.id,
          provider,
          undefined,
          // Holdings are imported by default, without a step before the
          // bank's own screen; the connection's settings turn it off later.
          supportsAssetSync ? { sync_assets: true } : undefined,
        )
        if (knownConnectionIds.has(connection.id)) {
          // Connecting the bank again re-authored the connection that already
          // held it (#1224): the callback only replaced its credentials, so the
          // accounts of this consent appear on a sync, not before.
          syncing = true
          await connections.sync(connection.id)
        }
      }
      invalidateSyncedRecords(queryClient)
      if (connection?.status === 'error') {
        // The bank is connected; only the first import was refused. The
        // connection card retries it with the credentials already stored.
        toast.warning(t('accounts.connectedImportFailed'))
      } else {
        toast.success(t('accounts.connected'))
      }
    } catch (err) {
      if (syncing && isSyncGatewayTimeout(err)) {
        toast.warning(t('accounts.syncTimedOut'))
      } else if (!quotaNotice.handle(err)) {
        toast.error(t('accounts.connectError'))
      }
    } finally {
      // Also after a failure: the callback may have reactivated the
      // connection before the sync failed, and the list must show that.
      queryClient.invalidateQueries({ queryKey: ['connections'] })
      handleClose()
    }
  }

  const handleClose = () => {
    setConnectToken(null)
    onClose()
  }

  if (!open || !connectToken) return null

  return (
    <PluggyConnect
      connectToken={connectToken}
      updateItem={updateItemId}
      onSuccess={handleSuccess}
      onClose={handleClose}
      onError={() => {
        toast.error(t('accounts.connectError'))
        handleClose()
      }}
    />
  )
}
