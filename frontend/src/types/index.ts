export interface User {
  id: string
  email: string
  is_active: boolean
  is_superuser: boolean
  is_verified: boolean
  is_2fa_enabled: boolean
  preferences: UserPreferences
  /** The theme picked from the library; null is Securo's own look. */
  theme?: string | null
  /**
   * An address an administrator asked to put on this account, waiting for the
   * person whose account it is to accept it (#556). The login address stays
   * `email` until then.
   */
  pending_email?: string | null
  /**
   * The day the operator of a managed instance closes this account on
   * (ADR 0059, ISO date). Until then it reads and exports and writes nothing.
   */
  closing_on?: string | null
  /** The operator of a managed instance opened this account, so it is the one that pays for it. */
  is_account_holder?: boolean
}

export interface AdminUser {
  id: string
  email: string
  /** An address an administrator asked for and its owner has not accepted yet. */
  pending_email?: string | null
  is_active: boolean
  is_superuser: boolean
  is_verified: boolean
  preferences: UserPreferences | null
}

export interface AdminUserList {
  items: AdminUser[]
  total: number
}

export interface AdminWorkspace {
  id: string
  name: string
  kind: string
  status: WorkspaceStatus
  status_changed_at: string | null
  /** Emails of the members with the owner role. */
  owners: string[]
  /** Email of the account that manages it; a managed workspace may have no owner member. */
  manager: string | null
}

export interface AdminWorkspaceList {
  items: AdminWorkspace[]
  total: number
}

/** One field an administrative action touched, with its old and new value. */
export interface AccessLogFieldChange {
  from?: string | boolean | null
  to?: string | boolean | null
  /** An address change the owner has not accepted yet (#556). */
  pending?: boolean
  /** A value too large to keep twice in the record (preferences). */
  changed?: boolean
}

/** One administrative action on an account, with the reason given (ADR 0042). */
export interface AdminAccessLogEntry {
  id: string
  actor_email: string
  /** The account's address; null for an entry about a workspace. */
  target_email: string | null
  target_user_id: string | null
  /** The workspace acted on, with the name it had at the time. */
  target_workspace_id?: string | null
  target_workspace_name?: string | null
  action: string
  /** Every field the action changed, keyed by field name (#556). */
  changes?: Record<string, AccessLogFieldChange> | null
  reason: string
  ip: string | null
  created_at: string
}

export interface AdminAccessLogList {
  items: AdminAccessLogEntry[]
  total: number
}

/** One limited counter of the account and what it holds now (ADR 0049). */
export interface QuotaUsage {
  counter: string
  current: number
  maximum: number
}

/** The account's own limits. `enforced` false: the instance sets none. */
export interface MyQuotas {
  enforced: boolean
  /** The operator's page about the limits, when it set one. */
  info_url: string | null
  /** False when the account fits every limit, or has none. */
  above: boolean
  /** When an excess starts to have an effect (ADR 0055); null, never. */
  effective_at: string | null
  in_effect: boolean
  /** Bank sync stops while the account holds more connections than its limit. */
  sync_paused: boolean
  /** Only the bounded counters; an unbounded one is never listed. */
  counters: QuotaUsageExcess[]
}

/** A bounded counter with how many to remove to fit it. */
export interface QuotaUsageExcess extends QuotaUsage {
  excess: number
}

export interface Passkey {
  id: string
  name: string
  transports: string[] | null
  aaguid: string | null
  device_type: string | null
  backed_up: boolean | null
  created_at: string
  last_used_at: string | null
}

export interface AccessToken {
  id: string
  /** The member who created the token. */
  user_id: string
  name: string
  token_prefix: string
  /** `<resource>:read` or `<resource>:write`; write includes read. */
  scopes: string[]
  created_at: string
  expires_at: string | null
  last_used_at: string | null
  revoked_at: string | null
  /** False once the token is revoked or expired. */
  is_active: boolean
}

export interface AccessTokenCreated extends AccessToken {
  /** Plaintext secret. Only present in the create response. */
  token: string
}

export interface PasskeyOptionsResponse {
  challenge_id: string
  options: Record<string, unknown>
}

export interface AppSetting {
  key: string
  /** null: never saved, so the setting's default applies. */
  value: string | null
}

export type WorkspaceRole = 'owner' | 'editor' | 'viewer' | 'manager'

export type WorkspaceKind = 'personal' | 'business'

/** A suspended workspace is read and exported, never changed (ADR 0052). */
export type WorkspaceStatus = 'active' | 'suspended'

export interface Workspace {
  id: string
  name: string
  // Widened on purpose: a workspace stored before the current kind list
  // still has to render. Writes are narrowed to WorkspaceKind.
  kind: string
  is_archived: boolean
  status: WorkspaceStatus
  default_currency: string
  locale: string | null
  /** The calendar this workspace keeps its books in, or null to follow the
   *  application timezone. */
  timezone: string | null
  /** The financial month rule (ADR 0105). All four null is the calendar month. */
  financial_month_mode: 'fixed_day' | null
  financial_month_day: number | null
  financial_month_shift_to_banking_day: boolean | null
  /** A country or subdivision (`FI`, `BR-SP`) whose holidays a shifted start avoids; null is weekends only. */
  financial_month_holiday_calendar: string | null
  /** Where the workspace files. Selects the fiscal document pack; never the
   *  interface language. */
  tax_jurisdiction: string | null
  icon: string | null
  color: string | null
  created_at: string
  created_by_user_id: string | null
  managed_by_user_id: string | null
  role: WorkspaceRole | null
  /** Modules this workspace shows. Resolved server-side; see lib/modules.ts. */
  enabled_modules: string[]
}

export interface WorkspaceMember {
  id: string
  user_id: string
  email: string
  display_name: string | null
  role: WorkspaceRole
  joined_at: string
}

/** A pending invitation, as the workspace owner sees it (ADR 0062). `link` is
 *  only set when the instance can't send email, for the owner to pass on. */
export interface WorkspaceInvitation {
  id: string
  email: string
  role: WorkspaceRole
  created_at: string
  expires_at: string
  link: string | null
}

/** What the holder of an invitation link sees before accepting it. */
export interface InvitationPreview {
  workspace_name: string
  invited_by: string | null
  email: string
  role: WorkspaceRole
  expires_at: string
}

export type OnboardingAudience = 'personal' | 'couple' | 'business'

/** The first-run conversation's tree (GET /onboarding). Ids only: the words
 *  live in the locale files under `onboardingChat`. */
export interface OnboardingCatalog {
  audiences: OnboardingAudience[]
  intents: Record<OnboardingAudience, string[]>
  branches: Record<string, Record<string, string[]>>
  max_intents: number
}

export interface OnboardingAnswers {
  audience: OnboardingAudience
  intents: string[]
  branch: Record<string, string>
  /** Where their numbers come from: the destination picked last. */
  numbers?: 'accounts' | 'import' | 'dashboard'
}

export interface OnboardingState {
  catalog: OnboardingCatalog
  answers: (Partial<OnboardingAnswers> & { skipped?: boolean; moved_to?: string }) | null
  can_open_business: boolean
  assistant: boolean
}

export type OnboardingFinding =
  | { kind: 'top_category'; month: string; category: string; amount: number; share: number; next_category?: string; ratio?: number; currency: string }
  | { kind: 'reserve'; average_expenses: number; months: number; target: number; covered: number; currency: string }
  | { kind: 'subscriptions'; count: number; monthly: number; currency: string }

export interface OnboardingDiscovery {
  intent: string | null
  state: 'no_data' | 'with_data'
  finding: OnboardingFinding | null
}

/** Which first steps a workspace has already taken (GET /dashboard/getting-started). */
export interface GettingStartedProgress {
  accounts: boolean
  transactions: boolean
  bank_connection: boolean
  budget: boolean
  goal: boolean
  shared: boolean
}

export interface UserPreferences {
  language?: string
  date_format?: string
  currency_display?: string
  display_name?: string
  onboarding_completed?: boolean
  /** The first access confirmed the language and theme. */
  first_access_confirmed?: boolean
  /** The first steps card on the dashboard: shown while active, gone once
   *  hidden or finished. Only set for accounts that went through the welcome. */
  getting_started?: 'active' | 'hidden' | 'done'
  /** Saved portfolio-performance selections, keyed by workspace id. */
  performance_views?: Record<string, SavedPerformanceView[]>
}

export interface SavedPerformanceView {
  id: string
  name: string
  wallet_ids: string[]
  asset_ids: string[]
}

export interface Category {
  id: string
  user_id: string
  group_id: string | null
  name: string
  icon: string
  color: string
  is_system: boolean
  is_hidden: boolean
  treat_as_transfer: boolean
  is_ignored: boolean
  is_income?: boolean
}

/** Active rules that assign a category, used when retiring one. */
export interface CategoryRuleUsage {
  rules: { id: string; name: string }[]
}

/** Everything that still points at a category, used when deleting one. */
export interface CategoryUsage {
  transactions: number
  budgets: number
  recurring_transactions: number
  rules: { id: string; name: string }[]
}

export interface CategoryGroup {
  id: string
  user_id: string
  name: string
  icon: string
  color: string
  position: number
  is_system: boolean
  is_hidden: boolean
  categories: Category[]
}

export interface ConnectionInstitution {
  name: string
  logo_url: string | null
}

export type AccountConnectionLinkStatus = 'active' | 'pending' | 'rejected'
export type AccountConnectionLinkAction = 'confirm' | 'reject'

export interface AccountConnectionLink {
  id: string
  account_id: string
  connection_id: string
  external_id: string
  is_primary_feed: boolean
  status: AccountConnectionLinkStatus
  last_synced_at?: string | null
  created_at: string
  account_name?: string | null
  account_masked_number?: string | null
  account_currency?: string | null
  connection_name?: string | null
  institution_name?: string | null
  provider?: string | null
  connection_status?: string | null
}

export interface BankConnection {
  id: string
  user_id: string
  provider: string
  institution_name: string
  display_name: string | null
  logo_url: string | null
  external_id: string
  status: string
  settings: ConnectionSettings | null
  last_sync_at: string | null
  /** Why the last sync failed, until a sync succeeds. */
  last_sync_failure?: SyncFailure | null
  created_at: string
  // Institutions this link spans (issue #345). Empty for one-institution
  // providers — institution_name covers those.
  institutions: ConnectionInstitution[]
  account_links?: AccountConnectionLink[]
  /** Set when a plugin syncs this connection: it is managed through that plugin connection. */
  plugin_connection_id?: string | null
  plugin_id?: string | null
  integration?: string | null
}

export type SyncFailureCode =
  | 'psu_present_required'
  | 'consent_expired'
  | 'reauthorize_at_provider'
  | 'rate_limited'
  | 'provider_error'
  | 'partial_sync'

export interface SyncFailure {
  code: SyncFailureCode
  at: string
  detail: string | null
}

export interface ConnectionSettings {
  payee_source?: 'auto' | 'merchant' | 'payment_data' | 'description' | 'none'
  import_pending?: boolean
  sync_assets?: boolean
  reserves_as_assets?: boolean
}

// Response of POST /connections/{id}/sync: the connection plus what the run
// actually did. "rate_limited" means the provider throttled the request
// (429): nothing was pulled and last_sync_at was left untouched (issue #736).
// "partial" means some accounts were throttled and skipped while the others
// were imported.
export interface SyncResult extends BankConnection {
  merged_count: number
  sync_outcome: 'refreshed' | 'partial' | 'rate_limited'
}

export type AccountType = 'checking' | 'savings' | 'credit_card' | 'loan' | 'investment' | 'wallet'

export interface Account {
  id: string
  user_id: string
  connection_id: string | null
  external_id: string | null
  name: string
  display_name: string | null
  // Last 4 chars of the bank's identifier for the account, when the provider
  // exposes one. Tells apart accounts a bank reports under an identical name.
  masked_number: string | null
  // Denormalized bank identity from the linked connection (null for manual
  // accounts). Used to render the institution logo next to the account.
  institution_name: string | null
  institution_logo_url: string | null
  type: string
  secured_asset_id?: string | null
  // Loan accounts only: contract terms the payment schedule is computed from.
  loan_kind?: LoanKind | null
  loan_original_amount?: number | null
  loan_interest_rate?: number | null
  loan_rate_period?: LoanRatePeriod | null
  loan_term_months?: number | null
  loan_first_payment_date?: string | null
  loan_amortization?: LoanAmortization | null
  // Corrections of an indexed contract, oldest first.
  loan_readjustments?: LoanReadjustment[] | null
  balance: number
  // Provider balance as reported; reserves are a separate display-only breakdown.
  current_balance: number
  reserved_balances?: {
    id: string
    external_id: string
    name: string | null
    currency: string
    amount: number
  }[]
  // Sum of the same-currency reservations, in the account's currency.
  reserved_total?: number
  previous_balance: number | null
  // Date of the opening-balance transaction; null when there is none.
  balance_date?: string | null
  balance_primary: number | null
  // No real FX rate: balance_primary is unset and totals use the native amount.
  fx_fallback?: boolean
  currency: string
  credit_limit: number | null
  available_credit: number | null
  statement_close_day: number | null
  payment_due_day: number | null
  next_close_date: string | null
  next_due_date: string | null
  // The card's newest closed bill; null when there is none to speak of.
  current_bill?: BillSettlement | null
  minimum_payment: number | null
  card_brand: string | null
  card_level: string | null
  shared_balance_group: string | null
  // Open bill (due today or later) of a card on a shared credit line, in the
  // account's currency. Null when the card has no such bill; the row then
  // keeps showing the balance.
  open_bill_total?: number | null
  // Same bill in the user's primary currency; null when not converted.
  open_bill_total_primary?: number | null
  // On a shared credit line, what the line still owes on its cards' open
  // bills with its payments counted, the same on each of its cards. Null off
  // a shared line or when a card's bill is unknown.
  line_open_bill_total?: number | null
  line_open_bill_total_primary?: number | null
  is_closed: boolean
  closed_at: string | null
  connection_links?: AccountConnectionLink[]
}

/** What was paid of a closed credit-card bill. */
export interface BillSettlement {
  due_date: string // YYYY-MM-DD
  total_amount: number
  currency: string
  status: 'open' | 'partial' | 'paid'
  paid_amount: number
  // Payments the bank has not confirmed yet, not part of paid_amount.
  pending_amount: number
  remaining_amount: number
  last_payment_date: string | null
}

export interface CreditCardBill {
  id: string
  account_id: string
  external_id: string
  due_date: string // YYYY-MM-DD
  total_amount: number
  currency: string
  minimum_payment: number | null
  // Null while the bill is still open for purchases.
  settlement?: BillSettlement | null
}

export interface AccountCard {
  id: string
  account_id: string
  masked_number: string
  label: string | null
}

export interface Collection {
  id: string
  user_id: string
  name: string
  icon: string
  color: string
  position: number
  account_ids: string[]
  account_count: number
  wallet_ids: string[]
  wallet_count: number
}

export interface AccountSummary {
  account_id: string
  current_balance: number
  opening_balance: number
  monthly_income: number
  monthly_expenses: number
  current_balance_primary: number | null
  opening_balance_primary: number | null
  monthly_income_primary: number | null
  monthly_expenses_primary: number | null
  projected_income?: number
  projected_expenses?: number
  projected_income_primary?: number | null
  projected_expenses_primary?: number | null
  /** Credit card only: the credit earlier cycles left on the card (#2345). */
  carried_credit?: number
  carried_credit_primary?: number | null
  fx_fallback?: boolean
}

/** Set when this transaction settles an invoice. Absent in workspaces
 *  without the invoicing module — the query behind it does not run there. */
export interface TransactionInvoiceLink {
  invoice_id: string
  number: number | null
  series: string | null
  /** The name an imported invoice arrived with; it carries no number of
   *  ours, so the badge reads this instead. */
  external_number: string | null
  amount: string
}

/** A description used before, with the category and payee of its latest use. */
export interface DescriptionSuggestion {
  description: string
  category_id: string | null
  payee_id: string | null
}

export interface Transaction {
  /** Every invoice this transaction settles — a payout net of fees
   *  settles several. Absent in a workspace without the module. */
  invoice_links?: TransactionInvoiceLink[] | null
  id: string
  user_id: string
  account_id: string | null
  category_id: string | null
  category: Category | null
  external_id: string | null
  description: string
  original_description: string | null
  /** The category the bank/provider sent for this row, in its own words
   *  (not translated by the app). Read-only; null when it has none. */
  provider_category?: string | null
  amount: number
  currency: string
  date: string
  type: 'debit' | 'credit'
  source: string
  status: 'posted' | 'pending'
  payee: string | null
  payee_id: string | null
  payee_name: string | null
  notes: string | null
  transfer_pair_id: string | null
  /**
   * The other leg of the transfer this row belongs to, when it is one.
   * The paginated list fills it so the badge can name the account the
   * transfer is linked to (issue #810); other endpoints leave it null.
   */
  transfer_counterpart?: { account_id: string; account_name: string } | null
  /** The incoming leg, on the outgoing row of a list asked with `collapse_transfers`. */
  transfer_leg?: Transaction | null
  amount_primary: number | null
  fx_rate_used: number | null
  fx_fallback: boolean
  /**
   * Whether the owner typed the conversion (ADR 0031). A derived one follows
   * the date and the amount, so the dialog never sends it back (#483).
   */
  fx_typed?: boolean
  attachment_count?: number
  /**
   * Reimbursement links (#1126). An anchor carries its amount less what its
   * counterparts pay back (negative once paid back more than in full, null
   * without a rate for a counterpart in another currency); a counterpart
   * what is left of it once its allocations are taken off.
   */
  reimbursement_role?: 'anchor' | 'counterpart' | null
  reimbursement_net?: number | null
  reimbursement_unallocated?: number | null
  /** Holdings a credit pays out for (#2457). */
  asset_links?: TransactionAssetLink[] | null
  installment_number: number | null
  total_installments: number | null
  installment_total_amount: number | null
  installment_purchase_date: string | null
  installment_series_id: string | null
  bill_id: string | null
  // Last four characters of the physical/virtual card that made this charge.
  // Null when the connected provider does not expose it.
  card_masked_number?: string | null
  // Manual override for which credit-card bill cycle this tx belongs to
  // (issue #92). Empty / null = use auto bucketing (Pluggy bill_id when
  // available, cycle math otherwise). Setting it forces the tx into the
  // bill whose due_date matches.
  effective_bill_date: string | null
  // Optional period-attribution override. The bank-provided `date` remains
  // unchanged; null restores automatic cash/accrual bucketing.
  reporting_date_override: string | null
  // The date the paginated list filtered and ordered this row by (#1386):
  // the override, a manual bill date or, in accrual mode, a card's bill due
  // date. Absent outside the list.
  reporting_date?: string | null
  // The recurring bill this transaction fulfills, if any (issue #116).
  recurring_transaction_id?: string | null
  splits: TransactionSplit[]
  // Settlements this credit pays back.
  settled_by?: { id: string; group_id: string; from_member_id: string; amount: number }[]
  // Split across several categories (#425): `category_id` is then null and
  // each part lives in `category_lines`, adding up to `amount`.
  has_category_lines?: boolean
  category_lines?: TransactionCategoryLine[]
  // Set by a list filtered by category: the part of a split row that falls
  // in the filter, so totals built from rows match the report they came from.
  matched_amount?: number | null
  matched_amount_primary?: number | null
  // Set by a list filtered by `income` or `expense`: what reimbursements take
  // off the row, or off its matched part, in that total.
  reimbursed_part?: number | null
  reimbursed_part_primary?: number | null
  // Paid back more than in full: the matched part is the excess, which counts
  // on the other side (a debit in the income list).
  reimbursement_excess?: boolean
  // Shared-transaction view fields. Set per-request when the viewer
  // is a linked split member but not the owner. Render `viewer_share`
  // as the amount and treat the row as read-only — editing belongs
  // to the parent's owner.
  is_shared?: boolean
  viewer_share?: number | null
  group_id?: string | null
  // Display name of the parent's owner (the person who actually paid).
  // Derived per-request from the group's `is_self` member.
  parent_owner_name?: string | null
  // Flag to exclude this transaction from reports and dashboard aggregations
  is_ignored: boolean
  // False until the person has seen this row (issue #636): a transaction a
  // sync or an import created starts here, and opening it or marking all as
  // read clears it. Absent on endpoints that do not carry the flag.
  is_read?: boolean
  // Keeps the transaction in the ledger/balance while excluding it from P&L.
  exclude_from_pnl?: boolean
  // Display only (#2056): left out of the dashboard's list, counted everywhere.
  hide_from_dashboard?: boolean
  // A marker to come back to the row later, with an optional reminder date
  // (YYYY-MM-DD) and note; only the flagged views read them.
  is_flagged?: boolean
  // Whether the money has already moved (issue #15). A statement row opens as
  // paid and a manual one as unpaid; only the user's mark changes it. No
  // total, balance or report reads it.
  is_paid?: boolean
  flag_due_date?: string | null
  flag_note?: string | null
  // Balance right after this row, filled by the server only when the list
  // was asked for it on a single non-credit-card account (#1202).
  // `running_balance_primary` is null when the account is in the primary
  // currency.
  running_balance?: number | null
  running_balance_primary?: number | null
  virtual?: boolean
}

// Scope for installment-series edits/deletes: "this" (default) only touches
// the target row, "future" touches it plus later installments, "all" touches
// the whole series. Ignored server-side for non-installment transactions.
export type TransactionApplyScope = 'this' | 'future' | 'all'

// Payload for POST /api/transactions/installments. `base` is
// the amount repeated as-is; the backend fans it out into `installments`
// equal parcels sharing the installment fingerprint and stores
// installment_total_amount = base.amount * installments.
export interface InstallmentSeriesInput {
  base: {
    account_id: string
    category_id?: string | null
    payee_id?: string | null
    description: string
    amount: number
    date: string
    type: 'debit' | 'credit'
    currency?: string
    notes?: string | null
    status?: 'posted' | 'pending'
    amount_primary?: number | null
    fx_rate_used?: number | null
    effective_bill_date?: string | null
    splits?: TransactionSplitsInput | null
    category_lines?: TransactionCategoryLinesInput | null
  }
  installments: number
  first_installment_status?: 'posted' | 'pending'
  installments_status?: 'posted' | 'pending'
  frequency?: 'monthly' | 'quarterly' | 'semiannual' | 'weekly' | 'biweekly' | 'yearly'
}

export type ShareType = 'equal' | 'exact' | 'percent'

export type CategoryLineShareType = 'exact' | 'percent'

export interface TransactionCategoryLine {
  id: string
  category_id: string
  amount: number
  share_type: CategoryLineShareType
  share_pct: number | null
  position: number
  notes: string | null
  category?: Category | null
}

export interface TransactionCategoryLineInput {
  category_id: string
  amount?: number | null
  share_pct?: number | null
  notes?: string | null
}

// Same semantics as `splits`: leave it out to keep the current parts, send
// two or more lines to split, send an empty list to undo the split.
export interface TransactionCategoryLinesInput {
  share_type: CategoryLineShareType
  lines: TransactionCategoryLineInput[]
}

export interface TransactionSplit {
  id: string
  transaction_id: string
  group_member_id: string
  share_amount: number
  share_type: string
  share_pct: number | null
  notes: string | null
  created_at: string
}

export interface TransactionSplitInput {
  group_member_id: string
  share_amount?: number | null
  share_pct?: number | null
  notes?: string | null
}

export interface TransactionSplitsInput {
  share_type: ShareType
  splits: TransactionSplitInput[]
}

// Payload the transaction dialog sends on save. `splits` is the normalized
// TransactionSplitsInput the split section produces, not the
// TransactionSplit[] rows the API returns, so the edit payload type reflects
// the form's actual shape.
// Narrows the flagged views by reminder date: past it, or within a week.
export type FlagDue = 'overdue' | 'soon'

export interface FlaggedSummary {
  flagged: number
  overdue: number
  due_soon: number
}

export type TransactionEditPayload = Omit<Partial<Transaction>, 'splits' | 'category_lines'> & {
  splits?: TransactionSplitsInput | null
  category_lines?: TransactionCategoryLinesInput
  // Replaces the settlements this credit pays back; no payers removes them.
  payback?: { group_id?: string; to_member_id?: string; payers: { member_id: string; amount: number }[] }
}

export type GroupKind = 'social' | 'cost_center' | 'project' | 'client' | 'other'

export interface Group {
  id: string
  user_id: string
  name: string
  kind: GroupKind
  default_currency: string
  icon: string
  color: string
  is_archived: boolean
  // Derived server-side per request. False = the current user is a
  // linked member, not the owner — UI should hide edit affordances.
  is_owner: boolean
  notes: string | null
  created_at: string
  members: GroupMember[]
}

export interface GroupMember {
  id: string
  group_id: string
  name: string
  linked_user_id: string | null
  email: string | null
  is_self: boolean
  created_at: string
}

export interface GroupSettlement {
  id: string
  group_id: string
  from_member_id: string
  to_member_id: string
  amount: number
  currency: string
  date: string
  transaction_id: string | null
  // The receiver's credit: the one that arrived, or the one the settlement wrote.
  receiver_transaction_id: string | null
  notes: string | null
  created_at: string
}

export interface GroupBalanceLine {
  member_id: string
  currency: string
  // Relative to the viewer: positive = member owes the viewer,
  // negative = the viewer owes the member.
  amount: number
  // FX-converted to the group's default currency for cross-currency rollups.
  amount_in_default_currency: number
}

export interface GroupBalances {
  group_id: string
  self_member_id: string | null
  default_currency: string
  lines: GroupBalanceLine[]
}

export interface GroupSummaryMonth {
  /** "YYYY-MM" — the client formats it for display. */
  month: string
  total: number
}

export interface GroupSummaryCategory {
  /** Null for transactions with no category. */
  category_id: string | null
  name: string | null
  color: string | null
  total: number
}

export interface GroupSummary {
  group_id: string
  default_currency: string
  total_moved: number
  months: GroupSummaryMonth[]
  categories: GroupSummaryCategory[]
}

/** A fiscal document belonging to a payee. `kind` mirrors the backend's
 *  closed TaxIdKind; the value arrives normalised. */
export interface PayeeTaxId {
  kind: string
  value: string
}

export interface Payee {
  id: string
  user_id: string | null
  name: string
  /** Legal nature, or null when unknown — the normal state for a row sync created. */
  type: 'person' | 'company' | null
  /** Where the row came from. Server-set at creation and never editable. */
  source: 'manual' | 'sync' | 'import'
  is_favorite: boolean
  notes: string | null
  email: string | null
  phone: string | null
  address: string | null
  website: string | null
  tax_ids: PayeeTaxId[]
  /** What a fiscal document says of it besides its name and tax ids. Null until filled in. */
  fiscal_details?: FiscalConfig | null
  created_at: string
  transaction_count: number
}

/** One document kind as the active workspace's jurisdiction describes it.
 *  `offered` marks the ones its pack asks for; the rest stay selectable,
 *  because a counterparty's country is not the workspace's. */
export interface TaxIdKindOption {
  kind: string
  label_key: string
  mask: string | null
  offered: boolean
}

export interface PayeeSummary {
  payee: Payee
  total_spent: number
  total_received: number
  transaction_count: number
  most_common_category: Category | null
  last_transaction_date: string | null
}

export interface RuleCondition {
  field: string
  op: string
  value: string | number
}

/** A nested group of conditions joined by its own operator.
 *
 * Groups let a rule mix AND and OR — `type is debit AND (contains UBER OR
 * contains 99POP)`. They hold leaf conditions only, capping rule depth at the
 * two levels the engine evaluates and the editor exposes.
 */
export interface RuleConditionGroup {
  op: 'and' | 'or'
  conditions: RuleCondition[]
}

/** An entry of a rule's condition list: a leaf condition or one group. */
export type RuleConditionNode = RuleCondition | RuleConditionGroup

/** The value of an `add_to_group` action: the choices of the bulk "Add to
 * group". No `member_splits` means every member of the group. */
export interface GroupShareAction {
  group_id: string
  share_type: 'equal' | 'percent'
  member_splits: { group_member_id: string; share_pct?: number }[]
}

/** The value of a `link_to_asset` action: a matching credit becomes income
 * from the holding. `cash_basis` says whether the credit is the net or the
 * gross; `withholding_rate`, in percent, works out the tax. */
export interface AssetLinkAction {
  asset_id: string
  income_type: AssetIncomeType
  cash_basis?: AssetIncomeCashBasis
  withholding_rate?: number | null
}

export interface RuleAction {
  op: string
  value: string | GroupShareAction | AssetLinkAction
}

export interface Rule {
  id: string
  user_id: string
  name: string
  conditions_op: 'and' | 'or'
  conditions: RuleConditionNode[]
  actions: RuleAction[]
  priority: number
  is_active: boolean
  apply_to_existing?: boolean
  overwrite_existing_categories?: boolean
}

export interface RuleExportItem {
  name: string
  conditions_op: 'and' | 'or'
  conditions: RuleConditionNode[]
  actions: RuleAction[]
  priority: number
  is_active: boolean
}

export interface RulePack {
  code: string
  /** English name; `names` has it per locale. */
  name: string
  names: Record<string, string>
  flag: string
  rule_count: number
  installed: boolean
  /** Rules in this workspace that still come from the pack. */
  rules_from_pack: number
}

/** Removing a pack deletes `remove` and keeps `keep`, the rules the user edited. */
export interface RulePackRemoval {
  remove: { id: string; name: string }[]
  keep: { id: string; name: string }[]
  /** Identifies this plan; removal is refused if the plan changed since. */
  token: string
}

/** Text per locale; always has `en`. */
export type LocalizedText = Record<string, string>

/** `use_local` puts the copy in the server's folder in the place of the public one; `disable` goes back. */
export type PluginAction = 'install' | 'update' | 'remove' | 'use_local' | 'disable'

/** The public catalog, or a folder on the server. */
export type PluginSource = 'catalog' | 'local'
export type PluginItemKind = 'category_groups' | 'categories' | 'rules'

/** One field of an integration's connection form. */
export interface PluginField {
  key: string
  label: LocalizedText
  /** Kept encrypted and never shown again. */
  secret: boolean
  required: boolean
  /** `file`: the person picks a file (ADR 0035). `choice`: one of `options` (ADR 0112). */
  type?: 'text' | 'file' | 'choice'
  /** For a file: the extensions it takes (`.pdf`); empty for any. */
  accept?: string[]
  /** For a file: the largest it takes, in KB. */
  max_kb?: number
  /** For a choice: what it offers, in the order shown. */
  options?: { value: string; label: LocalizedText }[]
  /** For a choice: the value selected when the form opens. */
  default?: string | null
}

/** A file picked for a file field, as sent to the API: its name and its content in base64. */
export interface PluginFileValue {
  name: string
  content: string
}

/** Work an integration runs on its own schedule, apart from syncing (ADR 0035). */
export interface PluginRoutine {
  key: string
  name: LocalizedText
  description?: LocalizedText | null
  every_minutes: number
  timeout_seconds?: number | null
}

/** How one routine of a connection last ran. */
export interface PluginConnectionRoutine {
  key: string
  every_minutes: number
  last_run_at: string | null
  last_error: string | null
  failures: number
}

/** A connection to an outside service that a plugin with code offers. */
export interface PluginIntegration {
  key: string
  name: LocalizedText
  description?: LocalizedText | null
  auth: 'credentials' | 'oauth' | 'none'
  fields: PluginField[]
  /** How often Securo asks the plugin to sync; null for never. */
  sync_minutes: number | null
  /** Work it runs on schedules of its own. */
  routines?: PluginRoutine[]
  /** Records it syncs as a connected bank; null for an integration that writes through the API. */
  provides?: PluginProvidedKind[] | null
}

export type PluginProvidedKind = 'accounts' | 'transactions' | 'bills' | 'holdings' | 'trades'

/** A host a plugin with code may reach, and why. */
export interface PluginHost {
  host: string
  purpose: LocalizedText
}

/** What a plugin with code may read or change in the workspace, and why. */
export interface PluginScope {
  scope: string
  purpose: LocalizedText
}

/** A theme a plugin adds to the library: colors for Securo's tokens, nothing else. */
export interface PluginTheme {
  key: string
  name: LocalizedText
  light: Record<string, string>
  dark: Record<string, string>
  radius?: number | null
  font?: 'sans' | 'mono' | 'serif' | null
}

export interface InstalledPlugin {
  plugin_id: string
  name: LocalizedText
  version: string
  commit: string
  /** Where the installed copy came from. */
  source?: PluginSource
  /** False for a local copy someone disabled: nothing of it runs. */
  enabled?: boolean
  /** The public version a local copy stands in for. */
  public_version?: string | null
  installed_at: string
  /** For plugins with code. */
  integrations: PluginIntegration[]
  network: PluginHost[]
  api_scopes: PluginScope[]
  /** For sign-in integrations: the address to register with the service. */
  redirect_uri: string | null
  /** Themes it adds to the library. */
  themes?: PluginTheme[]
  /** Reports it adds to the reports library. */
  reports?: PluginReportDefinition[]
  /** Dashboard widgets it adds to the library (ADR 0034). */
  widgets?: PluginWidgetDefinition[]
}

export type PluginConnectionStatus = 'pending' | 'active' | 'error' | 'needs_auth'

/** A connection made through a plugin. Its secrets never come back. */
export interface PluginConnection {
  id: string
  plugin_id: string
  integration: string
  /** The integration's name, when only the plugin's other copy has it. */
  integration_name?: LocalizedText | null
  /** It has a bank connection, whatever the copy in use provides. */
  syncs_as_bank?: boolean
  name: string
  status: PluginConnectionStatus
  /** Settings as typed; a file shows only its name and size. */
  config: Record<string, string | { name: string; size: number }>
  /** Secret fields that are set, by key. */
  secret_fields: string[]
  routines?: PluginConnectionRoutine[]
  sync_minutes: number | null
  last_sync_at: string | null
  last_error: string | null
  created_at: string
}

/** What the owner agrees to when adding, updating or removing a plugin with code. */
export interface PluginCodeConsent {
  network: PluginHost[]
  api_scopes: PluginScope[]
  integrations: {
    key: string
    name: LocalizedText
    auth: PluginIntegration['auth']
    provides?: PluginProvidedKind[] | null
  }[]
  /** On an update: hosts and scopes the installed version didn't have. */
  new_hosts: string[]
  new_scopes: string[]
  /** Connections in this workspace, removed along with the plugin. */
  connections: number
  /** An update to a version without code: its connections go, as on removal. */
  drops_code?: boolean
  /** Connections that stay but don't run: only the other copy, public or local, has their integration. */
  waiting?: number
  /** Bank connections the change ends: their accounts stay, as manual ones. */
  unlinks?: number
  /** MCP servers the agents would call, and on which host (ADR 0069). */
  mcp_servers?: { key: string; name: Record<string, string>; host: string }[] | null
  /** False when the plugin only describes MCP servers: nothing of it runs. */
  runs_code?: boolean
  /** On an update: MCP servers the new version no longer brings. */
  removed_mcp_servers?: { key: string; name: Record<string, string>; host: string }[] | null
  /** It ships scripts that draw its widgets in the viewer's browser (ADR 0114). */
  runs_in_browser?: boolean
  /** What those widgets can have its code on the server work out, with what people type in them (ADR 0116). */
  /** `saves`: it keeps what people enter, for the workspace (ADR 0118). */
  actions?: { key: string; name: LocalizedText; saves?: boolean }[]
  new_actions?: string[]
}

export interface PluginCatalogEntry {
  id: string
  owner: string
  /** Null for a plugin in a folder on the server that names none. */
  repository: string | null
  release: string
  commit: string
  name: LocalizedText
  description: LocalizedText
  version: string
  license: string
  min_securo_version: string
  /** How many items of each kind the plugin brings, by contribution kind. */
  contributes: Record<string, number>
  locales: string[]
  /** The repository's GitHub topics. */
  topics: string[]
  stars: number
  /** Stars gained in the last 7 days. */
  stars_7d: number
  added_at: string | null
  updated_at: string | null
  revoked: boolean
  revoked_reason: string | null
  /** This Securo is at least min_securo_version. */
  compatible: boolean
  /** This Securo can apply everything the plugin contributes. */
  supported: boolean
  /** The workspace types it's meant for. */
  workspaces: string[]
  /** It's meant for this workspace's type. */
  fits_workspace: boolean
  /** Where Securo serves the plugin's icon; null draws the generated badge. */
  icon_url: string | null
  /** Whether the catalog offers this, or a folder on the server. */
  source?: PluginSource
  /** An installed local copy whose folder is gone or can't be used: not for installing. */
  folder_missing?: boolean
  /** What the workspace has, whichever source it came from. */
  installed_version: string | null
  installed_source?: PluginSource | null
  /** False when what the workspace has is turned off. */
  enabled?: boolean
  update_available: boolean
  /** A newer release this Securo can't run yet; null when the one offered is the newest. */
  newer_version?: string | null
  /** The Securo that newer release needs. */
  newer_min_securo_version?: string | null
}

/** The plugins in folders on the server, and for an administrator the folders left out. */
export interface LocalPlugins {
  plugins: PluginCatalogEntry[]
  /** `folder` is null when it's the whole directory that can't be read. */
  problems: { folder: string | null; reason: string }[]
}

/** An item a plugin points at: one of its own, or a built-in default. */
export interface PluginRef {
  key: string
  name: LocalizedText
  default: boolean
}

/** A report a plugin adds to the library: what it adds up, how it splits it, how it's drawn. */
export interface PluginReportDefinition {
  key: string
  name: LocalizedText
  description?: LocalizedText | null
  /** Computed by the plugin's code, which returns a view; otherwise a query Securo runs. */
  code?: boolean
  inputs?: ('transactions' | 'accounts' | 'categories' | 'goals' | 'assets' | 'asset_transactions')[]
  measure: 'expenses' | 'income' | 'net'
  group_by?: 'category' | 'category_group' | 'payee' | 'account' | 'month' | null
  chart: 'bar' | 'line' | 'area' | 'pie' | 'table'
}

/** A dashboard widget a plugin adds (ADR 0034): a report sized for a card, with the width it starts at. */
export interface PluginWidgetDefinition extends PluginReportDefinition {
  width: 'third' | 'half' | 'two_thirds' | 'full'
  /** What it reads, counted back from the month on the dashboard. */
  period: 'month' | 'year_to_date' | 'last_12_months'
}

/** How a value in a view is shown. A percent is the number itself: 12.5 is 12.5%. */
export type ReportViewFormat = 'currency' | 'number' | 'percent' | 'text' | 'date'

/** A report's view: blocks Securo draws with its own components (ADR 0028). */
export interface ReportView {
  currency?: string
  blocks: ReportViewBlock[]
}

/** How much of a row a block takes, on wide screens; a phone stacks them. */
export type ReportViewWidth = 'quarter' | 'third' | 'half' | 'two_thirds' | 'full'

export interface ReportViewSeries {
  name: string
  values: (number | null)[]
  color?: string | null
  /** Drawn as bars, a line or an area, for a chart that mixes them. */
  kind?: 'bar' | 'line' | 'area' | null
  axis?: 'left' | 'right'
  stack?: string | null
  /** From this x on, a projection: drawn dashed. */
  projected_from?: string | number | null
  negative_color?: string | null
}

export interface ReportViewReference {
  label?: string | null
  y?: number | null
  x?: string | number | null
  axis?: 'left' | 'right'
  color?: string | null
}

/** What the browser needs for a block a plugin's script draws (ADR 0114). The block it is on is the plain version. */
export interface CustomWidget {
  plugin_id: string
  workspace_id: string
  /** The release its script and data are from. */
  commit: string
  /** The script's checksum, which it is fetched by. */
  script: string
  libraries: string[]
  /** Pixels held until the script has drawn. */
  height: number
  data: unknown
  /** The keys of its plugin's actions that save (ADR 0118): they go to the route behind the write gate. */
  saves?: string[]
  /** Whether the reader could save when the view was read. Only for turning buttons off: the save route checks for itself. */
  can_save?: boolean
}

interface ReportViewBlockBase {
  title?: string | null
  width?: ReportViewWidth | null
  custom?: CustomWidget | null
}

export type ReportViewBlock = ReportViewBlockBase &
  (
    | { type: 'kpi'; label: string; value: number | null; format?: ReportViewFormat; delta?: number | null; delta_format?: ReportViewFormat | null; delta_good?: 'up' | 'down'; hint?: string | null }
    | {
        type: 'chart'
        chart: 'bar' | 'stacked_bar' | 'horizontal_bar' | 'line' | 'area' | 'stacked_area' | 'pie' | 'donut' | 'scatter' | 'combo'
        x: (string | number)[]
        series: ReportViewSeries[]
        format?: ReportViewFormat
        y2_format?: ReportViewFormat | null
        x_format?: 'text' | 'date' | 'month' | 'number'
        /** A color per point, for a pie, a donut or a one-series bar chart. */
        colors?: (string | null)[] | null
        references?: ReportViewReference[]
      }
    | { type: 'heatmap'; x: (string | number)[]; y: (string | number)[]; values: (number | null)[][]; format?: ReportViewFormat; x_format?: 'text' | 'date' | 'month' | 'number'; color?: string | null }
    | { type: 'treemap'; items: { name: string; value?: number | null; color?: string | null; children?: { name: string; value: number; color?: string | null }[] }[]; format?: ReportViewFormat }
    | { type: 'sankey'; nodes: string[]; links: { source: number; target: number; value: number }[]; format?: ReportViewFormat }
    | { type: 'waterfall'; steps: { label: string; value: number; total?: boolean }[]; format?: ReportViewFormat }
    | { type: 'progress'; items: { label: string; value: number; target: number; color?: string | null; hint?: string | null }[]; format?: ReportViewFormat; over_is?: 'bad' | 'good' }
    | {
        type: 'table'
        columns: { key: string; label: string; format?: ReportViewFormat; total?: boolean; bar?: boolean; signed?: boolean }[]
        rows: Record<string, string | number | null>[]
        sort_by?: string | null
        sort_ascending?: boolean
        page_size?: number
      }
    | { type: 'text'; text: string }
  )

/** A plugin's report, added up by Securo for the period asked. */
export interface PluginReportResponse {
  key: string
  code?: boolean
  measure?: PluginReportDefinition['measure'] | null
  group_by?: PluginReportDefinition['group_by']
  chart?: PluginReportDefinition['chart'] | null
  currency: string
  /** A query report's groups. `label` is null for the rows the page names: `none` and `other`. */
  rows: { key: string; label: string | null; value: number; color: string | null }[]
  total: number
  /** A code report's view, as the plugin drew it. */
  view?: ReportView | null
}

export interface PluginContents {
  category_groups: { key: string; name: LocalizedText; icon: string; color: string }[]
  categories: {
    key: string
    name: LocalizedText
    icon: string
    color: string
    group: PluginRef | null
    treat_as_transfer: boolean
  }[]
  rules: {
    key: string
    name: string
    priority: number
    conditions_op: 'and' | 'or'
    conditions: RuleConditionNode[]
    actions: { op: string; value?: string | boolean | null; category: PluginRef | null }[]
  }[]
  integrations?: PluginIntegration[]
  /** MCP servers for the agents (ADR 0069): described, nothing runs. */
  mcp_servers?: { key: string; name: Record<string, string>; description: Record<string, string> | null; host: string }[]
  network?: PluginHost[]
  api_scopes?: PluginScope[]
  themes?: PluginTheme[]
  reports?: PluginReportDefinition[]
  widgets?: PluginWidgetDefinition[]
  /** Notifications its integrations can raise (ADR 0098). */
  notifications?: PluginNotificationDefinition[]
}

export interface PluginNotificationDefinition {
  key: string
  name: LocalizedText
  description: LocalizedText | null
  /** `event`: told once. `condition`: stays while the plugin keeps saying it. */
  mode: 'event' | 'condition'
}

/** What one release of a plugin changed, in its author's words. */
export interface PluginReleaseNotes {
  version: string
  /** The release's tag on GitHub. */
  release: string
  published_at: string | null
  /** Markdown; empty when the author wrote none. */
  notes: string
}

/** One plugin opened from the catalog. */
export interface PluginDetail {
  plugin: PluginCatalogEntry
  /** Markdown, from the catalog's verified copy. */
  readme: string | null
  /** Null when this Securo can't read what the plugin contains. */
  contents: PluginContents | null
  /** Every release the catalog has notes of, newest first. */
  releases: PluginReleaseNotes[]
  /** The versions among them that an update would bring. */
  whats_new: string[]
}

export interface PluginItem {
  kind: PluginItemKind
  key: string
  name: string
}

/** What installing, updating or removing a plugin does, item by item. */
export interface PluginPlan {
  action: PluginAction
  plugin_id: string
  version: string | null
  /** On removal: values the plugin keeps in this workspace, deleted with it (ADR 0118). */
  stored?: number
  /** A disable with no public version to go back to. */
  turns_off?: boolean
  commit: string | null
  token: string
  create: PluginItem[]
  update: PluginItem[]
  delete: PluginItem[]
  /** Edited by the user: left as they are. */
  keep: PluginItem[]
  /** No longer the plugin's (edited, or still in use): handed over to the user. */
  release: PluginItem[]
  /** Already in the workspace by name: left alone. */
  existing: PluginItem[]
  unresolved: PluginItem[]
  default_categories: string[]
  /** For plugins with code: what the owner agrees to. */
  code?: PluginCodeConsent | null
  /** Themes it adds to the library and takes out of it (members using one go back to Securo's own). */
  themes?: { added: { key: string; name: LocalizedText }[]; removed: { key: string; name: LocalizedText }[] } | null
  /** The releases it brings, newest first; on an install, only the one installed. */
  whats_new?: PluginReleaseNotes[]
  /** The plugin's GitHub repository, which its id doesn't have to match; set in the preview of an install or update. */
  repository?: string | null
}

export interface RuleExportPayload {
  format: 'securo-categorization-rules'
  version: number
  rules: RuleExportItem[]
}

export interface RuleImportResponse {
  imported: number
  skipped: number
  overwritten: number
}

/** One matched transaction in a rule preview, with the category the draft rule
 * would leave it in. `will_change` is false when the rule matches but changes
 * nothing — usually a transaction that already has a category the draft keeps. */
export interface RulePreviewItem {
  id: string
  date: string
  description: string
  amount: number
  currency: string
  type: 'debit' | 'credit'
  current_category_id: string | null
  current_category_name: string | null
  current_has_category_lines?: boolean
  new_category_id: string | null
  new_category_name: string | null
  will_change: boolean
  /** An "Add to group" action would share it with the group. */
  will_share?: boolean
  /** A "Link to holding" action would link it: the holding and the payout's
   * figures in its currency (null figures when no rate is stored yet). */
  link?: RulePreviewLink | null
  /** Why a "Link to holding" action would leave this credit unlinked. */
  link_skip?: RulePreviewLinkSkip | null
}

export type RulePreviewLinkSkip =
  | 'already_linked'
  | 'pending'
  | 'not_eligible'
  | 'holding_not_found'

export interface RulePreviewLink extends TransactionAssetLink {
  currency: string
  gross: number | null
  tax_withheld: number | null
}

export interface RulePreviewResponse {
  matched: number
  will_change: number
  will_share?: number
  will_link?: number
  /** False when the draft's flags mean saving it changes nothing right now —
   * an inactive rule, or one not being applied to existing transactions. */
  will_apply: boolean
  /** One window of the matches, newest first: `offset` through
   * `offset + limit`. More remain while `offset + sample.length < matched`. */
  sample: RulePreviewItem[]
  offset: number
}

export interface ImportLog {
  id: string
  user_id: string
  /** Null for an order import, which lands on holdings rather than an account. */
  account_id: string | null
  account_name: string | null
  /** Currency of the totals; null when the import has no account. */
  account_currency: string | null
  entity: 'transactions' | 'asset_orders'
  filename: string
  format: string
  transaction_count: number
  total_credit: number
  total_debit: number
  created_at: string
}

export interface ImportPreviewTransaction {
  description: string
  amount: number
  date: string
  type: 'debit' | 'credit'
  external_id?: string | null
  currency?: string | null
  fx_rate?: number | null
  payee_raw?: string | null
  category_name?: string | null
  suggested_category_id?: string | null
  suggested_category_name?: string | null
  excluded?: boolean
  category_id?: string | null
  force_uncategorized?: boolean
  notes?: string | null
  /** What an earlier version named this row, sent back so a re-import finds it. */
  previous_description?: string | null
  /** A split across categories read back from a CSV export. */
  category_lines?: { category_name: string; amount: number }[] | null
}

export interface ImportReviewTransaction extends ImportPreviewTransaction {
  _id: string
  excluded: boolean
  selected_category_id?: string | null
}

export type DocumentKind = 'statement' | 'receipt'
export type DocumentVision = 'yes' | 'no' | 'unknown'

export interface DocumentAiStatus {
  /** An owner picked a connection that still works for this workspace. */
  enabled: boolean
  configured: boolean
  connection_id: string | null
  connection_name: string | null
  provider: string | null
  model: string | null
  vision: DocumentVision
  vision_source: 'setting' | 'provider' | 'catalog' | 'none'
  max_file_size_mb: number
  max_pages: number
}

export interface DocumentAiSettings {
  connection_id: string | null
  /** Replaces the connection's default model when set. */
  model: string | null
  vision: 'auto' | 'true' | 'false'
}

export interface DocumentAiSettingsUpdate {
  connection_id: string | null
  model: string | null
  vision: 'auto' | 'true' | 'false'
}

export interface DocumentBalanceCheck {
  opening_balance: string
  closing_balance: string
  computed_closing_balance: string
  difference: string
  ok: boolean
}

export interface DocumentStatementInfo {
  kind: 'bank' | 'credit_card' | 'other'
  institution: string | null
  account_name: string | null
  account_last_digits: string | null
  currency: string | null
  period_start: string | null
  period_end: string | null
  opening_balance: string | null
  closing_balance: string | null
}

export interface DocumentReceiptInfo {
  merchant: string | null
  merchant_tax_id: string | null
  date: string | null
  total: string | null
  currency: string | null
  kind: 'purchase' | 'refund'
  payment_method: string | null
  category_hint: string | null
  items: { description: string; amount: string }[]
}

export interface DocumentReceiptMatch {
  transaction_id: string
  date: string
  description: string
  amount: string
  currency: string
  type: 'debit' | 'credit'
  account_id: string
  account_name: string
  attachments: number
}

export interface DocumentExtraction {
  id: string
  kind: DocumentKind
  status: 'pending' | 'processing' | 'done' | 'failed'
  filename: string
  content_type: string
  size: number
  provider: string | null
  model: string | null
  method: 'text' | 'vision' | null
  pages: number | null
  error_code: string | null
  error: string | null
  created_at: string
  completed_at: string | null
  confirmed_at: string | null
  transaction_id: string | null
  import_log_id: string | null
  statement: DocumentStatementInfo | null
  transactions: ImportPreviewTransaction[]
  balance_check: DocumentBalanceCheck | null
  suggested_account_id: string | null
  dropped: number
  truncated: boolean
  /** Scanned pages the model could not read (it takes no images). */
  unread_pages: number[]
  /** False when a transaction was created but its file could not be stored. */
  attached: boolean | null
  receipt: DocumentReceiptInfo | null
  matches: DocumentReceiptMatch[]
  suggested_category_id: string | null
}

export interface DocumentReceiptTransaction {
  account_id: string
  description: string
  amount: number
  date: string
  type: 'debit' | 'credit'
  currency?: string | null
  category_id?: string | null
  notes?: string | null
}

export interface FailedRow {
  line_number: number
  description: string
  raw_value: string
  error_reason: string
}

export interface HolidayCalendarCountry {
  country: string
  subdivisions: { code: string; name: string }[]
}

/** A brand charged again and again on a credit card (`/api/forecast/card-recurring`). */
export interface CardRecurringItem {
  key: string
  brand: string
  kind: 'subscription' | 'habit'
  merchant_names: string[]
  account_id: string
  occurrence_count: number
  months_with_charges: number
  first_seen_date: string
  last_seen_date: string
  last_amount: string
  monthly_cost: string
  annual_cost: string
  /** A subscription whose bill varies: monthly_cost is its average. */
  amount_varies: boolean
  currency: string
  is_active: boolean
}

export interface CardRecurringResponse {
  workspace_id: string
  currency: string
  items: CardRecurringItem[]
  active_subscriptions_monthly: string
  active_subscriptions_annual: string
  habits_annual: string
  installment_rows_left_out: number
  unconverted_currencies: string[]
}

export interface RecurringTransaction {
  id: string
  user_id: string
  account_id: string | null
  category_id: string | null
  description: string
  amount: number
  currency: string
  type: 'debit' | 'credit'
  frequency:
    | 'weekly'
    | 'biweekly'
    | 'fourweekly'
    | 'monthly'
    | 'quarterly'
    | 'semiannual'
    | 'yearly'
    | 'biennial'
    | 'triennial'
  weekend_adjustment: 'none' | 'previous_friday' | 'next_monday'
  day_of_month: number | null
  business_day: number | null
  count_saturdays: boolean
  /** Country code with an optional subdivision: `BR`, `BR-SP`, `US-NY`. */
  holiday_calendar: string | null
  grace_days: number
  match_keywords: string | null
  /** Optional counterparty required for automatic matching. */
  payee_id: string | null
  /** Use the last matched payment as the next projected amount. */
  follow_last_amount: boolean
  amount_tolerance_percent: number
  start_date: string
  end_date: string | null
  is_active: boolean
  auto_generate: boolean
  next_occurrence: string
  next_due_date?: string
  amount_primary: number | null
  fx_rate_used: number | null
  /** Split across categories: every occurrence starts with these parts. */
  has_category_lines?: boolean
  category_lines?: TransactionCategoryLine[]
  /** `detected` when Securo created it from a pattern in the transactions (ADR 0077); null when a person made it. */
  source?: 'detected' | null
}

// Read-only price-change projections. Derived from linked transaction
// history on the backend; never written back and never mutated client-side.
export type RecurringPriceChangeEligibility =
  | 'insufficient_history'
  | 'no_qualifying_change'
  | 'changes_detected'

export interface RecurringPriceChange {
  recurring_id: string
  previous_transaction_id: string
  current_transaction_id: string
  previous_date: string
  current_date: string
  // Exact two-decimal JSON strings; coerce only for display formatting.
  previous_amount: string
  current_amount: string
  currency: string
  direction: 'increase' | 'decrease'
  absolute_delta: string
  percent_delta: string
  gap_days: number
  baseline_occurrence_count: number
}

export interface RecurringPriceChangeHistory {
  recurring_id: string
  eligible_occurrence_count: number
  eligibility: RecurringPriceChangeEligibility
  changes: RecurringPriceChange[]
}

/** What the active recurring definitions expect in one month (#532). */
export interface RecurringMonthSummary {
  month: string
  currency: string
  income: string
  expenses: string
  net: string
  transfer_count: number
  unconverted_count: number
}

export interface ProjectedTransaction {
  recurring_id: string
  account_id: string | null
  description: string
  amount: number
  amount_primary: number | null
  currency: string
  type: 'debit' | 'credit'
  date: string
  /** The card bill's due date in accrual mode, else `date`. */
  reporting_date?: string | null
  category_id: string | null
  category_name: string | null
  category_icon: string | null
  category_color: string | null
  category_treat_as_transfer: boolean
  /** The total the occurrence counts in (#1177). */
  pnl_direction?: 'income' | 'expense'
  /** Split recurring template: the parts, in the occurrence's currency. */
  has_category_lines?: boolean
  category_lines?: {
    category_id: string
    category_name: string | null
    category_icon: string | null
    category_color: string | null
    amount: number
    treat_as_transfer: boolean
    pnl_direction?: 'income' | 'expense'
  }[]
}

export interface TransactionCalendarItem {
  kind: 'actual' | 'projected'
  id: string | null
  recurring_id: string | null
  date: string
  description: string
  amount: number
  amount_primary: number | null
  currency: string
  type: 'debit' | 'credit'
  account_id: string | null
  account_name: string | null
  category_id: string | null
  category_name: string | null
  category_icon: string | null
  category_color: string | null
  status: string | null
  source: string | null
  transfer_pair_id: string | null
  is_transfer: boolean
  is_ignored: boolean
  exclude_from_pnl: boolean
  has_category_lines?: boolean
}

export interface TransactionCalendarDay {
  date: string
  in_month: boolean
  ending_balance: number
  // Combined totals kept for backwards compatibility.
  income: number
  expense: number
  transfer_net: number
  actual_income: number
  actual_expense: number
  actual_transfer_net: number
  projected_income: number
  projected_expense: number
  projected_transfer_net: number
  actual_count: number
  projected_count: number
  has_income: boolean
  has_expense: boolean
  has_transfer: boolean
  items: TransactionCalendarItem[]
}

export interface TransactionCalendarResponse {
  month: string
  currency: string
  account_ids: string[] | null
  days: TransactionCalendarDay[]
}

export interface DashboardSummary {
  total_balance: Record<string, number>
  total_balance_primary: number
  projected_balance: Record<string, number>
  projected_balance_primary: number
  balance_date: string
  monthly_income: number
  monthly_expenses: number
  monthly_income_primary: number
  monthly_expenses_primary: number
  projected_income?: number
  projected_expenses?: number
  projected_income_primary?: number
  projected_expenses_primary?: number
  accounts_count: number
  pending_categorization: number
  pending_categorization_amount: number
  assets_value: Record<string, number>
  assets_value_primary: number
  /** Checking + savings + wallet (spendable / near-liquid). */
  cash_balance?: Record<string, number>
  cash_balance_primary?: number
  /** Accounts with type=investment (brokerage cash), distinct from assets_value. */
  investment_accounts?: Record<string, number>
  investment_accounts_primary?: number
  primary_currency: string
  // At least one currency bucket had no real FX rate, so the *_primary
  // totals sum it at 1:1 and are an estimate, not a conversion (issue #1165).
  fx_fallback?: boolean
  // Net pending balance from group splits in primary currency.
  // Negative = net liability, positive = net receivable. Already
  // accounts for partial settlements.
  pending_shares_net: number
}

export interface SpendingByCategory {
  category_id: string | null
  category_name: string
  category_icon: string
  category_color: string
  total: number
  projected_total: number
  percentage: number
}

export interface MonthlyTrend {
  month: string
  income: number
  expenses: number
}

export interface DailyBalance {
  day: number
  balance: number | null
}

export interface DailyBaseline {
  day: number
  median: number | null
  lower_quartile: number | null
  upper_quartile: number | null
}

/** End-of-day balance of one account, one point per day (#1202). */
export interface AccountRunningBalancePoint {
  date: string
  balance: number
  balance_primary: number | null
}

export interface BalanceHistory {
  current: DailyBalance[]
  /**
   * True when the curve counts rows linked by reimbursements for the user's
   * share only (netting). False for the real balance, including a chart
   * scoped to some accounts, which cannot net.
   */
  netted?: boolean
  opening_balance: number
  baseline: DailyBaseline[]
  comparison: DailyBalance[] | null
  /** The months ("YYYY-MM") compared to: the ones asked for, or the server's default. */
  comparison_months?: string[]
  comparison_month: string | null
  comparison_opening_balance: number | null
}

export interface Budget {
  id: string
  user_id: string
  category_id: string
  /** In `currency`, the currency it was typed in. */
  amount: number
  currency?: string | null
  /** The same limit in the viewer's display currency. */
  amount_primary?: number | string | null
  month: string
  is_recurring: boolean
}

export interface BudgetVsActual {
  category_id: string
  category_name: string
  category_icon: string
  category_color: string
  group_id: string | null
  group_name: string | null
  budget_amount: number | null
  actual_amount: number
  projected_amount: number
  prev_month_amount: number
  projected_prev_month_amount: number
  percentage_used: number | null
  is_recurring: boolean
}

export interface BudgetSuggestion {
  category_id: string
  category_name: string
  category_icon: string
  category_color: string
  group_id: string | null
  group_name: string | null
  suggested_amount: string
  total_spent: string
  months_with_data: number
  existing_budget: boolean
}

export interface BudgetSuggestionResponse {
  month: string
  months_requested: number
  months_analyzed: number
  suggestions: BudgetSuggestion[]
}

export interface Asset {
  id: string
  user_id: string
  name: string
  /** A user-defined label; provider syncs keep refreshing `name`. */
  display_name?: string | null
  type: string
  currency: string
  units: number | null
  valuation_method: string
  purchase_date: string | null
  purchase_price: number | null
  sell_date: string | null
  sell_price: number | null
  // True once sell_date has come; a sale dated later leaves the holding held until then.
  is_sold: boolean
  growth_type: string | null
  growth_rate: number | null
  growth_frequency: string | null
  growth_start_date: string | null
  is_archived: boolean
  position: number
  current_value: number | null
  current_value_primary: number | null
  gain_loss: number | null
  gain_loss_primary: number | null
  value_count: number
  source: string
  connection_id: string | null
  // The provider's key; a reserve synced as an asset starts with "reserved:" (ADR 0093).
  external_id?: string | null
  isin: string | null
  maturity_date: string | null
  group_id: string | null
  ticker: string | null
  ticker_exchange: string | null
  last_price: number | null
  last_price_at: string | null
  logo_url: string | null
  // Date the sync provider says current_value refers to (YYYY-MM-DD), when it
  // reports one. A stale date is the sign that a position stopped updating.
  provider_value_date: string | null
  // Set while the broker's value replaces a market quote that stopped moving:
  // that quote, its last day, and the day the broker's value refers to.
  stalled_quote?: { price: number; since: string; value_date: string } | null
  // The provider reports this open holding as withdrawn with no record of a
  // sale: it is held at its last known value until the user confirms the sale.
  unconfirmed_withdrawal?: boolean
  // A synced holding whose sale date the user entered, so they can undo it.
  sale_can_be_undone?: boolean
  // Ledger-derived (issue #235): weighted-average cost per unit (preço médio),
  // cost basis of held units, cumulative realized gain, and whether the holding
  // is driven by the transactions ledger.
  average_price: number | null
  total_invested: number | null
  realized_gain: number | null
  transaction_count: number
  /** Whether the ledger holds a trade a bank connection reported (#2683). */
  has_provider_trades?: boolean
  /** Whether the bank connection reports units; the ones shown may come from an import (#2683). */
  has_provider_units?: boolean
  /** Sold holdings only: average buy and sell price, cost of what was sold and what it brought in. */
  average_buy_price?: number | null
  average_sell_price?: number | null
  sold_cost?: number | null
  sale_proceeds?: number | null
  /** Everything the holding paid out that its return counts, before tax, in its own currency. */
  payout_total?: number | null
  /** Income of the last twelve months over what the units held cost, as a percentage. */
  yield_on_cost?: number | null
}

/** One order read from a broker CSV, before it reaches a holding. */
export interface AssetOrderImport {
  row: number
  ticker: string
  date: string
  kind: 'buy' | 'sell' | 'split'
  /** 0 on a split, which carries its ratio in old_units → new_units. */
  quantity: number
  price: number
  fee: number
  currency: string | null
  name: string | null
  notes: string | null
  external_id: string | null
  old_units?: number | null
  new_units?: number | null
  /** Preview only: what the price and the fee become in the holding's currency
   *  when the file paid in another one. Never read back by the import. */
  converted_price?: number | null
  converted_fee?: number | null
  converted_currency?: string | null
  /** The closed holding the preview put this row on. The import reads it back,
   *  so it has to be sent as it came. */
  holding_id?: string | null
}

export interface AssetImportRowError {
  row: number
  reason: string
  ticker: string | null
  detail: string | null
}

export interface AssetImportWarning {
  ticker: string
  reason: string
  wallet: string | null
}

export interface AssetImportPreview {
  orders: AssetOrderImport[]
  errors: AssetImportRowError[]
  warnings: AssetImportWarning[]
  csv_columns: string[]
  parse_error: string | null
  holdings_created: number
  holdings_matched: number
  skipped: number
}

export interface AssetImportResult {
  imported: number
  skipped: number
  holdings_created: number
  holdings_matched: number
  errors: AssetImportRowError[]
  warnings: AssetImportWarning[]
}

export interface AssetTransaction {
  id: string
  asset_id: string
  kind: 'buy' | 'sell' | 'split'
  quantity: number
  price: number
  fee: number
  date: string
  source: string
  notes: string | null
  // Split only: the units held before the split became `new_units` after it
  // (a 100-for-1 split is 1 → 100). Null on buys and sells.
  old_units: number | null
  new_units: number | null
  asset_name: string | null
  ticker: string | null
  currency: string | null
  logo_url: string | null
}

/** A split the server thinks a holding had, from a price that fell or rose
 * by a whole ratio (a 100-for-1 split is old_units 1, new_units 100). It is
 * only applied once the user confirms it. */
export interface AssetSplitSuggestion {
  id: string
  asset_id: string
  date: string
  old_units: number
  new_units: number
  /** 'listed': the market source lists the split. 'estimated': inferred from the price change. */
  source: 'listed' | 'estimated'
  price_before: number
  price_after: number
  units_before: number | null
  units_after: number | null
  average_price_before: number | null
  average_price_after: number | null
}

export type AssetIncomeType =
  | 'dividend'
  | 'interest_on_equity'
  | 'interest'
  | 'distribution'
  | 'return_of_capital'
  | 'other'

/** What a linked credit holds: the payout after tax withheld at source
 * ('net'), or before it, with the tax posted as its own debit ('gross'). */
export type AssetIncomeCashBasis = 'net' | 'gross'

/** A payout a holding made (#2457). Money fields are decimal strings. */
export interface AssetIncome {
  id: string
  asset_id: string
  income_type: AssetIncomeType
  amount: string
  tax_withheld: string
  net_amount: string
  currency: string
  /** The payment date; a linked payout reads it from its credit. */
  date: string
  ex_date: string | null
  notes: string | null
  cash_transaction_id: string | null
  cash_amount: string | null
  cash_currency: string | null
  cash_description: string | null
  cash_basis: AssetIncomeCashBasis
  /** Paid out already: a linked payout once its credit is posted, not
   * ignored and not in the future; an entered one once its date has come. */
  is_received: boolean
}

/** A holding's payouts and what it has received, in the holding's currency. */
export interface AssetIncomeList {
  asset_id: string
  currency: string
  /** Received payouts in `currency` only, return of capital left out; null when none. */
  received_gross: string | null
  received_net: string | null
  items: AssetIncome[]
}

/** Received income, in one currency. */
export interface AssetIncomeFigures {
  gross: string
  tax_withheld: string
  net: string
}

/** Income the holdings paid, by payment date, in the user's currency:
 * received payouts only, return of capital left out. */
export interface AssetIncomeSummary extends AssetIncomeFigures {
  currency: string
  /** Every month of the period (its first day), with its net split two ways;
   * past 50 years, only the months with income. */
  months: (AssetIncomeFigures & {
    month: string
    by_type: Partial<Record<AssetIncomeType, string>>
    by_holding: Record<string, string>
  })[]
  by_type: (AssetIncomeFigures & { income_type: AssetIncomeType })[]
  by_holding: (AssetIncomeFigures & {
    asset_id: string
    asset_name: string
    ticker: string | null
    asset_type: string
    isin: string | null
    is_sold: boolean
    /** The same income in the currencies it was recorded in. */
    recorded: { currency: string; gross: string; net: string }[]
  })[]
  /** Currencies with no exchange rate, left out of every figure. */
  unconverted_currencies: string[]
}

export interface AssetIncomeInput {
  income_type: AssetIncomeType
  amount: string
  tax_withheld: string
  date: string
  ex_date: string | null
  notes?: string | null
  /** The currency the figures were typed in; a new payout is refused when
   * the holding is now in another. */
  currency?: string
}

export interface AssetIncomeLinkInput {
  asset_id: string
  income_type: AssetIncomeType
  cash_amount?: string | null
  tax_withheld: string
  ex_date: string | null
  cash_basis: AssetIncomeCashBasis
  /** The part in the payout's currency, as the broker states it; only for a
   * credit in another currency. Omitted, the server converts at the credit
   * date's rate. */
  converted_part?: string | null
  /** The currency the tax and the stated amount were typed in; the server
   * refuses the save when the payout would be recorded in another. */
  currency?: string
}

export interface AssetIncomeLink {
  income_id: string
  asset_id: string
  asset_name: string
  ticker: string | null
  asset_type: string
  isin: string | null
  is_archived: boolean
  /** The payout's recorded currency. */
  currency: string
  income_type: AssetIncomeType
  cash_amount: string
  cash_basis: AssetIncomeCashBasis
  /** The part in the payout's currency: the net for basis net, the gross for basis gross. */
  converted_part: string
  amount: string
  tax_withheld: string
  net_amount: string
  ex_date: string | null
}

export interface TransactionAssetLinks {
  transaction_id: string
  currency: string
  amount: string
  unallocated: string
  links: AssetIncomeLink[]
  /** Sent back with a save: one made from a form opened on another version
   * is refused (409). */
  version: string
}

export interface TransactionAssetLink {
  asset_id: string
  asset_name: string
  ticker: string | null
  asset_type: string
  isin: string | null
  income_type: AssetIncomeType
}

export interface MarketSymbolMatch {
  symbol: string
  name: string | null
  exchange: string | null
  quote_type: string | null
}

export interface MarketSymbolQuote {
  symbol: string
  name: string | null
  exchange: string | null
  currency: string
  price: number
  quote_type: string | null
}

export type BenchmarkProvider = 'yahoo' | 'b3' | 'custom'

export interface BenchmarkMatch {
  symbol: string
  name: string
  exchange: string | null
  provider: BenchmarkProvider
}

export interface CustomBenchmarkComponent {
  provider: 'yahoo' | 'b3'
  symbol: string
  name: string
  exchange: string | null
  weight: number
}

export interface CustomBenchmark {
  id: string
  name: string
  components: CustomBenchmarkComponent[]
}

export type CustomBenchmarkComponentInput = CustomBenchmarkComponent

export interface CustomBenchmarkInput {
  name: string
  components: CustomBenchmarkComponentInput[]
}

export type PortfolioPerformancePeriod = '3m' | '6m' | 'ytd' | '1y' | '3y' | '5y' | 'max'

/** Time-weighted (how the holdings did) or money-weighted (how your money did). */
export type PerformanceMethod = 'twr' | 'mwr'

/** Per-point values and money moved, aligned with `points`, for range IRRs. */
/** Money put in and money taken out on one date, both positive. */
export type MoneyFlow = [number, number]

export interface MoneyWeightedSeries {
  values: number[]
  flows: MoneyFlow[]
  benchmark_values: Record<string, number[]>
  benchmark_flows: Record<string, MoneyFlow[]>
}

export interface PortfolioPerformancePoint {
  date: string
  portfolio: number
  benchmark: number | null
  // A benchmark is absent on dates before its own start_date.
  benchmarks: Record<string, number>
}

export interface PortfolioRisk {
  start_date: string
  observations: number
  annualized_return: number | null
  annualized_volatility: number | null
  max_drawdown: number | null
  current_drawdown: number | null
  sharpe: number | null
  sortino: number | null
  calmar: number | null
}

export interface HoldingPerformance {
  asset_id: string
  name: string
  ticker: string | null
  currency: string
  start_date: string
  end_date: string
  coverage_reason: 'period_start' | 'since_added' | 'valuation_history'
  period_return_pct: number | null
  contribution_pct: number | null
  weight_start_pct: number | null
  weight_end_pct: number | null
}

export interface BenchmarkPerformance {
  key: string
  symbol: string
  provider: BenchmarkProvider
  benchmark_return: number | null
  excess_return: number | null
  source_error?: 'unavailable' | 'rate_limited' | 'no_data' | 'no_fx_rate' | null
  // First date this benchmark is compared from. Later than the response's
  // start_date when the benchmark's history begins after the portfolio's.
  start_date: string | null
  risk?: PortfolioRisk | null
}

export interface HoldingTradeImport {
  available: boolean
  enabled: boolean
  // Connected holdings whose provider trades couldn't be imported.
  issues: HoldingTradeImportIssue[]
}

export interface HoldingTradeImportIssue {
  connection_id: string
  asset_id: string
  name: string
  ticker: string | null
  // incomplete: the history doesn't add up to the share count reported now.
  // no_history: the provider returned no trades at all.
  status: 'incomplete' | 'no_history'
}

export interface PortfolioPerformance {
  benchmark_symbol: string | null
  benchmark_provider: string | null
  method: PerformanceMethod
  period: PortfolioPerformancePeriod
  start_date: string
  valuation_start_date?: string | null
  end_date: string
  portfolio_return: number | null
  benchmark_return: number | null
  excess_return: number | null
  benchmarks: BenchmarkPerformance[]
  points: PortfolioPerformancePoint[]
  holdings?: HoldingPerformance[]
  money_weighted?: MoneyWeightedSeries | null
  risk?: PortfolioRisk | null
  /** Payouts in these currencies are left out: no exchange rate converts them. */
  unconverted_payout_currencies?: string[]
}

export interface AssetPriceRefreshResult {
  refreshed: number
  skipped: number
  rate_limited: number
}

export interface ArchivedAssetCounts {
  count: number
  by_wallet: Record<string, number>
  ungrouped: number
}

// Cumulative net money put into the portfolio's assets, one point per day it changed.
export interface PortfolioInvestedPoint {
  date: string
  amount: number
}

export interface AssetGroup {
  id: string
  user_id: string
  name: string
  icon: string
  color: string
  position: number
  source: string
  connection_id: string | null
  institution_name: string | null
  asset_count: number
  current_value: number
  current_value_primary: number
}

/** The rate a fixed-income holding grows at, in percent (ADR 0113): a year, on
 * top of a percentage of `index` when it follows one. */
export interface AccrualRate {
  annual_rate: number
  index: string | null
  index_percent: number
}

/** A holding with days before its first value that can be filled in (ADR 0080, ADR 0113). */
export interface HoldingGap {
  asset_id: string
  name: string
  currency: string
  start: string
  end: string
  /** What to search for: the holding's ticker, its provider's code, or its name. */
  query: string
  /** The holding's own market symbol, used without a search. */
  symbol: string | null
  has_filled_values: boolean
  /** Fixed income, filled in from its rate instead of a symbol: the one its
   * connection states, when it does, and the indexes it can follow. */
  accrual: { rate: AccrualRate | null; indexes: string[] } | null
}

export interface PriceHistoryGaps {
  gaps: HoldingGap[]
  /** Holdings with filled-in values, gap or not. */
  filled_asset_ids: string[]
  /** Those among them filled in from their rate. */
  accrual_asset_ids: string[]
}

export type PriceHistoryFillStatus = 'filled' | 'no_gap' | 'no_data' | 'currency_mismatch' | 'mismatch' | 'split_missing' | 'adjusted_units' | 'trades_disagree'

export interface PriceHistoryFillResult {
  status: PriceHistoryFillStatus
  filled: number
  /** With trades_disagree: nothing before this day can be filled in. */
  checked_from?: string | null
}

export interface AssetValue {
  id: string
  asset_id: string
  amount: number
  date: string
  source: string
}

export interface Goal {
  id: string
  user_id: string
  name: string
  target_amount: number
  current_amount: number
  initial_amount?: number
  currency: string
  target_amount_primary: number | null
  current_amount_primary: number | null
  target_date: string | null
  tracking_type: 'manual' | 'account' | 'asset' | 'asset_group' | 'net_worth'
  account_id: string | null
  asset_id: string | null
  asset_group_id: string | null
  status: 'active' | 'completed' | 'paused' | 'archived'
  icon: string | null
  color: string | null
  position: number
  metadata_json: Record<string, unknown> | null
  created_at: string
  updated_at: string
  percentage: number
  remaining_amount?: number
  is_debt_payoff?: boolean
  monthly_contribution: number | null
  on_track: 'ahead' | 'on_track' | 'behind' | 'overdue' | 'achieved' | null
  account_name: string | null
  asset_name: string | null
  asset_group_name: string | null
}

export interface GoalSummary {
  id: string
  name: string
  target_amount: number
  current_amount: number
  initial_amount?: number
  currency: string
  target_date: string | null
  status: string
  icon: string | null
  color: string | null
  percentage: number
  remaining_amount?: number
  is_debt_payoff?: boolean
  monthly_contribution: number | null
  on_track: string | null
}

export interface PaginatedResponse<T> {
  items: T[]
  total: number
  page: number
  limit: number
}

// Income / expense / net totals for all transactions matching the active
// filters (issue #185) — accompanies the paginated /transactions response.
export interface TransactionsSummary {
  income: number
  expense: number
  net: number
  // Absolute total of everything excluded from income/expense for the same
  // rows — transfers, treat_as_transfer categories and ignored items (#242).
  excluded: number
  currency: string
}

export interface PaginatedTransactions extends PaginatedResponse<Transaction> {
  summary?: TransactionsSummary
  /** With `collapse_transfers`, `total` counts rows and this the transactions behind them. */
  transaction_total?: number | null
}

// Reports (universal schema for all report types)
export interface ReportBreakdown {
  key: string
  label: string
  value: number
  color: string
}

export interface ReportSummary {
  primary_value: number
  change_amount: number
  change_percent: number | null
  breakdowns: ReportBreakdown[]
  // Net worth only: some amount had no exchange rate and was counted 1:1.
  fx_fallback?: boolean
}

export interface ReportDataPoint {
  date: string
  value: number
  breakdowns: Record<string, number>
  change: number | null
  composition?: ReportCompositionItem[]
}

export interface CashFlowTimingChange {
  from_date: string
  to_date: string
  amount: string
}

export interface ReportMeta {
  type: string
  series_keys: string[]
  currency: string
  interval: string
  forecast_start_date?: string | null
  baseline_active?: boolean
  baseline_lookback_days?: number | null
  runway_date?: string | null
  lowest_balance?: number | null
  lowest_balance_date?: string | null
  scenario?: { runway_date: string | null; lowest_balance: string; lowest_balance_date: string } | null
  held_installments?: number | null
}

export interface ReportCompositionItem {
  key: string
  label: string
  value: number
  color: string
  group: string
}

export interface CategoryTrendItem {
  key: string
  label: string
  color: string
  total: number
  group: string
  series: ReportDataPoint[]
}

export interface Attachment {
  id: string
  transaction_id: string
  filename: string
  content_type: string
  size: number
  created_at: string
}

export interface ReportResponse {
  summary: ReportSummary
  trend: ReportDataPoint[]
  meta: ReportMeta
  composition: ReportCompositionItem[]
  category_trend: CategoryTrendItem[]
}

// Income & expense statement: signed net amounts (credits positive, debits
// negative) per category group, aligned with `CategoryStatementResponse.months`.
export interface CategoryStatementRow {
  key: string
  kind: 'group' | 'category' | 'uncategorized'
  label: string | null
  icon: string | null
  color: string | null
  category_ids: string[]
  txn_type: 'credit' | 'debit' | null
  values: number[]
  children: CategoryStatementRow[]
}

export interface CategoryStatementSection {
  totals: number[]
  rows: CategoryStatementRow[]
}

export interface CategoryStatementResponse {
  currency: string
  /** "YYYY-MM", newest first. */
  months: string[]
  income: CategoryStatementSection
  expenses: CategoryStatementSection
}

// --- Invoices -------------------------------------------------------------
// The ledger of what clients owe. Only reachable from a business
// workspace: the module resolver leaves `invoices` out of a personal
// workspace's `enabled_modules`, so nothing below is ever fetched there.

/** A decision a human took. Never PATCHed directly — each one has its own
 *  endpoint, because a status that changed always has a reason. */
export type InvoiceStatus = 'draft' | 'open' | 'void' | 'uncollectible'

/** Which side of the ledger a document sits on. Everything the UI writes
 *  today is a receivable; `payable` exists so supplier documents have
 *  somewhere to land without a migration when that path arrives. */
export type InvoiceDirection = 'receivable' | 'payable'

/** What the UI renders. The three terminal decisions above, plus the four
 *  facts the server computes from allocations and the due date. Nothing
 *  here is stored in a column. */
export type InvoiceState =
  | 'draft'
  | 'open'
  | 'partial'
  | 'paid'
  | 'overdue'
  | 'void'
  | 'uncollectible'

export interface InvoiceLine {
  id: string
  /** Where the line came from, when it came from the catalog. The
   *  values below are still the line's own copy. */
  product_id: string | null
  price_id: string | null
  fiscal_refs: Record<string, string> | null
  /** The fiscal document it generates, "none", or null for as the product says. */
  fiscal_document_type: string | null
  description: string
  quantity: string
  unit: string | null
  unit_price: string
  tax_rate: string | null
  total: string
  position: number
}

export interface InvoiceLineInput {
  description: string
  quantity: string
  /** What the quantity counts — hours, words, pieces. Free text, because
   *  a list here would be a guess about somebody else's trade. */
  unit?: string | null
  unit_price: string
  tax_rate?: string | null
  /** Set when the line was filled from a product. Kept when the person
   *  then edits the values: it is still that product, at their price. */
  product_id?: string | null
  price_id?: string | null
  /** Fiscal references for the line. Filled from the product by the
   *  server when omitted. */
  fiscal_refs?: Record<string, string> | null
  fiscal_document_type?: string | null
}

// ---------------------------------------------------------------------------
// Catalog
// ---------------------------------------------------------------------------

export type ProductKind = 'service' | 'product'
export type PriceBilling = 'one_time' | 'recurring'

export interface ProductPrice {
  id: string
  product_id: string
  currency: string
  unit_price: string
  tax_rate: string | null
  billing: PriceBilling
  interval: InvoiceScheduleFrequency | null
  nickname: string | null
  /** A name of the workspace's own choosing, unique among its prices. */
  lookup_key: string | null
  active: boolean
  external_source: string | null
  external_id: string | null
  created_at: string
}

/** A fiscal reference the workspace's jurisdiction suggests on a product. */
export interface ProductFieldSpec {
  key: string
  label_key: string
  /** Which product kinds it applies to; empty means both. */
  kinds: ProductKind[]
}

export interface Product {
  id: string
  name: string
  description: string | null
  kind: ProductKind
  unit: string | null
  active: boolean
  origin: string
  external_source: string | null
  external_id: string | null
  custom_fields: Record<string, string> | null
  /** Fiscal references keyed as the jurisdiction suggests (`ncm`,
   *  `service_code`, `hs_code`...); any key is accepted. */
  fiscal_refs: Record<string, string> | null
  /** The fiscal document it generates, "none", or null for the workspace's default. */
  fiscal_document_type: string | null
  prices: ProductPrice[]
  created_at: string
  /** Derived by the server: how many invoices name this product. */
  invoice_count: number
}

export interface InstallmentInput {
  due_date: string
  amount: string
  label?: string | null
}

export type InstallmentState = 'open' | 'partial' | 'paid' | 'overdue' | 'draft' | 'void' | 'uncollectible'

export interface InvoiceInstallment {
  id: string
  position: number
  label: string | null
  due_date: string
  amount: string
  /** Derived: how much of it the settled money covers, first-to-last. */
  settled: string
  /** The part of `settled` that is tax the fiscal document withholds. */
  withheld: string
  state: InstallmentState
}

export type DeductionKind = 'withholding_tax' | 'gateway_fee' | 'fx_difference' | 'other'

/** Debt closed without money: tax withheld, a fee kept. Counts towards
 *  settled, never towards received. */
export interface InvoiceDeduction {
  id: string
  kind: DeductionKind
  tax_kind: string | null
  amount: string
  note: string | null
  transaction_id: string | null
  deducted_at: string
}

export interface InvoiceAllocation {
  id: string
  transaction_id: string | null
  credit_note_id: string | null
  amount: string
  method: string
  allocated_at: string
  transaction: {
    id: string
    description: string | null
    date: string | null
    amount: string | null
  } | null
}

/** What a filed document proves. Roles, not file types — a nota fiscal,
 *  a facture and a Rechnung are all `fiscal`, and each locale names it. */
export type InvoiceAttachmentKind = 'bill' | 'fiscal' | 'receipt' | 'contract' | 'other'

export interface InvoiceAttachment {
  id: string
  invoice_id: string
  /** The system that produced or delivered the file — a payment
   *  provider, a fiscal-document integration, a mailbox. Null when a
   *  person uploaded it here. */
  source: string | null
  /** Its id in that system, when it has one. */
  external_id: string | null
  kind: InvoiceAttachmentKind
  /** True on the one file that *is* the document. Downloading the invoice
   *  hands this file over instead of a page drawn from our own fields. */
  is_primary: boolean
  document_number: string | null
  issued_at: string | null
  filename: string
  content_type: string
  size: number
  created_at: string
}

export interface Invoice {
  id: string
  payee_id: string | null
  payee: { id: string; name: string } | null
  document_type: string
  direction: InvoiceDirection
  origin: string
  external_source: string | null
  external_id: string | null
  number: number | null
  series: string | null
  /** The name an imported document arrived with, reproduced verbatim.
   *  Null on anything we wrote, which our own counter names instead. */
  external_number: string | null
  status: InvoiceStatus
  state: InvoiceState
  issue_date: string
  due_date: string
  /** The accrual date — competência / fait générateur / Leistungsdatum.
   *  Defaults to `issue_date` and diverges when work was delivered in a
   *  different period from the one it was billed in. */
  competence_date: string | null
  sent_at: string | null
  currency: string
  subtotal: string
  discount: string
  tax_total: string
  total: string
  amount_paid: string
  /** Settled without cash. Not part of `amount_paid`. */
  amount_deducted: string
  balance: string
  days_overdue: number
  /** In a list, where the workspace issues them. Null where it can't have one. */
  fiscal_status?: InvoiceFiscalStatus | null
  /** The next date money is late after; null once nothing is owed. */
  next_due_date: string | null
  notes: string | null
  /** The fiscal document of the whole invoice, "none", or null for as its lines say. */
  fiscal_document_type: string | null
  internal_notes: string | null
  custom_fields: Record<string, string> | null
  /** Frozen at issuance: issuer, counterparty and labels as they were.
   *  Rendered instead of live settings so changing a logo never rewrites
   *  a document the client already received.
   *
   *  `unknown` rather than `any`: the shape is the server's and it grows
   *  (locale and payment details joined it after the first version), so
   *  every reader asserts the one field it wants instead of the type
   *  quietly promising all of them. */
  snapshot: Record<string, unknown> | null
  /** Present once a shareable link exists. Null until someone asks for
   *  one, and null again once revoked. */
  share_token: string | null
  /** Which agreement and period this invoice answers for, when it was
   *  born from or linked to one. Provenance only: nothing about the
   *  money reads these. */
  schedule_id: string | null
  schedule: { id: string; name: string; frequency: InvoiceScheduleFrequency; status: InvoiceScheduleStatus } | null
  sequence: number | null
  period_start: string | null
  period_end: string | null
  lines: InvoiceLine[]
  allocations: InvoiceAllocation[]
  installments: InvoiceInstallment[]
  deductions: InvoiceDeduction[]
  created_at: string
}

// ---------------------------------------------------------------------------
// Recurring invoices
// ---------------------------------------------------------------------------

/** Decisions a person took about an agreement. `past_due` is not one of
 *  them: it is derived from the agreement's invoices. */
export type InvoiceScheduleStatus = 'active' | 'paused' | 'ended'
export type InvoiceScheduleFrequency =
  | 'weekly'
  | 'biweekly'
  | 'monthly'
  | 'quarterly'
  | 'semiannual'
  | 'yearly'
export type InvoiceScheduleEndType = 'never' | 'on_date' | 'after_count'
export type InvoiceScheduleEndReason =
  | 'canceled_by_client'
  | 'canceled_by_us'
  | 'completed'
  | 'unpaid'
  | 'other'

/** What the agreement says from a date on. One row per price change. */
export interface InvoiceScheduleTerm {
  id: string
  effective_from: string
  lines: InvoiceLineInput[]
  discount: string
  subtotal: string
  tax_total: string
  total: string
  created_at: string
}

export interface InvoiceSchedule {
  id: string
  name: string
  payee_id: string | null
  payee: { id: string; name: string } | null
  origin: string
  external_source: string | null
  external_id: string | null
  status: InvoiceScheduleStatus
  pause_reason: 'manual' | 'failures' | null
  ended_at: string | null
  end_reason: InvoiceScheduleEndReason | null
  frequency: InvoiceScheduleFrequency
  start_date: string
  end_type: InvoiceScheduleEndType
  end_date: string | null
  end_count: number | null
  payment_terms_days: number | null
  currency: string
  notes: string | null
  custom_fields: Record<string, string> | null
  next_sequence: number
  last_generated_at: string | null
  consecutive_failures: number
  terms: InvoiceScheduleTerm[]
  created_at: string
  /** Derived by the server on every read; never stored. */
  current_term: InvoiceScheduleTerm | null
  next_term: InvoiceScheduleTerm | null
  monthly_amount: string
  next_period_start: string | null
  invoice_count: number
  amount_invoiced: string
  amount_paid: string
  past_due_count: number
}

export interface InvoiceScheduleCurrencySummary {
  currency: string
  monthly_recurring: string
  active_count: number
  ended_recently_count: number
  monthly_lost: string
  past_due_count: number
}

export interface InvoiceScheduleSummary {
  active_count: number
  paused_count: number
  ended_count: number
  by_currency: InvoiceScheduleCurrencySummary[]
}

export interface InvoiceSchedulePeriod {
  sequence: number
  period_start: string
  period_end: string
  taken: boolean
}

export interface InvoiceAgingBuckets {
  current: string
  d1_30: string
  d31_60: string
  d61_90: string
  d90_plus: string
}

export interface InvoiceSummary {
  outstanding: string
  overdue_amount: string
  overdue_count: number
  received_this_month: string
  buckets: InvoiceAgingBuckets
  upcoming: Invoice[]
}

export interface InvoiceCustomFieldDef {
  key: string
  label: string
  required?: boolean
}

export interface InvoiceTemplate {
  /** Overrides only. Anything left out falls back to the pack for the
   *  issuer's language, resolved server-side. */
  labels?: Record<string, string>
  custom_fields?: InvoiceCustomFieldDef[]
}

export interface InvoiceSettings {
  /** A starting point that fills the next three fields, not a mode: each
   *  one stays individually overridable afterwards. */
  preset: 'tracking' | 'document'
  document_required: boolean
  initial_state: 'draft' | 'open'
  tax_fields: 'hidden' | 'optional' | 'required'
  default_payment_terms_days: number
  number_prefix: string | null
  series: string | null
  next_number: number
  /** The uploaded mark, addressed by an id that never changes for a
   *  given file. Null when none was uploaded. */
  logo_id: string | null
  issuer_display_name: string | null
  footer_note: string | null
  /** Free text: a Pix key, an IBAN, a routing number. Shown on the
   *  document; never parsed. */
  payment_details: string | null
  accent_color: string | null
  template: InvoiceTemplate | null
}

/** The invoice resolved into a document: what the PDF prints and what the
 *  preview shows, from one definition on the server. Nothing here is
 *  recomputed on this side — a second implementation is how the two
 *  would come to disagree. */
export interface InvoiceDocumentParty {
  name: string | null
  legal_name?: string | null
  address: string | null
  email?: string | null
  /** Already masked server-side, because the PDF has no frontend to ask. */
  tax_ids: { label: string; value: string }[]
}

export interface InvoiceDocumentLine {
  description: string
  quantity: string
  unit: string | null
  unit_price: string
  total: string
  tax_rate: string | null
}

export interface InvoiceDocumentPayload {
  number: string | null
  status: InvoiceStatus
  state: InvoiceState
  issue_date: string
  due_date: string
  currency: string
  subtotal: string
  discount: string
  tax_total: string
  total: string
  amount_paid: string
  /** Settled without money arriving: tax withheld, a fee kept. */
  amount_deducted: string
  balance: string
  issuer: InvoiceDocumentParty
  client: InvoiceDocumentParty
  lines: InvoiceDocumentLine[]
  labels: Record<string, string>
  accent_color: string
  logo_url: string | null
  payment_details: string | null
  notes: string | null
  footer_note: string | null
  custom_fields: { label: string; value: string }[]
  /** On a payable the parties are already swapped server-side; this is
   *  carried so the page can say "received" instead of "issued". */
  direction: InvoiceDirection
  /** False when the invoice is only tracking money — the common case
   *  where the fiscal document was issued somewhere else entirely. */
  has_line_items: boolean
  /** Set when a real document was filed under this invoice. When it is,
   *  that file is the document and the page below is only a summary of
   *  it — nothing here needs redrawing. */
  source_file: { id: string; filename: string; content_type: string } | null
  /** The dates the money is expected on, when more than one. */
  installments: { label: string | null; due_date: string; amount: string }[]
}

export interface IssuerTaxId {
  kind: string
  value: string
}

export interface IssuerProfile {
  legal_name: string | null
  address: string | null
  tax_jurisdiction: string | null
  tax_ids: IssuerTaxId[]
}

export type FiscalEnvironment = 'test' | 'production'

export type FiscalFieldKind =
  | 'text'
  | 'percentage'
  | 'select'
  | 'boolean'
  | 'lookup'
  | 'certificate'
  | 'secret'

/** One thing an issuer asks a workspace for before it can issue. */
export interface FiscalConfigField {
  key: string
  /** A translation key, or plain text from an issuer that brings its own. */
  label: string
  kind: FiscalFieldKind
  required: boolean
  choices: string[]
}

export interface FiscalIssuer {
  key: string
  name: string
  jurisdiction: string
  document_type: string
  /** What people call that document. */
  document_name: string
  /** What it documents the sale of. */
  kinds: ProductKind[]
  environments: FiscalEnvironment[]
  config_fields: FiscalConfigField[]
  can_cancel: boolean
  can_replace: boolean
  can_check: boolean
  /** Settings that say what was sold, kept on each product too. */
  item_codes: string[]
}

export type FiscalConfig = Record<string, string | boolean>

/** What a saved certificate is recognized by. The thing itself never comes back. */
export interface FiscalCredential {
  key: string
  holder: string | null
  tax_id: string | null
  valid_until: string | null
}

export interface FiscalIssuerSetup {
  issuer: string
  is_active: boolean
  /** Each invoice asks for its document as it is issued. */
  automatic: boolean
  environment: FiscalEnvironment
  config: FiscalConfig
  credentials: FiscalCredential[]
  /** Required fields with nothing saved. */
  missing: string[]
}

/** Whether this workspace issues fiscal documents, and what each sale generates
 *  when the product doesn't say: a document type, or "none". */
export interface FiscalChoices {
  enabled: boolean
  service_document: string
  product_document: string
}

/** What an invoice generates. */
/** What is known of a client for a document, and what is still missing. */
export interface FiscalClientCheck {
  missing: FiscalProblem[]
  details: FiscalConfig
}

export interface FiscalNeed {
  /** Said for the whole invoice. Null is as its lines say. */
  chosen: string | null
  /** Null for nothing, or when it is mixed. */
  document_type: string | null
  /** Its lines go in different documents, so none is issued for the total. */
  mixed: boolean
  can_change: boolean
  /** Being issued by itself, or what stopped it. */
  automatic: {
    status: 'queued' | 'blocked'
    environment: FiscalEnvironment
    code: string | null
    missing: FiscalProblem[]
  } | null
}

export interface FiscalOption {
  value: string
  label: string
  /** Other settings this choice decides. Empty text clears one. */
  sets: Record<string, string>
  /** Of those, the ones filled with the usual answer while there are others. */
  review: string[]
}

export interface FiscalProblem {
  field: string
  message: string
}

export interface FiscalCheck {
  environment: FiscalEnvironment
  problems: FiscalProblem[]
}

export interface FiscalTaxId {
  kind: string
  value: string
}

/** What to issue from an invoice. Answers left out are as they were last time;
 *  given, they replace all of them. */
export interface FiscalIssuePayload {
  invoice_id: string
  details?: FiscalConfig
  customer?: FiscalConfig
  customer_name?: string
  /** An empty value removes that one. */
  customer_tax_ids?: FiscalTaxId[]
}

export interface FiscalPreview {
  issuer: string
  environment: FiscalEnvironment
  customer_name: string | null
  customer_tax_ids: FiscalTaxId[]
  /** As the client has it, in one text. */
  customer_address: string | null
  /** There is a client for the corrections to be saved on. */
  customer_saved: boolean
  currency: string
  subtotal: string
  discount: string
  total: string
  details: FiscalConfig
  customer: FiscalConfig
  /** What goes in the document where `details` says nothing. */
  applied: Record<string, string>
  /** Where a code given now stays, or null for in this document alone. */
  codes_kept_in: 'product' | 'settings' | null
  /** What the client keeps back. A null amount is the issuer's to work out. */
  withheld: { tax: string; amount: string | null }[]
  /** Empty when it can be issued. */
  missing: FiscalProblem[]
}

export type FiscalDocumentStatus =
  | 'pending'
  | 'processing'
  | 'unknown'
  | 'issued'
  | 'refused'
  | 'cancelled'

export interface FiscalDocument {
  id: string
  invoice_id: string | null
  issuer: string
  document_type: string
  /** What people call it. Null once its issuer is gone. */
  document_name: string | null
  environment: FiscalEnvironment
  status: FiscalDocumentStatus
  series: string
  number: number
  /** What the tax authorities know it by: the access key. */
  external_id: string | null
  document_number: string | null
  verification_url: string | null
  /** In the issuer's own codes and words. */
  refusals: { code: string; message: string }[]
  /** Attachments of the invoice, downloaded as any other. */
  files: { id: string; format: string; filename: string }[]
  customer_name: string | null
  currency: string | null
  total: string | null
  /** The day the service was delivered, which the month's taxes go by. */
  competence_date: string | null
  created_at: string
  requested_at: string
  issued_at: string | null
  cancelled_at: string | null
  /** Its issuer cancels documents at all. */
  can_cancel: boolean
  /** Asked to be cancelled, with the answer still to come. Until then it stands. */
  cancel_requested_at: string | null
  cancel_reason: string | null
  /** Why it wasn't cancelled, the last time it was asked for. */
  cancel_refusals: { code: string; message: string }[]
}

/** How an invoice's fiscal document stands. `missing`: it could have one. */
export type InvoiceFiscalStatus = FiscalDocumentStatus | 'missing'

export type FiscalDocumentGroup = 'refused' | 'waiting' | 'issued' | 'cancelled'

export interface FiscalDocumentFacets {
  /** Where the workspace issues now. */
  environment: FiscalEnvironment
  /** Those with any document. */
  environments: FiscalEnvironment[]
  /** `refused` is only what is still to be put right. */
  counts: Record<'all' | FiscalDocumentGroup, number>
}

export interface InvoiceShareLink {
  token: string
  /** A path, not a URL: only the browser reliably knows the public origin. */
  path: string
}

/** What the filter bar needs to render itself: which years have
 *  invoices, and how many sit in each state for the selected year.
 *  `open` and `overdue` count every year: what is owed is owed today. */
export interface InvoiceFacets {
  years: number[]
  counts: {
    all: number
    open: number
    overdue: number
    paid: number
    draft: number
    /** Without a fiscal document. Null where none is issued. */
    no_document?: number | null
  }
  /** Open invoices the selected year leaves out. */
  open_other_years: number
}

// ---------------------------------------------------------------------------
// Reconciliation
// ---------------------------------------------------------------------------

/** The signals matching consults, as the API sends them.
 *
 *  Deliberately not an open-ended condition tree like the categorization
 *  rules: matching runs on a fixed set of signals, and a form over exactly
 *  those is honest about what the engine can actually look at. */
/** Which moment a rule runs at.
 *
 *  `money_arrives`: a payment lands and we look for the promise it
 *  answers; the promise came first and was waiting.
 *  `invoice_issued`: a document is written and we look back at money that
 *  arrived before it existed, the client who pays and lets the nota
 *  follow. Weaker evidence: that money already had a life of its own.
 *  `both`: the rule trusts either. */
export type Trigger = 'money_arrives' | 'invoice_issued' | 'both'

export interface ReconciliationConditions {
  // -- Which money the rule is written for. Every one of these decides
  //    whether the rule is consulted at all, before any comparison. Absent
  //    means "no limit", never "none".
  /** Only money in these bank accounts. */
  accounts?: { in: string[] }
  /** Only money from these clients. Different from `counterparty`, which
   *  asks whether the payer is the one named on the invoice. */
  payees?: { in: string[] }
  /** Only money coming in, or only money going out. */
  direction?: 'any' | 'credit' | 'debit'
  /** What the statement line has to say, or must not. Case-insensitive. */
  /** One word, or several meaning *any of them*. Stored as written, so a
   *  rule naming one gateway stays a string and does not read as changed. */
  text?: { contains?: string | string[]; not_contains?: string | string[] }

  // -- How closely the pair has to fit.
  counterparty?: 'any' | 'same_payee'
  amount?: {
    /** `partial` is what makes two transactions on one invoice reachable:
     *  every other mode compares against the whole outstanding balance,
     *  and half of it is simply not that. */
    match: 'exact' | 'tolerance' | 'ratio' | 'partial' | 'set'
    percent?: string
    /** For `set`: how many invoices one payment may cover. */
    max_invoices?: number
    epsilon?: string
    ratios?: string
    difference_kind?: string
    /** For `partial`: the smallest fraction of the balance worth
     *  offering, so a token payment is not proposed as an instalment. */
    min_ratio?: string
    /** For `partial`: the largest, above which the gap is a fee or a
     *  withholding rather than an instalment. */
    max_ratio?: string
    /** Bounds on the movement itself, not on how close it is to the
     *  promise: "never link anything over ten thousand on its own". */
    min?: string
    max?: string
  }
  /** Asymmetric on purpose: late is measured from the due date, early from
   *  the day the promise was written. */
  date?: { before_days: number; after_days: number }
  description_similarity?: { min: string }
  currency?: {
    /** Whether a movement may settle a promise held in another currency. */
    conversion: 'reject' | 'allow'
    /** Only these currency codes. */
    in?: string[]
    /** Only currencies other than the workspace's own: what somebody
     *  means by "check anything that is not in our money". */
    foreign?: boolean
  }
  same_account?: boolean
  /** The defining condition of a transfer: the two legs are on different
   *  accounts. The inverse of `same_account`, and its own key so a rule
   *  reads as a list of things that must be true. */
  different_account?: boolean
  /** Only pairs where one of the two legs sits on an account of this
   *  kind. Either leg is enough: a rule that exists to be careful about
   *  credit cards has to fire whichever end the card is on. */
  account_types?: AccountType[]
  /** One side's statement text has to name the other side's account. The
   *  signal that tells two same-day transfers of the same amount apart,
   *  when one line reads "To FORTUNEO ACCOUNT" and the other does not. */
  account_name_in_description?: boolean
  /** How to separate candidates that all fit. `closest_date` takes the
   *  nearest in time and only gives up when nothing separates them, which
   *  is different from `unique_candidate` refusing whenever there is more
   *  than one. */
  tie_break?: 'closest_date'
  unique_candidate?: boolean
}

export interface ReconciliationRule {
  id: string
  node: string
  /** Set only for a rule the workspace wrote. A shipped rule keeps its
   *  translated name, which would otherwise freeze in one language the day
   *  somebody edited a threshold. */
  name?: string | null
  origin: 'default' | 'custom'
  /** Whether this workspace departed from what we ship. Drives the "you
   *  changed this" mark and the offer to put it back. */
  customised: boolean
  enabled: boolean
  outcome: 'link' | 'suggest'
  trigger: Trigger
  when: ReconciliationConditions
  position: number
}

export interface ReconciliationNode {
  node: string
  /** Whether the set is reachable for this workspace at all. The invoice
   *  rules mean nothing where the module is off. */
  active: boolean
  rules: ReconciliationRule[]
  /** Rules we ship that this workspace threw away. Sent so the page can
   *  offer them back: a shipped rule leaves a tombstone rather than a
   *  hole, so we still know its name, and without this the delete is a
   *  trap, because the row is gone and there is nothing left to click. */
  discarded: { id: string; node: string }[]
}

/** A matching policy as a file. Ids are resolved to names on the way out
 *  and looked up again on the way in: a UUID means nothing in another
 *  database. */
export interface ReconciliationPolicyFile {
  format: string
  version: number
  policy_version: number
  nodes: {
    node: string
    rules: {
      id: string
      origin: string
      name: string | null
      enabled: boolean
      outcome: string
      trigger: string
      when: Record<string, unknown>
    }[]
    discarded: string[]
  }[]
}

export interface ReconciliationRulePatch {
  enabled?: boolean
  outcome?: 'link' | 'suggest'
  trigger?: Trigger
  when?: ReconciliationConditions
  position?: number
}

export interface ReconciliationRuleDraft {
  node: string
  name: string
  outcome: 'link' | 'suggest'
  trigger?: Trigger
  when: ReconciliationConditions
  enabled?: boolean
  position?: number | null
}

/** One match the engine was not confident enough to make on its own.
 *
 *  `scores` is a per-signal breakdown rather than one number: "78% sure" is
 *  not something anyone can check, while "the amount is exact and the date
 *  is four days out" tells a person exactly where to look. */
export interface ReconciliationSuggestion {
  id: string
  node: string
  strategy_id: string
  expectation_kind: 'invoice' | 'recurring' | 'transaction'
  expectation_id: string
  expectation_label?: string | null
  amount: string
  scores: {
    strategy?: string
    description?: number
    amount_expected?: string
    amount_moved?: string
    amount_exact?: boolean
    days_apart?: number
    same_counterparty?: boolean
    currency?: string
  }
  status: 'pending' | 'accepted' | 'declined' | 'expired'
  created_at: string
  /** Everything this one question covers. A single entry for the ordinary
   *  case; several when one payment is offered against several invoices,
   *  which is answered whole or not at all. */
  covers: {
    expectation_kind: 'invoice' | 'recurring' | 'transaction'
    expectation_id: string
    label?: string | null
    amount: string
  }[]
  transaction?: {
    id: string
    description?: string | null
    amount: string
    currency?: string | null
    date: string
    type: string
    /** Which account the money moved on. With transfers in the queue the
     *  question is about accounts, so a row naming only the other side
     *  leaves the reader to work out which of theirs this one is. */
    account_id?: string | null
  } | null
}

/** One thing matching did.
 *
 *  `linked` means the rules did it on their own; `accepted` means a person
 *  did, by answering a question. They are never both written for one act:
 *  the allocation an acceptance produces is its consequence, not a second
 *  event, because the whole stream is organised around that one line. */
export interface ReconciliationHistoryEvent {
  id: string
  at: string
  action: 'linked' | 'suggested' | 'accepted' | 'declined' | 'expired' | 'unlinked'
  expectation_kind: 'invoice' | 'recurring' | 'transaction'
  expectation_id: string
  expectation_label?: string | null
  amount: string
  /** What `amount` is denominated in, resolved from the promise. */
  currency?: string | null
  strategy_id?: string | null
  /** Null means the rules acted on their own. */
  user_id?: string | null
  transaction_id?: string | null
  transaction_description?: string | null
}

export type LoanKind = 'mortgage' | 'auto' | 'personal' | 'student' | 'other'
export type LoanRatePeriod = 'monthly' | 'yearly_effective' | 'yearly_nominal'
export type LoanAmortization = 'price' | 'sac'

/** A correction of an indexed contract: from `date` on, balance and payment move by `percent`. */
export interface LoanReadjustment {
  date: string
  percent: number
}

export interface LoanInstallment {
  number: number
  due_date: string
  payment: number
  interest: number
  principal: number
  balance: number
  /** The combined percent of the readjustments applied from this installment on. */
  readjusted_by?: number | null
}

/** The lender's balance on a date, sent to bring a loan's ledger in line. */
export interface LoanBalanceUpdate {
  balance: number
  date: string
  description: string
  category_id?: string | null
}

/** What the backend recorded: positive when the debt grew, 0 when it already matched. */
export interface LoanBalanceAdjustment {
  adjustment: number
  current_debt: number
  transaction_id: string | null
}

/** A manual account's real balance today; on a card, the amount owed. */
export interface AccountBalanceUpdate {
  balance: number
  description: string
  exclude_from_pnl?: boolean
}

/** What the backend recorded: the signed change of the balance, 0 when it already matched. */
export interface AccountBalanceAdjustment {
  adjustment: number
  current_balance: number
  transaction_id: string | null
}

/** A loan's payment schedule, computed by the backend from its contract terms. */
export interface LoanSchedule {
  account_id: string
  currency: string
  current_debt: number
  configured: boolean
  missing: string[]
  monthly_payment: number | null
  payments_due: number | null
  remaining_payments: number | null
  next_payment: LoanInstallment | null
  scheduled_balance: number | null
  ahead_by: number | null
  total_interest: number | null
  total_paid: number | null
  payoff_date: string | null
  projected_payoff_date: string | null
  paid_off: boolean
  /** The next installment split on the real balance, when it differs from the contract's. */
  projected_next_payment?: LoanInstallment | null
  /** Payments left at the current pace, from the real balance. */
  projected_remaining_payments?: number | null
  /** The interest left in those payments, with the readjustments recorded so far. */
  projected_remaining_interest?: number | null
  installments: LoanInstallment[]
  /** Those payments one by one, from the real balance to zero. */
  projected_installments?: LoanInstallment[]
}

/**
 * Transactions by their place in a reimbursement link: either side (`linked`),
 * the original row that has reimbursements (`anchor`), a row that reimburses
 * another (`counterpart`), or neither (`unlinked`).
 */
export type ReimbursementFilter = 'linked' | 'anchor' | 'counterpart' | 'unlinked'

/** The row on the other side of a reimbursement allocation. */
export interface ReimbursementLinkedTransaction {
  id: string
  account_id: string
  description: string
  date: string
  amount: number | string
  currency: string
  type: 'debit' | 'credit'
  /** What is left of the row once its allocations are taken off. */
  unallocated: number | string
}

export interface ReimbursementAllocation {
  id: string
  anchor_id: string
  counterpart_id: string
  /** The part of the counterpart that pays the anchor back, in its currency. */
  amount: number | string
  created_at: string
  transaction: ReimbursementLinkedTransaction
}

/** A transaction's reimbursement links, from its own side. */
export interface TransactionReimbursements {
  transaction_id: string
  counterparts: ReimbursementAllocation[]
  anchors: ReimbursementAllocation[]
  unallocated: number | string
  over_allocated: boolean
  net_amount: number | string | null
}

export type AppNotificationKind =
  | 'connection_error'
  | 'recurring_failed'
  | 'budget_threshold'
  | 'flag_overdue'
  | 'reconciliation_pending'
  | 'category_suggestions'
  | 'invoice_overdue'
  | 'group_expense'
  | 'group_settlement'
  | 'backup_failed'
  | 'quota_excess'
  | 'account_closing'
  | 'agent_routine'
  | 'recurring_detected'

/** A notification a plugin declares, as `plugin:<plugin id>:<key>` (ADR 0098). */
export type PluginNotificationKind = `plugin:${string}`

export type QuotaCounter =
  | 'max_personal_workspaces'
  | 'max_business_workspaces'
  | 'max_bank_connections'
  | 'max_members_per_workspace'

export interface QuotaCounterExcess {
  counter: QuotaCounter
  current: number
  maximum: number | null
  excess: number
}

export interface NotificationPreference {
  kind: AppNotificationKind | PluginNotificationKind
  /** Each channel that reaches the person: `in_app`, and any other set up. */
  channels: Record<string, boolean>
  /** For a plugin's own kind: the plugin that declares it, and its words for it per language. */
  plugin_id?: string | null
  plugin?: LocalizedText | null
  name?: LocalizedText | null
  description?: LocalizedText | null
}

/** A notification of the current workspace: facts, the text is the client's. */
export type AppNotification = {
  id: string
  notified_at: string
  read_at: string | null
  resolved_at: string | null
} & (
  | {
      kind: 'connection_error'
      data: {
        name: string
        connection_id: string
        plugin_id?: string
        code: SyncFailureCode
      }
    }
  | { kind: 'recurring_failed'; data: { recurring_id: string; name: string; date: string } }
  | {
      kind: 'budget_threshold'
      data: {
        category_id: string
        name: string
        month: string
        threshold: number
        actual: string
        budget: string
        currency: string
      }
    }
  | { kind: 'flag_overdue'; data: { count: number } }
  | { kind: 'reconciliation_pending'; data: { count: number } }
  | { kind: 'category_suggestions'; data: { count: number } }
  | {
      kind: 'invoice_overdue'
      data: { invoice_id: string; name: string; date: string; amount: string; currency: string }
    }
  | {
      kind: 'group_expense'
      data: { group_id: string; group: string; actor: string } & (
        | { count: number }
        | { transaction_id: string; name: string; share: string; currency: string; changed: boolean }
      )
    }
  | {
      kind: 'group_settlement'
      data: {
        settlement_id: string
        group_id: string
        group: string
        actor: string
        payer: string
        receiver: string
        amount: string
        currency: string
      }
    }
  | { kind: 'backup_failed'; data: { failed_at: string } }
  | {
      kind: 'quota_excess'
      data: { effective_at: string; in_effect: boolean; sync_paused: boolean; counters: QuotaCounterExcess[] }
    }
  | { kind: 'account_closing'; data: { closing_on: string } }
  | { kind: 'agent_routine'; data: { routine_id: string; run_id: string; agent_id: string; routine: string; title: string } }
  | {
      kind: 'recurring_detected'
      data: { count: number; recurring_ids: string[]; trigger: 'sync' | 'first_sync' | 'import'; assistant: boolean }
    }
  | PluginNotification
)

/** What a plugin said, in its own words per language (ADR 0098), and what Securo knows of where it leads. */
export interface PluginNotification {
  kind: PluginNotificationKind
  data: {
    plugin_id: string
    plugin: LocalizedText
    connection_id: string
    connection: string
    text: LocalizedText
    /** An account the connection synced. */
    account_id?: string
    /** A transaction the connection synced. */
    transaction_id?: string
  }
}

export interface AppNotificationList {
  items: AppNotification[]
  total: number
  unread_count: number
}

/** A line of the month sheet widget. */
export interface MonthSheetRow {
  kind: 'income' | 'fixed' | 'card' | 'variable'
  transaction_id: string | null
  recurring_id: string | null
  account_id: string | null
  description: string
  detail: string | null
  date: string
  amount: string
  settled_amount: string
  /** The part of a card bill's `settled_amount` that did not leave the chosen
   * accounts in this month. */
  paid_outside_month: string
  remaining: string
  status: 'settled' | 'partial' | 'waiting' | 'planned' | 'open'
  can_settle: boolean
  /** The currency the amounts are in when no rate brings them to the sheet's;
   * the row is then out of every total. */
  unconverted_currency?: string | null
}

export interface MonthSheetSection {
  rows: MonthSheetRow[]
  total: string
}

export interface MonthSheetOutside {
  name: string | null
  category: string | null
  date: string | null
  amount: string
}

export interface MonthSheet {
  /** The key date of the month, the first of a calendar month. */
  month: string
  /** The first and last day the month covers (ADR 0105). */
  start: string
  end: string
  today: string
  currency: string
  income: MonthSheetSection
  fixed: MonthSheetSection
  cards: MonthSheetSection
  variable: MonthSheetSection
  opening_balance: string | null
  result: string
  outside: string
  outside_items: MonthSheetOutside[]
  /** Still to happen, and neither income nor spending: a loan payment. */
  outside_ahead: MonthSheetOutside[]
  days: { date: string; balance: string }[]
  balance: string | null
  expected_balance: string | null
}
