import axios from 'axios'
import type { LayoutItem } from '@/lib/library'
import { normalizeBudgetComparisonRows } from '@/lib/budget-settings-utils'
import type { AxiosResponse } from 'axios'
import { markDataChanged } from '@/lib/data-changed'
import type { FinancialMonthRule, FinancialMonthWindow } from '@/lib/financial-month'
import type { NumberFormat, DateFormat } from '@/lib/format'
import type {
  AppNotificationKind,
  CardRecurringResponse,
  AppNotificationList,
  NotificationPreference,
  PluginNotificationKind,
  User,
  AdminUser,
  AdminAccessLogList,
  MyQuotas,
  AdminUserList,
  AdminWorkspace,
  AdminWorkspaceList,
  WorkspaceStatus,
  Passkey,
  PasskeyOptionsResponse,
  AccessToken,
  AccessTokenCreated,
  AppSetting,
  Category,
  CategoryRuleUsage,
  CategoryUsage,
  CategoryGroup,
  BankConnection,
  AccountConnectionLink,
  AccountConnectionLinkAction,
  ConnectionSettings,
  SyncResult,
  Account,
  AccountCard,
  AccountSummary,
  AccountBalanceAdjustment,
  AccountBalanceUpdate,
  AccountRunningBalancePoint,
  Collection,
  CreditCardBill,
  LoanBalanceAdjustment,
  LoanBalanceUpdate,
  LoanSchedule,
  DescriptionSuggestion,
  Transaction,
  TransactionReimbursements,
  ReimbursementFilter,
  ReimbursementLinkedTransaction,
  Payee,
  PayeeSummary,
  DeductionKind,
  InstallmentInput,
  Invoice,
  InvoiceDirection,
  InvoiceDocumentPayload,
  InvoiceFacets,
  InvoiceSchedule,
  InvoiceScheduleEndReason,
  InvoiceScheduleEndType,
  InvoiceScheduleFrequency,
  InvoiceSchedulePeriod,
  InvoiceScheduleStatus,
  InvoiceScheduleSummary,
  Product,
  ProductFieldSpec,
  ProductKind,
  PriceBilling,
  InvoiceLineInput,
  InvoiceShareLink,
  FiscalCheck,
  FiscalChoices,
  FiscalClientCheck,
  FiscalConfig,
  FiscalDocument,
  FiscalDocumentFacets,
  FiscalDocumentGroup,
  FiscalEnvironment,
  FiscalIssuePayload,
  FiscalIssuer,
  FiscalIssuerSetup,
  FiscalNeed,
  FiscalOption,
  FiscalPreview,
  IssuerProfile,
  IssuerTaxId,
  InvoiceSettings,
  InvoiceSummary,
  RecurringTransaction,
  HolidayCalendarCountry,
  RecurringPriceChange,
  RecurringPriceChangeHistory,
  RecurringMonthSummary,
  ProjectedTransaction,
  TransactionCalendarResponse,
  Budget,
  BudgetVsActual,
  BudgetSuggestionResponse,
  Rule,
  RuleAction,
  RuleConditionNode,
  RuleExportPayload,
  RulePack,
  RulePackRemoval,
  InstalledPlugin,
  LocalPlugins,
  PluginConnection,
  PluginFileValue,
  PluginAction,
  PluginCatalogEntry,
  PluginPlan,
  PluginSource,
  PluginDetail,
  RuleImportResponse,
  RulePreviewResponse,
  ImportLog,
  ImportPreviewTransaction,
  FailedRow,
  PayeeTaxId,
  TaxIdKindOption,
  Workspace,
  WorkspaceKind,
  WorkspaceMember,
  WorkspaceInvitation,
  InvitationPreview,
  WorkspaceRole,
  ArchivedAssetCounts,
  Asset,
  AssetGroup,
  AssetImportPreview,
  AssetImportResult,
  AssetOrderImport,
  AssetPriceRefreshResult,
  AssetTransaction,
  AssetIncome,
  AssetIncomeInput,
  AssetIncomeList,
  AssetIncomeSummary,
  AssetIncomeLinkInput,
  AssetLinkAction,
  AssetSplitSuggestion,
  TransactionAssetLinks,
  AssetValue,
  MarketSymbolMatch,
  MarketSymbolQuote,
  BenchmarkMatch,
  CustomBenchmark,
  CustomWidget,
  CustomBenchmarkInput,
  HoldingTradeImport,
  PerformanceMethod,
  PortfolioPerformance,
  PortfolioPerformancePeriod,
  Attachment,
  Goal,
  GoalSummary,
  DashboardSummary,
  GettingStartedProgress,
  OnboardingAnswers,
  OnboardingDiscovery,
  OnboardingState,
  SpendingByCategory,
  MonthlyTrend,
  MonthSheet,
  BalanceHistory,
  PaginatedTransactions,
  ReportResponse,
  CashFlowTimingChange,
  PluginReportResponse,
  CategoryStatementResponse,
  Group,
  GroupKind,
  GroupMember,
  GroupSettlement,
  GroupBalances,
  GroupSummary,
  TransactionSplitsInput,
  TransactionEditPayload,
  FlagDue,
  FlaggedSummary,
  InstallmentSeriesInput,
  TransactionApplyScope,
  InvoiceAttachment,
  ReconciliationNode,
  ReconciliationPolicyFile,
  ReconciliationRule,
  ReconciliationRuleDraft,
  ReconciliationRulePatch,
  ReconciliationSuggestion,
  ReconciliationHistoryEvent,
  DocumentAiSettings,
  DocumentAiSettingsUpdate,
  DocumentAiStatus,
  DocumentExtraction,
  DocumentKind,
  DocumentReceiptTransaction,
  PortfolioInvestedPoint,
  AccrualRate,
  PriceHistoryFillResult,
  PriceHistoryGaps,
} from '@/types'

const api = axios.create({
  baseURL: '/api',
})
export { api }

// Storage key for the currently-selected workspace ID. Lives in
// localStorage so reloads + new tabs stay on the same workspace until
// the user picks another one.
export const WORKSPACE_STORAGE_KEY = 'workspace_id'

// Add auth token + active workspace header to requests
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token')
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  const workspaceId = localStorage.getItem(WORKSPACE_STORAGE_KEY)
  // A request that names its workspace keeps it (a save queued before a switch).
  if (workspaceId && !config.headers['X-Workspace-Id']) {
    config.headers['X-Workspace-Id'] = workspaceId
  }
  return config
})

// Handle auth errors
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem('token')
      window.location.href = '/login'
    }
    return Promise.reject(error)
  }
)

declare module 'axios' {
  interface AxiosRequestConfig {
    /** Set on POSTs that only read (previews, sign-in, tokens, tests) so
     * they do not tell other tabs that data changed. */
    skipDataChanged?: boolean
  }
}

/** Request config for a POST that changes nothing on the server. */
const readOnly = { skipDataChanged: true } as const

// A successful mutation here changes data that other tabs may be showing.
// The bump fires the `storage` event in those tabs, where
// `useCrossTabRefresh` turns it into a cache invalidation (issue #763).
// Read-only POSTs opt out: a preview query re-run by that invalidation would
// otherwise bump again and make two open tabs refresh each other forever.
api.interceptors.response.use(
  (response: AxiosResponse) => {
    const method = (response.config.method ?? 'get').toLowerCase()
    if (method !== 'get' && !response.config.skipDataChanged) markDataChanged()
    return response
  },
  (error: unknown) => Promise.reject(error)
)

// Workspaces
export const workspaces = {
  list: async (): Promise<Workspace[]> => {
    const { data } = await api.get('/workspaces')
    return data
  },
  current: async (): Promise<Workspace> => {
    const { data } = await api.get('/workspaces/current')
    return data
  },
  create: async (payload: {
    name: string
    kind?: WorkspaceKind
    default_currency?: string
    locale?: string
    tax_jurisdiction?: string | null
    icon?: string
    color?: string
    self_membership?: boolean
  }): Promise<Workspace> => {
    const { data } = await api.post('/workspaces', payload)
    return data
  },
  // `kind` is absent on purpose: it is fixed when the workspace is created.
  update: async (
    id: string,
    payload: Partial<
      Pick<Workspace, 'name' | 'icon' | 'color' | 'default_currency' | 'locale'>
    > & {
      tax_jurisdiction?: string | null
      timezone?: string | null
      financial_month_mode?: Workspace['financial_month_mode']
      financial_month_day?: number | null
      financial_month_shift_to_banking_day?: boolean | null
    },
  ): Promise<Workspace> => {
    const { data } = await api.patch(`/workspaces/${id}`, payload)
    return data
  },
  listMembers: async (id: string): Promise<WorkspaceMember[]> => {
    const { data } = await api.get(`/workspaces/${id}/members`)
    return data
  },
  // Membership takes the invited person's acceptance (ADR 0062): the owner
  // names an address and gets the same answer whether it has an account.
  invite: async (id: string, payload: { email: string; role?: WorkspaceRole }): Promise<WorkspaceInvitation> => {
    const { data } = await api.post(`/workspaces/${id}/invitations`, payload)
    return data
  },
  listInvitations: async (id: string): Promise<WorkspaceInvitation[]> => {
    const { data } = await api.get(`/workspaces/${id}/invitations`)
    return data
  },
  revokeInvitation: async (id: string, invitationId: string): Promise<void> => {
    await api.delete(`/workspaces/${id}/invitations/${invitationId}`)
  },
  changeRole: async (id: string, memberUserId: string, role: WorkspaceRole): Promise<WorkspaceMember> => {
    const { data } = await api.patch(`/workspaces/${id}/members/${memberUserId}`, { role })
    return data
  },
  removeMember: async (id: string, memberUserId: string): Promise<void> => {
    await api.delete(`/workspaces/${id}/members/${memberUserId}`)
  },
  stats: async (id: string): Promise<{ members: number; accounts: number; transactions: number }> => {
    const { data } = await api.get(`/workspaces/${id}/stats`)
    return data
  },
  archive: async (id: string): Promise<Workspace> => {
    const { data } = await api.post(`/workspaces/${id}/archive`)
    return data
  },
}

// The invited person's side: the link's token is the credential.
export const invitations = {
  preview: async (token: string): Promise<InvitationPreview> => {
    const { data } = await api.get(`/invitations/${encodeURIComponent(token)}`)
    return data
  },
  accept: async (token: string): Promise<Workspace> => {
    const { data } = await api.post('/invitations/accept', { token })
    return data
  },
  acceptWithNewAccount: async (
    token: string,
    password: string,
    language?: string,
  ): Promise<{ access_token: string; token_type: string }> => {
    const { data } = await api.post('/invitations/accept-new', { token, password, language })
    return data
  },
}

// Setup
export const setup = {
  status: async (): Promise<{ has_users: boolean }> => {
    const { data } = await api.get('/setup/status')
    return data
  },
  createAdmin: async (email: string, password: string, currency = 'USD', name = '', language = 'en'): Promise<{ access_token: string }> => {
    const { data } = await api.post('/setup/create-admin', { email, password, currency, name, language })
    return data
  },
}

// Auth
export type ResetPasswordResult =
  | { access_token: string; token_type: string }
  | { requires_2fa: true; temp_token: string; available_methods: string[] }
  | null

export const auth = {
  login: async (email: string, password: string) => {
    const formData = new URLSearchParams()
    formData.append('username', email)
    formData.append('password', password)
    const { data } = await api.post('/auth/login', formData, {
      ...readOnly,
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    })
    return data
  },
  register: async (email: string, password: string, preferences?: Record<string, string>) => {
    const { data } = await api.post('/auth/register', { email, password, preferences })
    return data
  },
  /** Ask for a recovery link. Unknown addresses get the same answer. */
  forgotPassword: async (email: string): Promise<void> => {
    await api.post('/auth/forgot-password', { email }, readOnly)
  },
  /**
   * Set a new password from an emailed link. A recovery link answers nothing;
   * a first-access link answers a session, or the 2FA step, like sign-in.
   */
  resetPassword: async (token: string, password: string): Promise<ResetPasswordResult> => {
    const { data } = await api.post('/auth/reset-password', { token, password }, readOnly)
    return data ?? null
  },
  me: async (): Promise<User> => {
    const { data } = await api.get('/users/me')
    return data
  },
  updateMe: async (updates: Partial<User>): Promise<User> => {
    const { data } = await api.patch('/users/me', updates)
    return data
  },
  /**
   * A new password ends every session issued under the old one, this one
   * included; the answer hands back a session under the new password.
   */
  changePassword: async (password: string): Promise<{ user: User; sessionToken: string | null }> => {
    const { data, headers } = await api.patch('/users/me', { password })
    const sessionToken = headers['x-session-token']
    return { user: data, sessionToken: typeof sessionToken === 'string' ? sessionToken : null }
  },
  /**
   * Move the account to the address an administrator asked for (ADR 0042,
   * #556). Only the person whose account it is can, from their own session —
   * which is what makes the request useless as a way into the account.
   *
   * `email` is the address that was on screen: sending it back means accepting
   * the address the person read, not whatever an administrator asked for after.
   */
  confirmEmailChange: async (email: string): Promise<User> => {
    const { data } = await api.post('/users/me/email-change', { email })
    return data
  },
  declineEmailChange: async (): Promise<void> => {
    await api.delete('/users/me/email-change')
  },
  setup2fa: async (): Promise<{ secret: string; otpauth_uri: string }> => {
    const { data } = await api.post('/auth/2fa/setup')
    return data
  },
  enable2fa: async (code: string): Promise<void> => {
    await api.post('/auth/2fa/enable', { code })
  },
  disable2fa: async (password: string, code: string): Promise<void> => {
    await api.post('/auth/2fa/disable', { password, code })
  },
  verify2fa: async (tempToken: string, code: string): Promise<{ access_token: string; token_type: string }> => {
    const { data } = await api.post('/auth/2fa/verify', { temp_token: tempToken, code }, readOnly)
    return data
  },
  listPasskeys: async (): Promise<Passkey[]> => {
    const { data } = await api.get('/auth/passkeys')
    return data
  },
  registerPasskeyOptions: async (name: string): Promise<PasskeyOptionsResponse> => {
    const { data } = await api.post('/auth/passkeys/register/options', { name })
    return data
  },
  verifyPasskeyRegistration: async (
    challengeId: string,
    name: string,
    credential: Record<string, unknown>,
  ): Promise<Passkey> => {
    const { data } = await api.post('/auth/passkeys/register/verify', {
      challenge_id: challengeId,
      name,
      credential,
    })
    return data
  },
  deletePasskey: async (id: string): Promise<void> => {
    await api.delete(`/auth/passkeys/${id}`)
  },
  passkeyAuthenticationOptions: async (email?: string): Promise<PasskeyOptionsResponse> => {
    const { data } = await api.post('/auth/passkeys/authenticate/options', { email }, readOnly)
    return data
  },
  verifyPasskeyAuthentication: async (
    challengeId: string,
    credential: Record<string, unknown>,
  ): Promise<{ access_token: string; token_type: string }> => {
    const { data } = await api.post('/auth/passkeys/authenticate/verify', {
      challenge_id: challengeId,
      credential,
    }, readOnly)
    return data
  },
  passkeySecondFactorOptions: async (tempToken: string): Promise<PasskeyOptionsResponse> => {
    const { data } = await api.post('/auth/passkeys/2fa/options', { temp_token: tempToken }, readOnly)
    return data
  },
  verifyPasskeySecondFactor: async (
    tempToken: string,
    challengeId: string,
    credential: Record<string, unknown>,
  ): Promise<{ access_token: string; token_type: string }> => {
    const { data } = await api.post('/auth/passkeys/2fa/verify', {
      temp_token: tempToken,
      challenge_id: challengeId,
      credential,
    }, readOnly)
    return data
  },
  oidcConfig: async (): Promise<{ enabled: boolean; provider_name: string; local_auth_enabled: boolean; password_reset_enabled: boolean }> => {
    // The login card blocks on this call while it decides which sign-in
    // methods to offer, so a hung request must fail fast and let the caller
    // fall back instead of leaving the page stuck on its loading state.
    const { data } = await api.get('/auth/oidc/config', { timeout: 5000 })
    return data
  },
  oidcLogoutUrl: async (): Promise<{
    /** Where to send the browser so the provider session ends too (#1623). */
    logout_url: string
  }> => {
    // Only the sign-out asks this: it may reach the provider, so it is kept
    // off /config, which the sign-in page waits on.
    const { data } = await api.get('/auth/oidc/logout-url', { timeout: 10000 })
    return data
  },
}

/** Administrative actions on my account, and on members of workspaces I own (ADR 0042). */
export const accessLog = {
  mine: async (params?: { page?: number; limit?: number }): Promise<AdminAccessLogList> => {
    const { data } = await api.get('/access-log/mine', { params })
    return data
  },
}

// The account's own usage limits on a managed instance (ADR 0049, ADR 0055)
export const quotas = {
  mine: async (): Promise<MyQuotas> => {
    const { data } = await api.get('/quotas/mine')
    return data
  },
}

// Access tokens. Created, listed, and revoked in one workspace. `workspaceId`
// pins each request to the workspace the screen shows, whatever the
// interceptor would send if another tab switched in the meantime. An owner's
// list includes every member's tokens.
export const accessTokens = {
  /** Every scope a token can carry, as `<resource>:read` or `<resource>:write`. */
  scopes: async (): Promise<string[]> => {
    const { data } = await api.get('/access-tokens/scopes')
    return data.scopes
  },
  list: async (workspaceId?: string | null): Promise<AccessToken[]> => {
    const { data } = await api.get('/access-tokens', workspaceHeader(workspaceId))
    return data
  },
  create: async (
    body: { name: string; scopes: string[]; expires_in_days: number | null },
    workspaceId?: string | null,
  ): Promise<AccessTokenCreated> => {
    const { data } = await api.post('/access-tokens', body, workspaceHeader(workspaceId))
    return data
  },
  revoke: async (id: string, workspaceId?: string | null): Promise<void> => {
    await api.delete(`/access-tokens/${id}`, workspaceHeader(workspaceId))
  },
}

// Categories
export const categories = {
  list: async (): Promise<Category[]> => {
    const { data } = await api.get('/categories')
    return data
  },
  listIncludingHidden: async (): Promise<Category[]> => {
    const { data } = await api.get('/categories', { params: { include_hidden: true } })
    return data
  },
  create: async (category: Partial<Category>): Promise<Category> => {
    const { data } = await api.post('/categories', category)
    return data
  },
  update: async (
    id: string,
    category: Partial<Category>,
    options?: { deactivateRules?: boolean },
  ): Promise<Category> => {
    const { data } = await api.patch(`/categories/${id}`, category, {
      params: options?.deactivateRules ? { deactivate_rules: true } : undefined,
    })
    return data
  },
  ruleUsage: async (id: string): Promise<CategoryRuleUsage> => {
    const { data } = await api.get(`/categories/${id}/rule-usage`)
    return data
  },
  usage: async (id: string): Promise<CategoryUsage> => {
    const { data } = await api.get(`/categories/${id}/usage`)
    return data
  },
  delete: async (id: string, transferToId?: string): Promise<void> => {
    await api.delete(`/categories/${id}`, {
      params: transferToId ? { transfer_to_category_id: transferToId } : undefined,
    })
  },
}

// Category Groups
export const categoryGroups = {
  list: async (): Promise<CategoryGroup[]> => {
    const { data } = await api.get('/category-groups')
    return data
  },
  listIncludingHidden: async (): Promise<CategoryGroup[]> => {
    const { data } = await api.get('/category-groups', { params: { include_hidden: true } })
    return data
  },
  create: async (group: Partial<CategoryGroup>): Promise<CategoryGroup> => {
    const { data } = await api.post('/category-groups', group)
    return data
  },
  update: async (id: string, group: Partial<CategoryGroup>): Promise<CategoryGroup> => {
    const { data } = await api.patch(`/category-groups/${id}`, group)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/category-groups/${id}`)
  },
}

// Bank Connections
export const connections = {
  ownCredentials: async (): Promise<OwnProviderCredentialStatus[]> => {
    const { data } = await api.get('/own-provider-credentials')
    return data
  },
  setOwnCredentials: async (provider: string, values: Record<string, string>): Promise<void> => {
    await api.put(`/own-provider-credentials/${encodeURIComponent(provider)}`, { values })
  },
  removeOwnCredentials: async (provider: string): Promise<void> => {
    await api.delete(`/own-provider-credentials/${encodeURIComponent(provider)}`)
  },
  list: async (): Promise<BankConnection[]> => {
    const { data } = await api.get('/connections')
    return data
  },
  getProviders: async (): Promise<{ name: string; display_name: string; description: string; flow_type: string; configured: boolean; requires_institution_select?: boolean; supports_asset_sync?: boolean }[]> => {
    const { data } = await api.get('/connections/providers')
    return data.providers
  },
  /** The providers plus whether this is a hosted instance (ADR 0045). */
  getProviderCatalog: async (): Promise<{ providers: { name: string; display_name: string; description: string; flow_type: string; configured: boolean; requires_institution_select?: boolean; supports_asset_sync?: boolean }[]; managed: boolean }> => {
    const { data } = await api.get('/connections/providers')
    return { providers: data.providers, managed: data.managed === true }
  },
  getConnectToken: async (provider = 'pluggy'): Promise<string> => {
    const { data } = await api.post('/connections/connect-token', { provider }, readOnly)
    return data.access_token
  },
  getOAuthUrl: async (provider: string, flow_params?: Record<string, unknown>): Promise<string> => {
    const { data } = await api.post('/connections/oauth/url', { provider, flow_params }, readOnly)
    return data.url
  },
  listInstitutions: async (
    provider: string,
    country?: string,
  ): Promise<{
    countries: string[]
    institutions: {
      name: string
      display_name: string
      country: string
      logo?: string | null
      bic?: string | null
      psu_types: string[]
      max_consent_days?: number | null
      max_history_days?: number | null
    }[]
  }> => {
    const { data } = await api.get(`/connections/${provider}/institutions`, {
      params: country ? { country } : undefined,
    })
    return data
  },
  handleCallback: async (
    code: string,
    provider: string,
    state?: string,
    settings?: Pick<ConnectionSettings, 'sync_assets'>,
    reconnectConnectionId?: string,
  ): Promise<BankConnection> => {
    const { data } = await api.post('/connections/oauth/callback', {
      code,
      provider,
      state,
      reconnect_connection_id: reconnectConnectionId,
      ...settings,
    })
    return data
  },
  getReauthUrl: async (connectionId: string): Promise<string> => {
    const { data } = await api.post(`/connections/${connectionId}/oauth/reauth-url`, undefined, readOnly)
    return data.url
  },
  // retryTradeImport asks the provider again for holdings whose trade
  // history didn't add up last time, even if no position moved.
  // workspaceId pins the request to the workspace it was started in, so a
  // batch that outlives a workspace switch keeps syncing the same one.
  sync: async (
    id: string,
    options?: { retryTradeImport?: boolean; workspaceId?: string | null },
  ): Promise<SyncResult> => {
    const config = {
      ...workspaceHeader(options?.workspaceId),
      ...(options?.retryTradeImport ? { params: { retry_trade_import: true } } : {}),
    }
    const { data } = await api.post(
      `/connections/${id}/sync`,
      undefined,
      Object.keys(config).length ? config : undefined,
    )
    return data
  },
  // One-time backfill: pairs the transfer rows the active rules are sure
  // about across the whole history, not only the rows that just arrived.
  detectTransfers: async (): Promise<{ pairs_created: number }> => {
    const { data } = await api.post('/connections/transfers/detect')
    return data
  },
  getReconnectToken: async (connectionId: string): Promise<string> => {
    const { data } = await api.post(`/connections/${connectionId}/reconnect-token`, undefined, readOnly)
    return data.access_token
  },
  updateSettings: async (
    id: string,
    settings: Partial<ConnectionSettings> & { display_name?: string | null },
  ): Promise<BankConnection> => {
    const { data } = await api.patch(`/connections/${id}/settings`, settings)
    return data
  },
  resolveAccountLink: async (
    connectionId: string,
    linkId: string,
    action: AccountConnectionLinkAction,
  ): Promise<AccountConnectionLink> => {
    const { data } = await api.post(`/connections/${connectionId}/account-links/${linkId}`, { action })
    return data
  },
  // Disconnecting keeps the accounts and their history unless the caller
  // asks for them to be deleted too.
  delete: async (id: string, { keepAccounts = true }: { keepAccounts?: boolean } = {}): Promise<void> => {
    await api.delete(`/connections/${id}`, { params: { keep_accounts: keepAccounts } })
  },
}

// Accounts
export const accounts = {
  list: async (includeClosed = false): Promise<Account[]> => {
    const { data } = await api.get('/accounts', { params: { include_closed: includeClosed } })
    return data
  },
  get: async (id: string): Promise<Account> => {
    const { data } = await api.get(`/accounts/${id}`)
    return data
  },
  create: async (account: {
    name: string
    type: string
    balance?: number
    balance_date?: string
    currency?: string
    secured_asset_id?: string | null
    credit_limit?: number | null
    statement_close_day?: number | null
    payment_due_day?: number | null
  }): Promise<Account> => {
    const { data } = await api.post('/accounts', account)
    return data
  },
  update: async (id: string, account: Partial<Account>): Promise<Account> => {
    const { data } = await api.patch(`/accounts/${id}`, account)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/accounts/${id}`)
  },
  summary: async (id: string, from?: string, to?: string, billId?: string, unbilledOnly?: boolean): Promise<AccountSummary> => {
    const { data } = await api.get(`/accounts/${id}/summary`, { params: { from, to, bill_id: billId, unbilled_only: unbilledOnly || undefined } })
    return data
  },
  balanceHistory: async (id: string, from?: string, to?: string): Promise<{ date: string; balance: number; balance_primary?: number; fx_fallback?: boolean }[]> => {
    const { data } = await api.get(`/accounts/${id}/balance-history`, { params: { from, to } })
    return data
  },
  runningBalance: async (id: string, from?: string, to?: string): Promise<AccountRunningBalancePoint[]> => {
    const { data } = await api.get(`/accounts/${id}/running-balance`, { params: { from, to } })
    return data
  },
  loanSchedule: async (id: string): Promise<LoanSchedule> => {
    const { data } = await api.get(`/accounts/${id}/loan-schedule`)
    return data
  },
  adjustLoanBalance: async (id: string, body: LoanBalanceUpdate): Promise<LoanBalanceAdjustment> => {
    const { data } = await api.post(`/accounts/${id}/loan-balance`, body)
    return data
  },
  adjustBalance: async (id: string, body: AccountBalanceUpdate): Promise<AccountBalanceAdjustment> => {
    const { data } = await api.post(`/accounts/${id}/balance-adjustment`, body)
    return data
  },
  bills: async (id: string, limit = 24): Promise<CreditCardBill[]> => {
    const { data } = await api.get(`/accounts/${id}/bills`, { params: { limit } })
    return data
  },
  linkedCards: async (id?: string): Promise<AccountCard[]> => {
    const { data } = await api.get(id ? `/accounts/${id}/linked-cards` : '/accounts/linked-cards')
    return data
  },
  updateLinkedCards: async (
    id: string,
    cards: { id: string; label: string }[],
  ): Promise<AccountCard[]> => {
    const { data } = await api.patch(`/accounts/${id}/linked-cards`, { cards })
    return data
  },
  close: async (id: string): Promise<Account> => {
    const { data } = await api.post(`/accounts/${id}/close`)
    return data
  },
  reopen: async (id: string): Promise<Account> => {
    const { data } = await api.post(`/accounts/${id}/reopen`)
    return data
  },
}

export interface MortgagePaymentAllocation {
  loan_account_id: string
  loan_name: string
  principal_amount: number
  interest_amount: number
  payment_amount: number
  principal_percentage: number
  interest_percentage: number
  historical: boolean
  bank_managed: boolean
}

export const mortgagePayments = {
  get: async (paymentId: string): Promise<{
    payment_transaction_id: string
    payment_amount: number
    currency: string
    payment_account_name: string
    allocations: MortgagePaymentAllocation[]
    principal_total: number
    interest_total: number
    principal_percentage: number
    interest_percentage: number
  }> => {
    const { data } = await api.get(`/mortgage-payments/${paymentId}`)
    return data
  },
  replace: async (
    paymentId: string,
    allocations: {
      loan_account_id: string
      principal_amount: number
      interest_amount: number
    }[],
  ) => {
    const { data } = await api.put(`/mortgage-payments/${paymentId}`, { allocations })
    return data
  },
  remove: async (paymentId: string): Promise<void> => {
    await api.delete(`/mortgage-payments/${paymentId}`)
  },
}

// Transactions
export const transactions = {
  list: async (params?: {
    account_id?: string
    account_ids?: string[]
    linked_card_ids?: string[]
    category_id?: string
    category_ids?: string[]
    payee_id?: string
    uncategorized?: boolean
    shared_as_uncategorized?: boolean
    workspace_only?: boolean
    open_accounts_only?: boolean
    type?: string
    status?: string
    from?: string
    to?: string
    bill_id?: string
    group_id?: string
    unbilled_only?: boolean
    statement_view?: boolean
    q?: string
    page?: number
    limit?: number
    include_opening_balance?: boolean
    include_running_balance?: boolean
    exclude_transfers?: boolean
    user_pnl_only?: boolean
    exclude_ignored?: boolean
    exclude_hidden_from_dashboard?: boolean
    flagged?: boolean
    flag_due?: FlagDue
    unpaid_only?: boolean
    unread_only?: boolean
    reimbursement?: ReimbursementFilter
    tags?: string[]
    min_amount?: number
    max_amount?: number
    sort_by?: string
    sort_dir?: 'asc' | 'desc'
    accounting_mode?: 'cash' | 'accrual'
  }): Promise<PaginatedTransactions> => {
    const { data } = await api.get('/transactions', {
      params,
      paramsSerializer: { indexes: null },
    })
    return data
  },
  calendar: async (params?: {
    month?: string
    account_id?: string
    account_ids?: string[]
    date_basis?: 'reporting' | 'bank'
  }): Promise<TransactionCalendarResponse> => {
    const { data } = await api.get('/transactions/calendar', {
      params,
      paramsSerializer: { indexes: null },
    })
    return data
  },
  get: async (id: string): Promise<Transaction> => {
    const { data } = await api.get(`/transactions/${id}`)
    return data
  },
  descriptionSuggestions: async (q: string, limit = 8): Promise<DescriptionSuggestion[]> => {
    const { data } = await api.get('/transactions/description-suggestions', { params: { q, limit } })
    return data
  },
  create: async (transaction: TransactionEditPayload): Promise<Transaction> => {
    const { data } = await api.post('/transactions', transaction)
    return data
  },
  createInstallments: async (payload: InstallmentSeriesInput): Promise<Transaction[]> => {
    const { data } = await api.post('/transactions/installments', payload)
    return data
  },
  update: async (
    id: string,
    transaction: TransactionEditPayload & {
      apply_to_transfer_pair?: boolean
      apply_to?: TransactionApplyScope
    },
  ): Promise<Transaction> => {
    const { data } = await api.patch(`/transactions/${id}`, transaction)
    return data
  },
  delete: async (id: string, applyTo: TransactionApplyScope = 'this'): Promise<void> => {
    await api.delete(`/transactions/${id}`, { params: { apply_to: applyTo } })
  },
  toggleIgnore: async (id: string): Promise<Transaction> => {
    const { data } = await api.patch(`/transactions/${id}/ignore`)
    return data
  },
  // Issue #636: clear the "new" marker of one row, or of every unread row in
  // the workspace. `workspaceId` pins the write to the workspace the list was
  // rendered with, whatever the interceptor would send if another tab switched
  // in the meantime.
  markRead: async (id: string, workspaceId?: string | null): Promise<Transaction> => {
    const { data } = await api.patch(`/transactions/${id}/read`, undefined, workspaceHeader(workspaceId))
    return data
  },
  // Issue #2039: the way back, put the marker on one row again.
  markUnread: async (id: string, workspaceId?: string | null): Promise<Transaction> => {
    const { data } = await api.patch(`/transactions/${id}/unread`, undefined, workspaceHeader(workspaceId))
    return data
  },
  markAllRead: async (workspaceId?: string | null): Promise<{ updated: number }> => {
    const { data } = await api.post('/transactions/read-all', undefined, workspaceHeader(workspaceId))
    return data
  },
  unlinkRecurring: async (id: string): Promise<Transaction> => {
    const { data } = await api.patch(`/transactions/${id}/unlink-recurring`)
    return data
  },
  postToday: async (id: string): Promise<Transaction> => {
    const { data } = await api.post(`/transactions/${id}/post-today`)
    return data
  },
  createTransfer: async (transfer: {
    from_account_id: string
    to_account_id: string
    amount: number
    date: string
    description: string
    notes?: string
    destination_amount?: number
  }): Promise<{ debit: Transaction; credit: Transaction; transfer_pair_id: string }> => {
    const { data } = await api.post('/transactions/transfer', transfer)
    return data
  },
  bulkCategorize: async (transactionIds: string[], categoryId: string | null): Promise<{ updated: number; skipped_split?: number }> => {
    const { data } = await api.patch('/transactions/bulk-categorize', {
      transaction_ids: transactionIds,
      category_id: categoryId,
    })
    return data
  },
  bulkAddTags: async (transactionIds: string[], tags: string[]): Promise<{ updated: number }> => {
    const { data } = await api.patch('/transactions/bulk-add-tags', {
      transaction_ids: transactionIds,
      tags,
    })
    return data
  },
  bulkFlag: async (
    transactionIds: string[],
    isFlagged: boolean,
    flagDueDate?: string,
  ): Promise<{ updated: number }> => {
    const { data } = await api.patch('/transactions/bulk-flag', {
      transaction_ids: transactionIds,
      is_flagged: isFlagged,
      flag_due_date: flagDueDate,
    })
    return data
  },
  flaggedSummary: async (): Promise<FlaggedSummary> => {
    const { data } = await api.get('/transactions/flagged-summary')
    return data
  },
  bulkRemoveTags: async (transactionIds: string[], tags: string[]): Promise<{ updated: number }> => {
    const { data } = await api.patch('/transactions/bulk-remove-tags', {
      transaction_ids: transactionIds,
      tags,
    })
    return data
  },
  bulkAddToGroup: async (
    transactionIds: string[],
    groupId: string,
    options?: {
      share_type?: 'equal' | 'percent'
      member_splits?: { group_member_id: string; share_pct?: number }[]
    },
  ): Promise<{ updated: number; skipped: number }> => {
    const { data } = await api.patch('/transactions/bulk-add-to-group', {
      transaction_ids: transactionIds,
      group_id: groupId,
      ...(options?.share_type ? { share_type: options.share_type } : {}),
      ...(options?.member_splits ? { member_splits: options.member_splits } : {}),
    })
    return data
  },
  bulkDelete: async (transactionIds: string[]): Promise<{ deleted: number }> => {
    const { data } = await api.post('/transactions/bulk-delete', {
      transaction_ids: transactionIds,
    })
    return data
  },
  linkTransfer: async (transactionIds: string[]): Promise<{ debit: Transaction; credit: Transaction; transfer_pair_id: string }> => {
    const { data } = await api.post('/transactions/link-transfer', {
      transaction_ids: transactionIds,
    })
    return data
  },
  createTransferCounterpart: async (
    transactionId: string,
    toAccountId: string,
  ): Promise<{ debit: Transaction; credit: Transaction; transfer_pair_id: string }> => {
    const { data } = await api.post(`/transactions/${transactionId}/create-counterpart`, {
      to_account_id: toAccountId,
    })
    return data
  },
  transferCandidates: async (transactionId: string, params?: { limit?: number; window_days?: number }): Promise<Transaction[]> => {
    const { data } = await api.get(`/transactions/${transactionId}/transfer-candidates`, { params })
    return data
  },
  transferPair: async (transactionId: string): Promise<Transaction | null> => {
    const { data } = await api.get(`/transactions/${transactionId}/transfer-pair`)
    return data
  },
  unlinkTransfer: async (pairId: string): Promise<void> => {
    await api.delete(`/connections/transfers/${pairId}`)
  },
  reimbursements: async (transactionId: string): Promise<TransactionReimbursements> => {
    const { data } = await api.get(`/transactions/${transactionId}/reimbursements`)
    return data
  },
  /** Replace every counterpart of the anchor `transactionId`. */
  replaceReimbursements: async (
    transactionId: string,
    allocations: { counterpart_id: string; amount: string }[],
  ): Promise<TransactionReimbursements> => {
    const { data } = await api.put(`/transactions/${transactionId}/reimbursements`, { allocations })
    return data
  },
  reimbursementCandidates: async (
    transactionId: string,
    params: { looking_for: 'counterparts' | 'anchors'; q?: string; from?: string; to?: string; limit?: number },
  ): Promise<ReimbursementLinkedTransaction[]> => {
    const { data } = await api.get(`/transactions/${transactionId}/reimbursement-candidates`, { params })
    return data
  },
  previewImport: async (file: File, options?: {
    date_format?: string
    flip_amount?: boolean
    inflow_column?: string
    outflow_column?: string
    column_mapping?: Record<string, string>
  }): Promise<{ transactions: ImportPreviewTransaction[]; detected_format: string; csv_columns?: string[]; parse_error?: string | null; failed_rows?: FailedRow[] }> => {
    const formData = new FormData()
    formData.append('file', file)
    if (options?.date_format) formData.append('date_format', options.date_format)
    if (options?.flip_amount) formData.append('flip_amount', 'true')
    if (options?.inflow_column) formData.append('inflow_column', options.inflow_column)
    if (options?.outflow_column) formData.append('outflow_column', options.outflow_column)
    if (options?.column_mapping && Object.keys(options.column_mapping).length > 0) {
      formData.append('column_mapping', JSON.stringify(options.column_mapping))
    }
    const { data } = await api.post('/transactions/import/preview', formData, readOnly)
    return data
  },
  import: async (
    account_id: string,
    transactions: ImportPreviewTransaction[],
    filename: string,
    detected_format: string,
    options?: { detect_duplicates?: boolean; document_extraction_id?: string },
  ): Promise<{ imported: number; skipped: number; excluded: number; import_log_id: string }> => {
    const payload: {
      account_id: string
      transactions: ImportPreviewTransaction[]
      filename: string
      detected_format: string
      detect_duplicates?: boolean
      document_extraction_id?: string
    } = { account_id, transactions, filename, detected_format }

    if (typeof options?.detect_duplicates === 'boolean') {
      payload.detect_duplicates = options.detect_duplicates
    }
    if (options?.document_extraction_id) {
      payload.document_extraction_id = options.document_extraction_id
    }

    const { data } = await api.post('/transactions/import', payload)
    return data
  },
  export: async (params?: {
    account_id?: string
    account_ids?: string[]
    linked_card_ids?: string[]
    category_id?: string
    category_ids?: string[]
    payee_id?: string
    uncategorized?: boolean
    type?: string
    status?: string
    from?: string
    to?: string
    q?: string
    tags?: string[]
    exclude_ignored?: boolean
    flagged?: boolean
    flag_due?: FlagDue
    unpaid_only?: boolean
    unread_only?: boolean
    reimbursement?: ReimbursementFilter
    transaction_ids?: string[]
  }): Promise<void> => {
    const { data } = await api.get('/transactions/export', {
      params,
      responseType: 'blob',
      paramsSerializer: { indexes: null },
    })
    const blob = new Blob([data], { type: 'text/csv;charset=utf-8;' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `transactions-${new Date().toISOString().slice(0, 10)}.csv`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
  },
  attachments: {
    list: async (transactionId: string): Promise<Attachment[]> => {
      const { data } = await api.get(`/transactions/${transactionId}/attachments`)
      return data
    },
    upload: async (transactionId: string, file: File): Promise<Attachment> => {
      const formData = new FormData()
      formData.append('file', file)
      const { data } = await api.post(`/transactions/${transactionId}/attachments`, formData)
      return data
    },
    downloadUrl: async (transactionId: string, attachmentId: string): Promise<string> => {
      const { data } = await api.get(`/transactions/${transactionId}/attachments/${attachmentId}`, {
        responseType: 'blob',
      })
      return URL.createObjectURL(data)
    },
    rename: async (transactionId: string, attachmentId: string, filename: string): Promise<Attachment> => {
      const { data } = await api.patch(`/transactions/${transactionId}/attachments/${attachmentId}`, { filename })
      return data
    },
    delete: async (transactionId: string, attachmentId: string): Promise<void> => {
      await api.delete(`/transactions/${transactionId}/attachments/${attachmentId}`)
    },
  },
}

// Payees
/** Jurisdiction metadata. Labels, masks and ordering come from the server so
 *  the browser cannot disagree with it about what a document looks like. */
export const fiscal = {
  jurisdictions: async (): Promise<string[]> => {
    const { data } = await api.get('/fiscal/jurisdictions')
    return data.jurisdictions
  },
  taxIdKinds: async (): Promise<{
    jurisdiction: string | null
    kinds: TaxIdKindOption[]
    /** Country to documents, for grouping and searching the picker by country. */
    jurisdictions: { code: string; kinds: string[] }[]
  }> => {
    const { data } = await api.get('/fiscal/tax-id-kinds')
    return data
  },
  /** Fiscal references the workspace's jurisdiction suggests on a product. */
  productFields: async (): Promise<{ jurisdiction: string | null; fields: ProductFieldSpec[] }> => {
    const { data } = await api.get('/fiscal/product-fields')
    return data
  },
}

export interface PayeeWritePayload {
  name?: string
  /** Null clears the legal nature. `source` is never writable. */
  type?: 'person' | 'company' | null
  notes?: string
  email?: string | null
  phone?: string | null
  address?: string | null
  website?: string | null
  is_favorite?: boolean
  /** Replaces the whole set. Omit to leave documents untouched. */
  tax_ids?: PayeeTaxId[]
  /** Replaces all of it. Omit to leave it untouched. */
  fiscal_details?: FiscalConfig
}

export interface PricePayload {
  currency: string
  unit_price: string
  tax_rate?: string | null
  billing?: PriceBilling
  interval?: InvoiceScheduleFrequency | null
  nickname?: string | null
  lookup_key?: string | null
}

export interface ProductPayload {
  name?: string
  description?: string | null
  kind?: ProductKind
  unit?: string | null
  active?: boolean
  fiscal_refs?: Record<string, string> | null
  fiscal_document_type?: string | null
  prices?: PricePayload[]
}

/** The catalog: what the workspace sells. Gated like invoices. */
export const products = {
  list: async (params?: { active?: boolean | null; kind?: ProductKind; q?: string }): Promise<Product[]> => {
    const { data } = await api.get('/products', {
      params: {
        ...(params?.active === undefined ? {} : { active: params.active }),
        ...(params?.kind ? { kind: params.kind } : {}),
        ...(params?.q ? { q: params.q } : {}),
      },
    })
    return data
  },
  get: async (id: string): Promise<Product> => {
    const { data } = await api.get(`/products/${id}`)
    return data
  },
  create: async (payload: ProductPayload): Promise<Product> => {
    const { data } = await api.post('/products', payload)
    return data
  },
  update: async (id: string, payload: ProductPayload): Promise<Product> => {
    const { data } = await api.patch(`/products/${id}`, payload)
    return data
  },
  remove: async (id: string): Promise<void> => {
    await api.delete(`/products/${id}`)
  },
  addPrice: async (id: string, payload: PricePayload): Promise<Product> => {
    const { data } = await api.post(`/products/${id}/prices`, payload)
    return data
  },
  updatePrice: async (id: string, priceId: string, payload: Partial<PricePayload> & { active?: boolean }): Promise<Product> => {
    const { data } = await api.patch(`/products/${id}/prices/${priceId}`, payload)
    return data
  },
  removePrice: async (id: string, priceId: string): Promise<Product> => {
    const { data } = await api.delete(`/products/${id}/prices/${priceId}`)
    return data
  },
}

export const payees = {
  list: async (params?: { q?: string; type?: string; is_favorite?: boolean } | Record<string, unknown>): Promise<Payee[]> => {
    const cleanParams = params && !('queryKey' in params) ? params : undefined
    const { data } = await api.get('/payees', { params: cleanParams })
    return data
  },
  get: async (id: string): Promise<Payee> => {
    const { data } = await api.get(`/payees/${id}`)
    return data
  },
  summary: async (id: string, from?: string, to?: string): Promise<PayeeSummary> => {
    const { data } = await api.get(`/payees/${id}/summary`, { params: { from, to } })
    return data
  },
  create: async (payee: PayeeWritePayload & { name: string }): Promise<Payee> => {
    const { data } = await api.post('/payees', payee)
    return data
  },
  update: async (id: string, payee: PayeeWritePayload): Promise<Payee> => {
    const { data } = await api.patch(`/payees/${id}`, payee)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/payees/${id}`)
  },
  merge: async (targetId: string, sourceIds: string[]): Promise<{ merged: number; transactions_reassigned: number }> => {
    const { data } = await api.post('/payees/merge', { target_id: targetId, source_ids: sourceIds })
    return data
  },
  bulkDelete: async (ids: string[]): Promise<{ deleted: number }> => {
    const { data } = await api.post('/payees/bulk-delete', { ids })
    return data
  },
}

// Groups (split transactions)
export interface GroupCreatePayload {
  name: string
  kind?: GroupKind
  default_currency?: string
  icon?: string
  color?: string
  notes?: string | null
}

export interface GroupMemberPayload {
  name: string
  linked_user_id?: string | null
  email?: string | null
  is_self?: boolean
}

export interface GroupSettlementPayload {
  from_member_id: string
  to_member_id: string
  amount: number
  currency: string
  date: string
  transaction_id?: string | null
  // The receiver's credit that already arrived, linked instead of creating one.
  receiver_transaction_id?: string | null
  notes?: string | null
  // When provided, the backend creates a debit transaction on this
  // account and links it via transaction_id. Mutually exclusive with
  // passing transaction_id directly.
  account_id?: string | null
  // The receiver's side: the credit lands on this account of theirs.
  // Mutually exclusive with receiver_transaction_id.
  receiver_account_id?: string | null
  description?: string | null
}

export const groups = {
  list: async (includeArchived = false, filters: { q?: string; status?: 'active' | 'archived' | 'all' } = {}): Promise<Group[]> => {
    const { data } = await api.get('/groups', { params: { include_archived: includeArchived, ...filters } })
    return data
  },
  get: async (id: string): Promise<Group> => {
    const { data } = await api.get(`/groups/${id}`)
    return data
  },
  create: async (payload: GroupCreatePayload): Promise<Group> => {
    const { data } = await api.post('/groups', payload)
    return data
  },
  update: async (id: string, payload: Partial<GroupCreatePayload> & { is_archived?: boolean }): Promise<Group> => {
    const { data } = await api.patch(`/groups/${id}`, payload)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/groups/${id}`)
  },
  members: {
    list: async (groupId: string): Promise<GroupMember[]> => {
      const { data } = await api.get(`/groups/${groupId}/members`)
      return data
    },
    create: async (groupId: string, payload: GroupMemberPayload): Promise<GroupMember> => {
      const { data } = await api.post(`/groups/${groupId}/members`, payload)
      return data
    },
    update: async (groupId: string, memberId: string, payload: Partial<GroupMemberPayload>): Promise<GroupMember> => {
      const { data } = await api.patch(`/groups/${groupId}/members/${memberId}`, payload)
      return data
    },
    delete: async (groupId: string, memberId: string): Promise<void> => {
      await api.delete(`/groups/${groupId}/members/${memberId}`)
    },
  },
  settlements: {
    list: async (groupId: string): Promise<GroupSettlement[]> => {
      const { data } = await api.get(`/groups/${groupId}/settlements`)
      return data
    },
    create: async (groupId: string, payload: GroupSettlementPayload): Promise<GroupSettlement> => {
      const { data } = await api.post(`/groups/${groupId}/settlements`, payload)
      return data
    },
    update: async (groupId: string, settlementId: string, payload: Partial<GroupSettlementPayload>): Promise<GroupSettlement> => {
      const { data } = await api.patch(`/groups/${groupId}/settlements/${settlementId}`, payload)
      return data
    },
    delete: async (groupId: string, settlementId: string): Promise<void> => {
      await api.delete(`/groups/${groupId}/settlements/${settlementId}`)
    },
    // The member being paid links the credit that really arrived, in place
    // of the one the settlement wrote for them.
    linkReceiverTransaction: async (groupId: string, settlementId: string, transactionId: string): Promise<GroupSettlement> => {
      const { data } = await api.put(
        `/groups/${groupId}/settlements/${settlementId}/receiver-transaction`,
        { transaction_id: transactionId },
      )
      return data
    },
  },
  balances: async (groupId: string): Promise<GroupBalances> => {
    const { data } = await api.get(`/groups/${groupId}/balances`)
    return data
  },
  summary: async (groupId: string): Promise<GroupSummary> => {
    const { data } = await api.get(`/groups/${groupId}/summary`)
    return data
  },
  transactions: async (groupId: string, limit = 20): Promise<Transaction[]> => {
    const { data } = await api.get(`/groups/${groupId}/transactions`, {
      params: { limit },
    })
    return data
  },
}

// Helper re-export so transaction-creation forms have a typed entry point.
export type { TransactionSplitsInput }

// User lookup: exact-match resolution for linking group members to
// existing Securo users. Returns null on miss (404).
export interface UserLookupResult {
  id: string
  email: string
  /** The name the person set for themselves; null when they never set one. */
  display_name: string | null
}

export const users = {
  lookupByEmail: async (email: string): Promise<UserLookupResult | null> => {
    try {
      const { data } = await api.get('/users/lookup', { params: { email } })
      return data
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status
      if (status === 404) return null
      throw err
    }
  },
  directory: async (): Promise<UserLookupResult[]> => {
    const { data } = await api.get('/users/directory')
    return data
  },
}


// Categorization Rules
export const rules = {
  list: async (): Promise<Rule[]> => {
    const { data } = await api.get('/rules')
    return data
  },
  /** Provider categories the workspace already received, for the
   * `provider_category` condition's suggestions. */
  providerCategories: async (): Promise<string[]> => {
    const { data } = await api.get('/rules/provider-categories')
    return data
  },
  create: async (rule: Omit<Rule, 'id' | 'user_id'>): Promise<Rule & { applied_count: number }> => {
    const { data } = await api.post('/rules', rule)
    return data
  },
  update: async (id: string, rule: Partial<Rule>): Promise<Rule & { applied_count: number }> => {
    const { data } = await api.patch(`/rules/${id}`, rule)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/rules/${id}`)
  },
  preview: async (draft: {
    conditions_op: 'and' | 'or'
    conditions: RuleConditionNode[]
    actions: RuleAction[]
    is_active?: boolean
    apply_to_existing?: boolean
    overwrite_existing_categories?: boolean
    /** One window of the matches: `limit` of them starting at `offset`,
     * newest first. The counts are exact whatever the window is. */
    limit?: number
    offset?: number
  }): Promise<RulePreviewResponse> => {
    const { data } = await api.post('/rules/preview', draft, readOnly)
    return data
  },
  applyAll: async (): Promise<{ applied: number }> => {
    const { data } = await api.post('/rules/apply-all')
    return data
  },
  exportFile: async (): Promise<void> => {
    const { data } = await api.get('/rules/export', { responseType: 'blob' })
    const blob = new Blob([data], { type: 'application/json;charset=utf-8;' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `securo-categorization-rules-${new Date().toISOString().slice(0, 10)}.json`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
  },
  importFile: async (payload: RuleExportPayload, overwrite = false): Promise<RuleImportResponse> => {
    const { data } = await api.post('/rules/import', { payload, overwrite })
    return data
  },
  packs: async (): Promise<RulePack[]> => {
    const { data } = await api.get('/rules/packs')
    return data
  },
  packRemoval: async (packCode: string): Promise<RulePackRemoval> => {
    const { data } = await api.get(`/rules/packs/${packCode}/removal`)
    return data
  },
  /** `token` is the preview's; the server answers 409 if the plan changed since. */
  removePack: async (packCode: string, token: string): Promise<RulePackRemoval> => {
    const { data } = await api.delete(`/rules/packs/${packCode}`, { params: { token } })
    return data
  },
  installPack: async (
    packCode: string,
    createMissingCategories = false,
  ): Promise<{ installed: number; unresolved: number; categories_created: number }> => {
    const { data } = await api.post(`/rules/packs/${packCode}/install`, null, {
      params: { create_missing_categories: createMissingCategories },
    })
    return data
  },
}

// Recurring Transactions
// Reconciliation: the rules matching follows, and the matches it was
// not confident enough to make on its own.
export const reconciliation = {
  rules: async (): Promise<ReconciliationNode[]> => {
    const { data } = await api.get('/reconciliation/rules')
    return data
  },
  updateRule: async (
    node: string,
    id: string,
    patch: ReconciliationRulePatch,
  ): Promise<ReconciliationRule> => {
    const { data } = await api.patch(
      `/reconciliation/rules/${encodeURIComponent(node)}/${encodeURIComponent(id)}`,
      patch,
    )
    return data
  },
  /** Set the order rules are tried in. Names every rule in the set: the
   *  first match wins, so a half-implicit order rearranges itself the day
   *  a new default ships. */
  reorderRules: async (
    node: string,
    order: string[],
  ): Promise<ReconciliationRule[]> => {
    const { data } = await api.put(
      `/reconciliation/rules/${encodeURIComponent(node)}/order`,
      { order },
    )
    return data
  },
  createRule: async (rule: ReconciliationRuleDraft): Promise<ReconciliationRule> => {
    const { data } = await api.post('/reconciliation/rules', rule)
    return data
  },
  /** Get rid of a rule, whoever wrote it: ours included. What happens
   *  underneath differs (a rule of your own is a row and goes; one of
   *  ours ships in the image, so a tombstone records that this workspace
   *  does not run it) but that is our problem, not something to make a
   *  person learn. */
  deleteRule: async (node: string, id: string): Promise<void> => {
    await api.delete(
      `/reconciliation/rules/${encodeURIComponent(node)}/${encodeURIComponent(id)}`,
    )
  },
  /** Forget everything this workspace did to one of our rules (a moved
   *  threshold, a place in the order, a deletion), and go back to
   *  whatever we ship today. */
  resetRule: async (node: string, id: string): Promise<void> => {
    await api.post(
      `/reconciliation/rules/${encodeURIComponent(node)}/${encodeURIComponent(id)}/reset`,
    )
  },
  /** `node` narrows the file to one set. Each set is its own card with
   *  its own button, and a button under one heading that hands over
   *  another set's rules is a button that lies. */
  exportRules: async (node?: string): Promise<void> => {
    const { data } = await api.get('/reconciliation/rules/export', {
      responseType: 'blob',
      params: node ? { node } : undefined,
    })
    const blob = new Blob([data], { type: 'application/json;charset=utf-8;' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    // The set in the filename, so two exports do not overwrite each
    // other in the downloads folder on the same day.
    const set = node ? `-${node.split('.').pop()}` : ''
    a.download = `securo-reconciliation-rules${set}-${new Date().toISOString().slice(0, 10)}.json`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
  },
  /** Replaces rather than merges: order is the mechanism here, and there
   *  is no correct way to interleave two orderings. Hence `overwrite`. */
  importRules: async (
    payload: ReconciliationPolicyFile,
    overwrite = false,
    node?: string,
  ): Promise<{ imported: number; skipped: number }> => {
    const { data } = await api.post(
      '/reconciliation/rules/import',
      { payload, overwrite },
      { params: node ? { node } : undefined },
    )
    return data
  },
  /** What matching did, newest first. `expectationId` narrows it to
   *  everything that ever happened to one invoice. */
  history: async (
    expectationId?: string,
  ): Promise<ReconciliationHistoryEvent[]> => {
    const { data } = await api.get('/reconciliation/history', {
      params: expectationId ? { expectation_id: expectationId } : undefined,
    })
    return data
  },
  suggestions: async (): Promise<ReconciliationSuggestion[]> => {
    const { data } = await api.get('/reconciliation/suggestions')
    return data
  },
  accept: async (id: string): Promise<ReconciliationSuggestion> => {
    const { data } = await api.post(`/reconciliation/suggestions/${id}/accept`)
    return data
  },
  decline: async (id: string): Promise<ReconciliationSuggestion> => {
    const { data } = await api.post(`/reconciliation/suggestions/${id}/decline`)
    return data
  },
}

export const recurring = {
  list: async (): Promise<RecurringTransaction[]> => {
    const { data } = await api.get('/recurring-transactions')
    return data
  },
  // `skip_first` and `source_transaction_id` are write-only: the first moves
  // the first occurrence one period ahead when the transaction that would
  // cover it already exists, and the second links that transaction to the new
  // bill so it is not offered again.
  create: async (
    rt: Partial<RecurringTransaction> & {
      skip_first?: boolean
      source_transaction_id?: string
    },
  ): Promise<RecurringTransaction> => {
    const { data } = await api.post('/recurring-transactions', rt)
    return data
  },
  update: async (id: string, rt: Partial<RecurringTransaction>): Promise<RecurringTransaction> => {
    const { data } = await api.patch(`/recurring-transactions/${id}`, rt)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/recurring-transactions/${id}`)
  },
  generate: async (): Promise<{ generated: number }> => {
    const { data } = await api.post('/recurring-transactions/generate')
    return data
  },
  /**
   * Generate one bill's next occurrence now, whether or not its date has come.
   * `nextOccurrence` is the one the row showed: the API refuses (409) when the
   * bill has moved on since, instead of generating the one after it.
   */
  generateNow: async (
    id: string,
    nextOccurrence: string,
  ): Promise<{
    generated: number
    linked: number
    /** The day the settled occurrence was due, by the bill's rules as the API read them. */
    due_date: string
    recurring: RecurringTransaction
  }> => {
    const { data } = await api.post(`/recurring-transactions/${id}/generate`, {
      next_occurrence: nextOccurrence,
    })
    return data
  },
  holidayCalendars: async (): Promise<HolidayCalendarCountry[]> => {
    const { data } = await api.get('/recurring-transactions/holiday-calendars')
    return data
  },
  /** Subscriptions and habits found on card charges over the last 12 months. */
  cardDetected: async (): Promise<CardRecurringResponse> => {
    const { data } = await api.get('/forecast/card-recurring')
    return data
  },
  // Read-only price-change projections. Explicit methods keep the
  // wire paths visible; both are plain GETs with no optimistic mutation.
  recentPriceChanges: async (limit = 20): Promise<RecurringPriceChange[]> => {
    const { data } = await api.get('/recurring-transactions/price-changes/recent', {
      params: { limit },
    })
    return data
  },
  priceHistory: async (id: string): Promise<RecurringPriceChangeHistory> => {
    const { data } = await api.get(`/recurring-transactions/${id}/price-changes`)
    return data
  },
  /**
   * `month` is `"YYYY-MM"`; totals come in the primary currency. With
   * `source: 'detected'` only the definitions Securo detected count.
   */
  monthSummary: async (
    month: string,
    source?: 'detected',
  ): Promise<RecurringMonthSummary> => {
    const { data } = await api.get('/recurring-transactions/summary', {
      params: source ? { month: `${month}-01`, source } : { month: `${month}-01` },
    })
    return data
  },
}

// Budgets
export const budgets = {
  // `workspaceId` pins the read to one workspace, for a screen that must not
  // follow the active one when another tab switches it. `primaryMonth` gives
  // `amount_primary` at that month's rate, for a copy preview into it.
  list: async (month?: string, workspaceId?: string | null, primaryMonth?: string): Promise<Budget[]> => {
    const { data } = await api.get('/budgets', {
      params: { month, primary_month: primaryMonth },
      ...workspaceHeader(workspaceId),
    })
    return data
  },
  create: async (budget: { category_id: string; amount: number; month: string; is_recurring?: boolean }): Promise<Budget> => {
    const { data } = await api.post('/budgets', budget)
    return data
  },
  update: async (id: string, budget: { amount?: number; effective_month?: string }): Promise<Budget> => {
    const { data } = await api.patch(`/budgets/${id}`, budget)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/budgets/${id}`)
  },
  comparison: async (month?: string): Promise<BudgetVsActual[]> => {
    const { data } = await api.get('/budgets/comparison', { params: { month } })
    return normalizeBudgetComparisonRows(data)
  },
  suggestions: async (month: string, months: number): Promise<BudgetSuggestionResponse> => {
    const { data } = await api.get('/budgets/suggestions', { params: { month, months } })
    return data
  },
  createBatch: async (payload: {
    month: string
    is_recurring: boolean
    items: { category_id: string; amount: number }[]
  }): Promise<Budget[]> => {
    const { data } = await api.post('/budgets/batch', payload)
    return data
  },
  // Pinned to the workspace the preview was built from: the active one can
  // change under an open dialog when another tab switches it.
  copyMonth: async (payload: {
    source_month: string
    target_month: string
    adjustment_percentage?: number
    overwrite_existing?: boolean
  }, workspaceId?: string | null): Promise<Budget[]> => {
    const { data } = await api.post('/budgets/copy-month', payload, workspaceHeader(workspaceId))
    return data
  },
}

// Goals
export const goals = {
  list: async (status?: string): Promise<Goal[]> => {
    const { data } = await api.get('/goals', { params: { status } })
    return data
  },
  get: async (id: string): Promise<Goal> => {
    const { data } = await api.get(`/goals/${id}`)
    return data
  },
  create: async (goal: Partial<Goal>): Promise<Goal> => {
    const { data } = await api.post('/goals', goal)
    return data
  },
  update: async (id: string, goal: Partial<Goal>): Promise<Goal> => {
    const { data } = await api.patch(`/goals/${id}`, goal)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/goals/${id}`)
  },
  summary: async (limit = 3): Promise<GoalSummary[]> => {
    const { data } = await api.get('/goals/summary', { params: { limit } })
    return data
  },
}

// Dashboard
// Repeated `account_ids=a&account_ids=b` (no [] brackets) so FastAPI's
// list[UUID] query param parses them. Only attached when a filter is active.
const acctIdsParam = (accountIds?: string[]) =>
  accountIds && accountIds.length > 0
    ? { params: { account_ids: accountIds }, paramsSerializer: { indexes: null as null } }
    : {}

export const onboarding = {
  get: async (): Promise<OnboardingState> => (await api.get('/onboarding')).data,
  save: async (
    body: OnboardingAnswers & {
      business_name?: string
      source?: 'chips' | 'assistant'
      notes?: { question: string; answer: string; value?: string }[]
    },
  ): Promise<{ workspace_id: string; switched: boolean }> => (await api.post('/onboarding', body)).data,
  skip: async (): Promise<void> => {
    await api.post('/onboarding/skip')
  },
  discovery: async (): Promise<OnboardingDiscovery> => (await api.get('/onboarding/discovery')).data,
  /** The assistant reads a sentence into the tree's ids (agents on only). */
  interpret: async (text: string, audience?: string): Promise<Partial<OnboardingAnswers>> =>
    (await api.post('/agents/onboarding/interpret', { text, audience })).data,
  /** At most one question of the assistant's own, with answers to tap (agents on only). */
  followUp: async (
    body: OnboardingAnswers,
  ): Promise<{ question: string | null; suggestions: { label: string; value: string | null }[] }> =>
    (await api.post('/agents/onboarding/follow-up', body)).data,
  /** The assistant's opening message, saved as a new chat (agents on only). */
  greeting: async (signOff?: string, title?: string): Promise<{ agent_id: string; conversation_id: string }> =>
    (
      await api.post('/agents/onboarding/greeting', {
        ...(signOff ? { sign_off: signOff } : {}),
        ...(title ? { title } : {}),
      })
    ).data,
}

export const dashboard = {
  monthSheet: async (month: string, accountIds?: string[]): Promise<MonthSheet> => {
    const { data } = await api.get('/dashboard/month-sheet', { params: { month, account_ids: accountIds }, paramsSerializer: { indexes: null } })
    return data
  },
  gettingStarted: async (): Promise<GettingStartedProgress> => {
    const { data } = await api.get('/dashboard/getting-started')
    return data
  },
  summary: async (month?: string, balanceDate?: string, accountIds?: string[], assetGroupIds?: string[], accountingMode?: 'cash' | 'accrual'): Promise<DashboardSummary> => {
    const hasFilter = (accountIds && accountIds.length > 0) || (assetGroupIds && assetGroupIds.length > 0)
    const { data } = await api.get('/dashboard/summary', {
      params: {
        month, balance_date: balanceDate, accounting_mode: accountingMode,
        ...(accountIds && accountIds.length > 0 ? { account_ids: accountIds } : {}),
        ...(assetGroupIds && assetGroupIds.length > 0 ? { asset_group_ids: assetGroupIds } : {}),
      },
      ...(hasFilter ? { paramsSerializer: { indexes: null as null } } : {}),
    })
    return data
  },
  spendingByCategory: async (month?: string, accountIds?: string[]): Promise<SpendingByCategory[]> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/dashboard/spending-by-category', { params: { month, ...(extra.params ?? {}) }, ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}) })
    return data
  },
  monthlyTrend: async (months = 6, accountIds?: string[]): Promise<MonthlyTrend[]> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/dashboard/monthly-trend', { params: { months, ...(extra.params ?? {}) }, ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}) })
    return data
  },
  projectedTransactions: async (params?: { month?: string; account_id?: string; from?: string; to?: string; accounting_mode?: 'cash' | 'accrual' }): Promise<ProjectedTransaction[]> => {
    const { data } = await api.get('/dashboard/projected-transactions', { params })
    return data
  },
  balanceHistory: async (
    month?: string,
    accountIds?: string[],
    comparisonMonths?: string[],
    /** Count rows linked by reimbursements for the user's share only. On unless false. */
    netting?: boolean,
  ): Promise<BalanceHistory> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/dashboard/balance-history', {
      params: {
        month,
        ...(extra.params ?? {}),
        ...(comparisonMonths?.length ? { comparison_months: comparisonMonths } : {}),
        ...(netting === false ? { netting: false } : {}),
      },
      paramsSerializer: { indexes: null },
    })
    return data
  },
  balanceHistoryMonths: async (accountIds?: string[]): Promise<string[]> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/dashboard/balance-history/months', {
      params: extra.params,
      ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}),
    })
    return data
  },
}

function normalizeCustomBenchmark(benchmark: CustomBenchmark): CustomBenchmark {
  return {
    ...benchmark,
    components: benchmark.components.map((component) => ({
      ...component,
      weight: Number(component.weight),
    })),
  }
}

// Assets
export const assets = {
  // workspaceId pins the read to one workspace, for a caller whose cache
  // belongs to it while another tab may have switched the shared default.
  reorder: async (assetIds: string[]): Promise<void> => {
    await api.put('/assets/order', { asset_ids: assetIds })
  },
  list: async (includeArchived = false, workspaceId?: string | null): Promise<Asset[]> => {
    const { data } = await api.get('/assets', {
      params: { include_archived: includeArchived },
      ...workspaceHeader(workspaceId),
    })
    return data
  },
  archivedCount: async (): Promise<ArchivedAssetCounts> => {
    const { data } = await api.get('/assets/archived-count')
    return data
  },
  get: async (id: string): Promise<Asset> => {
    const { data } = await api.get(`/assets/${id}`)
    return data
  },
  create: async (asset: Partial<Asset> & { name: string; type: string; current_value?: number }): Promise<Asset> => {
    const { data } = await api.post('/assets', asset)
    return data
  },
  update: async (id: string, asset: Partial<Asset>, opts?: { regenerateGrowth?: boolean }): Promise<Asset> => {
    const { data } = await api.patch(`/assets/${id}`, asset, {
      params: opts?.regenerateGrowth ? { regenerate_growth: true } : undefined,
    })
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/assets/${id}`)
  },
  values: async (id: string): Promise<AssetValue[]> => {
    const { data } = await api.get(`/assets/${id}/values`)
    return data
  },
  valueTrend: async (id: string, months = 12): Promise<{ date: string; amount: number }[]> => {
    const { data } = await api.get(`/assets/${id}/value-trend`, { params: { months } })
    return data
  },
  addValue: async (id: string, value: { amount: number; date: string }): Promise<AssetValue> => {
    const { data } = await api.post(`/assets/${id}/values`, value)
    return data
  },
  // Sets that day's value, where addValue would put a second one next to it.
  setDayValue: async (id: string, value: { amount: number; date: string }): Promise<AssetValue> => {
    const { data } = await api.post(`/assets/${id}/values`, value, { params: { replace_day: true } })
    return data
  },
  archiveBatch: async (
    assetIds: string[],
    isArchived = true,
  ): Promise<{ updated_count: number; missing_ids?: string[] }> => {
    const { data } = await api.post('/assets/archive', {
      asset_ids: assetIds,
      is_archived: isArchived,
    })
    return data
  },
  backfill: async (
    id: string,
    payload: {
      purchase_date?: string
      purchase_price?: number
      values?: { date: string; amount: number }[]
      force?: boolean
      lots?: { date: string; amount: number }[]
      overwrite_purchase_fields?: boolean
      replace_valuations?: boolean
    },
  ): Promise<{ asset: Asset; values_created: number }> => {
    const { data } = await api.post(`/assets/${id}/backfill`, payload)
    return data
  },
  deleteValue: async (valueId: string): Promise<void> => {
    await api.delete(`/assets/values/${valueId}`)
  },
  portfolioTrend: async (): Promise<{ assets: { id: string; name: string; display_name: string | null; type: string; group_id: string | null }[]; trend: Record<string, unknown>[]; total: number }> => {
    const { data } = await api.get('/assets/portfolio-trend')
    return data
  },
  portfolioInvested: async (assetGroupIds?: string[] | null): Promise<PortfolioInvestedPoint[]> => {
    const hasGroups = assetGroupIds != null && assetGroupIds.length > 0
    const { data } = await api.get('/assets/portfolio-invested', {
      params: hasGroups ? { asset_group_ids: assetGroupIds } : {},
      paramsSerializer: { indexes: null as null },
    })
    return data
  },
  benchmarkSearch: async (q: string, limit = 15): Promise<BenchmarkMatch[]> => {
    const { data } = await api.get('/assets/benchmarks/search', { params: { q, limit } })
    return data
  },
  listCustomBenchmarks: async (workspaceId?: string | null): Promise<CustomBenchmark[]> => {
    const { data } = await api.get<CustomBenchmark[]>(
      '/assets/benchmarks/custom',
      workspaceHeader(workspaceId),
    )
    return data.map(normalizeCustomBenchmark)
  },
  createCustomBenchmark: async (
    payload: CustomBenchmarkInput,
    workspaceId?: string | null,
  ): Promise<CustomBenchmark> => {
    const { data } = await api.post<CustomBenchmark>(
      '/assets/benchmarks/custom',
      payload,
      workspaceHeader(workspaceId),
    )
    return normalizeCustomBenchmark(data)
  },
  updateCustomBenchmark: async (
    id: string,
    payload: CustomBenchmarkInput,
    workspaceId?: string | null,
  ): Promise<CustomBenchmark> => {
    const { data } = await api.patch<CustomBenchmark>(
      `/assets/benchmarks/custom/${id}`,
      payload,
      workspaceHeader(workspaceId),
    )
    return normalizeCustomBenchmark(data)
  },
  deleteCustomBenchmark: async (id: string, workspaceId?: string | null): Promise<void> => {
    await api.delete(`/assets/benchmarks/custom/${id}`, workspaceHeader(workspaceId))
  },
  performance: async (
    benchmarks: BenchmarkMatch[],
    period: PortfolioPerformancePeriod,
    assetGroupIds?: string[] | null,
    selectedAssetGroupIds?: string[],
    assetIds?: string[],
    workspaceId?: string | null,
    method: PerformanceMethod = 'twr',
    includeHoldings = false,
    startDate?: string,
    endDate?: string,
  ): Promise<PortfolioPerformance> => {
    const hasGroups = assetGroupIds != null && assetGroupIds.length > 0
    const { data } = await api.get('/assets/performance', {
      ...workspaceHeader(workspaceId),
      params: {
        ...(benchmarks.length
          ? {
              provider: benchmarks.map((item) => item.provider),
              benchmark: benchmarks.map((item) => item.symbol),
            }
          : {}),
        period,
        method,
        ...(includeHoldings ? { include_holdings: true } : {}),
        ...(hasGroups ? { asset_group_ids: assetGroupIds } : {}),
        ...(selectedAssetGroupIds?.length
          ? { selected_asset_group_ids: selectedAssetGroupIds }
          : {}),
        ...(assetIds?.length ? { asset_ids: assetIds } : {}),
        ...(startDate ? { start_date: startDate } : {}),
        ...(endDate ? { end_date: endDate } : {}),
      },
      paramsSerializer: { indexes: null as null },
    })
    return data
  },
  tradeImport: async (workspaceId?: string | null): Promise<HoldingTradeImport> => {
    const { data } = await api.get('/assets/performance/trade-import', workspaceHeader(workspaceId))
    return data
  },
  enableTradeImport: async (workspaceId?: string | null): Promise<HoldingTradeImport> => {
    const { data } = await api.post(
      '/assets/performance/trade-import',
      undefined,
      workspaceHeader(workspaceId),
    )
    return data
  },
  marketSearch: async (q: string, limit = 15, currency?: string): Promise<MarketSymbolMatch[]> => {
    const { data } = await api.get('/assets/market/search', {
      params: { q, limit, ...(currency ? { currency } : {}) },
    })
    return data
  },
  marketQuote: async (symbol: string): Promise<MarketSymbolQuote> => {
    const { data } = await api.get('/assets/market/quote', { params: { symbol } })
    return data
  },
  refreshPrice: async (id: string): Promise<Asset> => {
    const { data } = await api.post(`/assets/${id}/refresh-price`)
    return data
  },
  refreshPrices: async (workspaceId?: string | null): Promise<AssetPriceRefreshResult> => {
    try {
      const { data } = await api.post('/assets/refresh-prices', undefined, workspaceHeader(workspaceId))
      return data
    } catch (error) {
      // A 429 can arrive after the provider answered for part of the portfolio
      // and the service committed those prices. The response interceptor only
      // signals on success, so tell the other tabs here; the tab that asked
      // still gets the error and refetches with its own counters.
      const response = (error as { response?: { status?: number; data?: { detail?: { refreshed?: number } } } }).response
      if (response?.status === 429 && Number(response.data?.detail?.refreshed ?? 0) > 0) {
        markDataChanged()
      }
      throw error
    }
  },
  // Price a bank-synced holding from the market under `ticker`.
  linkTicker: async (id: string, ticker: string): Promise<Asset> => {
    const { data } = await api.post(`/assets/${id}/link-ticker`, { ticker })
    return data
  },
  // Value a bank-synced holding by what the bank reports again.
  unlinkTicker: async (id: string): Promise<Asset> => {
    const { data } = await api.delete(`/assets/${id}/link-ticker`)
    return data
  },
  // Transaction ledger (issue #235)
  transactions: async (id: string): Promise<AssetTransaction[]> => {
    const { data } = await api.get(`/assets/${id}/transactions`)
    return data
  },
  allTransactions: async (params?: { ticker?: string; kind?: 'buy' | 'sell' }): Promise<AssetTransaction[]> => {
    const { data } = await api.get('/assets/transactions', { params })
    return data
  },
  addTransaction: async (
    id: string,
    tx:
      | { kind: 'buy' | 'sell'; quantity: number; price: number; fee?: number; date: string; notes?: string }
      | { kind: 'split'; old_units: number; new_units: number; date: string; notes?: string },
  ): Promise<Asset> => {
    const { data } = await api.post(`/assets/${id}/transactions`, tx)
    return data
  },
  updateTransaction: async (
    txId: string,
    tx: Partial<{ kind: 'buy' | 'sell' | 'split'; quantity: number; price: number; fee: number; old_units: number; new_units: number; date: string; notes: string }>,
  ): Promise<Asset> => {
    const { data } = await api.patch(`/assets/transactions/${txId}`, tx)
    return data
  },
  deleteTransaction: async (txId: string): Promise<Asset> => {
    const { data } = await api.delete(`/assets/transactions/${txId}`)
    return data
  },
  splitSuggestions: async (): Promise<AssetSplitSuggestion[]> => {
    const { data } = await api.get('/assets/split-suggestions')
    return data
  },
  /** Records the suggested split, or the ratio and date the user edited it to. */
  acceptSplitSuggestion: async (
    id: string,
    edit?: { old_units: number; new_units: number; date: string },
  ): Promise<Asset> => {
    const { data } = await api.post(`/assets/split-suggestions/${id}/accept`, edit ?? {})
    return data
  },
  dismissSplitSuggestion: async (id: string): Promise<void> => {
    await api.post(`/assets/split-suggestions/${id}/dismiss`)
  },
  incomes: async (assetId: string): Promise<AssetIncomeList> => {
    const { data } = await api.get(`/assets/${assetId}/incomes`)
    return data
  },
  /** Income received by month, type and holding, since `startDate` (all of it when left out). */
  incomeSummary: async ({ startDate, assetGroupIds, workspaceId }: {
    startDate?: string
    assetGroupIds?: string[] | null
    /** The workspace the answer is cached under, which another browser tab can switch away from. */
    workspaceId: string
  }): Promise<AssetIncomeSummary> => {
    const { data } = await api.get('/assets/incomes/summary', {
      ...workspaceHeader(workspaceId),
      params: {
        start_date: startDate,
        asset_group_ids: assetGroupIds?.length ? assetGroupIds : undefined,
      },
      paramsSerializer: { indexes: null as null },
    })
    return data
  },
  createIncome: async (assetId: string, income: AssetIncomeInput): Promise<AssetIncome> => {
    const { data } = await api.post(`/assets/${assetId}/incomes`, income)
    return data
  },
  updateIncome: async (incomeId: string, income: Partial<AssetIncomeInput>): Promise<AssetIncome> => {
    const { data } = await api.patch(`/assets/incomes/${incomeId}`, income)
    return data
  },
  deleteIncome: async (incomeId: string): Promise<void> => {
    await api.delete(`/assets/incomes/${incomeId}`)
  },
  incomeLinks: async (transactionId: string): Promise<TransactionAssetLinks> => {
    const { data } = await api.get(`/assets/income-links/${transactionId}`)
    return data
  },
  /** Link several credits, each whole, to one holding. */
  linkCredits: async (
    transactionIds: string[],
    { asset_id, ...link }: AssetLinkAction,
  ): Promise<{ updated: number; skipped: number; no_rate: string[] }> => {
    const { data } = await api.post(`/assets/${asset_id}/income-links`, { transaction_ids: transactionIds, ...link })
    return data
  },
  replaceIncomeLinks: async (
    transactionId: string,
    links: AssetIncomeLinkInput[],
    version?: string,
  ): Promise<TransactionAssetLinks> => {
    const { data } = await api.put(`/assets/income-links/${transactionId}`, { links, version })
    return data
  },
  buy: async (
    tx: { ticker: string; quantity: number; price: number; fee?: number; date: string; name?: string; group_id?: string | null; notes?: string },
  ): Promise<Asset> => {
    const { data } = await api.post('/assets/buy', tx)
    return data
  },
  previewImport: async (
    file: File,
    options?: { column_mapping?: Record<string, string>; date_format?: string; group_id?: string | null },
  ): Promise<AssetImportPreview> => {
    const formData = new FormData()
    formData.append('file', file)
    if (options?.date_format) formData.append('date_format', options.date_format)
    if (options?.group_id) formData.append('group_id', options.group_id)
    if (options?.column_mapping && Object.keys(options.column_mapping).length > 0) {
      formData.append('column_mapping', JSON.stringify(options.column_mapping))
    }
    const { data } = await api.post('/assets/import/preview', formData, readOnly)
    return data
  },
  importOrders: async (
    orders: AssetOrderImport[],
    group_id?: string | null,
    filename?: string,
  ): Promise<AssetImportResult> => {
    const { data } = await api.post('/assets/import', { orders, group_id: group_id || null, filename })
    return data
  },
  importTemplate: async (): Promise<void> => {
    const { data } = await api.get('/assets/import/template', { responseType: 'blob' })
    const url = URL.createObjectURL(new Blob([data], { type: 'text/csv;charset=utf-8;' }))
    const a = document.createElement('a')
    a.href = url
    a.download = 'securo-asset-orders.csv'
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
  },
}

// Asset Groups ("wallets")
export const assetGroups = {
  list: async (workspaceId?: string | null): Promise<AssetGroup[]> => {
    const { data } = await api.get('/asset-groups', workspaceHeader(workspaceId))
    return data
  },
  create: async (group: Partial<AssetGroup> & { name: string }): Promise<AssetGroup> => {
    const { data } = await api.post('/asset-groups', group)
    return data
  },
  update: async (id: string, group: Partial<AssetGroup>): Promise<AssetGroup> => {
    const { data } = await api.patch(`/asset-groups/${id}`, group)
    return data
  },
  reorder: async (groupIds: string[]): Promise<void> => {
    await api.put('/asset-groups/order', { group_ids: groupIds })
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/asset-groups/${id}`)
  },
}

// Collections — user-defined account groups for filtering (issue #105)
export const collections = {
  list: async (): Promise<Collection[]> => {
    const { data } = await api.get('/collections')
    return data
  },
  create: async (payload: { name: string; icon?: string; color?: string; account_ids?: string[]; wallet_ids?: string[] }): Promise<Collection> => {
    const { data } = await api.post('/collections', payload)
    return data
  },
  update: async (id: string, payload: Partial<{ name: string; icon: string; color: string; position: number; account_ids: string[]; wallet_ids: string[] }>): Promise<Collection> => {
    const { data } = await api.patch(`/collections/${id}`, payload)
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/collections/${id}`)
  },
}

// Reports
export const reports = {
  netWorth: async (
    months = 12,
    interval = 'monthly',
    accountIds?: string[],
    assetGroupIds?: string[],
    period?: 'ytd',
    startDate?: string,
    endDate?: string,
  ): Promise<ReportResponse> => {
    const hasFilter = (accountIds && accountIds.length > 0) || (assetGroupIds && assetGroupIds.length > 0)
    const { data } = await api.get('/reports/net-worth', {
      params: {
        months, interval, period,
        ...(startDate && endDate ? { start_date: startDate, end_date: endDate } : {}),
        ...(accountIds && accountIds.length > 0 ? { account_ids: accountIds } : {}),
        ...(assetGroupIds && assetGroupIds.length > 0 ? { asset_group_ids: assetGroupIds } : {}),
      },
      ...(hasFilter ? { paramsSerializer: { indexes: null as null } } : {}),
    })
    return data
  },
  // `days` requests an exact rolling window ending today, instead of the
  // month-aligned window `months` produces. `startDate`/`endDate` (both
  // required together) pin the window to an explicit calendar range and
  // override the preset selectors on the backend.
  incomeExpenses: async (
    months = 12,
    interval = 'monthly',
    accountIds?: string[],
    period?: 'ytd',
    days?: number,
    startDate?: string,
    endDate?: string,
    // A preset sent as explicit dates (This Month, a window stepped back)
    // keeps its projections; a custom range is actuals only.
    includeForecasts = false,
  ): Promise<ReportResponse> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/reports/income-expenses', {
      params: {
        months, interval, period, days,
        ...(startDate && endDate
          ? { start_date: startDate, end_date: endDate, ...(includeForecasts ? { include_forecasts: true } : {}) }
          : {}),
        ...(extra.params ?? {}),
      },
      ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}),
    })
    return data
  },
  cashFlow: async (months = 6, interval = 'daily', baseline = false, accountIds?: string[]): Promise<ReportResponse> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/reports/cash-flow', { params: { months, interval, baseline, ...(extra.params ?? {}) }, ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}) })
    return data
  },
  // The cash flow report with one projected payment moved. A POST so the
  // amount and dates travel in the body, not in a logged query string.
  // workspaceId pins the request to the workspace the form was filled in.
  cashFlowScenario: async (
    body: { months: number; interval: string; baseline: boolean; account_ids?: string[] } & CashFlowTimingChange,
    workspaceId?: string | null,
  ): Promise<ReportResponse> => {
    const { data } = await api.post('/reports/cash-flow/scenario', body, {
      ...readOnly,
      ...workspaceHeader(workspaceId),
    })
    return data
  },
  // `month` is "YYYY-MM"; the response covers it and the `months - 1` before it.
  categoryStatement: async (month: string, months: number, accountIds?: string[]): Promise<CategoryStatementResponse> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get('/reports/category-statement', { params: { month, months, ...(extra.params ?? {}) }, ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}) })
    return data
  },
  // Oldest and newest transaction dates in the workspace (opening
  // balances excluded). The reports page builds its year picker from
  // these bounds (issue #765).
  /**
   * A report an installed plugin declares, or (on the dashboard) one of its
   * widgets (ADR 0034); `pluginId` is "owner/name".
   */
  plugin: async (
    pluginId: string,
    key: string,
    startDate: string,
    endDate: string,
    accountIds?: string[],
    surface: 'reports' | 'dashboard' = 'reports',
  ): Promise<PluginReportResponse> => {
    const extra = acctIdsParam(accountIds)
    const { data } = await api.get(`/${surface}/plugins/${pluginId}/${encodeURIComponent(key)}`, {
      params: { start_date: startDate, end_date: endDate, ...(extra.params ?? {}) },
      ...(extra.paramsSerializer ? { paramsSerializer: extra.paramsSerializer } : {}),
    })
    return data
  },
  dataRange: async (): Promise<{ min_date: string | null; max_date: string | null }> => {
    const { data } = await api.get('/reports/data-range')
    return data
  },
}

// Currencies
export const currencies = {
  list: async (): Promise<{ code: string; symbol: string; name: string; flag: string }[]> => {
    const { data } = await api.get('/currencies')
    return data
  },
}

// FX Rates
export const fxRates = {
  refresh: async (): Promise<{ synced: boolean; rates_count: number; date: string }> => {
    const { data } = await api.post('/fx-rates/refresh')
    return data
  },
  status: async (): Promise<{ last_sync_date: string | null; total_rates: number; fx_sync_mode: string; configured: boolean }> => {
    const { data } = await api.get('/fx-rates/status')
    return data
  },
}

// Import Logs
export const importLogs = {
  list: async (): Promise<ImportLog[]> => {
    const { data } = await api.get('/import-logs')
    return data
  },
  delete: async (id: string): Promise<void> => {
    await api.delete(`/import-logs/${id}`)
  },
}

// Settings
export const settings = {
  attachments: async (): Promise<{ allowed_extensions: string[]; max_file_size_mb: number; max_attachments_per_transaction: number }> => {
    const { data } = await api.get('/settings/attachments')
    return data
  },
}

// Backup
export type BackupContent = 'configuration' | 'data' | 'both'
export type BackupRestoreMode = 'new_workspace' | 'current_workspace'

export interface BackupConfig {
  scheduled_enabled: boolean
  storage_shared: boolean
  schedule: 'daily' | 'weekly'
  content: BackupContent
  retention_count: number
  retention_days: number | null
  last_run_at: string | null
  next_run_at: string | null
}

export interface BackupItem {
  id: string
  filename: string
  size_bytes: number
  created_at: string
  workspace_id: string | null
  workspace_name: string | null
  content: BackupContent
  entity_counts: Record<string, number>
}

export interface BackupPreview {
  valid: boolean
  format_version: string | null
  export_date: string | null
  workspace_id: string | null
  workspace_name: string | null
  content: BackupContent
  entity_counts: Record<string, number>
  warnings: string[]
}

export interface BackupRestoreResult {
  workspace_id: string
  workspace_name: string
  mode: BackupRestoreMode
  content: BackupContent
  restored_counts: Record<string, number>
  warnings: string[]
}

export type BackupConfigUpdate = Partial<Omit<BackupConfig, 'last_run_at' | 'next_run_at'>>

function downloadBlob(data: BlobPart, filename: string) {
  const blob = new Blob([data], { type: 'application/zip' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}

function filenameFromDisposition(disposition?: string): string | null {
  const match = disposition?.match(/filename="?([^";]+)"?/i)
  return match?.[1] ?? null
}

export const backup = {
  getConfig: async (): Promise<BackupConfig> => {
    const { data } = await api.get('/backups/config')
    return data
  },
  updateConfig: async (payload: BackupConfigUpdate): Promise<BackupConfig> => {
    const { data } = await api.put('/backups/config', payload)
    return data
  },
  list: async (): Promise<BackupItem[]> => {
    const { data } = await api.get('/backups')
    return data
  },
  run: async (content?: BackupContent): Promise<BackupItem> => {
    const { data } = await api.post('/backups/run', content ? { content } : {})
    return data
  },
  previewUpload: async (file: File, password?: string): Promise<BackupPreview> => {
    const form = new FormData()
    form.append('file', file)
    if (password) form.append('password', password)
    const { data } = await api.post('/backups/preview-upload', form)
    return data
  },
  restoreUpload: async (
    file: File,
    payload: {
      content: BackupContent
      mode: BackupRestoreMode
      confirmation?: string
      password?: string
    },
  ): Promise<BackupRestoreResult> => {
    const form = new FormData()
    form.append('file', file)
    form.append('content', payload.content)
    form.append('mode', payload.mode)
    if (payload.confirmation) form.append('confirmation', payload.confirmation)
    if (payload.password) form.append('password', payload.password)
    const { data } = await api.post('/backups/restore-upload', form)
    return data
  },
  previewStored: async (id: string): Promise<BackupPreview> => {
    const { data } = await api.get(`/backups/${id}/preview`)
    return data
  },
  restoreStored: async (
    id: string,
    payload: { content: BackupContent; mode: BackupRestoreMode; confirmation?: string },
  ): Promise<BackupRestoreResult> => {
    const { data } = await api.post(`/backups/${id}/restore`, payload)
    return data
  },
  downloadStored: async (id: string): Promise<void> => {
    const response = await api.get(`/backups/${id}/download`, { responseType: 'blob' })
    const filename = filenameFromDisposition(response.headers['content-disposition']) ?? `${id}.zip`
    downloadBlob(response.data, filename)
  },
  download: async (content: BackupContent = 'both'): Promise<void> => {
    const { data } = await api.get('/export/backup', { params: { content }, responseType: 'blob' })
    downloadBlob(data, `securo-backup-${new Date().toISOString().slice(0, 10)}.zip`)
  },
  /** Send the optional password in the body so it never enters URL logs. */
  downloadProtected: async (password?: string): Promise<void> => {
    const { data } = await api.post(
      '/export/backup',
      password ? { password } : {},
      { ...readOnly, responseType: 'blob' },
    )
    downloadBlob(data, `securo-backup-${new Date().toISOString().slice(0, 10)}.zip`)
  },
}

// Accountant export: the categorized transactions and the profit and loss of
// one period, as two CSV files inside a zip. Business workspaces only.
export const accountantExport = {
  download: async (startDate: string, endDate: string): Promise<void> => {
    const { data, headers } = await api.get('/export/accountant', {
      params: { start_date: startDate, end_date: endDate },
      responseType: 'blob',
    })
    const blob = new Blob([data], { type: 'application/zip' })
    const url = URL.createObjectURL(blob)
    // The server names the file after the workspace and the period; fall
    // back to the same shape when the header isn't readable.
    const disposition = String(headers['content-disposition'] ?? '')
    const filename = /filename="?([^";]+)"?/.exec(disposition)?.[1]
    const a = document.createElement('a')
    a.href = url
    a.download = filename ?? `securo-accountant-${startDate}_${endDate}.zip`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
  },
}

// Admin

/** What the admin screen may change on this instance (ADR 0045). */
export interface InstanceMode {
  managed: boolean
  locked_settings: string[]
  locked_providers: boolean
}

export interface ProviderSettingStatus {
  name: string
  configured: boolean
  can_store_secrets: boolean
  /** The fields a workspace can replace with its own, when the provider takes them. */
  workspace_fields?: string[] | null
  fields: Record<string, {
    configured: boolean
    source: 'app' | 'environment' | 'none'
    invalid: boolean
    environment_configured: boolean
  }>
  /** Callback URL to register with the provider, derived from the server URL. */
  redirect_uri?: string | null
}

/** The signed-in member's own provider account in this workspace. */
export interface OwnProviderCredentialStatus {
  provider: string
  fields: string[]
  has_credentials: boolean
  invalid: boolean
  /** Whether there is a client to fall back to without their own. */
  shared_available: boolean
  can_store_secrets: boolean
}

export interface MemberProviderCredentialStatus {
  user_id: string
  email: string
  /** Connections under this member's own account. */
  connections: number
  has_credentials: boolean
  invalid: boolean
}

export interface WorkspaceProviderCredentialStatus {
  workspace_id: string
  name: string
  creator_email: string | null
  connections: number
  has_credentials: boolean
  invalid: boolean
  members: MemberProviderCredentialStatus[]
  /** Someone outside the members works in it too, under the workspace's account. */
  has_manager: boolean
}

export interface TimezoneSetting {
  /** The timezone in use, after fallbacks. */
  timezone: string
  /** What an administrator saved, valid or not; null when nothing is saved. */
  saved: string | null
  /** Where the application lands without a saved value. */
  fallback: string
  available: string[]
}

export interface EmailTemplate {
  subject: string
  body: string
}

/** How the recovery email is set up, and the templates it would use. */
export interface EmailState {
  enabled: boolean
  provider: 'smtp' | 'resend'
  /** The From address; read-only, it comes from the server environment. */
  sender: string
  /** The recovery message, keyed by language: 'en' and 'pt'. */
  templates: Record<string, EmailTemplate>
  /** The message an operator-opened account gets to set its first password. */
  first_access_templates: Record<string, EmailTemplate>
}

export type EmailTemplateSets = Pick<EmailState, 'templates' | 'first_access_templates'>

export const financialMonths = {
  /** The calendars a rule can avoid; unlike the recurring route, open with that module off. */
  holidayCalendars: async (): Promise<HolidayCalendarCountry[]> => {
    const { data } = await api.get('/financial-months/holiday-calendars')
    return data
  },
  /**
   * The financial months a rule produces over a range of years (ADR 0105). The
   * answer depends on the rule alone, so the server and the browser both keep it.
   */
  window: async (rule: FinancialMonthRule, fromYear: number, toYear: number): Promise<FinancialMonthWindow> => {
    const { data } = await api.get('/financial-months', {
      params: {
        mode: rule.mode,
        day: rule.day,
        shift_to_banking_day: rule.shiftToBankingDay,
        holiday_calendar: rule.holidayCalendar ?? undefined,
        from_year: fromYear,
        to_year: toYear,
      },
    })
    return data
  },
}

export const timezones = {
  list: async (): Promise<{ default: string; available: string[] }> => {
    const { data } = await api.get('/timezones')
    return data
  },
}

export const admin = {
  listUsers: async (params?: { search?: string; page?: number; limit?: number }): Promise<AdminUserList> => {
    const { data } = await api.get('/admin/users', { params })
    return data
  },
  getUser: async (id: string): Promise<AdminUser> => {
    const { data } = await api.get(`/admin/users/${id}`)
    return data
  },
  createUser: async (user: { email: string; password: string; is_superuser?: boolean; preferences?: Record<string, unknown> }): Promise<AdminUser> => {
    const { data } = await api.post('/admin/users', user)
    return data
  },
  /** Changing an account needs a reason, and it is logged (ADR 0042). */
  updateUser: async (id: string, user: { reason: string; email?: string; is_active?: boolean; is_superuser?: boolean; preferences?: Record<string, unknown> }): Promise<AdminUser> => {
    const { data } = await api.patch(`/admin/users/${id}`, user)
    return data
  },
  deleteUser: async (id: string, reason: string): Promise<void> => {
    await api.delete(`/admin/users/${id}`, { params: { reason } })
  },
  accessLog: async (params?: { user_id?: string; page?: number; limit?: number }): Promise<AdminAccessLogList> => {
    const { data } = await api.get('/admin/access-log', { params })
    return data
  },
  instanceMode: async (): Promise<InstanceMode> => {
    const { data } = await api.get('/admin/instance-mode')
    return data
  },
  listWorkspaces: async (params?: { search?: string; page?: number; limit?: number }): Promise<AdminWorkspaceList> => {
    const { data } = await api.get('/admin/workspaces', { params })
    return data
  },
  updateWorkspaceStatus: async (
    id: string,
    status: WorkspaceStatus,
    reason: string,
  ): Promise<AdminWorkspace> => {
    const { data } = await api.patch(`/admin/workspaces/${id}/status`, { status, reason })
    return data
  },
  providerSettings: async (): Promise<ProviderSettingStatus[]> => {
    const { data } = await api.get('/admin/provider-settings')
    return data
  },
  emailState: async (): Promise<EmailState> => {
    const { data } = await api.get('/admin/email')
    return data
  },
  /** Replace both template sets; an empty set restores its built-in text. */
  updateEmailTemplates: async (sets: EmailTemplateSets): Promise<EmailState> => {
    const { data } = await api.put('/admin/email', {
      templates: sets.templates,
      first_access_templates: sets.first_access_templates,
    })
    return data
  },
  updateProviderSettings: async (
    provider: string,
    values: Record<string, string | boolean | null>,
  ): Promise<ProviderSettingStatus> => {
    const { data } = await api.patch(`/admin/provider-settings/${encodeURIComponent(provider)}`, { values })
    return data
  },
  workspaceProviderCredentials: async (provider: string): Promise<WorkspaceProviderCredentialStatus[]> => {
    const { data } = await api.get(`/admin/provider-settings/${encodeURIComponent(provider)}/workspaces`)
    return data
  },
  setWorkspaceProviderCredentials: async (provider: string, workspaceId: string, values: Record<string, string>): Promise<void> => {
    await api.put(
      `/admin/provider-settings/${encodeURIComponent(provider)}/workspaces/${encodeURIComponent(workspaceId)}`,
      { values },
    )
  },
  removeWorkspaceProviderCredentials: async (provider: string, workspaceId: string): Promise<void> => {
    await api.delete(`/admin/provider-settings/${encodeURIComponent(provider)}/workspaces/${encodeURIComponent(workspaceId)}`)
  },
  setMemberProviderCredentials: async (provider: string, workspaceId: string, userId: string, values: Record<string, string>): Promise<void> => {
    await api.put(
      `/admin/provider-settings/${encodeURIComponent(provider)}/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}`,
      { values },
    )
  },
  removeMemberProviderCredentials: async (provider: string, workspaceId: string, userId: string): Promise<void> => {
    await api.delete(
      `/admin/provider-settings/${encodeURIComponent(provider)}/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}`,
    )
  },
  getSetting: async (key: string): Promise<AppSetting> => {
    const { data } = await api.get(`/admin/settings/${key}`)
    return data
  },
  updateSetting: async (key: string, value: string): Promise<AppSetting> => {
    const { data } = await api.patch(`/admin/settings/${key}`, { value })
    return data
  },
  deleteSetting: async (key: string): Promise<void> => {
    await api.delete(`/admin/settings/${key}`)
  },
  timezone: async (): Promise<TimezoneSetting> => {
    const { data } = await api.get('/admin/timezone')
    return data
  },
  registrationStatus: async (): Promise<{ enabled: boolean }> => {
    const { data } = await api.get('/admin/registration-status')
    return data
  },
  accountingMode: async (): Promise<{ mode: 'cash' | 'accrual' }> => {
    const { data } = await api.get('/admin/accounting-mode')
    return data
  },
  numberFormat: async (): Promise<{ format: NumberFormat }> => {
    const { data } = await api.get('/admin/number-format')
    return data
  },
  dateFormat: async (): Promise<{ format: DateFormat }> => {
    const { data } = await api.get('/admin/date-format')
    return data
  },
  defaultColors: async (): Promise<{ light: string | null; dark: string | null }> => {
    const { data } = await api.get('/admin/default-colors')
    return data
  },
}

// How someone arranged the dashboard and the reports in this workspace;
// null is Securo's default arrangement.
export interface UiLayouts {
  dashboard: LayoutItem[] | null
  reports: LayoutItem[] | null
}

function workspaceHeader(workspaceId?: string | null) {
  return workspaceId ? { headers: { 'X-Workspace-Id': workspaceId } } : undefined
}

export const uiLayouts = {
  get: async (workspaceId?: string | null): Promise<UiLayouts> => {
    const { data } = await api.get('/ui/layouts', workspaceHeader(workspaceId))
    return data
  },
  // `workspaceId` pins a read or a write to one workspace, whatever the active
  // one is when it goes out (a queued save, another tab switching).
  save: async (surface: 'dashboard' | 'reports', items: LayoutItem[], workspaceId?: string | null): Promise<void> => {
    await api.put(`/ui/layouts/${surface}`, { items }, workspaceHeader(workspaceId))
  },
  reset: async (surface: 'dashboard' | 'reports', workspaceId?: string | null): Promise<void> => {
    await api.delete(`/ui/layouts/${surface}`, workspaceHeader(workspaceId))
  },
}

// Reading a notification changes nothing other tabs show.
export type NotificationFilter = 'open' | 'unread' | 'all'

export const notifications = {
  list: async (
    params: { status?: NotificationFilter; limit?: number; offset?: number } = {},
  ): Promise<AppNotificationList> => {
    const { data } = await api.get('/notifications', { params })
    return data
  },
  preferences: async (): Promise<NotificationPreference[]> => {
    const { data } = await api.get('/notifications/preferences')
    return data
  },
  // `workspaceId` pins the write: it may wait in line while another tab switches workspace.
  setPreference: async (change: {
    kind: AppNotificationKind | PluginNotificationKind
    channel: string
    enabled: boolean
    workspaceId?: string
  }): Promise<void> => {
    await api.put(
      `/notifications/preferences/${change.kind}/${change.channel}`,
      { enabled: change.enabled },
      { ...readOnly, ...workspaceHeader(change.workspaceId) },
    )
  },
  markRead: async (id: string): Promise<void> => {
    await api.post(`/notifications/${id}/read`, undefined, readOnly)
  },
  markAllRead: async (): Promise<void> => {
    await api.post('/notifications/read-all', undefined, readOnly)
  },
}

// Global search (powers the command palette)
export type SearchHitType =
  | 'transaction'
  | 'account'
  | 'payee'
  | 'category'
  | 'goal'
  | 'asset'
  | 'fiscal_document'

export interface SearchHit {
  type: SearchHitType
  id: string
  label: string
  subtitle: string | null
  amount: number | null
  currency: string | null
  date: string | null
  icon: string | null
  color: string | null
  meta: Record<string, unknown>
}

export const search = {
  query: async (q: string, limit = 5): Promise<SearchHit[]> => {
    if (!q.trim()) return []
    const { data } = await api.get('/search', { params: { q, limit } })
    return data.results as SearchHit[]
  },
}

// App-level feature flags (whether optional modules like agents are mounted)
export interface AppInfo {
  features: { agents: boolean; tesouro_direto?: boolean; performance_benchmarks?: boolean; plugins?: boolean; document_ai?: boolean; voice_input?: boolean; category_fallback?: boolean; category_fallback_settings?: boolean; fiscal_documents?: boolean; managed?: boolean }
  /** The operator's page for the account holder's subscription; only a hosted instance sends one. */
  account_management_url?: string | null
}

// Filling in a holding's values before it was added (ADR 0080).
export const priceHistory = {
  gaps: async (): Promise<PriceHistoryGaps> => {
    const { data } = await api.get('/price-history/gaps')
    return data
  },
  /** Fill from a market symbol's closes or, for fixed income, from its rate. */
  fill: async (assetId: string, source: string | AccrualRate): Promise<PriceHistoryFillResult> => {
    const body = typeof source === 'string' ? { symbol: source } : { rate: source }
    const { data } = await api.post(`/price-history/assets/${assetId}/fill`, body)
    return data
  },
  remove: async (assetId: string): Promise<{ removed: number }> => {
    const { data } = await api.delete(`/price-history/assets/${assetId}`)
    return data
  },
}

export const info = {
  get: async (): Promise<AppInfo> => {
    const { data } = await api.get('/info')
    return data
  },
}

// What happens to a transaction no rule categorized (ADR 0076) -- only
// reachable when info.features.category_fallback === true.
export type CategoryFallbackMode = 'suggest' | 'apply'

export interface CategoryFallback {
  agent_id: string | null
  mode: CategoryFallbackMode
  agents: { id: string; name: string; model: string | null }[]
  /** Name of the picked agent, also when it belongs to another member. */
  agent_name: string | null
  agent_is_mine: boolean
  /** Uncategorized transactions the agent has not read yet. */
  waiting: number
  /** Of those, the ones from before the agent was picked: read only on request. */
  older: number
  /** Suggestions waiting for a person. */
  pending: number
  last_run_at: string | null
}

export interface CategorySuggestion {
  transaction_id: string
  description: string
  payee: string | null
  date: string
  amount: string
  type: 'debit' | 'credit'
  currency: string
  category_id: string
  category_name: string
  confidence: number | null
}

/** An uncategorized transaction with a description like another's. */
export interface SimilarTransaction {
  transaction_id: string
  description: string
  payee: string | null
  date: string
  amount: string
  type: 'debit' | 'credit'
  currency: string
  suggested_category_id: string | null
}

export interface CategoryRuleHint {
  field: 'payee_id' | 'payee' | 'description'
  value: string
  label: string
  category_id: string
  category_name: string
  count: number
}

export const categoryFallback = {
  get: async (): Promise<CategoryFallback> => (await api.get('/category-fallback')).data,
  update: async (body: { agent_id: string | null; mode: CategoryFallbackMode }): Promise<CategoryFallback> =>
    (await api.put('/category-fallback', body)).data,
  runNow: async (): Promise<{ queued: boolean }> => (await api.post('/category-fallback/run')).data,
  /** Suggestions waiting for a person, shown in Rules > Waiting for you. */
  suggestions: async (): Promise<CategorySuggestion[]> => (await api.get('/category-fallback/suggestions')).data,
  accept: async (transactionIds: string[]): Promise<{ changed: number; rule_hints: CategoryRuleHint[] }> =>
    (await api.post('/category-fallback/suggestions/accept', { transaction_ids: transactionIds })).data,
  reject: async (transactionIds: string[]): Promise<{ rejected: number }> =>
    (await api.post('/category-fallback/suggestions/reject', { transaction_ids: transactionIds })).data,
  /** File each transaction under the category the person chose: the agent's or another. */
  decide: async (
    decisions: { transaction_id: string; category_id: string }[],
  ): Promise<{ changed: number; rule_hints: CategoryRuleHint[] }> =>
    (await api.post('/category-fallback/suggestions/decide', { decisions })).data,
  /** The newest similar ones, at most 499, and how many there are in all. */
  similar: async (transactionId: string): Promise<{ transactions: SimilarTransaction[]; total: number }> =>
    (await api.get(`/category-fallback/suggestions/${transactionId}/similar`)).data,
}

// Document reading -- only reachable when info.features.document_ai === true.
export const documentAi = {
  status: async (): Promise<DocumentAiStatus> => {
    const { data } = await api.get('/document-ai/status')
    return data
  },
  getSettings: async (): Promise<DocumentAiSettings> => {
    const { data } = await api.get('/document-ai/settings')
    return data
  },
  updateSettings: async (payload: DocumentAiSettingsUpdate): Promise<DocumentAiSettings> => {
    const { data } = await api.put('/document-ai/settings', payload)
    return data
  },
  resetSettings: async (): Promise<void> => {
    await api.delete('/document-ai/settings')
  },
  upload: async (file: File, kind: DocumentKind): Promise<DocumentExtraction> => {
    const formData = new FormData()
    formData.append('file', file)
    formData.append('kind', kind)
    // Stores the file and queues the read; nothing lands until confirmed.
    const { data } = await api.post('/document-ai/extractions', formData, readOnly)
    return data
  },
  get: async (id: string): Promise<DocumentExtraction> => {
    const { data } = await api.get(`/document-ai/extractions/${id}`)
    return data
  },
  retry: async (id: string): Promise<DocumentExtraction> => {
    const { data } = await api.post(`/document-ai/extractions/${id}/retry`, undefined, readOnly)
    return data
  },
  remove: async (id: string): Promise<void> => {
    await api.delete(`/document-ai/extractions/${id}`, readOnly)
  },
  attach: async (id: string, transactionId: string): Promise<DocumentExtraction> => {
    const { data } = await api.post(`/document-ai/extractions/${id}/attach`, { transaction_id: transactionId })
    return data
  },
  createTransaction: async (id: string, payload: DocumentReceiptTransaction): Promise<DocumentExtraction> => {
    const { data } = await api.post(`/document-ai/extractions/${id}/transaction`, payload)
    return data
  },
}

// Plugins -- only reachable when info.features.plugins === true.
export const plugins = {
  /** Installed in this workspace; reads the database only, never the catalog. */
  installed: async (): Promise<InstalledPlugin[]> => {
    const { data } = await api.get('/plugins')
    return data
  },
  /** The text of a script an installed plugin draws its widgets with, by its checksum (ADR 0114). */
  script: async (sha256: string, signal?: AbortSignal): Promise<string> => {
    const { data } = await api.get(`/plugins/scripts/${sha256}`, { responseType: 'text', signal })
    return data
  },
  /**
   * Have the plugin's code work something out for an open widget (ADR 0116): in the workspace and at the release its
   * data came from. With a timeout: a widget waits for the answer, and a broken connection may never say a word.
   */
  runAction: async (widget: CustomWidget, action: string, args: unknown): Promise<unknown> => {
    const { data } = await api.post(
      `/plugins/${widget.plugin_id}/actions/${encodeURIComponent(action)}`, { commit: widget.commit, args },
      { ...readOnly, headers: { 'X-Workspace-Id': widget.workspace_id }, timeout: 60_000 },
    )
    return data.result
  },
  /** The catalog: fetched from the index now, so only call it when the user asks or a plugin's icon is on screen (ADR 0026). */
  catalog: async (): Promise<PluginCatalogEntry[]> => {
    const { data } = await api.get('/plugins/catalog')
    return data
  },
  /** The plugins in folders on the server: never a request beyond it. */
  local: async (): Promise<LocalPlugins> => {
    const { data } = await api.get('/plugins/local')
    return data
  },
  /** One plugin with its README and contents: read from the catalog, or its folder, when it's opened. */
  details: async (pluginId: string): Promise<PluginDetail> => {
    const { data } = await api.get(`/plugins/${pluginId}`)
    return data
  },
  /** `source` says which copy to install, when both the catalog and a folder have the plugin. */
  plan: async (pluginId: string, action: PluginAction, source?: PluginSource): Promise<PluginPlan> => {
    const { data } = await api.get(`/plugins/${pluginId}/plan`, { params: { action, source } })
    return data
  },
  /** Applies the plan the user saw; the server answers 409 if it changed since. */
  apply: async (pluginId: string, plan: PluginPlan, source?: PluginSource): Promise<PluginPlan> => {
    const { data } = await api.post(`/plugins/${pluginId}/apply`, {
      action: plan.action,
      commit: plan.commit,
      token: plan.token,
      source,
    })
    return data
  },
  /** Connections made through plugins with code in this workspace. */
  connections: async (): Promise<PluginConnection[]> => {
    const { data } = await api.get('/plugins/connections')
    return data
  },
  /** Sign-in integrations answer with the link to send the browser to. */
  connect: async (body: {
    plugin_id: string
    integration: string
    name: string
    values: Record<string, string | PluginFileValue>
  }): Promise<{ connection: PluginConnection; authorize_url: string | null }> => {
    const { data } = await api.post('/plugins/connections', body)
    return data
  },
  /** New form values; fields left blank keep what they had. Then it syncs afresh. */
  updateValues: async (
    connectionId: string,
    body: { name?: string; values: Record<string, string | PluginFileValue> },
  ): Promise<PluginConnection> => {
    const { data } = await api.put(`/plugins/connections/${connectionId}/values`, body)
    return data
  },
  authorize: async (connectionId: string): Promise<{ authorize_url: string; redirect_uri: string }> => {
    const { data } = await api.post(`/plugins/connections/${connectionId}/authorize`)
    return data
  },
  sync: async (connectionId: string): Promise<PluginConnection> => {
    const { data } = await api.post(`/plugins/connections/${connectionId}/sync`)
    return data
  },
  /** Run one routine of a connection now, and wait for it (ADR 0035). */
  runRoutine: async ({ connectionId, routine }: { connectionId: string; routine: string }): Promise<PluginConnection> => {
    const { data } = await api.post(`/plugins/connections/${connectionId}/routines/${encodeURIComponent(routine)}/run`)
    return data
  },
  disconnect: async (connectionId: string): Promise<void> => {
    await api.delete(`/plugins/connections/${connectionId}`)
  },
  oauthCallback: async (code: string, state: string): Promise<PluginConnection> => {
    const { data } = await api.post('/plugins/oauth/callback', { code, state })
    return data
  },
}

// Agents / MCP / RAG -- only meaningful when info.features.agents === true.
export interface Agent {
  id: string
  name: string
  description: string | null
  system_prompt: string
  icon: string
  color: string
  connection_id: string | null
  provider: string | null
  model: string | null
  temperature: number
  max_history_messages: number
  top_n: number
  similarity_threshold: number
  extra: Record<string, unknown>
  auto_context: boolean
  // The agent remembers lasting facts across conversations (ADR 0071).
  memory_enabled?: boolean
  is_archived: boolean
  is_default: boolean
  // The workspace's assistant on a managed instance (ADR 0064).
  is_managed?: boolean
  // Populated by GET /agents (list endpoint) for the agents page.
  // Single-agent endpoints leave them at 0 since the row-level page
  // already shows tabs for both lists.
  conversation_count: number
  knowledge_count: number
  created_at: string
  updated_at: string
}

export type LlmConnectionKind = 'ollama' | 'openai' | 'anthropic' | 'openai_compatible'

/** When a routine runs, in the workspace's timezone (ADR 0070). */
export type RoutineSchedule =
  | { frequency: 'hourly'; every: number }
  | { frequency: 'daily'; time: string }
  | { frequency: 'weekly'; weekdays: number[]; time: string }
  | { frequency: 'monthly'; day: number; time: string }
  | { frequency: 'once'; at: string }

export interface RoutineRunSummary {
  id: string
  status: 'queued' | 'running' | 'reported' | 'silent' | 'failed'
  trigger: 'schedule' | 'manual'
  report_title: string | null
  error: string | null
  reason: 'creator_left' | 'cannot_write' | 'agent_gone' | 'timeout' | 'stopped' | 'agent_error' | null
  conversation_id: string | null
  created_at: string | null
  finished_at: string | null
}

export interface RoutineRun extends RoutineRunSummary {
  routine_id: string
  report: string | null
}

/** Work an agent does on its own, on a schedule (ADR 0070). */
export interface AgentRoutine {
  id: string
  agent_id: string
  name: string
  instructions: string
  schedule: RoutineSchedule
  notify: 'new' | 'always'
  active: boolean
  paused_reason: string | null
  next_run_at: string | null
  last_run_at: string | null
  created_by: string
  mine: boolean
  can_manage: boolean
  last_run: RoutineRunSummary | null
}

export interface RoutinePayload {
  name: string
  instructions: string
  schedule: RoutineSchedule
  notify: 'new' | 'always'
}

/** An MCP server the workspace's agents can reach (ADR 0069). */
export interface McpServer {
  id: string | null
  name: string
  label: string
  /** builtin: Securo's own; instance: set by whoever runs this Securo; manual or plugin: this workspace's. */
  source: 'builtin' | 'instance' | 'manual' | 'plugin'
  /** Scheme and host only. */
  address: string
  enabled: boolean
  ready: boolean
  plugin_id: string | null
  description: string | null
  header_name: string | null
  has_secret: boolean
  fields: { key: string; label: string; secret: boolean; required: boolean; value: string | null; filled: boolean }[]
  tool_count: number | null
  last_error: string | null
  checked_at: string | null
}

export interface McpServerChanges {
  label?: string
  enabled?: boolean
  url?: string
  header_name?: string | null
  header_value?: string
  clear_header?: boolean
  values?: Record<string, string>
}

export interface LlmConnection {
  id: string
  name: string
  kind: LlmConnectionKind
  base_url: string | null
  default_model: string | null
  extra: Record<string, unknown>
  is_default: boolean
  has_api_key: boolean
  created_at: string
  updated_at: string
}

export interface LlmConnectionPayload {
  name: string
  kind: LlmConnectionKind
  base_url?: string | null
  api_key?: string | null
  default_model?: string | null
  extra?: Record<string, unknown>
  is_default?: boolean
}

export interface LlmConnectionTestResult {
  ok: boolean
  detail: string
  models?: string[]
}

export interface AgentConversation {
  id: string
  agent_id: string
  channel: string
  title: string | null
  created_at: string
  updated_at: string
}

/** A conversation with an answer the person has not seen yet. */
export interface AgentUnreadAnswer {
  conversation_id: string
  agent_id: string
  title: string | null
  answered_at: string
}

/** A run going right now, as the agent button shows it. */
export interface AgentRunNow {
  run_id: string
  conversation_id: string | null
  agent_id: string | null
  label: string
  // thinking | writing | tool:<name>
  activity: string
  started_at: number
}

export interface AgentMessage {
  id: string
  role: 'system' | 'user' | 'assistant' | 'tool'
  ordinal: number
  content: string | null
  tool_calls: Array<{ id: string; name: string; arguments: Record<string, unknown> }> | null
  tool_result: { tool_call_id?: string; name?: string; data?: unknown; ok?: boolean } | null
  citations: unknown[] | null
  // Names, kinds and sizes of the files sent with a user message.
  attachments?: Array<{ name: string; kind: 'image' | 'pdf'; size: number }> | null
  input_tokens: number | null
  output_tokens: number | null
  created_at: string
}

export interface AgentToolHandle {
  server: string
  name: string
  description: string
  is_proposal: boolean
  enabled: boolean
}

export interface KnowledgeDoc {
  id: string
  agent_id: string
  title: string
  source: string | null
  mime: string
  size_bytes: number
  status: 'pending' | 'processing' | 'ready' | 'failed'
  error: string | null
  chunk_count: number
  pinned: boolean
  created_at: string
  updated_at: string
}

/** "person": about whoever is talking, theirs alone; "general": read in everyone's conversations. */
export type MemoryScope = 'person' | 'general'

export interface AgentMemoryEntry {
  id: string
  scope: MemoryScope
  /** Read by this agent only; otherwise by every agent of the workspace. */
  agent_only: boolean
  content: string
  source: 'agent' | 'person'
  created_at: string | null
  updated_at: string | null
}

export interface AgentMemoryList {
  enabled: boolean
  general: AgentMemoryEntry[]
  mine: AgentMemoryEntry[]
  can_edit_general: boolean
  /** Entries stored of each kind, other agents' own included: what the limit counts. */
  mine_used: number
  general_used: number
  max_entries: number
  max_chars: number
}

/** What learning changed, as the chat shows it (with Undo). */
export interface MemoryChange {
  op: 'add' | 'update' | 'remove'
  scope: MemoryScope
  agent_only?: boolean
  id: string
  content?: string
  previous?: string
}

export const agents = {
  info: async () => {
    const { data } = await api.get('/agents/info')
    return data as {
      enabled: boolean
      providers: string[]
      embedding_dim: number
      default_top_n: number
      default_similarity_threshold: number
      extra_mcp_servers_configured: boolean
      mcp_external_ttl_days: number
      external_mcp_url: string
    }
  },
  // Voice input (ADR 0066): transcribed by the LLM connection the workspace
  // owner picked in the workspace settings.
  voiceInput: {
    status: async (): Promise<{ enabled: boolean; connection_name: string | null; model: string | null }> => {
      const { data } = await api.get('/agents/voice-input/status')
      return data
    },
    getSettings: async (): Promise<{ connection_id: string | null; model: string | null }> => {
      const { data } = await api.get('/agents/voice-input/settings')
      return data
    },
    updateSettings: async (payload: { connection_id: string | null; model: string | null }) => {
      const { data } = await api.put('/agents/voice-input/settings', payload)
      return data as { connection_id: string | null; model: string | null }
    },
  },
  // Answers run on their own (ADR 0068): find the one going in a
  // conversation, or stop one.
  runs: {
    active: async (conversationId: string): Promise<{ run_id: string | null; status: string | null }> => {
      const { data } = await api.get(`/agents/conversations/${conversationId}/run`)
      return data
    },
    cancel: async (runId: string): Promise<void> => {
      await api.post(`/agents/runs/${runId}/cancel`)
    },
    // What the agents are doing for this person right now (the agent button).
    mine: async (): Promise<AgentRunNow[]> => {
      const { data } = await api.get('/agents/runs/active')
      return data.items
    },
  },
  // A recorded clip in, its text out. Nothing is stored.
  // The clip goes as the raw body, typed by Content-Type, so the server reads
  // it into memory only (a multipart upload can spill to a temporary file).
  transcribe: async (audio: Blob): Promise<{ text: string }> => {
    const { data } = await api.post('/agents/transcriptions', audio, {
      headers: { 'Content-Type': audio.type || 'audio/webm' },
    })
    return data
  },
  mcpTokens: {
    create: async (): Promise<{ token: string; expires_in_seconds: number; expires_in_days: number }> => {
      const { data } = await api.post('/agents/mcp-tokens')
      return data
    },
  },
  memory: {
    list: async (agentId: string): Promise<AgentMemoryList> => {
      const { data } = await api.get('/agents/memory', { params: { agent_id: agentId } })
      return data
    },
    add: async (agentId: string, scope: MemoryScope, content: string, agentOnly = false): Promise<AgentMemoryEntry> => {
      const { data } = await api.post('/agents/memory', { agent_id: agentId, scope, content, agent_only: agentOnly })
      return data
    },
    /** Rewrite an entry, and/or keep it for every agent or for `agent_id` alone. */
    edit: async (
      id: string, changes: { content?: string; agent_only?: boolean; agent_id?: string; expected?: string },
    ): Promise<AgentMemoryEntry> => {
      const { data } = await api.patch(`/agents/memory/${id}`, changes)
      return data
    },
    remove: async (id: string): Promise<void> => {
      await api.delete(`/agents/memory/${id}`)
    },
  },
  routines: {
    list: async (agentId?: string): Promise<AgentRoutine[]> => {
      const { data } = await api.get('/agents/routines', { params: agentId ? { agent_id: agentId } : {} })
      return data
    },
    create: async (agentId: string, payload: RoutinePayload): Promise<AgentRoutine> => {
      const { data } = await api.post('/agents/routines', { agent_id: agentId, ...payload })
      return data
    },
    update: async (id: string, changes: Partial<RoutinePayload> & { active?: boolean }): Promise<AgentRoutine> => {
      const { data } = await api.patch(`/agents/routines/${id}`, changes)
      return data
    },
    remove: async (id: string): Promise<void> => {
      await api.delete(`/agents/routines/${id}`)
    },
    runNow: async (id: string): Promise<RoutineRunSummary> => {
      const { data } = await api.post(`/agents/routines/${id}/run`)
      return data
    },
    runs: async (id: string): Promise<RoutineRunSummary[]> => {
      const { data } = await api.get(`/agents/routines/${id}/runs`)
      return data
    },
    run: async (runId: string): Promise<RoutineRun> => {
      const { data } = await api.get(`/agents/routines/runs/${runId}`)
      return data
    },
  },
  mcpServers: {
    list: async (): Promise<McpServer[]> => {
      const { data } = await api.get('/agents/mcp-servers')
      return data
    },
    create: async (payload: { label: string; url: string; header_name?: string; header_value?: string }): Promise<McpServer> => {
      const { data } = await api.post('/agents/mcp-servers', payload)
      return data
    },
    update: async (id: string, changes: McpServerChanges): Promise<McpServer> => {
      const { data } = await api.patch(`/agents/mcp-servers/${id}`, changes)
      return data
    },
    remove: async (id: string): Promise<void> => {
      await api.delete(`/agents/mcp-servers/${id}`)
    },
    check: async (id: string): Promise<{ server: McpServer; tools: { name: string; description: string }[] }> => {
      const { data } = await api.post(`/agents/mcp-servers/${id}/check`)
      return data
    },
  },
  list: async (includeArchived = false): Promise<Agent[]> => {
    const { data } = await api.get('/agents', { params: { include_archived: includeArchived } })
    return data
  },
  // Default agent for the global slide-over chat panel. Returns the
  // user-flagged default; falls back to the most recent agent.
  // Throws 404 if the user has no agents at all.
  getDefault: async (): Promise<Agent> => {
    const { data } = await api.get('/agents/default')
    return data
  },
  get: async (id: string): Promise<Agent> => {
    const { data } = await api.get(`/agents/${id}`)
    return data
  },
  create: async (
    payload: Partial<Agent> & {
      name: string
      /** Tool whitelist saved with the agent in the same transaction. */
      tools?: { server: string; tool_name: string; enabled: boolean }[]
    },
  ): Promise<Agent> => {
    const { data } = await api.post('/agents', payload)
    return data
  },
  update: async (id: string, payload: Partial<Agent>): Promise<Agent> => {
    const { data } = await api.patch(`/agents/${id}`, payload)
    return data
  },
  remove: async (id: string): Promise<void> => {
    await api.delete(`/agents/${id}`)
  },
  tools: async (id: string): Promise<{ servers: { name: string }[]; tools: AgentToolHandle[]; unreachable?: string[] }> => {
    const { data } = await api.get(`/agents/${id}/tools`)
    return data
  },
  setTools: async (id: string, items: { server: string; tool_name: string; enabled: boolean }[]): Promise<void> => {
    await api.put(`/agents/${id}/tools`, items)
  },
  knowledge: {
    list: async (id: string): Promise<{ items: KnowledgeDoc[]; total: number }> => {
      const { data } = await api.get(`/agents/${id}/knowledge`)
      return data
    },
    upload: async (id: string, file: File, pinned = false): Promise<KnowledgeDoc> => {
      const fd = new FormData()
      fd.append('file', file)
      fd.append('pinned', String(pinned))
      const { data } = await api.post(`/agents/${id}/knowledge`, fd)
      return data
    },
    pin: async (agentId: string, docId: string, pinned: boolean): Promise<KnowledgeDoc> => {
      const { data } = await api.patch(`/agents/${agentId}/knowledge/${docId}/pin`, null, {
        params: { pinned },
      })
      return data
    },
    remove: async (agentId: string, docId: string): Promise<void> => {
      await api.delete(`/agents/${agentId}/knowledge/${docId}`)
    },
  },
  conversations: {
    // Answers the person has not seen yet, for the agent button's count.
    unread: async (): Promise<{ count: number; items: AgentUnreadAnswer[] }> => {
      const { data } = await api.get('/agents/conversations/unread')
      return data
    },
    /** Read up to `through`, the last message the chat showed. */
    markRead: async (id: string, through: string): Promise<void> => {
      await api.post(`/agents/conversations/${id}/read`, { through })
    },
    list: async (agentId?: string, limit = 50): Promise<AgentConversation[]> => {
      const { data } = await api.get('/agents/conversations', { params: { agent_id: agentId, limit } })
      return data
    },
    get: async (id: string): Promise<AgentConversation> => {
      const { data } = await api.get(`/agents/conversations/${id}`)
      return data
    },
    messages: async (id: string, limit = 200): Promise<AgentMessage[]> => {
      const { data } = await api.get(`/agents/conversations/${id}/messages`, { params: { limit } })
      return data
    },
    rename: async (id: string, title: string): Promise<AgentConversation> => {
      const { data } = await api.patch(`/agents/conversations/${id}`, { title })
      return data
    },
    generateTitle: async (id: string): Promise<AgentConversation> => {
      const { data } = await api.post(`/agents/conversations/${id}/generate-title`)
      return data
    },
    remove: async (id: string): Promise<void> => {
      await api.delete(`/agents/conversations/${id}`)
    },
  },
  // Streaming chat endpoint — caller handles the SSE response themselves
  // (see lib/agents-stream.ts). We just expose the URL + body builder.
  chatUrl: (agentId: string) => `/api/agents/${agentId}/chat`,

  connections: {
    list: async (): Promise<LlmConnection[]> => {
      const { data } = await api.get('/agents/connections')
      return data
    },
    get: async (id: string): Promise<LlmConnection> => {
      const { data } = await api.get(`/agents/connections/${id}`)
      return data
    },
    create: async (payload: LlmConnectionPayload): Promise<LlmConnection> => {
      const { data } = await api.post('/agents/connections', payload)
      return data
    },
    update: async (id: string, payload: Partial<LlmConnectionPayload>): Promise<LlmConnection> => {
      const { data } = await api.patch(`/agents/connections/${id}`, payload)
      return data
    },
    remove: async (id: string): Promise<void> => {
      await api.delete(`/agents/connections/${id}`)
    },
    test: async (id: string): Promise<LlmConnectionTestResult> => {
      const { data } = await api.post(`/agents/connections/${id}/test`, undefined, readOnly)
      return data
    },
  },
}

export default api

// Invoices — business workspaces only. Every route 404s for a workspace
// without the module, so these are never called from a personal one.
export interface InvoiceWritePayload {
  direction?: InvoiceDirection
  /** Keep it a draft even where the workspace would open it on creation.
   *  Not a status field — only the difference between "still writing
   *  this" and "this is owed". Ignored on update. */
  as_draft?: boolean
  /** Provenance, for anything that did not originate here: a gateway
   *  sync, a forwarded email, a photographed supplier invoice. */
  origin?: 'local' | 'imported'
  external_source?: string
  external_id?: string
  payee_id?: string | null
  issue_date?: string
  due_date?: string
  competence_date?: string | null
  currency?: string
  total?: string
  discount?: string
  notes?: string | null
  internal_notes?: string | null
  custom_fields?: Record<string, string> | null
  lines?: InvoiceLineInput[]
  /** More than one due date. Must add up to the total; an empty list clears it. */
  installments?: InstallmentInput[]
}

export interface MakeRecurringPayload {
  frequency: InvoiceScheduleFrequency
  start_date?: string
  name?: string
  end_type?: InvoiceScheduleEndType
  end_date?: string | null
  end_count?: number | null
  payment_terms_days?: number | null
}

export interface InvoiceScheduleWritePayload {
  name?: string
  payee_id?: string | null
  frequency?: InvoiceScheduleFrequency
  start_date?: string
  end_type?: InvoiceScheduleEndType
  end_date?: string | null
  end_count?: number | null
  payment_terms_days?: number | null
  currency?: string
  notes?: string | null
  custom_fields?: Record<string, string> | null
  /** Create only: the first term, in force from `start_date`. */
  lines?: InvoiceLineInput[]
  discount?: string | null
}

export interface InvoiceScheduleTermPayload {
  effective_from?: string
  lines?: InvoiceLineInput[]
  discount?: string | null
}

/** Recurring invoices: an agreement that emits one invoice per period.
 *  Its own prefix, because `/invoices/{id}` would swallow `schedules`. */
export const invoiceSchedules = {
  list: async (params?: { status?: InvoiceScheduleStatus; payee_id?: string }): Promise<InvoiceSchedule[]> => {
    const { data } = await api.get('/invoice-schedules', { params })
    return data
  },
  summary: async (): Promise<InvoiceScheduleSummary> => {
    const { data } = await api.get('/invoice-schedules/summary')
    return data
  },
  get: async (id: string): Promise<InvoiceSchedule> => {
    const { data } = await api.get(`/invoice-schedules/${id}`)
    return data
  },
  invoices: async (id: string): Promise<Invoice[]> => {
    const { data } = await api.get(`/invoice-schedules/${id}/invoices`)
    return data
  },
  periods: async (id: string, ahead = 3): Promise<InvoiceSchedulePeriod[]> => {
    const { data } = await api.get(`/invoice-schedules/${id}/periods`, { params: { ahead } })
    return data
  },
  create: async (payload: InvoiceScheduleWritePayload): Promise<InvoiceSchedule> => {
    const { data } = await api.post('/invoice-schedules', payload)
    return data
  },
  update: async (id: string, payload: InvoiceScheduleWritePayload): Promise<InvoiceSchedule> => {
    const { data } = await api.patch(`/invoice-schedules/${id}`, payload)
    return data
  },
  remove: async (id: string): Promise<void> => {
    await api.delete(`/invoice-schedules/${id}`)
  },
  pause: async (id: string): Promise<InvoiceSchedule> => {
    const { data } = await api.post(`/invoice-schedules/${id}/pause`)
    return data
  },
  resume: async (id: string): Promise<InvoiceSchedule> => {
    const { data } = await api.post(`/invoice-schedules/${id}/resume`)
    return data
  },
  end: async (id: string, payload: { reason: InvoiceScheduleEndReason; ended_at?: string }): Promise<InvoiceSchedule> => {
    const { data } = await api.post(`/invoice-schedules/${id}/end`, payload)
    return data
  },
  /** Emit the next period now, whether or not its date has come. */
  generate: async (id: string): Promise<Invoice[]> => {
    const { data } = await api.post(`/invoice-schedules/${id}/generate`)
    return data
  },
  addTerm: async (id: string, payload: InvoiceScheduleTermPayload): Promise<InvoiceSchedule> => {
    const { data } = await api.post(`/invoice-schedules/${id}/terms`, payload)
    return data
  },
  updateTerm: async (id: string, termId: string, payload: InvoiceScheduleTermPayload): Promise<InvoiceSchedule> => {
    const { data } = await api.patch(`/invoice-schedules/${id}/terms/${termId}`, payload)
    return data
  },
  removeTerm: async (id: string, termId: string): Promise<InvoiceSchedule> => {
    const { data } = await api.delete(`/invoice-schedules/${id}/terms/${termId}`)
    return data
  },
  /** Say an existing invoice answers for a period of this agreement. */
  link: async (id: string, payload: { invoice_id: string; period_start: string }): Promise<Invoice> => {
    const { data } = await api.post(`/invoice-schedules/${id}/link`, payload)
    return data
  },
}

export interface FiscalDocumentFilters {
  environment?: FiscalEnvironment
  /** By competence, both days in. */
  start?: string
  end?: string
  /** Client, number or key. */
  q?: string
}

export const fiscalDocuments = {
  issuers: async (): Promise<FiscalIssuer[]> => {
    const { data } = await api.get('/fiscal-documents/issuers')
    return data
  },
  choices: async (workspaceId?: string): Promise<FiscalChoices> => {
    const { data } = await api.get('/fiscal-documents/settings', workspaceHeader(workspaceId))
    return data
  },
  /** What is left out stays as it is. `workspaceId` pins the write: it may
   *  wait in line while the person switches workspace. */
  saveChoices: async (
    payload: Partial<FiscalChoices>,
    workspaceId?: string,
  ): Promise<FiscalChoices> => {
    const { data } = await api.put(
      '/fiscal-documents/settings',
      payload,
      workspaceHeader(workspaceId),
    )
    return data
  },
  /** `environment` is the one the person was shown, and `confirmed` that they
   *  know real documents will go out with nobody checking them. */
  saveMode: async (
    issuer: string,
    payload: { automatic: boolean; environment: FiscalEnvironment; confirmed: boolean },
  ): Promise<FiscalIssuerSetup> => {
    const { data } = await api.put(`/fiscal-documents/issuers/${issuer}/mode`, payload)
    return data
  },
  /** Null for the usual document. */
  client: async (payeeId: string, documentType: string | null): Promise<FiscalClientCheck> => {
    const { data } = await api.get(`/fiscal-documents/clients/${payeeId}`, {
      params: documentType ? { document_type: documentType } : {},
    })
    return data
  },
  /** What an invoice generates. */
  need: async (invoiceId: string): Promise<FiscalNeed> => {
    const { data } = await api.get(`/fiscal-documents/invoices/${invoiceId}`)
    return data
  },
  /** A document type, "none", or null for as its lines say. */
  saveNeed: async (invoiceId: string, documentType: string | null): Promise<FiscalNeed> => {
    const { data } = await api.put(`/fiscal-documents/invoices/${invoiceId}`, {
      document_type: documentType,
    })
    return data
  },
  setup: async (issuer: string): Promise<FiscalIssuerSetup> => {
    const { data } = await api.get(`/fiscal-documents/issuers/${issuer}/setup`)
    return data
  },
  /** Replaces the whole config. */
  saveSetup: async (
    issuer: string,
    payload: { environment: FiscalEnvironment; config: FiscalConfig },
  ): Promise<FiscalIssuerSetup> => {
    const { data } = await api.put(`/fiscal-documents/issuers/${issuer}/setup`, payload)
    return data
  },
  /** What the issuer signs with, all of it together: it replaces what was there. */
  saveSealed: async (issuer: string, values: Record<string, File | string>): Promise<FiscalIssuerSetup> => {
    const formData = new FormData()
    for (const [key, value] of Object.entries(values)) formData.append(key, value)
    const { data } = await api.put(`/fiscal-documents/issuers/${issuer}/credentials`, formData)
    return data
  },
  removeSealed: async (issuer: string): Promise<void> => {
    await api.delete(`/fiscal-documents/issuers/${issuer}/credentials`)
  },
  options: async (
    issuer: string,
    payload: { field: string; query: string; config: FiscalConfig },
  ): Promise<FiscalOption[]> => {
    const { data } = await api.post(`/fiscal-documents/issuers/${issuer}/options`, payload, readOnly)
    return data
  },
  /** Contacts the issuer with what is saved. Issues nothing. */
  check: async (issuer: string, environment: FiscalEnvironment): Promise<FiscalCheck> => {
    const { data } = await api.post(
      `/fiscal-documents/issuers/${issuer}/check`,
      { environment },
      readOnly,
    )
    return data
  },
  /** What would be issued and what it still needs. Issues nothing. */
  preview: async (payload: FiscalIssuePayload): Promise<FiscalPreview> => {
    const { data } = await api.post('/fiscal-documents/preview', payload, readOnly)
    return data
  },
  /** `environment` is the one the person was shown. The answer may still be
   *  waiting or refused: its `status` says. */
  issue: async (
    payload: FiscalIssuePayload & { environment: FiscalEnvironment },
  ): Promise<FiscalDocument> => {
    const { data } = await api.post('/fiscal-documents', payload)
    return data
  },
  /** Asked for, not necessarily done: the document that comes back tells. */
  cancel: async (
    id: string,
    payload: { reason: string; reason_code?: string },
  ): Promise<FiscalDocument> => {
    const { data } = await api.post(`/fiscal-documents/${id}/cancel`, payload)
    return data
  },
  /** Newest first. */
  ofInvoice: async (invoiceId: string): Promise<FiscalDocument[]> => {
    const { data } = await api.get('/fiscal-documents', { params: { invoice_id: invoiceId } })
    return data.items
  },
  /** Of one environment: the one issued in now, unless told. */
  list: async (
    params: FiscalDocumentFilters & {
      status?: FiscalDocumentGroup
      limit?: number
      offset?: number
    },
  ): Promise<{ items: FiscalDocument[]; total: number }> => {
    const { data } = await api.get('/fiscal-documents', { params })
    return data
  },
  facets: async (params: FiscalDocumentFilters): Promise<FiscalDocumentFacets> => {
    const { data } = await api.get('/fiscal-documents/facets', { params })
    return data
  },
  /** One file with the XML and the PDF of all that the filters list. Says how
   *  many files aren't in it. A refusal is thrown with its `code`. */
  downloadArchive: async (
    params: FiscalDocumentFilters & { status?: FiscalDocumentGroup },
  ): Promise<{ missing: number }> => {
    const { data, headers } = await api
      .get('/fiscal-documents/archive', { params, responseType: 'blob' })
      .catch(async (error) => {
        // A blob was asked for, so the reason comes as one too.
        if (axios.isAxiosError(error) && error.response?.data instanceof Blob) {
          error.response.data = await error.response.data
            .text()
            .then(JSON.parse)
            .catch(() => null)
        }
        throw error
      })
    const url = URL.createObjectURL(new Blob([data], { type: 'application/zip' }))
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download =
      /filename="?([^";]+)"?/.exec(String(headers['content-disposition'] ?? ''))?.[1] ??
      'fiscal-documents.zip'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
    return { missing: Number(headers['x-files-missing'] ?? 0) }
  },
  /** Asks the issuer how it stands. */
  refresh: async (id: string): Promise<FiscalDocument> => {
    const { data } = await api.post(`/fiscal-documents/${id}/refresh`)
    return data
  },
}

export const invoices = {
  facets: async (year?: number, direction?: InvoiceDirection): Promise<InvoiceFacets> => {
    const { data } = await api.get('/invoices/facets', {
      params: { ...(year ? { year } : {}), ...(direction ? { direction } : {}) },
    })
    return data
  },
  list: async (params?: { state?: string; year?: number; direction?: InvoiceDirection; payee_id?: string; schedule_id?: string; q?: string; fiscal?: 'missing'; limit?: number; offset?: number } | Record<string, unknown>): Promise<Invoice[]> => {
    const cleanParams = params && !('queryKey' in params) ? params : undefined
    const { data } = await api.get('/invoices', { params: cleanParams })
    return data
  },
  get: async (id: string): Promise<Invoice> => {
    const { data } = await api.get(`/invoices/${id}`)
    return data
  },
  summary: async (direction?: InvoiceDirection): Promise<InvoiceSummary> => {
    const { data } = await api.get('/invoices/summary', {
      params: direction ? { direction } : undefined,
    })
    return data
  },
  create: async (payload: InvoiceWritePayload): Promise<Invoice> => {
    const { data } = await api.post('/invoices', payload)
    return data
  },
  update: async (id: string, payload: InvoiceWritePayload): Promise<Invoice> => {
    const { data } = await api.patch(`/invoices/${id}`, payload)
    return data
  },
  remove: async (id: string): Promise<void> => {
    await api.delete(`/invoices/${id}`)
  },
  /** Turn this invoice into period one of a new agreement that repeats it. */
  makeRecurring: async (id: string, payload: MakeRecurringPayload): Promise<InvoiceSchedule> => {
    const { data } = await api.post(`/invoices/${id}/make-recurring`, payload)
    return data
  },
  /** The invoice stops answering for a period. It stays as it is. */
  unlinkSchedule: async (id: string): Promise<Invoice> => {
    const { data } = await api.delete(`/invoices/${id}/schedule`)
    return data
  },
  // The decisions. Each is its own call for the same reason it is its own
  // route on the server: a status change always has a cause.
  issue: async (id: string): Promise<Invoice> => {
    const { data } = await api.post(`/invoices/${id}/issue`)
    return data
  },
  void: async (id: string): Promise<Invoice> => {
    const { data } = await api.post(`/invoices/${id}/void`)
    return data
  },
  writeOff: async (id: string): Promise<Invoice> => {
    const { data } = await api.post(`/invoices/${id}/uncollectible`)
    return data
  },
  reopen: async (id: string): Promise<Invoice> => {
    const { data } = await api.post(`/invoices/${id}/reopen`)
    return data
  },
  allocate: async (id: string, transactionId: string, amount?: string): Promise<Invoice> => {
    const { data } = await api.post(`/invoices/${id}/allocations`, {
      transaction_id: transactionId,
      ...(amount ? { amount } : {}),
    })
    return data
  },
  /** Close part of the debt without money: tax withheld, a fee kept. */
  deduct: async (
    id: string,
    payload: { kind: DeductionKind; amount: string; tax_kind?: string | null; note?: string | null; transaction_id?: string | null },
  ): Promise<Invoice> => {
    const { data } = await api.post(`/invoices/${id}/deductions`, payload)
    return data
  },
  undeduct: async (id: string, deductionId: string): Promise<Invoice> => {
    const { data } = await api.delete(`/invoices/${id}/deductions/${deductionId}`)
    return data
  },
  unallocate: async (id: string, allocationId: string): Promise<Invoice> => {
    const { data } = await api.delete(`/invoices/${id}/allocations/${allocationId}`)
    return data
  },
  settings: async (): Promise<InvoiceSettings> => {
    const { data } = await api.get('/invoices/settings')
    return data
  },
  updateSettings: async (payload: Partial<InvoiceSettings>): Promise<InvoiceSettings> => {
    const { data } = await api.patch('/invoices/settings', payload)
    return data
  },
  issuer: async (): Promise<IssuerProfile> => {
    const { data } = await api.get('/invoices/issuer')
    return data
  },
  updateIssuer: async (payload: {
    legal_name?: string | null
    address?: string | null
    tax_ids?: IssuerTaxId[]
  }): Promise<IssuerProfile> => {
    const { data } = await api.patch('/invoices/issuer', payload)
    return data
  },
  document: async (id: string): Promise<InvoiceDocumentPayload> => {
    const { data } = await api.get(`/invoices/${id}/document`)
    return data
  },
  /** Fetched as a blob rather than linked directly: the PDF route needs
   *  the Authorization header and the workspace header the interceptor
   *  adds, which a plain <a href> would not carry. */
  pdf: async (id: string): Promise<Blob> => {
    const { data } = await api.get(`/invoices/${id}/pdf`, { responseType: 'blob' })
    return data
  },
  /** The statement of account: payments and deductions since issue. */
  statement: async (id: string): Promise<Blob> => {
    const { data } = await api.get(`/invoices/${id}/statement`, { responseType: 'blob' })
    return data
  },
  share: async (id: string): Promise<InvoiceShareLink> => {
    const { data } = await api.post(`/invoices/${id}/share`)
    return data
  },
  unshare: async (id: string): Promise<void> => {
    await api.delete(`/invoices/${id}/share`)
  },
  /** The workspace's mark. Uploaded rather than linked, so a rendered
   *  document never fetches an image from somebody else's host. */
  uploadLogo: async (file: File): Promise<InvoiceSettings> => {
    const form = new FormData()
    form.append('file', file)
    const { data } = await api.post('/invoices/settings/logo', form)
    return data
  },
  removeLogo: async (): Promise<InvoiceSettings> => {
    const { data } = await api.delete('/invoices/settings/logo')
    return data
  },
  /** By id, not "the current one": a document issued under an older mark
   *  froze that id, and asking for the current logo would repaint it. */
  logoUrl: async (logoId: string): Promise<string> => {
    const { data } = await api.get(`/invoices/logo/${logoId}`, { responseType: 'blob' })
    return URL.createObjectURL(data)
  },
  /** The paper gathered under an invoice: the bill, the fiscal document,
   *  a receipt, the contract behind it. */
  attachments: {
    list: async (invoiceId: string): Promise<InvoiceAttachment[]> => {
      const { data } = await api.get(`/invoices/${invoiceId}/attachments`)
      return data
    },
    upload: async (
      invoiceId: string,
      file: File,
      fields: { kind?: string; document_number?: string; issued_at?: string; is_primary?: boolean } = {},
    ): Promise<InvoiceAttachment> => {
      const form = new FormData()
      form.append('file', file)
      Object.entries(fields).forEach(([key, value]) => {
        if (value !== undefined && value !== null && value !== '') form.append(key, String(value))
      })
      const { data } = await api.post(`/invoices/${invoiceId}/attachments`, form)
      return data
    },
    /** Same reason as `pdf` above: the route needs headers a plain
     *  <a href> would not carry, so the bytes come back as a blob. */
    blobUrl: async (invoiceId: string, attachmentId: string): Promise<string> => {
      const { data } = await api.get(`/invoices/${invoiceId}/attachments/${attachmentId}`, {
        responseType: 'blob',
      })
      return URL.createObjectURL(data)
    },
    update: async (
      invoiceId: string,
      attachmentId: string,
      payload: Partial<Pick<InvoiceAttachment, 'kind' | 'document_number' | 'issued_at' | 'is_primary'>>,
    ): Promise<InvoiceAttachment> => {
      const { data } = await api.patch(`/invoices/${invoiceId}/attachments/${attachmentId}`, payload)
      return data
    },
    remove: async (invoiceId: string, attachmentId: string): Promise<void> => {
      await api.delete(`/invoices/${invoiceId}/attachments/${attachmentId}`)
    },
  },
}

/** The shared invoice. Unauthenticated by design — the token is the whole
 *  credential — so these bypass the api instance and its interceptors. */
export const publicInvoices = {
  get: async (token: string): Promise<InvoiceDocumentPayload> => {
    // Bare axios, not the shared instance: the interceptors would attach
    // an Authorization header and a workspace id, and this route must
    // work for someone who has neither.
    const { data } = await axios.get(`/api/public/invoices/${token}`)
    return data
  },
  pdfUrl: (token: string): string => `/api/public/invoices/${token}/pdf`,
}
