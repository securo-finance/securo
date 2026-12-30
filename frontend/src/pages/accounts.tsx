import { useEffect, useEffectEvent, useId, useMemo, useRef, useState } from 'react'
import { formatAccountMask, getAccountLabel, getAccountName } from '@/lib/account-utils'
import { getConnectionName } from '@/lib/connection-utils'
import {
  isConnectionBusy,
  isSyncGatewayTimeout,
  SYNC_FAILURE_MESSAGE_KEY,
  syncFailureAction,
  syncFailureCodeFromResponse,
} from '@/lib/sync-failure'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale, useDisplayLocaleSettled, useDateLocale } from '@/hooks/use-display-locale'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import axios from 'axios'
import { accounts, assets, categories as categoriesApi, categoryGroups as categoryGroupsApi, connections, currencies, plugins as pluginsApi } from '@/lib/api'
import { localDateString, todayInTimezone } from '@/lib/date-utils'
import { extractApiError } from '@/lib/api-errors'
import { fullCounter } from '@/lib/quota'
import { useMyQuotas, useQuotaNotice } from '@/hooks/use-quota'
import { invalidateFinancialQueries, invalidateSyncedRecords } from '@/lib/invalidate-queries'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { Badge } from '@/components/ui/badge'
import { CategorySelect } from '@/components/category-select'
import { Skeleton } from '@/components/ui/skeleton'
import type {
  Account,
  AccountConnectionLink,
  AccountConnectionLinkAction,
  BankConnection,
  InstalledPlugin,
  LoanAmortization,
  LoanPastPaymentResolution,
  LoanPastPaymentsMatchedPayment,
  LoanPastPaymentsPreview,
  LoanRatePeriod,
  PluginConnection,
} from '@/types'
import { RefreshCw, TriangleAlert, Unlink, Settings, Users, X } from 'lucide-react'
import { AccountIcon, ConnectionLogo } from '@/components/account-icon'
import { getAccountTypeConfig } from '@/lib/account-type-config'
import { AccountPageActions } from '@/components/account-page-actions'
import { AccountRowActions } from '@/components/account-row-actions'
import { PageHeader } from '@/components/page-header'
import { PageRefreshButton } from '@/components/page-refresh-button'
import { BankConnectDialog } from '@/components/bank-connect-dialog'
import { ConnectorSelectDialog, type Provider } from '@/components/connector-select-dialog'
import { pluginConnectors } from '@/lib/plugin-connectors'
import { PluginAvatar } from '@/components/plugin-avatar'
import { usePluginIcons } from '@/hooks/use-plugin-icons'
import { PluginConnectionDialog } from '@/components/plugin-connections'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { localized } from '@/lib/localized-text'
import { OAuthConnectDialog } from '@/components/oauth-connect-dialog'
import { TokenConnectDialog } from '@/components/token-connect-dialog'
import { ConnectionSettingsDialog } from '@/components/connection-settings-dialog'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useAuth } from '@/contexts/auth-context'
import { useCollectionFilter } from '@/contexts/collection-filter-context'
import { useHasModule, useWorkspace } from '@/contexts/workspace-context'
import { formatAmountInput, formatCurrency, parseAmountInput } from '@/lib/format'
import { AmountField } from '@/components/amount-field'
import { amountText, readAmount, relocaleDraft, unreadableAmount } from '@/lib/amount-bounds'
import { billNotice } from '@/lib/card-bill-status'
import { LOAN_COLLATERAL_TYPES } from '@/lib/property-equity'

// Account types offered in the create/edit dialog. Shared between the manual
// type selector and the connected-account override selector so the list stays
// in one place.
const ACCOUNT_TYPE_OPTIONS = [
  { value: 'checking', labelKey: 'accounts.typeChecking' },
  { value: 'savings', labelKey: 'accounts.typeSavings' },
  { value: 'credit_card', labelKey: 'accounts.typeCreditCard' },
  { value: 'loan', labelKey: 'accounts.typeLoan' },
  { value: 'investment', labelKey: 'accounts.typeInvestment' },
  { value: 'wallet', labelKey: 'accounts.typeWallet' },
] as const

/** What the card's line says about its bill, after the account type. */
function CardBillNotice({ card }: { card: Account }) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const { mask } = usePrivacyMode()
  const bill = card.current_bill
  const notice = billNotice(t, bill, card.next_due_date)
  if (!notice) return null
  const tone =
    notice.covered ? 'text-emerald-600'
      : notice.days != null && notice.days <= 3 ? 'text-amber-600'
        : 'text-muted-foreground'
  return (
    <>
      {' · '}<span className={tone}>{notice.text}</span>
      {!notice.covered && bill?.status === 'partial' && (
        <> · <span className="tabular-nums">
          {t('accounts.billRemaining', { amount: mask(formatCurrency(bill.remaining_amount, bill.currency, locale)) })}
        </span></>
      )}
    </>
  )
}

export default function AccountsPage() {
  const { t, i18n } = useTranslation()
  const navigate = useNavigate()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const { user } = useAuth()
  const { activeAccountIds } = useCollectionFilter()
  const { canWrite, current: currentWorkspace } = useWorkspace()
  const quotaNotice = useQuotaNotice()
  // A new connection fills the number of the workspace's creator. When that is
  // this account and it is already full, say so instead of opening the flow:
  // the refusal would only come after the whole bank consent.
  const connectionsFull = currentWorkspace?.created_by_user_id === user?.id
    ? fullCounter(quotaNotice.quotas, 'max_bank_connections')
    : null
  const [connectorSelectOpen, setConnectorSelectOpen] = useState(false)
  const openConnectBank = () =>
    connectionsFull ? quotaNotice.show(connectionsFull, currentWorkspace) : setConnectorSelectOpen(true)
  // The first-run conversation sends here to connect a bank: once the usage
  // limits are known, it goes through the same check as the button, then the
  // request leaves the history entry, so a reload doesn't repeat it.
  const location = useLocation()
  const connectRequested = Boolean((location.state as { connectBank?: boolean } | null)?.connectBank)
  const { isFetched: quotasFetched } = useMyQuotas()
  const connectRequestHandled = useRef<string | null>(null)
  const onConnectRequest = useEffectEvent(() => {
    if (canWrite) openConnectBank()
  })
  useEffect(() => {
    if (!connectRequested || !quotasFetched || connectRequestHandled.current === location.key) return
    connectRequestHandled.current = location.key
    onConnectRequest()
    navigate(location.pathname, { replace: true, state: null })
  }, [connectRequested, quotasFetched, location.key, location.pathname, navigate])
  // The "Viewing" bar sits directly above this page, so its scope has to reach
  // the lists too — the sidebar was already filtered, this page was not.
  // null = no active collection = every account.
  const inActiveCollection = (a: Account) => !activeAccountIds || activeAccountIds.includes(a.id)
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const queryClient = useQueryClient()
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingAccount, setEditingAccount] = useState<Account | null>(null)
  const [serverDuplicateLoanName, setServerDuplicateLoanName] = useState<string | null>(null)
  const [reopeningDuplicate, setReopeningDuplicate] = useState<{ id: string; existingName: string } | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [undoGeneratedOnDelete, setUndoGeneratedOnDelete] = useState(true)
  const [selectedProvider, setSelectedProvider] = useState<Provider | null>(null)
  const [settingsConnection, setSettingsConnection] = useState<BankConnection | null>(null)
  const [disconnectingConnection, setDisconnectingConnection] = useState<BankConnection | null>(null)
  const [deleteOnDisconnect, setDeleteOnDisconnect] = useState(false)
  const [closingAccountId, setClosingAccountId] = useState<string | null>(null)
  const [reconnectConnId, setReconnectConnId] = useState<string | null>(null)
  const [reconnectItemId, setReconnectItemId] = useState<string | null>(null)
  const [tokenReconnectConnection, setTokenReconnectConnection] = useState<BankConnection | null>(null)
  // A plugin's form: a new connection from Connect Bank, or new values to reconnect one.
  const [pluginForm, setPluginForm] = useState<{
    plugin: InstalledPlugin
    integration?: string
    connection?: PluginConnection
  } | null>(null)
  const { pluginsEnabled } = useFeatureFlags()

  const { data: accountsList, isLoading: accountsLoading, isFetching: accountsFetching } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accounts.list(),
  })

  const { data: connectionsList, isLoading: connectionsLoading } = useQuery({
    queryKey: ['connections'],
    queryFn: connections.list,
  })

  const { data: providersList } = useQuery({
    queryKey: ['connections', 'providers'],
    queryFn: connections.getProviders,
    staleTime: 1000 * 60 * 10,
  })

  const { data: installedPlugins } = useQuery({
    queryKey: ['plugins', 'installed'],
    queryFn: pluginsApi.installed,
    enabled: pluginsEnabled,
  })
  const pluginsById = useMemo(
    () => new Map((installedPlugins ?? []).map((plugin) => [plugin.plugin_id, plugin])),
    [installedPlugins],
  )
  // Only a plugin connection without a logo draws the plugin's avatar.
  const pluginIcons = usePluginIcons(pluginsEnabled && (connectionsList ?? []).some((c) => c.plugin_id && !c.logo_url))
  const hasPluginConnections = (connectionsList ?? []).some((c) => c.plugin_connection_id)
  // A plugin's connection syncs in the background: follow it until it settles,
  // then show what it brought in.
  const { data: pluginConnectionsList, dataUpdatedAt: pluginConnectionsFetchedAt } = useQuery({
    queryKey: ['plugin-connections'],
    queryFn: pluginsApi.connections,
    enabled: pluginsEnabled && hasPluginConnections,
    refetchInterval: (query) => (query.state.data?.some((c) => c.status === 'pending') ? 3000 : false),
  })
  // Each connection that stops syncing refreshes the page, even while another still syncs.
  const syncingKey = (pluginConnectionsList ?? [])
    .filter((c) => c.status === 'pending')
    .map((c) => c.id)
    .sort()
    .join(',')
  const wasSyncing = useRef<Set<string>>(new Set())
  useEffect(() => {
    // Runs on every successful fetch (even one returning the same data), so a
    // connection added to `wasSyncing` by a form whose sync settled before any
    // poll saw it pending still refreshes.
    const syncing = new Set(syncingKey ? syncingKey.split(',') : [])
    if ([...wasSyncing.current].some((id) => !syncing.has(id))) invalidateSyncedRecords(queryClient)
    wasSyncing.current = syncing
  }, [pluginConnectionsFetchedAt, syncingKey, queryClient])

  const providersByName = useMemo(() => {
    const map = new Map<string, Provider>()
    for (const p of providersList ?? []) map.set(p.name, p as Provider)
    return map
  }, [providersList])

  const handleReconnectClick = async (conn: BankConnection) => {
    if (conn.plugin_connection_id) {
      // Read what the form needs, waiting for it if the page hasn't loaded it yet.
      let installedNow: InstalledPlugin[]
      let connectionsNow: PluginConnection[]
      try {
        ;[installedNow, connectionsNow] = await Promise.all([
          queryClient.fetchQuery({ queryKey: ['plugins', 'installed'], queryFn: pluginsApi.installed }),
          queryClient.fetchQuery({ queryKey: ['plugin-connections'], queryFn: pluginsApi.connections }),
        ])
      } catch {
        toast.error(t('common.error'))
        return
      }
      const plugin = installedNow.find((p) => p.plugin_id === conn.plugin_id)
      const pluginConnection = connectionsNow.find((c) => c.id === conn.plugin_connection_id)
      if (!plugin || !pluginConnection) {
        toast.error(t('accounts.pluginUnavailable'))
        return
      }
      setPluginForm({ plugin, connection: pluginConnection })
      return
    }
    const providerInfo = providersByName.get(conn.provider)
    if (providerInfo?.flow_type === 'oauth') {
      try {
        const url = await connections.getReauthUrl(conn.id)
        window.location.assign(url)
      } catch (e) {
        const message = e instanceof Error ? e.message : String(e)
        toast.error(message || t('accounts.connectError'))
      }
      return
    }
    if (providerInfo?.flow_type === 'token') {
      setTokenReconnectConnection(conn)
      return
    }
    // Widget flow (Pluggy): re-open the widget with the existing item_id.
    setReconnectConnId(conn.id)
    setReconnectItemId(conn.external_id)
  }

  const { data: closedAccountsList } = useQuery({
    queryKey: ['accounts', 'closed'],
    queryFn: () => accounts.list(true),
  })
  const closedAccounts = closedAccountsList?.filter((a) => a.is_closed && inActiveCollection(a)) ?? []

  const syncMutation = useMutation({
    mutationFn: (id: string) => connections.sync(id),
    onSuccess: (result) => {
      invalidateSyncedRecords(queryClient)
      // The provider can throttle the sync (429) and still return success
      // without pulling anything: say so instead of a false "Sync completed".
      if (result.sync_outcome === 'rate_limited') {
        toast.warning(t('accounts.syncRateLimited'))
      } else if (result.sync_outcome === 'partial') {
        toast.warning(t('accounts.syncPartial'))
      } else {
        toast.success(t('accounts.syncDone'))
      }
      const merged = result?.merged_count
      if (merged && merged > 0) {
        toast.info(t('accounts.mergedCount', { count: merged }))
      }
    },
    onError: (err) => {
      queryClient.invalidateQueries({ queryKey: ['connections'] })
      // A gateway timeout (504) means a proxy stopped waiting for a long sync,
      // not that the bank failed — the backend may still finish it (#2016).
      if (isSyncGatewayTimeout(err)) {
        toast.warning(t('accounts.syncTimedOut'))
        return
      }
      // The same translated message the connection card shows, never the
      // server's English detail; that stays only for an operator problem.
      const response = axios.isAxiosError(err) ? err.response : undefined
      const detail = response?.data?.detail
      const code = syncFailureCodeFromResponse(response?.status, detail)
      if (code) {
        toast.error(t(SYNC_FAILURE_MESSAGE_KEY[code]))
        return
      }
      if (response?.status === 409) {
        const detailCode =
          detail && typeof detail === 'object' && 'code' in detail
            ? (detail as { code?: unknown }).code
            : undefined
        if (isConnectionBusy(err)) {
          toast.warning(t('accounts.connectionBusy'))
          return
        }
        toast.error(
          t(
            detailCode === 'connection_reconnected'
              ? 'accounts.connectionReconnected'
              : 'accounts.connectionDisconnected',
          ),
        )
        return
      }
      const message = typeof detail === 'string' ? detail : detail?.message
      toast.error(message || t('accounts.syncError'))
    },
  })

  const disconnectMutation = useMutation({
    mutationFn: ({ id, keepAccounts }: { id: string; keepAccounts: boolean }) =>
      connections.delete(id, { keepAccounts }),
    onSuccess: (_data, { keepAccounts }) => {
      // Also reads the usage limits again: a place in the bank connection limit may be free now.
      invalidateSyncedRecords(queryClient)
      setDisconnectingConnection(null)
      toast.success(t(keepAccounts ? 'accounts.disconnectedKept' : 'accounts.disconnected'))
    },
  })

  const [pendingResolveLinkIds, setPendingResolveLinkIds] = useState<Set<string>>(() => new Set())
  const resolveLinkMutation = useMutation({
    mutationFn: ({
      connectionId,
      linkId,
      action,
    }: {
      connectionId: string
      linkId: string
      action: AccountConnectionLinkAction
    }) => connections.resolveAccountLink(connectionId, linkId, action),
    onMutate: ({ linkId }) => {
      setPendingResolveLinkIds((prev) => {
        const next = new Set(prev)
        next.add(linkId)
        return next
      })
    },
    onSuccess: (resolvedLink, { connectionId, linkId, action }) => {
      queryClient.setQueryData<BankConnection[]>(['connections'], (prev) =>
        prev?.map((conn) =>
          conn.id !== connectionId
            ? conn
            : {
              ...conn,
              account_links: (conn.account_links ?? []).map((link) =>
                link.id === linkId ? resolvedLink : link,
              ),
            },
        ),
      )
      invalidateFinancialQueries(queryClient)
      toast.success(
        t(action === 'confirm' ? 'accounts.jointAccountConfirmed' : 'accounts.jointAccountKeptSeparate'),
      )
    },
    onError: (err) => {
      toast.error(extractApiError(err, t('common.error')))
    },
    onSettled: async (_data, error, { linkId }) => {
      try {
        if (!error) {
          await queryClient.invalidateQueries({ queryKey: ['connections'] })
        }
      } finally {
        setPendingResolveLinkIds((prev) => {
          if (!prev.has(linkId)) return prev
          const next = new Set(prev)
          next.delete(linkId)
          return next
        })
      }
    },
  })

  const activeLinksByAccountId = useMemo(() => {
    const map = new Map<string, Map<string, AccountConnectionLink>>()
    const add = (link: AccountConnectionLink) => {
      if (link.status !== 'active') return
      let byConn = map.get(link.account_id)
      if (!byConn) {
        byConn = new Map()
        map.set(link.account_id, byConn)
      }
      byConn.set(link.connection_id, link)
    }
    for (const acc of accountsList ?? []) {
      for (const link of acc.connection_links ?? []) add(link)
    }
    for (const conn of connectionsList ?? []) {
      for (const link of conn.account_links ?? []) add(link)
    }
    const out = new Map<string, AccountConnectionLink[]>()
    for (const [accountId, byConn] of map.entries()) {
      out.set(accountId, [...byConn.values()])
    }
    return out
  }, [accountsList, connectionsList])

  const openDisconnectDialog = (conn: BankConnection) => {
    setDeleteOnDisconnect(false)
    setDisconnectingConnection(conn)
  }
  // A connection that is already disconnected kept its accounts, so the only
  // thing left to do with it is to delete them.
  const alreadyDisconnected = disconnectingConnection?.status === 'disconnected'
  const deletingOnDisconnect = alreadyDisconnected || deleteOnDisconnect
  const disconnectingName = disconnectingConnection ? getConnectionName(disconnectingConnection, t) : ''

  const duplicateLoanNameFromError = (err: unknown): string | null => {
    const response = axios.isAxiosError(err) ? err.response : (err as { response?: { status?: number; data?: { detail?: unknown } } } | null)?.response
    if (response?.status !== 409) return null
    const detail = response.data?.detail
    if (!detail || typeof detail !== 'object' || Array.isArray(detail)) return null
    const record = detail as Record<string, unknown>
    if (record.code !== 'duplicate_loan_terms') return null
    return String(record.existing_account_name ?? record.name ?? '')
  }

  const createMutation = useMutation({
    mutationFn: (data: {
      name: string
      type: string
      balance?: number
      balance_date?: string
      currency?: string
      confirm_duplicate_loan?: boolean
      past_payments_resolutions?: LoanPastPaymentResolution[]
    }) => accounts.create(data),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setServerDuplicateLoanName(null)
      setDialogOpen(false)
      toast.success(t('accounts.created'))
    },
    // The backend's own sentence ("unsupported currency code: 'X'") says what
    // to fix; the generic text left the person guessing (issue #296).
    onError: (error) => {
      const dupName = duplicateLoanNameFromError(error)
      if (dupName !== null) {
        setServerDuplicateLoanName(dupName)
        queryClient.invalidateQueries({ queryKey: ['accounts'] })
      }
      toast.error(extractApiError(error, t('common.error')))
    },
  })

  const updateMutation = useMutation({
    mutationFn: ({
      id,
      ...data
    }: Partial<Account> & {
      id: string
      confirm_duplicate_loan?: boolean
      regenerate_past_payments?: boolean
      past_payments_fees?: number | null
      past_payments_resolutions?: LoanPastPaymentResolution[]
    }) => accounts.update(id, data),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setServerDuplicateLoanName(null)
      setDialogOpen(false)
      setEditingAccount(null)
      toast.success(t('accounts.updated'))
    },
    onError: (err, variables) => {
      const dupName = duplicateLoanNameFromError(err)
      if (dupName !== null) {
        setServerDuplicateLoanName(dupName)
        queryClient.invalidateQueries({ queryKey: ['accounts'] })
        toast.error(extractApiError(err, t('common.error')))
        return
      }
      const original = editingAccount?.type
      const crossesLoan = !!original && !!variables.type && variables.type !== original
        && (variables.type === 'loan' || original === 'loan')
      toast.error(crossesLoan ? t('accounts.loanRetypeBlocked') : extractApiError(err, t('common.error')))
    },
  })

  const deleteMutation = useMutation({
    mutationFn: ({ id, undoGeneratedPayments }: { id: string; undoGeneratedPayments: boolean }) =>
      accounts.delete(id, { undoGeneratedPayments }),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      queryClient.invalidateQueries({ queryKey: ['import-logs'] })
      setDeletingId(null)
      toast.success(t('accounts.deleted'))
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  const closeMutation = useMutation({
    mutationFn: (id: string) => accounts.close(id),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setClosingAccountId(null)
      toast.success(t('accounts.accountClosed'))
    },
    onError: () => toast.error(t('common.error')),
  })

  const reopenMutation = useMutation({
    mutationFn: ({ id, confirmDuplicateLoan = false }: { id: string; confirmDuplicateLoan?: boolean }) =>
      confirmDuplicateLoan ? accounts.reopen(id, { confirmDuplicateLoan: true }) : accounts.reopen(id),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      setReopeningDuplicate(null)
      toast.success(t('accounts.accountReopened'))
    },
    onError: (err, variables) => {
      const dupName = duplicateLoanNameFromError(err)
      if (dupName !== null) {
        setReopeningDuplicate({ id: variables.id, existingName: dupName })
        return
      }
      if (isConnectionBusy(err)) {
        toast.warning(t('accounts.connectionBusy'))
      } else {
        toast.error(extractApiError(err, t('common.error')))
      }
    },
  })

  const isLoading = accountsLoading || connectionsLoading
  const visibleAccounts = accountsList?.filter((a) => inActiveCollection(a)) ?? []
  const manualAccounts = visibleAccounts.filter(
    (a) => a.connection_id === null && !activeLinksByAccountId.has(a.id),
  )

  const deletingAccount = accountsList?.find((a) => a.id === deletingId) ?? null
  const deletingGeneratedCount =
    deletingAccount?.type === 'loan' ? (deletingAccount.generated_past_payments_count ?? 0) : 0
  const deletingCanUndoGenerated =
    deletingAccount?.type === 'loan'
    && deletingGeneratedCount > 0
    && Boolean(deletingAccount.can_undo_generated_past_payments)

  const renderOpenAccount = (acc: Account, connectionId?: string) => {
    const cfg = getAccountTypeConfig(acc.type)
    const bal = Number(acc.current_balance)
    const isCC = acc.type === 'credit_card'
    const isJoint = connectionId !== undefined && (activeLinksByAccountId.get(acc.id)?.length ?? 0) > 1
    const accountMask = formatAccountMask(acc)
    return (
      <div key={acc.id} className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-y-1.5 px-4 py-3 transition-colors hover:bg-muted/50 sm:flex sm:items-center sm:gap-x-2 sm:px-5">
        <Link to={`/accounts/${acc.id}`} className="flex min-w-0 flex-1 items-start gap-3 sm:items-center">
          <AccountIcon account={acc} />
          <div className="min-w-0 flex-1">
            <div className="flex min-w-0 flex-wrap items-center gap-1.5 sm:flex-nowrap">
              <p className="min-w-0 break-words text-sm font-medium text-foreground sm:truncate">{getAccountName(acc)}</p>
              {isJoint && (
                <Badge variant="secondary" className="inline-flex h-4 shrink-0 items-center gap-1 px-1.5 py-0 text-[10px]">
                  <Users className="h-2.5 w-2.5" />
                  {acc.connection_id === connectionId ? t('accounts.jointAccount') : t('accounts.jointSecondaryFeed')}
                </Badge>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              {t(cfg.label)}
              {accountMask && <> · <span className="tabular-nums">{accountMask}</span></>}
              {acc.shared_balance_group && <> · <span>{t('accounts.sharedCreditBalance')}</span></>}
              {isCC && <CardBillNotice card={acc} />}
            </p>
          </div>
        </Link>
        <div className="col-span-2 col-start-1 row-start-2 min-w-0 ps-11 sm:shrink-0 sm:ps-0 sm:text-end">
          <p className={`text-sm font-semibold tabular-nums ${(acc.type === 'credit_card' ? bal > 0 : bal < 0) ? 'text-rose-500' : 'text-foreground'}`}>
            {mask(formatCurrency(bal, acc.currency, locale))}
          </p>
          {isCC && acc.available_credit != null ? (
            <p className="text-[10px] text-muted-foreground tabular-nums">
              {t('accounts.availableCredit')}: {mask(formatCurrency(Number(acc.available_credit), acc.currency, locale))}
            </p>
          ) : acc.balance_primary != null && acc.currency !== userCurrency && (
            <p className="text-[10px] text-muted-foreground tabular-nums">
              {mask(formatCurrency(acc.balance_primary, userCurrency, locale))}
            </p>
          )}
        </div>
        {canWrite && (
          <div className="col-start-2 row-start-1">
            <AccountRowActions
              accountName={getAccountName(acc)}
              onEdit={() => { setEditingAccount(acc); setDialogOpen(true) }}
              onClose={() => setClosingAccountId(acc.id)}
              onDelete={
                connectionId === undefined
                  ? () => {
                    setUndoGeneratedOnDelete(true)
                    setDeletingId(acc.id)
                  }
                  : undefined
              }
              deletePending={deleteMutation.isPending}
            />
          </div>
        )}
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <PageHeader
        section={t('accounts.title')}
        title={t('accounts.title')}
        action={
          <div className="flex items-center gap-2">
            <PageRefreshButton
              onRefresh={() => queryClient.refetchQueries({ type: 'active' })}
              refreshing={accountsFetching}
            />
            <AccountPageActions
              canWrite={canWrite}
              onAddAccount={() => { setEditingAccount(null); setDialogOpen(true) }}
              onConnectBank={openConnectBank}
              onOpenCollections={() => navigate('/collections')}
            />
          </div>
        }
      />

      {isLoading ? (
        <div className="space-y-3">
          {Array.from({ length: 3 }).map((_, i) => <Skeleton key={i} className="h-16 rounded-xl" />)}
        </div>
      ) : (
        <div className="space-y-6">
          {/* Manual Accounts */}
          <div className="bg-card rounded-xl border border-border shadow-sm">
            <div className="flex items-center justify-between px-5 py-3.5 border-b border-border">
              <h2 className="text-sm font-medium text-muted-foreground">{t('accounts.manualAccounts')}</h2>
            </div>
            {manualAccounts.length > 0 ? (
              <div className="divide-y divide-muted">
                {manualAccounts.map((acc) => renderOpenAccount(acc))}
              </div>
            ) : (
              <div className="px-5 py-8 text-center">
                <p className="text-sm text-muted-foreground">
                  {t(activeAccountIds ? 'accounts.emptyFiltered' : 'accounts.noManualAccounts')}
                </p>
              </div>
            )}
          </div>

          {/* Bank Connections */}
          {connectionsList && connectionsList.length > 0 ? (
            <div className="space-y-3">
              {connectionsList.map((conn) => {
                const activeLinkedIds = new Set(
                  (conn.account_links ?? [])
                    .filter((l) => l.status === 'active')
                    .map((l) => l.account_id),
                )
                const connAccounts = visibleAccounts.filter(
                  (a) => a.connection_id === conn.id || activeLinkedIds.has(a.id),
                )
                const pendingLinks = (conn.account_links ?? []).filter((l) => l.status === 'pending')
                const needsReconnect = conn.status !== 'active'
                // An error state does not always mean the token is dead: an
                // upstream auth issue can be fixed without re-pasting, so the
                // row offers a plain retry next to the reconnect action.
                const canRetrySync = conn.status === 'error'
                const syncPending = syncMutation.isPending && syncMutation.variables === conn.id
                return (
                  <div key={conn.id} className="bg-card rounded-xl border border-border shadow-sm">
                    {/* Connection header */}
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-3.5 sm:px-5">
                      <div className="flex min-w-0 flex-1 items-center gap-3">
                        {/* One bank's favicon would misrepresent a multi-
                            institution link — fall back to the generic icon. */}
                        {conn.plugin_id && !conn.logo_url ? (
                          <PluginAvatar
                            seed={conn.plugin_id}
                            label={localized(pluginsById.get(conn.plugin_id)?.name ?? { en: conn.institution_name }, i18n.language)}
                            src={pluginIcons.get(conn.plugin_id)}
                            className="h-8 w-8 rounded-lg text-[11px]"
                          />
                        ) : (
                          <ConnectionLogo
                            logoUrl={(conn.institutions?.length ?? 0) > 1 ? null : conn.logo_url}
                          />
                        )}
                        <div>
                          <div className="flex flex-wrap items-center gap-2">
                            <p className="min-w-0 break-words text-sm font-semibold text-foreground">{getConnectionName(conn, t)}</p>
                            <Badge
                              variant={conn.status === 'active' ? 'default' : 'secondary'}
                              className={
                                conn.status === 'active'
                                  ? 'text-[10px] px-1.5 py-0 h-4'
                                  : 'text-[10px] px-1.5 py-0 h-4 border border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                              }
                            >
                              {t(`accounts.connectionStatus.${conn.status}`, conn.status)}
                            </Badge>
                          </div>
                          {conn.last_sync_at && (
                            <p className="text-[11px] text-muted-foreground mt-0.5">
                              {t('accounts.lastSync')}: {new Date(conn.last_sync_at).toLocaleString(dateLocale)}
                            </p>
                          )}
                          {conn.last_sync_failure && conn.status !== 'disconnected' && (() => {
                            const failure = conn.last_sync_failure
                            const action = syncFailureAction(failure.code)
                            return (
                              <p
                                className="text-[11px] text-amber-700 dark:text-amber-300 mt-0.5"
                                data-testid="sync-failure"
                              >
                                {/* A partial sync did read the bank: it did not fail. */}
                                {failure.code !== 'partial_sync' && (
                                  <>
                                    {t('accounts.syncFailure.failedAt', {
                                      when: new Date(failure.at).toLocaleString(dateLocale),
                                    })}
                                    {' '}
                                  </>
                                )}
                                {t(SYNC_FAILURE_MESSAGE_KEY[failure.code])}
                                {canWrite && action !== 'wait' && (
                                  <>
                                    {' '}
                                    <button
                                      type="button"
                                      className="font-medium underline underline-offset-2 hover:text-amber-800 dark:hover:text-amber-200 disabled:opacity-50"
                                      disabled={syncPending}
                                      onClick={() => action === 'reconnect' ? handleReconnectClick(conn) : syncMutation.mutate(conn.id)}
                                    >
                                      {action === 'reconnect' ? t('accounts.reconnect') : t('accounts.syncFailure.syncNow')}
                                    </button>
                                  </>
                                )}
                              </p>
                            )
                          })()}
                        </div>
                      </div>
                      {canWrite && (
                        <div className="flex flex-wrap items-center gap-1.5 max-sm:w-full max-sm:justify-end">
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-8 w-8 p-0 text-muted-foreground hover:text-foreground"
                            onClick={() => setSettingsConnection(conn)}
                            title={t('connections.settings')}
                          >
                            <Settings size={14} />
                          </Button>
                          {canRetrySync && (
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-8 w-8 p-0 text-muted-foreground hover:text-foreground"
                              onClick={() => syncMutation.mutate(conn.id)}
                              disabled={syncPending}
                              title={t('accounts.retrySync')}
                              aria-label={t('accounts.retrySync')}
                            >
                              <RefreshCw size={14} className={syncPending ? 'animate-spin' : ''} />
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            size="sm"
                            className={needsReconnect
                              ? 'relative h-8 w-8 p-0 text-amber-500 hover:bg-amber-500/10 hover:text-amber-600 dark:text-amber-400 dark:hover:text-amber-300'
                              : 'h-8 w-8 p-0 text-muted-foreground hover:text-foreground'}
                            onClick={() => needsReconnect ? handleReconnectClick(conn) : syncMutation.mutate(conn.id)}
                            disabled={syncPending}
                            title={needsReconnect
                              ? conn.status === 'expired'
                                ? t('accounts.connectionExpired')
                                : conn.status === 'disconnected'
                                  ? t('accounts.connectionDisconnected')
                                  : t('accounts.connectionError')
                              : t('accounts.sync')}
                            aria-label={needsReconnect ? t('accounts.reconnect') : t('accounts.sync')}
                          >
                            <RefreshCw size={14} className={syncPending ? 'animate-spin' : ''} />
                            {needsReconnect && (
                              <TriangleAlert
                                aria-hidden="true"
                                className="absolute end-0.5 top-0.5 size-2.5 rounded-full bg-card text-amber-500"
                              />
                            )}
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-8 w-8 p-0 text-muted-foreground hover:text-rose-500"
                            onClick={() => openDisconnectDialog(conn)}
                            disabled={disconnectMutation.isPending}
                            title={conn.status === 'disconnected' ? t('accounts.removeConnection') : t('accounts.disconnect')}
                          >
                            <Unlink size={14} />
                          </Button>
                        </div>
                      )}
                    </div>
                    {/* Pending joint-account link candidates */}
                    {pendingLinks.length > 0 && (
                      <div
                        className="px-5 py-3 bg-amber-500/10 border-b border-border space-y-2"
                        data-testid="pending-account-links"
                      >
                        <p className="text-xs font-semibold text-amber-800 dark:text-amber-300">
                          {t('accounts.pendingLinkCandidateTitle')}
                        </p>
                        {pendingLinks.map((link) => {
                          const targetAcc =
                            accountsList?.find((a) => a.id === link.account_id)
                            ?? closedAccountsList?.find((a) => a.id === link.account_id)
                          const targetConn = connectionsList?.find((c) => c.id === targetAcc?.connection_id)
                          const fallbackMask = formatAccountMask({
                            masked_number: link.account_masked_number,
                          })
                          const fallbackName = link.account_name ?? link.external_id
                          const accountLabel = targetAcc
                            ? getAccountLabel(targetAcc)
                            : (fallbackMask ? `${fallbackName} ${fallbackMask}` : fallbackName)
                          const connectionLabel = targetConn
                            ? getConnectionName(targetConn, t)
                            : (targetAcc?.institution_name ?? '')
                          const linkBusy = pendingResolveLinkIds.has(link.id)
                          return (
                            <div
                              key={link.id}
                              className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between text-xs text-foreground"
                            >
                              <p className="text-muted-foreground">
                                {connectionLabel
                                  ? t('accounts.pendingLinkCandidateDesc', {
                                    account: accountLabel,
                                    connection: connectionLabel,
                                  })
                                  : t('accounts.pendingLinkCandidateDescNoConnection', {
                                    account: accountLabel,
                                  })}
                              </p>
                              {canWrite && (
                                <div className="flex items-center gap-2 shrink-0">
                                  <Button
                                    size="sm"
                                    variant="outline"
                                    className="h-7 px-2.5 text-xs"
                                    disabled={linkBusy}
                                    onClick={() =>
                                      resolveLinkMutation.mutate({
                                        connectionId: conn.id,
                                        linkId: link.id,
                                        action: 'confirm',
                                      })
                                    }
                                  >
                                    {t('accounts.confirmJointAccount')}
                                  </Button>
                                  <Button
                                    size="sm"
                                    variant="ghost"
                                    className="h-7 px-2.5 text-xs"
                                    disabled={linkBusy}
                                    onClick={() =>
                                      resolveLinkMutation.mutate({
                                        connectionId: conn.id,
                                        linkId: link.id,
                                        action: 'reject',
                                      })
                                    }
                                  >
                                    {t('accounts.keepSeparateAccount')}
                                  </Button>
                                </div>
                              )}
                            </div>
                          )
                        })}
                      </div>
                    )}
                    {/* Accounts list */}
                    {connAccounts.length > 0 ? (
                      <div className="divide-y divide-muted">
                        {connAccounts.map((acc) => renderOpenAccount(acc, conn.id))}
                      </div>
                    ) : (
                      <div className="px-5 py-4">
                        <p className="text-sm text-muted-foreground">
                          {t(activeAccountIds ? 'accounts.emptyFiltered' : 'accounts.noAccountsFound')}
                        </p>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          ) : (
            <div className="bg-card rounded-xl border border-dashed border-border p-8 text-center">
              <p className="text-sm text-muted-foreground">{t('accounts.noBankConnections')}</p>
            </div>
          )}

          {/* Closed Accounts */}
          {closedAccounts.length > 0 && (
            <div className="bg-card rounded-xl border border-border shadow-sm opacity-60">
              <div className="flex items-center justify-between px-5 py-3.5 border-b border-border">
                <h2 className="text-sm font-medium text-muted-foreground">{t('accounts.closedAccounts')}</h2>
              </div>
              <div className="divide-y divide-muted">
                {closedAccounts.map((acc) => {
                  return (
                    <div key={acc.id} className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-y-1.5 px-4 py-3 sm:flex sm:items-center sm:px-5">
                      <div className="flex items-center gap-3 flex-1 min-w-0">
                        <AccountIcon account={acc} />
                        <p className="min-w-0 break-words text-sm font-medium text-muted-foreground sm:truncate">{getAccountLabel(acc)}</p>
                      </div>
                      {canWrite && (
                        <Button
                          variant="ghost"
                          size="sm"
                          className="text-xs text-muted-foreground hover:text-foreground h-7 px-2 me-3"
                          onClick={() => reopenMutation.mutate({ id: acc.id })}
                          disabled={reopenMutation.isPending}
                        >
                          {t('accounts.reopen')}
                        </Button>
                      )}
                      <p className="col-span-2 col-start-1 row-start-2 ps-11 text-sm font-semibold tabular-nums text-muted-foreground sm:w-32 sm:ps-0 sm:text-end">
                        {mask(formatCurrency(Number(acc.current_balance), acc.currency, locale))}
                      </p>
                    </div>
                  )
                })}
              </div>
            </div>
          )}
        </div>
      )}

      {/* Confirm delete dialog */}
      <Dialog open={!!deletingId} onOpenChange={() => setDeletingId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('accounts.confirmDeleteTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            {t('accounts.confirmDeleteDesc')}
          </p>
          {deletingCanUndoGenerated && (
            <div className="flex items-start justify-between gap-3 rounded-lg border border-border p-3">
              <div className="space-y-1">
                <Label
                  id="delete-undo-generated-label"
                  htmlFor="delete-undo-generated"
                  className="cursor-pointer"
                >
                  {t('accounts.deleteUndoGeneratedPayments', { count: deletingGeneratedCount })}
                </Label>
                <p className="text-xs text-muted-foreground">
                  {t('accounts.deleteUndoGeneratedPaymentsHint')}
                </p>
              </div>
              <Switch
                id="delete-undo-generated"
                aria-labelledby="delete-undo-generated-label"
                checked={undoGeneratedOnDelete}
                onCheckedChange={setUndoGeneratedOnDelete}
              />
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeletingId(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() =>
                deletingId &&
                deleteMutation.mutate({
                  id: deletingId,
                  undoGeneratedPayments: deletingCanUndoGenerated && undoGeneratedOnDelete,
                })
              }
              disabled={deleteMutation.isPending}
            >
              {deleteMutation.isPending ? t('common.loading') : t('common.delete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Confirm disconnect dialog */}
      <Dialog open={!!disconnectingConnection} onOpenChange={() => setDisconnectingConnection(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('accounts.confirmDisconnectTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground" data-testid="disconnect-description">
            {/* A plugin's connection is removed, not archived: there is nothing to reconnect later. */}
            {disconnectingConnection?.plugin_connection_id && !deletingOnDisconnect
              ? t('plugins.connections.removeBankHint', { name: disconnectingName })
              : t(
                deletingOnDisconnect ? 'accounts.confirmDisconnectDesc' : 'accounts.confirmDisconnectKeepDesc',
                { institution: disconnectingName },
              )}
          </p>
          {!alreadyDisconnected && (
            <label className="text-sm inline-flex items-center gap-2 cursor-pointer">
              <input
                type="checkbox"
                checked={deleteOnDisconnect}
                onChange={(e) => setDeleteOnDisconnect(e.target.checked)}
              />
              {t('accounts.disconnectAlsoDelete')}
            </label>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDisconnectingConnection(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => disconnectingConnection && disconnectMutation.mutate({
                id: disconnectingConnection.id,
                keepAccounts: !deletingOnDisconnect,
              })}
              disabled={disconnectMutation.isPending}
            >
              {disconnectMutation.isPending
                ? t('common.loading')
                : alreadyDisconnected ? t('accounts.removeConnection') : t('accounts.disconnect')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Confirm close dialog */}
      <Dialog open={!!closingAccountId} onOpenChange={() => setClosingAccountId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('accounts.close')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            {t('accounts.confirmClose')}
          </p>
          {accountsList?.find(a => a.id === closingAccountId)?.connection_id && (
            <p className="text-sm text-amber-600 font-medium">
              {t('accounts.confirmCloseBank')}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setClosingAccountId(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="default"
              onClick={() => closingAccountId && closeMutation.mutate(closingAccountId)}
              disabled={closeMutation.isPending}
            >
              {closeMutation.isPending ? t('common.loading') : t('accounts.close')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Connector Select Dialog */}
      <ConnectorSelectDialog
        open={connectorSelectOpen}
        onClose={() => setConnectorSelectOpen(false)}
        onSelect={(provider) => setSelectedProvider(provider)}
        plugins={pluginConnectors(installedPlugins)}
        onSelectPlugin={({ plugin, integration }) => setPluginForm({ plugin, integration: integration.key })}
      />

      {/* A plugin's form — a new connection, or new values to reconnect one */}
      {pluginForm && (
        <PluginConnectionDialog
          plugin={pluginForm.plugin}
          integration={pluginForm.integration}
          connection={pluginForm.connection}
          onClose={() => setPluginForm(null)}
          onDone={(saved) => {
            // Follow its first sync until it settles, even if no poll sees it pending.
            wasSyncing.current.add(saved.id)
            queryClient.invalidateQueries({ queryKey: ['connections'] })
            queryClient.invalidateQueries({ queryKey: ['plugin-connections'] })
          }}
        />
      )}

      {/* Bank Connect Dialog — widget-based (Pluggy) */}
      <BankConnectDialog
        open={!!selectedProvider && selectedProvider.flow_type === 'widget'}
        onClose={() => setSelectedProvider(null)}
        provider={selectedProvider?.name}
        supportsAssetSync={selectedProvider?.supports_asset_sync ?? false}
      />

      {/* OAuth Connect Dialog — institution-pickers (Enable Banking) */}
      <OAuthConnectDialog
        open={!!selectedProvider && selectedProvider.flow_type === 'oauth'}
        onClose={() => setSelectedProvider(null)}
        provider={selectedProvider?.name ?? ''}
        supportsAssetSync={selectedProvider?.supports_asset_sync ?? false}
      />

      {/* Token Connect Dialog — paste-a-token flow (SimpleFIN) */}
      <TokenConnectDialog
        open={!!selectedProvider && selectedProvider.flow_type === 'token'}
        onClose={() => setSelectedProvider(null)}
        provider={selectedProvider?.name ?? ''}
        supportsAssetSync={selectedProvider?.supports_asset_sync ?? false}
      />

      {/* Reconnect Dialog — widget-based (Pluggy) */}
      <BankConnectDialog
        open={!!reconnectConnId}
        onClose={() => { setReconnectConnId(null); setReconnectItemId(null) }}
        reconnectConnectionId={reconnectConnId ?? undefined}
        updateItemId={reconnectItemId ?? undefined}
      />

      {/* Reconnect Dialog — paste-a-token flow (SimpleFIN) */}
      <TokenConnectDialog
        open={!!tokenReconnectConnection}
        onClose={() => setTokenReconnectConnection(null)}
        provider={tokenReconnectConnection?.provider ?? ''}
        reconnectConnectionId={tokenReconnectConnection?.id}
      />

      {/* Connection Settings Dialog */}
      <ConnectionSettingsDialog
        open={!!settingsConnection}
        onClose={() => setSettingsConnection(null)}
        connection={settingsConnection}
        supportsAssetSync={
          settingsConnection
            ? providersByName.get(settingsConnection.provider)?.supports_asset_sync ?? false
            : false
        }
        hasReservedBalances={
          !!settingsConnection &&
          (accountsList ?? []).some(
            (a) => a.connection_id === settingsConnection.id && (a.reserved_balances?.length ?? 0) > 0,
          )
        }
      />

      {/* Reopen duplicate loan confirmation */}
      <Dialog open={!!reopeningDuplicate} onOpenChange={() => setReopeningDuplicate(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('accounts.reopenDuplicateTitle')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">
            {t('accounts.duplicateLoanTermsWarning', { name: reopeningDuplicate?.existingName ?? '' })}
          </p>
          <DialogFooter>
            <Button variant="outline" onClick={() => setReopeningDuplicate(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              disabled={reopenMutation.isPending}
              onClick={() => {
                if (!reopeningDuplicate) return
                reopenMutation.mutate({ id: reopeningDuplicate.id, confirmDuplicateLoan: true })
              }}
            >
              {reopenMutation.isPending ? t('common.loading') : t('accounts.reopen')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Account Dialog */}
      <AccountDialog
        open={dialogOpen}
        onClose={() => { setDialogOpen(false); setEditingAccount(null); setServerDuplicateLoanName(null) }}
        account={editingAccount}
        serverDuplicateLoanName={serverDuplicateLoanName}
        onClearServerDuplicate={() => setServerDuplicateLoanName(null)}
        onSave={(data) => {
          if (editingAccount) {
            updateMutation.mutate({ id: editingAccount.id, ...data })
          } else {
            createMutation.mutate(data as { name: string; type: string; balance?: number; balance_date?: string; currency?: string; confirm_duplicate_loan?: boolean })
          }
        }}
        loading={createMutation.isPending || updateMutation.isPending}
      />
    </div>
  )
}

// The contract terms of a loan as the dialog edits them (inputs hold strings).
type LoanTermsForm = {
  kind: string
  amount: string
  rate: string
  period: LoanRatePeriod
  term: string
  firstPayment: string
  amortization: LoanAmortization
  readjustments: { date: string; percent: string }[]
}

const LOAN_KINDS = ['mortgage', 'auto', 'personal', 'student', 'other'] as const

// Default "Housing" category display names across locales (mirrors backend/app/data/default_categories.json).
const HOUSING_CATEGORY_NAMES = new Set([
  'housing',
  'moradia',
  'habitação',
  'wohnen',
  'logement',
  'vivienda',
  'casa',
  'mieszkanie',
  'жильё',
  'житло',
  'wonen',
  'bývanie',
  'lakhatás',
  'bydlení',
  'στέγαση',
  'आवास',
  '住居',
  'דיור',
  '住房',
])

/** Decimals and range of the loan rate fields (schemas/account.py); the
 * rate is stored with 6 decimals, so a saved one opens and saves back whole. */
const LOAN_RATE_BOUNDS = { places: 6, min: 0, max: 100 }
const READJUSTMENT_PLACES = 6
const READJUSTMENT_BOUNDS = { places: READJUSTMENT_PLACES, above: -100, max: 100 }

function loanTermsFrom(account: Account | null | undefined, currency: string, locale: string): LoanTermsForm {
  return {
    kind: account?.loan_kind ?? '',
    amount: amountText(account?.loan_original_amount, locale),
    rate: amountText(account?.loan_interest_rate, locale, LOAN_RATE_BOUNDS.places),
    // Brazilian loans are usually quoted per month; elsewhere a yearly APR.
    period: account?.loan_rate_period ?? (currency === 'BRL' ? 'monthly' : 'yearly_nominal'),
    term: account?.loan_term_months?.toString() ?? '',
    firstPayment: account?.loan_first_payment_date ?? '',
    amortization: account?.loan_amortization ?? 'price',
    readjustments: (account?.loan_readjustments ?? []).map((row) => ({
      date: row.date,
      percent: amountText(row.percent, locale, READJUSTMENT_PLACES),
    })),
  }
}

type LoanTermsPayload = Pick<
  Account,
  | 'loan_kind'
  | 'loan_original_amount'
  | 'loan_interest_rate'
  | 'loan_rate_period'
  | 'loan_term_months'
  | 'loan_first_payment_date'
  | 'loan_amortization'
  | 'loan_readjustments'
>

function normalizeLoanReadjustments(
  rows: { date: string; percent: number }[] | null | undefined,
): string {
  return [...(rows ?? [])]
    .sort((a, b) => a.date.localeCompare(b.date))
    .map((r) => `${r.date}:${Number(r.percent)}`)
    .join('|')
}

function loanTermsMatch(account: Account, payload: LoanTermsPayload): boolean {
  const amountMatches =
    account.loan_original_amount == null
      ? payload.loan_original_amount == null
      : payload.loan_original_amount != null
      && Math.round(Number(account.loan_original_amount) * 100)
      === Math.round(payload.loan_original_amount * 100)
  const rateMatches =
    account.loan_interest_rate == null
      ? payload.loan_interest_rate == null
      : payload.loan_interest_rate != null
      && Number(account.loan_interest_rate) === Number(payload.loan_interest_rate)
  return (
    amountMatches
    && rateMatches
    && (account.loan_rate_period ?? null) === (payload.loan_rate_period ?? null)
    && (account.loan_term_months ?? null) === (payload.loan_term_months ?? null)
    && (account.loan_first_payment_date ?? null) === (payload.loan_first_payment_date ?? null)
    && (account.loan_amortization ?? null) === (payload.loan_amortization ?? null)
    && normalizeLoanReadjustments(account.loan_readjustments)
    === normalizeLoanReadjustments(payload.loan_readjustments)
  )
}

function loanTermsPayload(terms: LoanTermsForm, locale: string): LoanTermsPayload {
  const number = (value: string) => (value.trim() === '' ? null : Number(value))
  return {
    loan_kind: (terms.kind || null) as Account['loan_kind'],
    loan_original_amount: parseAmountInput(terms.amount, locale),
    loan_interest_rate: readAmount(terms.rate, locale, LOAN_RATE_BOUNDS),
    loan_rate_period: terms.period,
    loan_term_months: number(terms.term),
    loan_first_payment_date: terms.firstPayment || null,
    loan_amortization: terms.amortization,
    // An empty row is dropped (a half-filled one never gets here, see
    // readjustmentProblem); none at all clears the list.
    loan_readjustments: (() => {
      const rows = terms.readjustments
        .filter((row) => row.date && row.percent.trim() !== '')
        .map((row) => ({ date: row.date, percent: readAmount(row.percent, locale, READJUSTMENT_BOUNDS) as number }))
      return rows.length ? rows : null
    })(),
  }
}

type ReadjustmentProblem = {
  message:
  | 'accounts.loanReadjustmentIncomplete'
  | 'accounts.loanReadjustmentDecimals'
  | 'accounts.loanReadjustmentDuplicateDate'
  | 'common.invalidAmount'
  // Rows whose percent field is at fault, to mark it.
  rows: number[]
}

/**
 * What the API would refuse in the readjustment rows (schemas/account.py,
 * LoanReadjustment): a half-filled row, a percent that doesn't read in the
 * display locale or falls outside (-100, 100], one with more than six
 * decimals, two rows on one date. Null when they can be sent.
 */
function readjustmentProblem(
  terms: LoanTermsForm,
  locale: string,
  stale: (index: number, percent: string) => boolean = () => false,
): ReadjustmentProblem | null {
  const rows = terms.readjustments
  if (rows.some((row) => !row.date !== (row.percent.trim() === ''))) {
    return { message: 'accounts.loanReadjustmentIncomplete', rows: [] }
  }
  const filled = rows.flatMap((row, index) => (row.date ? [{ ...row, index, value: parseAmountInput(row.percent, locale) }] : []))
  const { above, max } = READJUSTMENT_BOUNDS
  const unreadable = filled.filter(({ value, index, percent }) => value == null || value <= above || value > max || stale(index, percent))
  if (unreadable.length) return { message: 'common.invalidAmount', rows: unreadable.map((row) => row.index) }
  const tooPrecise = filled.filter(({ percent }) => unreadableAmount(percent, locale, READJUSTMENT_BOUNDS))
  if (tooPrecise.length) return { message: 'accounts.loanReadjustmentDecimals', rows: tooPrecise.map((row) => row.index) }
  const dates = filled.map((row) => row.date)
  if (new Set(dates).size !== dates.length) return { message: 'accounts.loanReadjustmentDuplicateDate', rows: [] }
  return null
}

function defaultResolutionForMatch(match: LoanPastPaymentsMatchedPayment): LoanPastPaymentResolution {
  const top = match.candidates[0]
  if (!top) return { number: match.number, action: 'skip', transaction_id: null }
  const canLink = match.recommended_action ? match.recommended_action === 'link' : top.can_link
  return {
    number: match.number,
    action: canLink ? 'link' : 'skip',
    transaction_id: top.transaction_id,
  }
}

function effectiveResolutionForMatch(
  match: LoanPastPaymentsMatchedPayment,
  overrides: Record<number, LoanPastPaymentResolution>,
): LoanPastPaymentResolution {
  const override = overrides[match.number]
  if (!override) return defaultResolutionForMatch(match)
  if (override.action === 'generate') return override
  if (override.action === 'skip' && !override.transaction_id) return override
  const candidate = match.candidates.find((c) => c.transaction_id === override.transaction_id)
  if (!candidate) return defaultResolutionForMatch(match)
  if (override.action === 'link' && !candidate.can_link) return defaultResolutionForMatch(match)
  return override
}

function encodeResolutionValue(res: LoanPastPaymentResolution): string {
  if (res.action === 'generate') return 'generate'
  if (res.action === 'link' && res.transaction_id) return `link:${res.transaction_id}`
  if (res.action === 'skip' && res.transaction_id) return `skip:${res.transaction_id}`
  return 'skip'
}

function decodeResolutionValue(number: number, value: string): LoanPastPaymentResolution {
  if (value === 'generate') return { number, action: 'generate' }
  if (value === 'skip') return { number, action: 'skip', transaction_id: null }
  if (value.startsWith('link:')) {
    return { number, action: 'link', transaction_id: value.slice(5) }
  }
  if (value.startsWith('skip:')) {
    return { number, action: 'skip', transaction_id: value.slice(5) }
  }
  return { number, action: 'generate' }
}

function formatIsoDate(isoDate: string, dateLocale: string): string {
  const parsed = new Date(`${isoDate}T00:00:00`)
  return Number.isNaN(parsed.getTime()) ? isoDate : parsed.toLocaleDateString(dateLocale)
}

function PastPaymentsReviewPanel({
  preview,
  isError,
  isFetching,
  onRetry,
  currency,
  locale,
  dateLocale,
  overrides,
  onChangeResolution,
  onLinkAllSuggested,
  onGenerateAll,
  testIdPrefix = 'past-payments',
}: {
  preview: LoanPastPaymentsPreview | undefined
  isError: boolean
  isFetching: boolean
  onRetry: () => void
  currency: string
  locale: string
  dateLocale: string
  overrides: Record<number, LoanPastPaymentResolution>
  onChangeResolution: (resolution: LoanPastPaymentResolution) => void
  onLinkAllSuggested: () => void
  onGenerateAll: (matches: LoanPastPaymentsMatchedPayment[]) => void
  testIdPrefix?: string
}) {
  const { t } = useTranslation()

  if (isError) {
    return (
      <div
        role="alert"
        data-testid={`${testIdPrefix}-preview-error`}
        className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
      >
        <span>{t('accounts.loanPastPaymentsPreviewFailed')}</span>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-7 shrink-0 px-2 text-xs"
          disabled={isFetching}
          onClick={onRetry}
        >
          {t('common.retry')}
        </Button>
      </div>
    )
  }

  if (!preview) return null

  const matches = preview.matched_payments
  const matchedCount = matches.length
  const hasMatches = matchedCount > 0

  const effectiveByNumber = new Map<number, LoanPastPaymentResolution>()
  for (const match of matches) {
    effectiveByNumber.set(match.number, effectiveResolutionForMatch(match, overrides))
  }

  let linkedCount = 0
  let skippedCount = 0
  let duplicateGenerateCount = 0
  let extraGenerateTotal = 0
  for (const match of matches) {
    const res = effectiveByNumber.get(match.number)!
    if (res.action === 'generate') {
      duplicateGenerateCount += 1
      extraGenerateTotal += match.scheduled_amount + (match.fees_amount ?? 0)
    } else if (res.action === 'link') {
      linkedCount += 1
    } else {
      skippedCount += 1
    }
  }
  const linkedOrSkippedCount = linkedCount + skippedCount

  const newExpenseCount = hasMatches
    ? Math.max(0, preview.expense_count - linkedOrSkippedCount)
    : preview.expense_count
  const baseUnmatchedTotal =
    preview.unmatched_expense_total
    ?? Math.max(0, Math.round((preview.expense_total - preview.matched_total) * 100) / 100)
  const newExpenseTotal = hasMatches
    ? Math.round((baseUnmatchedTotal + extraGenerateTotal) * 100) / 100
    : preview.expense_total

  return (
    <div
      role="status"
      data-testid={`${testIdPrefix}-preview`}
      className={
        preview.total_count === 0 || hasMatches
          ? 'rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200 space-y-2'
          : 'rounded-md border border-border bg-muted/50 px-3 py-2 text-xs text-foreground space-y-1'
      }
    >
      {preview.total_count === 0 ? (
        <p>
          {preview.stop_reason === 'payment_below_interest'
            ? t('accounts.loanPastPaymentsPreviewZeroBelowInterest')
            : t('accounts.loanPastPaymentsPreviewZeroNoDates')}
        </p>
      ) : (
        <>
          {hasMatches && (
            <div className="space-y-2" data-testid={`${testIdPrefix}-matches`}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="font-medium tabular-nums">
                  {t('accounts.loanPastPaymentsMatchedTitle', {
                    count: matchedCount,
                    total: formatCurrency(preview.matched_total, currency, locale),
                  })}
                </p>
                <div className="flex flex-wrap items-center gap-1.5">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-9 sm:h-7 bg-background px-2.5 text-xs text-foreground"
                    onClick={onLinkAllSuggested}
                  >
                    {t('accounts.loanPastPaymentsLinkAllSuggested')}
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-9 sm:h-7 bg-background px-2.5 text-xs text-foreground"
                    onClick={() => onGenerateAll(matches)}
                  >
                    {t('accounts.loanPastPaymentsGenerateAll')}
                  </Button>
                </div>
              </div>
              <ul className="max-h-56 space-y-2 overflow-y-auto rounded border border-amber-500/20 bg-background/80 p-2 text-xs text-foreground tabular-nums">
                {matches.map((match) => {
                  const res = effectiveByNumber.get(match.number)!
                  const cands = match.candidates
                  const scheduled = match.scheduled_amount
                  const scheduledFees = match.fees_amount ?? 0
                  const generatedAmount = Math.round((scheduled + scheduledFees) * 100) / 100
                  const claimedByOther = new Set<string>()
                  for (const [otherNum, otherRes] of effectiveByNumber.entries()) {
                    if (otherNum !== match.number && otherRes.action === 'link' && otherRes.transaction_id) {
                      claimedByOther.add(otherRes.transaction_id)
                    }
                  }
                  const selectedCand =
                    res.transaction_id
                      ? cands.find((c) => c.transaction_id === res.transaction_id) ?? null
                      : null
                  const feesDiff =
                    res.action === 'link' && selectedCand && scheduled > 0
                      ? Math.round((selectedCand.amount - scheduled) * 100) / 100
                      : res.action === 'generate'
                        ? scheduledFees
                        : 0
                  return (
                    <li
                      key={match.number}
                      data-testid={`${testIdPrefix}-match-row-${match.number}`}
                      className="min-w-0 space-y-1 border-b border-border/50 pb-2 last:border-b-0 last:pb-0"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-1.5">
                          <span className="font-medium truncate">
                            {t('accounts.loanPastPaymentsInstallmentLabel', {
                              number: match.number,
                              date: formatIsoDate(match.due_date, dateLocale),
                            })}
                          </span>
                          {cands[0]?.currently_linked && (
                            <Badge variant="secondary" className="h-4 px-1 text-[10px] font-normal">
                              {t('accounts.loanPastPaymentsAlreadyLinkedBadge')}
                            </Badge>
                          )}
                        </div>
                        <span className="shrink-0 text-muted-foreground">
                          {formatCurrency(generatedAmount, currency, locale)}
                        </span>
                      </div>
                      <Select
                        value={encodeResolutionValue(res)}
                        onValueChange={(value) =>
                          onChangeResolution(decodeResolutionValue(match.number, value))
                        }
                      >
                        <SelectTrigger
                          aria-label={t('accounts.loanPastPaymentsRowActionLabel', {
                            number: match.number,
                          })}
                          className="h-10 sm:h-8 w-full min-w-0 overflow-hidden bg-background text-xs [&_[data-slot=select-value]]:truncate"
                        >
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {cands.map((cand) => {
                            const optValue = cand.can_link
                              ? `link:${cand.transaction_id}`
                              : `skip:${cand.transaction_id}`
                            const optDesc = cand.description || t('accounts.payments')
                            const optAmount = formatCurrency(cand.amount, currency, locale)
                            const optDate = formatIsoDate(cand.date, dateLocale)
                            const optLabel = cand.can_link
                              ? t('accounts.loanPastPaymentsActionLink', {
                                description: optDesc,
                                date: optDate,
                                amount: optAmount,
                              })
                              : t('accounts.loanPastPaymentsActionKeepExisting', {
                                description: optDesc,
                                date: optDate,
                                amount: optAmount,
                              })
                            return (
                              <SelectItem
                                key={optValue}
                                value={optValue}
                                textValue={optLabel}
                                disabled={cand.can_link && claimedByOther.has(cand.transaction_id)}
                              >
                                {optLabel}
                              </SelectItem>
                            )
                          })}
                          <SelectItem value="generate">
                            {t('accounts.loanPastPaymentsActionGenerate', {
                              amount: formatCurrency(generatedAmount, currency, locale),
                            })}
                          </SelectItem>
                          <SelectItem value="skip">
                            {t('accounts.loanPastPaymentsActionSkip')}
                          </SelectItem>
                        </SelectContent>
                      </Select>
                      {feesDiff > 0.005 && (
                        <p className="text-xs text-muted-foreground">
                          {t('accounts.loanPastPaymentsFeesNote', {
                            amount: formatCurrency(feesDiff, currency, locale),
                          })}
                        </p>
                      )}
                    </li>
                  )
                })}
              </ul>
            </div>
          )}
          <p className="tabular-nums">
            {hasMatches && linkedOrSkippedCount > 0
              ? newExpenseCount > 0
                ? linkedCount > 0 && skippedCount > 0
                  ? t('accounts.loanPastPaymentsPreviewAfterLinkAndSkip', {
                    expenseCount: newExpenseCount,
                    expenseTotal: formatCurrency(newExpenseTotal, currency, locale),
                    linkedCount,
                    skippedCount,
                  })
                  : skippedCount > 0
                    ? t('accounts.loanPastPaymentsPreviewAfterSkipOnly', {
                      expenseCount: newExpenseCount,
                      expenseTotal: formatCurrency(newExpenseTotal, currency, locale),
                      skippedCount,
                    })
                    : t('accounts.loanPastPaymentsPreviewAfterSkip', {
                      expenseCount: newExpenseCount,
                      expenseTotal: formatCurrency(newExpenseTotal, currency, locale),
                      skippedCount: linkedCount,
                    })
                : linkedCount > 0 && skippedCount > 0
                  ? t('accounts.loanPastPaymentsPreviewAllLinkedAndSkipped', {
                    linkedCount,
                    skippedCount,
                  })
                  : skippedCount > 0
                    ? t('accounts.loanPastPaymentsPreviewAllSkippedOnly', {
                      skippedCount,
                    })
                    : t('accounts.loanPastPaymentsPreviewAllSkipped', {
                      skippedCount: linkedCount,
                    })
              : preview.expense_count > 0 && preview.principal_only_count > 0
                ? t('accounts.loanPastPaymentsPreviewMixed', {
                  expenseCount: preview.expense_count,
                  expenseTotal: formatCurrency(preview.expense_total, currency, locale),
                  principalCount: preview.principal_only_count,
                  principalTotal: formatCurrency(preview.principal_only_total, currency, locale),
                })
                : preview.expense_count > 0
                  ? t('accounts.loanPastPaymentsPreviewExpenses', {
                    count: preview.expense_count,
                    total: formatCurrency(preview.expense_total, currency, locale),
                  })
                  : t('accounts.loanPastPaymentsPreviewPrincipal', {
                    count: preview.principal_only_count,
                    total: formatCurrency(preview.principal_only_total, currency, locale),
                  })}
          </p>
          {duplicateGenerateCount > 0 && (
            <p className="text-amber-900 dark:text-amber-200">
              {t('accounts.loanPastPaymentsIncludeWarning', { count: duplicateGenerateCount })}
            </p>
          )}
          {preview.stop_reason === 'payment_below_interest' && (
            <p className="text-amber-900 dark:text-amber-200">
              {t('accounts.loanPastPaymentsPreviewStoppedBelowInterest')}
            </p>
          )}
        </>
      )}
    </div>
  )
}

export function AccountDialog({
  open,
  onClose,
  account,
  onSave,
  loading,
  serverDuplicateLoanName = null,
  onClearServerDuplicate,
}: {
  open: boolean
  onClose: () => void
  account: Account | null
  onSave: (data: {
    name?: string
    display_name?: string | null
    type?: string
    balance?: number
    balance_date?: string
    currency?: string
    secured_asset_id?: string | null
    credit_limit?: number | null
    statement_close_day?: number | null
    payment_due_day?: number | null
    generate_past_payments?: boolean
    past_payments_account_id?: string | null
    create_past_payments_account?: boolean
    past_payments_account_name?: string | null
    past_payments_category_id?: string | null
    past_payments_fees?: number | null
    skip_existing_past_payments?: boolean
    past_payments_resolutions?: LoanPastPaymentResolution[]
    confirm_duplicate_loan?: boolean
    regenerate_past_payments?: boolean
  }) => void
  loading: boolean
  serverDuplicateLoanName?: string | null
  onClearServerDuplicate?: () => void
}) {
  const { t } = useTranslation()
  const formId = useId()
  const { user } = useAuth()
  const timeZone = useEffectiveTimezone()
  const hasModule = useHasModule()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  // Typed numbers are read in the workspace's format: until it loads, the
  // number fields and Save wait, or "1.000" typed under the fallback would
  // be read as another amount once it lands (#2518).
  const localeSettled = useDisplayLocaleSettled()
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const { data: supportedCurrencies } = useQuery({
    queryKey: ['currencies'],
    queryFn: currencies.list,
    staleTime: Infinity,
  })
  const { data: assetsList } = useQuery({
    queryKey: ['assets'],
    queryFn: () => assets.list(),
    enabled: open && hasModule('assets'),
  })
  const [name, setName] = useState(account?.name ?? '')
  const [displayName, setDisplayName] = useState(account?.display_name ?? '')
  const [type, setType] = useState(account?.type ?? 'checking')
  const [balance, setBalance] = useState(() => amountText(account?.balance ?? 0, locale))
  const [currency, setCurrency] = useState(account?.currency ?? userCurrency)
  // The opening balance's own date (issue #1204); today for a new account
  // or one without an opening balance.
  const initialBalanceDate = () => account?.balance_date ?? localDateString()
  const [balanceDate, setBalanceDate] = useState(initialBalanceDate)
  const [balanceDatePicked, setBalanceDatePicked] = useState(false)
  const [creditLimit, setCreditLimit] = useState(() => amountText(account?.credit_limit, locale))
  const [statementCloseDay, setStatementCloseDay] = useState(account?.statement_close_day?.toString() ?? '')
  const [paymentDueDay, setPaymentDueDay] = useState(account?.payment_due_day?.toString() ?? '')
  const [securedAssetId, setSecuredAssetId] = useState(account?.secured_asset_id ?? '')
  const [loanTerms, setLoanTerms] = useState(() => loanTermsFrom(account, account?.currency ?? userCurrency, locale))
  // Opened by the user, not by the amount: clearing the amount must not collapse it.
  const [termsOpen, setTermsOpen] = useState(() => account?.loan_original_amount != null)
  const [generatePastPayments, setGeneratePastPayments] = useState(false)
  const [pastPaymentsAccountMode, setPastPaymentsAccountMode] = useState('__none__')
  const [pastPaymentsAccountName, setPastPaymentsAccountName] = useState('')
  const [pastPaymentsCategoryId, setPastPaymentsCategoryId] = useState('')
  const [pastPaymentsCategoryPicked, setPastPaymentsCategoryPicked] = useState(false)
  const [pastPaymentsFees, setPastPaymentsFees] = useState('')
  const [resolutionOverrides, setResolutionOverrides] = useState<Record<number, LoanPastPaymentResolution>>({})
  const [hasResolutionChoices, setHasResolutionChoices] = useState(false)
  const [confirmDuplicateLoan, setConfirmDuplicateLoan] = useState(false)
  const [regeneratePastPayments, setRegeneratePastPayments] = useState(false)
  const [readjustmentError, setReadjustmentError] = useState<ReadjustmentProblem | null>(null)
  // Amounts that did not read before a format change and would read after
  // it, by field: each stays refused until edited (see relocaleDraft).
  const [staleDrafts, setStaleDrafts] = useState<Record<string, string>>({})
  const isStale = (field: string, text: string) => staleDrafts[field] === text
  const staleReadjustment = (index: number, percent: string) => isStale(`readjustment:${index}`, percent)
  const setLoanTerm = <K extends keyof LoanTermsForm>(key: K, value: LoanTermsForm[K]) => {
    setLoanTerms((prev) => ({ ...prev, [key]: value }))
    setResolutionOverrides((prev) =>
      Object.fromEntries(
        Object.entries(prev).filter(([, res]) => res.action === 'generate'),
      ),
    )
    setConfirmDuplicateLoan(false)
    onClearServerDuplicate?.()
    if (key === 'readjustments') setReadjustmentError(null)
  }

  const properties = (assetsList ?? []).filter((asset) => LOAN_COLLATERAL_TYPES.includes(asset.type))
  // Send the link the select shows: a saved id that is no longer a listed
  // property (it changed type) would otherwise be resent and rejected.
  const securedAssetIsListed = !!securedAssetId && (!assetsList || properties.some((asset) => asset.id === securedAssetId))
  const [formSource, setFormSource] = useState<{
    account: typeof account
    balanceDate: string
    locale: string
  } | null>(null)
  if (!formSource || formSource.account !== account) {
    const date = initialBalanceDate()
    setFormSource({ account, balanceDate: date, locale })
    setName(account?.name ?? '')
    setDisplayName(account?.display_name ?? '')
    setType(account?.type ?? 'checking')
    setBalance(amountText(account?.balance ?? 0, locale))
    setCurrency(account?.currency ?? userCurrency)
    setBalanceDate(date)
    setBalanceDatePicked(false)
    setCreditLimit(amountText(account?.credit_limit, locale))
    setStatementCloseDay(account?.statement_close_day?.toString() ?? '')
    setPaymentDueDay(account?.payment_due_day?.toString() ?? '')
    setSecuredAssetId(account?.secured_asset_id ?? '')
    setLoanTerms(loanTermsFrom(account, account?.currency ?? userCurrency, locale))
    setReadjustmentError(null)
    setStaleDrafts({})
    setTermsOpen(account?.loan_original_amount != null)
    setGeneratePastPayments(false)
    setPastPaymentsAccountMode('__none__')
    setPastPaymentsAccountName('')
    setPastPaymentsCategoryId('')
    setPastPaymentsCategoryPicked(false)
    setPastPaymentsFees('')
    setResolutionOverrides({})
    setHasResolutionChoices(false)
    setConfirmDuplicateLoan(false)
    setRegeneratePastPayments(false)
  } else if (formSource.locale !== locale) {
    // The number format can land after the dialog opened: write every amount
    // again in it, keeping the number it meant, or "5.25" written under the
    // fallback would no longer read under a comma locale.
    const before = formSource.locale
    setFormSource({ ...formSource, locale })
    const stale: Record<string, string> = {}
    const rewrite = (field: string, text: string, places = 2) => {
      if (isStale(field, text)) {
        stale[field] = text
        return text
      }
      const draft = relocaleDraft(text, before, locale, places)
      if (draft.stale) stale[field] = draft.text
      return draft.text
    }
    setBalance(rewrite('balance', balance))
    setCreditLimit(rewrite('creditLimit', creditLimit))
    setPastPaymentsFees(rewrite('pastPaymentsFees', pastPaymentsFees))
    setLoanTerms({
      ...loanTerms,
      amount: rewrite('loanAmount', loanTerms.amount),
      rate: rewrite('loanRate', loanTerms.rate, LOAN_RATE_BOUNDS.places),
      readjustments: loanTerms.readjustments.map((row, index) => ({
        ...row,
        percent: rewrite(`readjustment:${index}`, row.percent, READJUSTMENT_PLACES),
      })),
    })
    setStaleDrafts(stale)
  }
  // A card or loan balance is what is owed, never below zero.
  const balanceMin = type === 'credit_card' || type === 'loan' ? 0 : undefined
  // A changed balance defaults to today in the workspace, once its timezone is known.
  const typedBalance = parseAmountInput(balance, locale)
  const autoBalanceDate = !!account && !balanceDatePicked && !!timeZone
    && typedBalance != null && typedBalance !== Number(account.balance)
  const effectiveBalanceDate = autoBalanceDate ? todayInTimezone(timeZone) : balanceDate
  const today = timeZone ? todayInTimezone(timeZone) : localDateString()
  const isPastBalanceDate = Boolean(effectiveBalanceDate && effectiveBalanceDate < today)
  const loanTermsNumber = Number(loanTerms.term)
  const loanTermsComplete =
    type === 'loan'
    && !isStale('loanAmount', loanTerms.amount)
    && (parseAmountInput(loanTerms.amount, locale) ?? 0) > 0
    && !isStale('loanRate', loanTerms.rate)
    && readAmount(loanTerms.rate, locale, LOAN_RATE_BOUNDS) !== null
    && Number.isInteger(loanTermsNumber)
    && loanTermsNumber >= 1
    && loanTermsNumber <= 600
    && Boolean(loanTerms.firstPayment)
  const showPastPaymentsToggle = !account && type === 'loan' && isPastBalanceDate && (typedBalance ?? 0) > 0
  const canGeneratePastPayments = showPastPaymentsToggle && loanTermsComplete
  const pastPaymentOptionsEnabled = open && canGeneratePastPayments && generatePastPayments

  const { data: existingAccounts } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accounts.list(),
    enabled: open && (type === 'loan' || pastPaymentOptionsEnabled),
  })
  const { data: categoryList } = useQuery({
    queryKey: ['categories'],
    queryFn: () => categoriesApi.list(),
    enabled: pastPaymentOptionsEnabled,
  })
  const { data: groupList } = useQuery({
    queryKey: ['categoryGroups'],
    queryFn: () => categoryGroupsApi.list(),
    enabled: pastPaymentOptionsEnabled,
  })

  // A new account starts on a free preference or the instance default, and the
  // select only lists the supported codes: without this the list showed one
  // currency while the form sent another, refused with no way to see why
  // (issue #296). An account being edited keeps its own currency even when it
  // is no longer supported.
  const supportedCodes = supportedCurrencies?.map((c) => c.code)
  const effectiveCurrency =
    !account && supportedCodes?.length && !supportedCodes.includes(currency)
      ? supportedCodes.includes(userCurrency)
        ? userCurrency
        : supportedCodes[0]
      : currency

  const payingAccounts = (existingAccounts ?? []).filter(
    (acc) =>
      !acc.is_closed
      && !acc.connection_id
      && acc.type !== 'loan'
      && acc.type !== 'credit_card'
      && acc.currency.toUpperCase() === effectiveCurrency.toUpperCase(),
  )
  const createPastPaymentsAccount = pastPaymentsAccountMode === '__create__'
  const selectedPayingAccount =
    !createPastPaymentsAccount && pastPaymentsAccountMode !== '__none__'
      ? (payingAccounts.find((acc) => acc.id === pastPaymentsAccountMode) ?? null)
      : null
  const selectedPayingAccountValid = selectedPayingAccount !== null
  const recordsPastPaymentExpenses = createPastPaymentsAccount || selectedPayingAccountValid
  const pastPaymentsFeesInvalid =
    isStale('pastPaymentsFees', pastPaymentsFees)
    || unreadableAmount(pastPaymentsFees, locale, { min: 0 })
  const parsedPastPaymentsFees =
    !pastPaymentsFeesInvalid && pastPaymentsFees.trim() !== ''
      ? parseAmountInput(pastPaymentsFees, locale)
      : null
  const pastPaymentsPreviewInput = (() => {
    if (!open || !canGeneratePastPayments || !generatePastPayments || typedBalance == null || typedBalance <= 0) {
      return null
    }
    if (readjustmentProblem(loanTerms, locale, staleReadjustment)) return null
    const payload = loanTermsPayload(loanTerms, locale)
    if (
      payload.loan_original_amount == null
      || payload.loan_interest_rate == null
      || payload.loan_rate_period == null
      || payload.loan_term_months == null
      || !payload.loan_first_payment_date
      || payload.loan_amortization == null
    ) {
      return null
    }
    return {
      balance: typedBalance,
      balance_date: effectiveBalanceDate,
      currency: effectiveCurrency,
      loan_original_amount: payload.loan_original_amount,
      loan_interest_rate: payload.loan_interest_rate,
      loan_rate_period: payload.loan_rate_period,
      loan_term_months: payload.loan_term_months,
      loan_first_payment_date: payload.loan_first_payment_date,
      loan_amortization: payload.loan_amortization,
      loan_readjustments: payload.loan_readjustments ?? null,
      past_payments_account_id: selectedPayingAccountValid ? pastPaymentsAccountMode : null,
      create_past_payments_account: createPastPaymentsAccount,
      ...(recordsPastPaymentExpenses && parsedPastPaymentsFees != null && parsedPastPaymentsFees > 0 && {
        past_payments_fees: parsedPastPaymentsFees,
      }),
    }
  })()
  const {
    data: pastPaymentsPreview,
    isError: pastPaymentsPreviewError,
    isFetching: pastPaymentsPreviewFetching,
    refetch: refetchPastPaymentsPreview,
  } = useQuery({
    queryKey: ['loan-past-payments-preview', pastPaymentsPreviewInput],
    queryFn: () => accounts.previewLoanPastPayments(pastPaymentsPreviewInput!),
    enabled: pastPaymentsPreviewInput !== null,
  })
  const duplicateLoanName = (() => {
    if (type !== 'loan') return null
    if (serverDuplicateLoanName !== null) return serverDuplicateLoanName
    if (!loanTermsComplete) return null
    if (readjustmentProblem(loanTerms, locale, staleReadjustment)) return null
    const payload = loanTermsPayload(loanTerms, locale)
    if (
      payload.loan_original_amount == null
      || payload.loan_interest_rate == null
      || payload.loan_rate_period == null
      || payload.loan_term_months == null
      || !payload.loan_first_payment_date
      || payload.loan_amortization == null
    ) {
      return null
    }
    // When editing an existing loan, only flag a duplicate if this edit newly
    // introduces matching terms (or retypes a non-loan into a loan) so renaming
    // or updating the balance of an already-confirmed duplicate loan works cleanly.
    if (account) {
      if (account.is_closed) return null
      if (account.type === 'loan' && loanTermsMatch(account, payload)) return null
    }
    const matchedLoan = (existingAccounts ?? []).find(
      (acc) =>
        acc.id !== account?.id
        && !acc.is_closed
        && acc.type === 'loan'
        && acc.currency.toUpperCase() === effectiveCurrency.toUpperCase()
        && loanTermsMatch(acc, payload),
    )
    if (matchedLoan) return getAccountName(matchedLoan)
    if (!account && pastPaymentsPreview?.duplicate_loan_detected) {
      return pastPaymentsPreview.duplicate_loan_name ?? ''
    }
    return null
  })()
  const isDuplicateLoan = duplicateLoanName !== null
  const hasPayerGeneratedOnEdit =
    Boolean(account?.can_undo_generated_past_payments)
    && (account?.generated_past_payments_count ?? 0) > 0
  const hasStandaloneGeneratedOnEdit =
    !hasPayerGeneratedOnEdit
    && Boolean(account?.can_regenerate_past_payments)
    && (account?.generated_standalone_payments_count ?? 0) > 0
  const hasLinkedOnlyGeneratedOnEdit =
    !hasPayerGeneratedOnEdit
    && !hasStandaloneGeneratedOnEdit
    && Boolean(account?.can_regenerate_past_payments)
  const canRegeneratePastPaymentsOnEdit = (() => {
    if (
      !account
      || account.connection_id
      || account.is_closed
      || account.type !== 'loan'
      || type !== 'loan'
      || (!hasPayerGeneratedOnEdit && !hasStandaloneGeneratedOnEdit && !hasLinkedOnlyGeneratedOnEdit)
    ) {
      return false
    }
    const balanceChanged = typedBalance != null && typedBalance !== Number(account.balance)
    const dateChanged = effectiveBalanceDate !== formSource?.balanceDate
    const payload = loanTermsPayload(loanTerms, locale)
    return balanceChanged || dateChanged || !loanTermsMatch(account, payload)
  })()
  const editPastPaymentsPreviewInput = (() => {
    if (
      !open
      || !account
      || !canRegeneratePastPaymentsOnEdit
      || !regeneratePastPayments
      || typedBalance == null
      || typedBalance <= 0
    ) {
      return null
    }
    if (readjustmentProblem(loanTerms, locale, staleReadjustment)) return null
    const payload = loanTermsPayload(loanTerms, locale)
    if (
      payload.loan_original_amount == null
      || payload.loan_interest_rate == null
      || payload.loan_rate_period == null
      || payload.loan_term_months == null
      || !payload.loan_first_payment_date
      || payload.loan_amortization == null
    ) {
      return null
    }
    return {
      account_id: account.id,
      balance: typedBalance,
      balance_date: effectiveBalanceDate,
      currency: effectiveCurrency,
      loan_original_amount: payload.loan_original_amount,
      loan_interest_rate: payload.loan_interest_rate,
      loan_rate_period: payload.loan_rate_period,
      loan_term_months: payload.loan_term_months,
      loan_first_payment_date: payload.loan_first_payment_date,
      loan_amortization: payload.loan_amortization,
      loan_readjustments: payload.loan_readjustments ?? null,
      ...(parsedPastPaymentsFees != null && {
        past_payments_fees: parsedPastPaymentsFees,
      }),
    }
  })()
  const {
    data: editPastPaymentsPreview,
    isError: editPastPaymentsPreviewError,
    isFetching: editPastPaymentsPreviewFetching,
    refetch: refetchEditPastPaymentsPreview,
  } = useQuery({
    queryKey: ['loan-past-payments-edit-preview', editPastPaymentsPreviewInput],
    queryFn: () => accounts.previewLoanPastPayments(editPastPaymentsPreviewInput!),
    enabled: editPastPaymentsPreviewInput !== null,
  })
  const buildPastPaymentsResolutions = (
    preview: LoanPastPaymentsPreview | undefined,
  ): LoanPastPaymentResolution[] | undefined => {
    if (!preview?.matched_payments.length) return undefined
    return preview.matched_payments.map(
      (match) => effectiveResolutionForMatch(match, resolutionOverrides),
    )
  }
  const handleChangePastPaymentResolution = (resolution: LoanPastPaymentResolution) => {
    setHasResolutionChoices(true)
    setResolutionOverrides((prev) => ({
      ...prev,
      [resolution.number]: resolution,
    }))
  }
  const handleLinkAllSuggested = () => {
    setHasResolutionChoices(false)
    setResolutionOverrides({})
  }
  const handleGenerateAllPastPayments = (rows: LoanPastPaymentsMatchedPayment[]) => {
    setHasResolutionChoices(true)
    setResolutionOverrides(
      Object.fromEntries(
        rows.map((row) => [
          row.number,
          { number: row.number, action: 'generate' as const },
        ]),
      ),
    )
  }
  const waitingForPastPaymentsPreview =
    hasResolutionChoices
    && (
      (pastPaymentsPreviewInput !== null && (pastPaymentsPreviewFetching || pastPaymentsPreviewError || !pastPaymentsPreview))
      || (editPastPaymentsPreviewInput !== null && (editPastPaymentsPreviewFetching || editPastPaymentsPreviewError || !editPastPaymentsPreview))
    )
  const expenseCategories = (categoryList ?? []).filter((cat) => !cat.is_ignored)
  const defaultHousingCategory =
    expenseCategories
      .filter(
        (cat) =>
          !cat.is_hidden
          && !cat.is_income
          && !cat.treat_as_transfer
          && HOUSING_CATEGORY_NAMES.has(cat.name.normalize('NFKC').trim().toLowerCase()),
      )
      .sort((a, b) => Number(b.is_system) - Number(a.is_system))[0]
    ?? null
  const effectivePastPaymentsCategoryId = pastPaymentsCategoryPicked
    ? pastPaymentsCategoryId
    : (defaultHousingCategory?.id ?? '')
  // Always send the displayed selection explicitly (including null when empty)
  // so the backend never silently assigns a renamed default category that was
  // not shown in the picker.
  const pastPaymentsCategoryPayload = {
    past_payments_category_id: effectivePastPaymentsCategoryId || null,
  }

  return (
    <Dialog open={open} onOpenChange={onClose}>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>
            {account ? t('accounts.editAccount') : t('accounts.addManual')}
          </DialogTitle>
        </DialogHeader>
        <form
          key={account?.id ?? 'new'}
          onSubmit={(e) => {
            e.preventDefault()
            const isConnected = !!account?.connection_id
            if (!localeSettled || waitingForPastPaymentsPreview) return
            // Each field already says when its text doesn't read as an amount.
            const showingPastPaymentsFees =
              (canGeneratePastPayments && generatePastPayments && recordsPastPaymentExpenses)
              || (canRegeneratePastPaymentsOnEdit && regeneratePastPayments && (hasPayerGeneratedOnEdit || hasLinkedOnlyGeneratedOnEdit))
            if (
              (!isConnected && (isStale('balance', balance) || unreadableAmount(balance, locale, { min: balanceMin })))
              || (type === 'credit_card' && (isStale('creditLimit', creditLimit) || unreadableAmount(creditLimit, locale, { min: 0 })))
              || (type === 'loan' && (isStale('loanAmount', loanTerms.amount) || unreadableAmount(loanTerms.amount, locale, { min: 0.01 })))
              || (type === 'loan' && (isStale('loanRate', loanTerms.rate) || unreadableAmount(loanTerms.rate, locale, LOAN_RATE_BOUNDS)))
              || (showingPastPaymentsFees && pastPaymentsFeesInvalid)
            ) {
              if (type === 'loan' && !(showingPastPaymentsFees && pastPaymentsFeesInvalid)) setTermsOpen(true)
              return
            }
            const readjustmentCheck = type === 'loan' ? readjustmentProblem(loanTerms, locale, staleReadjustment) : null
            if (readjustmentCheck) {
              setTermsOpen(true)
              setReadjustmentError(readjustmentCheck)
              return
            }
            if (isDuplicateLoan && !confirmDuplicateLoan) {
              return
            }
            const isCC = type === 'credit_card'
            const parseDay = (v: string) => {
              const n = parseInt(v, 10)
              return Number.isFinite(n) && n >= 1 && n <= 31 ? n : null
            }
            // Editing: only move the opening balance when the date was changed.
            const dateChanged = !account || effectiveBalanceDate !== formSource?.balanceDate
            onSave({
              ...(!isConnected && {
                name,
                // Left empty: a new account opens at zero, an edit keeps its balance.
                balance: typedBalance ?? undefined,
                ...(dateChanged && { balance_date: effectiveBalanceDate }),
                currency: effectiveCurrency,
              }),
              type,
              ...(type === 'loan' && {
                secured_asset_id: securedAssetIsListed ? securedAssetId : null,
                ...loanTermsPayload(loanTerms, locale),
                ...(isDuplicateLoan && confirmDuplicateLoan && {
                  confirm_duplicate_loan: true,
                }),
                ...(canRegeneratePastPaymentsOnEdit && regeneratePastPayments && (() => {
                  const editResolutions = buildPastPaymentsResolutions(editPastPaymentsPreview)
                  return {
                    regenerate_past_payments: true,
                    ...((hasPayerGeneratedOnEdit || hasLinkedOnlyGeneratedOnEdit) && parsedPastPaymentsFees != null && {
                      past_payments_fees: parsedPastPaymentsFees,
                    }),
                    ...(editResolutions && { past_payments_resolutions: editResolutions }),
                  }
                })()),
                ...(canGeneratePastPayments && generatePastPayments && {
                  generate_past_payments: true,
                  ...(createPastPaymentsAccount && {
                    create_past_payments_account: true,
                    ...(pastPaymentsAccountName.trim() && {
                      past_payments_account_name: pastPaymentsAccountName.trim(),
                    }),
                    ...pastPaymentsCategoryPayload,
                    ...(parsedPastPaymentsFees != null && parsedPastPaymentsFees > 0 && {
                      past_payments_fees: parsedPastPaymentsFees,
                    }),
                  }),
                  ...(selectedPayingAccountValid && (() => {
                    const createResolutions = buildPastPaymentsResolutions(pastPaymentsPreview)
                    return {
                      past_payments_account_id: pastPaymentsAccountMode,
                      ...pastPaymentsCategoryPayload,
                      ...(parsedPastPaymentsFees != null && parsedPastPaymentsFees > 0 && {
                        past_payments_fees: parsedPastPaymentsFees,
                      }),
                      skip_existing_past_payments: true,
                      ...(createResolutions && { past_payments_resolutions: createResolutions }),
                    }
                  })()),
                }),
              }),
              display_name: displayName.trim() || null,
              ...(isCC && {
                credit_limit: parseAmountInput(creditLimit, locale),
                statement_close_day: parseDay(statementCloseDay),
                payment_due_day: parseDay(paymentDueDay),
              }),
            })
          }}
          className="min-w-0 space-y-4"
        >
          <div className="space-y-2">
            <Label htmlFor={`${formId}-name`}>{t('accounts.accountName')}</Label>
            <Input id={`${formId}-name`} value={name} onChange={(e) => setName(e.target.value)} required disabled={!!account?.connection_id} />
          </div>
          {account?.connection_id && (
            <div className="space-y-2">
              <Label htmlFor={`${formId}-display-name`}>{t('accounts.displayName')}</Label>
              <Input
                id={`${formId}-display-name`}
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder={name}
              />
              <p className="text-xs text-muted-foreground">{t('accounts.displayNameHint')}</p>
            </div>
          )}
          {account?.connection_id && (
            <div className="space-y-2">
              <Label htmlFor={`${formId}-type`}>{t('accounts.accountType')}</Label>
              <select
                id={`${formId}-type`}
                className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
                value={type}
                onChange={(e) => {
                  setType(e.target.value)
                  setConfirmDuplicateLoan(false)
                  onClearServerDuplicate?.()
                }}
              >
                {ACCOUNT_TYPE_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>{t(o.labelKey)}</option>
                ))}
              </select>
              <p className="text-xs text-muted-foreground">{t('accounts.typeOverrideHint')}</p>
            </div>
          )}
          {!account?.connection_id && (
            <>
              <div className="grid gap-4 min-[370px]:grid-cols-2">
                <div className="space-y-2">
                  <Label htmlFor={`${formId}-type`}>{t('accounts.accountType')}</Label>
                  <select
                    id={`${formId}-type`}
                    className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
                    value={type}
                    onChange={(e) => {
                      setType(e.target.value)
                      setConfirmDuplicateLoan(false)
                      onClearServerDuplicate?.()
                    }}
                  >
                    {ACCOUNT_TYPE_OPTIONS.map((o) => (
                      <option key={o.value} value={o.value}>{t(o.labelKey)}</option>
                    ))}
                  </select>
                  {account && type !== account.type && (type === 'loan' || account.type === 'loan') && (
                    <p className="text-xs text-muted-foreground">{t('accounts.loanRetypeHint')}</p>
                  )}
                </div>
                <div className="space-y-2">
                  <Label htmlFor={`${formId}-currency`}>{t('accounts.currency')}</Label>
                  <select
                    id={`${formId}-currency`}
                    className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
                    value={effectiveCurrency}
                    onChange={(e) => {
                      setCurrency(e.target.value)
                      setResolutionOverrides({})
                      setConfirmDuplicateLoan(false)
                      onClearServerDuplicate?.()
                    }}
                  >
                    {(supportedCurrencies ?? [{ code: userCurrency, symbol: userCurrency, name: userCurrency, flag: '' }]).map((c) => (
                      <option key={c.code} value={c.code}>{c.flag} {c.name}</option>
                    ))}
                  </select>
                </div>
              </div>
              <div className="grid gap-4 min-[370px]:grid-cols-2">
                <div className="space-y-2">
                  <AmountField
                    label={type === 'credit_card'
                      ? t('accounts.balanceCreditCard')
                      : type === 'loan'
                        ? t('accounts.balanceLoan')
                        : t('accounts.balance')}
                    value={balance}
                    stale={isStale('balance', balance)}
                    onChange={(value) => {
                      setBalance(value)
                      setResolutionOverrides({})
                    }}
                    locale={locale}
                    bounds={{ min: balanceMin }}
                    disabled={!localeSettled}
                  />
                </div>
                <div className="space-y-2">
                  <Label id={`${formId}-balance-date-label`} htmlFor={`${formId}-balance-date`}>{t('accounts.balanceDate')}</Label>
                  <DatePickerInput
                    id={`${formId}-balance-date`}
                    labelledBy={`${formId}-balance-date-label`}
                    value={effectiveBalanceDate}
                    onChange={(date) => {
                      setBalanceDate(date)
                      setBalanceDatePicked(true)
                      setResolutionOverrides({})
                    }}
                    className="w-full justify-start"
                  />
                </div>
              </div>
              {type === 'credit_card' && (
                <p className="text-xs text-muted-foreground -mt-2">
                  {t('accounts.balanceCreditCardHint')}
                </p>
              )}
              {type === 'loan' && (
                <p className="text-xs text-muted-foreground -mt-2">
                  {t('accounts.balanceLoanHint')}
                </p>
              )}
              {showPastPaymentsToggle && (
                <div className="space-y-3 rounded-lg border border-border p-3">
                  <div className="flex items-start justify-between gap-3">
                    <div className="space-y-1">
                      <Label
                        id={`${formId}-generate-past-payments-label`}
                        htmlFor={`${formId}-generate-past-payments`}
                        className={loanTermsComplete ? 'cursor-pointer' : 'cursor-not-allowed opacity-70'}
                      >
                        {t('accounts.loanGeneratePastPayments')}
                      </Label>
                      <p className="text-xs text-muted-foreground">
                        {loanTermsComplete
                          ? t('accounts.loanGeneratePastPaymentsHint')
                          : t('accounts.loanGeneratePastPaymentsNeedsTerms')}
                      </p>
                    </div>
                    <Switch
                      id={`${formId}-generate-past-payments`}
                      aria-labelledby={`${formId}-generate-past-payments-label`}
                      checked={loanTermsComplete && generatePastPayments}
                      onCheckedChange={(checked) => {
                        setGeneratePastPayments(checked)
                        if (!checked) {
                          setHasResolutionChoices(false)
                          setResolutionOverrides({})
                        }
                      }}
                      disabled={!loanTermsComplete || !localeSettled}
                    />
                  </div>
                  {loanTermsComplete && generatePastPayments && (
                    <div className="space-y-3 border-t border-border pt-3">
                      <div className="space-y-1.5">
                        <Label htmlFor={`${formId}-past-payments-account`}>
                          {t('accounts.loanPastPaymentsAccount')}
                        </Label>
                        <Select
                          value={
                            createPastPaymentsAccount
                              ? '__create__'
                              : selectedPayingAccountValid
                                ? pastPaymentsAccountMode
                                : '__none__'
                          }
                          onValueChange={(value) => {
                            setPastPaymentsAccountMode(value)
                            setHasResolutionChoices(false)
                            setResolutionOverrides({})
                          }}
                        >
                          <SelectTrigger
                            id={`${formId}-past-payments-account`}
                            className="w-full min-w-0 overflow-hidden [&_[data-slot=select-value]]:truncate"
                          >
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="__none__">{t('accounts.loanPastPaymentsAccountNone')}</SelectItem>
                            <SelectItem value="__create__">{t('accounts.loanPastPaymentsAccountCreate')}</SelectItem>
                            {payingAccounts.map((acc) => (
                              <SelectItem key={acc.id} value={acc.id}>
                                {getAccountName(acc)}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                        <p className="text-xs text-muted-foreground">
                          {createPastPaymentsAccount
                            ? t('accounts.loanPastPaymentsCreateHint')
                            : selectedPayingAccountValid
                              ? t('accounts.loanPastPaymentsAccountHint')
                              : t('accounts.loanPastPaymentsNoneHint')}
                        </p>
                      </div>
                      {createPastPaymentsAccount && (
                        <div className="space-y-1.5">
                          <Label htmlFor={`${formId}-past-payments-account-name`}>
                            {t('accounts.loanPastPaymentsAccountName')}
                          </Label>
                          <Input
                            id={`${formId}-past-payments-account-name`}
                            value={pastPaymentsAccountName}
                            onChange={(e) => setPastPaymentsAccountName(e.target.value)}
                            placeholder={`${name.trim() || t('accounts.typeLoan')} — ${t('accounts.payments')}`}
                            maxLength={255}
                          />
                        </div>
                      )}
                      {recordsPastPaymentExpenses && (
                        <>
                          <div className="space-y-1.5">
                            <Label
                              id={`${formId}-past-payments-category-label`}
                              htmlFor={`${formId}-past-payments-category`}
                            >
                              {t('accounts.loanPastPaymentsCategory')}
                            </Label>
                            <CategorySelect
                              id={`${formId}-past-payments-category`}
                              labelledBy={`${formId}-past-payments-category-label`}
                              value={effectivePastPaymentsCategoryId}
                              onChange={(value) => {
                                setPastPaymentsCategoryId(value)
                                setPastPaymentsCategoryPicked(true)
                              }}
                              categories={expenseCategories}
                              groups={groupList ?? []}
                              allowNone
                              creatable
                            />
                          </div>
                          <div className="space-y-1.5">
                            <AmountField
                              label={t('accounts.loanPastPaymentsFees')}
                              value={pastPaymentsFees}
                              stale={isStale('pastPaymentsFees', pastPaymentsFees)}
                              onChange={(value) => {
                                setPastPaymentsFees(value)
                                setResolutionOverrides({})
                              }}
                              locale={locale}
                              bounds={{ min: 0 }}
                              placeholder={formatAmountInput(0, locale)}
                              disabled={!localeSettled}
                            />
                            <p className="text-xs text-muted-foreground">
                              {t('accounts.loanPastPaymentsFeesHint')}
                            </p>
                          </div>
                        </>
                      )}
                      <PastPaymentsReviewPanel
                        preview={pastPaymentsPreview}
                        isError={pastPaymentsPreviewError}
                        isFetching={pastPaymentsPreviewFetching}
                        onRetry={() => void refetchPastPaymentsPreview()}
                        currency={effectiveCurrency}
                        locale={locale}
                        dateLocale={dateLocale}
                        overrides={resolutionOverrides}
                        onChangeResolution={handleChangePastPaymentResolution}
                        onLinkAllSuggested={handleLinkAllSuggested}
                        onGenerateAll={handleGenerateAllPastPayments}
                      />
                    </div>
                  )}
                </div>
              )}
            </>
          )}
          {type === 'loan' && (
            <div className="space-y-2">
              <Label htmlFor={`${formId}-secured-asset`}>{t('accounts.securedProperty')}</Label>
              <select
                id={`${formId}-secured-asset`}
                className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
                value={securedAssetId}
                onChange={(e) => setSecuredAssetId(e.target.value)}
              >
                <option value="">{t('accounts.noSecuredProperty')}</option>
                {properties.map((asset) => (
                  <option key={asset.id} value={asset.id}>{asset.name}</option>
                ))}
              </select>
              <details
                className="rounded-lg border border-border p-3 mt-2"
                open={termsOpen}
                onToggle={(e) => setTermsOpen(e.currentTarget.open)}
              >
                <summary className="cursor-pointer text-sm font-medium">{t('accounts.loanTerms')}</summary>
                <div className="grid grid-cols-2 gap-3 pt-3">
                  <div className="space-y-1">
                    <Label htmlFor={`${formId}-loan-kind`}>{t('accounts.loanKind')}</Label>
                    <select id={`${formId}-loan-kind`} className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary" value={loanTerms.kind} onChange={(e) => setLoanTerm('kind', e.target.value)}>
                      <option value="">{t('accounts.loanKindNone')}</option>
                      {LOAN_KINDS.map((kind) => (
                        <option key={kind} value={kind}>{t(`accounts.loanKinds.${kind}`)}</option>
                      ))}
                    </select>
                  </div>
                  <div className="space-y-1">
                    <AmountField
                      label={t('accounts.loanOriginalAmount')}
                      value={loanTerms.amount}
                      stale={isStale('loanAmount', loanTerms.amount)}
                      onChange={(value) => setLoanTerm('amount', value)}
                      locale={locale}
                      bounds={{ min: 0.01 }}
                      disabled={!localeSettled}
                    />
                  </div>
                  <div className="space-y-1">
                    <AmountField
                      label={t('accounts.loanInterestRate')}
                      value={loanTerms.rate}
                      stale={isStale('loanRate', loanTerms.rate)}
                      onChange={(value) => setLoanTerm('rate', value)}
                      locale={locale}
                      bounds={LOAN_RATE_BOUNDS}
                      disabled={!localeSettled}
                    />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor={`${formId}-loan-period`}>{t('accounts.loanRatePeriod')}</Label>
                    <select id={`${formId}-loan-period`} className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary" value={loanTerms.period} onChange={(e) => setLoanTerm('period', e.target.value as LoanRatePeriod)}>
                      <option value="monthly">{t('accounts.loanRatePeriods.monthly')}</option>
                      <option value="yearly_effective">{t('accounts.loanRatePeriods.yearly_effective')}</option>
                      <option value="yearly_nominal">{t('accounts.loanRatePeriods.yearly_nominal')}</option>
                    </select>
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor={`${formId}-loan-term`}>{t('accounts.loanTermMonths')}</Label>
                    <Input id={`${formId}-loan-term`} type="number" step="1" min="1" max="600" value={loanTerms.term} onChange={(e) => setLoanTerm('term', e.target.value)} />
                  </div>
                  <div className="space-y-1">
                    <Label id={`${formId}-loan-first-payment-label`} htmlFor={`${formId}-loan-first-payment`}>{t('accounts.loanFirstPayment')}</Label>
                    <DatePickerInput id={`${formId}-loan-first-payment`} labelledBy={`${formId}-loan-first-payment-label`} value={loanTerms.firstPayment} onChange={(value) => setLoanTerm('firstPayment', value)} className="w-full justify-start" />
                  </div>
                  <div className="space-y-1 col-span-2">
                    <Label htmlFor={`${formId}-loan-amortization`}>{t('accounts.loanAmortization')}</Label>
                    <select id={`${formId}-loan-amortization`} className="w-full border border-border rounded-lg px-3 py-2 text-sm bg-card text-foreground focus:outline-none focus:ring-2 focus:ring-primary" value={loanTerms.amortization} onChange={(e) => setLoanTerm('amortization', e.target.value as LoanAmortization)}>
                      <option value="price">{t('accounts.loanAmortizations.price')}</option>
                      <option value="sac">{t('accounts.loanAmortizations.sac')}</option>
                    </select>
                  </div>
                  <div className="space-y-2 col-span-2">
                    <Label>{t('accounts.loanReadjustments')}</Label>
                    <p className="text-xs text-muted-foreground">{t('accounts.loanReadjustmentsHint')}</p>
                    {loanTerms.readjustments.map((row, index) => (
                      <div key={index} className="flex items-center gap-2">
                        <DatePickerInput
                          value={row.date}
                          onChange={(value) =>
                            setLoanTerm(
                              'readjustments',
                              loanTerms.readjustments.map((other, i) => (i === index ? { ...other, date: value } : other)),
                            )
                          }
                          className="flex-1 justify-start"
                        />
                        <Input
                          type="text"
                          inputMode="decimal"
                          disabled={!localeSettled}
                          className="w-28"
                          aria-label={t('accounts.loanReadjustmentPercent')}
                          aria-invalid={readjustmentError?.rows.includes(index) || undefined}
                          placeholder="%"
                          value={row.percent}
                          onChange={(e) =>
                            setLoanTerm(
                              'readjustments',
                              loanTerms.readjustments.map((other, i) =>
                                i === index ? { ...other, percent: e.target.value } : other,
                              ),
                            )
                          }
                        />
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-sm"
                          aria-label={t('accounts.loanReadjustmentRemove')}
                          // Locked with the rest of the loan terms until the format lands.
                          disabled={!localeSettled}
                          onClick={() =>
                            setLoanTerm(
                              'readjustments',
                              loanTerms.readjustments.filter((_, i) => i !== index),
                            )
                          }
                        >
                          <X className="size-4" />
                        </Button>
                      </div>
                    ))}
                    {readjustmentError && (
                      <p role="alert" className="text-xs text-destructive">
                        {t(readjustmentError.message, { example: formatAmountInput(1234.56, locale) })}
                      </p>
                    )}
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() =>
                        setLoanTerm('readjustments', [...loanTerms.readjustments, { date: '', percent: '' }])
                      }
                    >
                      {t('accounts.loanReadjustmentAdd')}
                    </Button>
                  </div>
                </div>
              </details>
            </div>
          )}
          {type === 'credit_card' && (
            <div className="space-y-4 rounded-lg border border-border bg-muted/30 p-4">
              <div className="space-y-2">
                <AmountField
                  label={t('accounts.creditLimit')}
                  value={creditLimit}
                  stale={isStale('creditLimit', creditLimit)}
                  onChange={setCreditLimit}
                  locale={locale}
                  bounds={{ min: 0 }}
                  disabled={!localeSettled}
                  placeholder={formatAmountInput(0, locale, 2, 2)}
                />
              </div>
              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label htmlFor={`${formId}-statement-close-day`}>{t('accounts.statementCloseDay')}</Label>
                  <Input
                    id={`${formId}-statement-close-day`}
                    type="number"
                    min="1"
                    max="31"
                    value={statementCloseDay}
                    onChange={(e) => setStatementCloseDay(e.target.value)}
                    placeholder={t('accounts.dayOfMonthHint')}
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor={`${formId}-payment-due-day`}>{t('accounts.paymentDueDay')}</Label>
                  <Input
                    id={`${formId}-payment-due-day`}
                    type="number"
                    min="1"
                    max="31"
                    value={paymentDueDay}
                    onChange={(e) => setPaymentDueDay(e.target.value)}
                    placeholder={t('accounts.dayOfMonthHint')}
                  />
                </div>
              </div>
            </div>
          )}
          {canRegeneratePastPaymentsOnEdit && (
            <div
              data-testid="regenerate-past-payments-prompt"
              className="rounded-lg border border-border bg-muted/40 p-3 text-xs text-foreground space-y-2"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="space-y-1">
                  <p className="font-medium">
                    {t('accounts.regeneratePastPaymentsPromptTitle')}
                  </p>
                  <Label
                    id={`${formId}-regenerate-past-payments-label`}
                    htmlFor={`${formId}-regenerate-past-payments`}
                    className="cursor-pointer font-normal text-xs leading-snug"
                  >
                    {hasPayerGeneratedOnEdit
                      ? t('accounts.regeneratePastPaymentsLabel', {
                        count: account?.generated_past_payments_count ?? 0,
                      })
                      : hasStandaloneGeneratedOnEdit
                        ? t('accounts.regeneratePastPaymentsPrincipalLabel', {
                          count: account?.generated_standalone_payments_count ?? 0,
                        })
                        : t('accounts.regeneratePastPaymentsPromptTitle')}
                  </Label>
                  <p className="text-muted-foreground">
                    {t('accounts.regeneratePastPaymentsHint')}
                  </p>
                </div>
                <Switch
                  id={`${formId}-regenerate-past-payments`}
                  aria-labelledby={`${formId}-regenerate-past-payments-label`}
                  checked={regeneratePastPayments}
                  onCheckedChange={(checked) => {
                    setRegeneratePastPayments(checked)
                    if (!checked) {
                      setHasResolutionChoices(false)
                      setResolutionOverrides({})
                    }
                  }}
                />
              </div>
              {regeneratePastPayments && (
                <>
                  {(hasPayerGeneratedOnEdit || hasLinkedOnlyGeneratedOnEdit) && (
                    <div className="space-y-1.5 border-t border-border pt-2">
                      <AmountField
                        label={t('accounts.loanPastPaymentsFees')}
                        value={pastPaymentsFees}
                        stale={isStale('pastPaymentsFees', pastPaymentsFees)}
                        onChange={(value) => {
                          setPastPaymentsFees(value)
                          setResolutionOverrides({})
                        }}
                        locale={locale}
                        bounds={{ min: 0 }}
                        placeholder={formatAmountInput(0, locale)}
                        disabled={!localeSettled}
                        className="bg-background"
                      />
                      <p className="text-xs text-muted-foreground">
                        {t('accounts.loanPastPaymentsFeesHint')}
                      </p>
                    </div>
                  )}
                  <PastPaymentsReviewPanel
                    preview={editPastPaymentsPreview}
                    isError={editPastPaymentsPreviewError}
                    isFetching={editPastPaymentsPreviewFetching}
                    onRetry={() => void refetchEditPastPaymentsPreview()}
                    currency={effectiveCurrency}
                    locale={locale}
                    dateLocale={dateLocale}
                    overrides={resolutionOverrides}
                    onChangeResolution={handleChangePastPaymentResolution}
                    onLinkAllSuggested={handleLinkAllSuggested}
                    onGenerateAll={handleGenerateAllPastPayments}
                    testIdPrefix="regenerate-past-payments"
                  />
                </>
              )}
            </div>
          )}
          {isDuplicateLoan && (
            <div
              role="alert"
              data-testid="duplicate-loan-warning"
              className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2.5 text-xs text-amber-900 dark:text-amber-200 space-y-2"
            >
              <p className="font-medium [overflow-wrap:anywhere]">
                {t('accounts.duplicateLoanTermsWarning', { name: duplicateLoanName })}
              </p>
              {!account && canGeneratePastPayments && generatePastPayments && (
                <p>{t('accounts.duplicateLoanTermsPastPaymentsNote')}</p>
              )}
              <label className="flex cursor-pointer items-start gap-2 text-foreground">
                <input
                  type="checkbox"
                  className="mt-0.5 accent-primary"
                  checked={confirmDuplicateLoan}
                  onChange={(e) => setConfirmDuplicateLoan(e.target.checked)}
                />
                <span>{t('accounts.duplicateLoanTermsConfirm')}</span>
              </label>
            </div>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              {t('common.cancel')}
            </Button>
            <Button
              type="submit"
              disabled={
                loading
                || !localeSettled
                || (isDuplicateLoan && !confirmDuplicateLoan)
                || waitingForPastPaymentsPreview
              }
            >
              {loading ? t('common.loading') : t('common.save')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
