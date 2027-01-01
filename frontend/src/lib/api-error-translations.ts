// The app configures the default i18next instance (see lib/i18n.ts); reading
// it here avoids importing that module and its browser-only setup.
import i18n from 'i18next'
import { quotaMessageKey } from '@/lib/quota'

/**
 * Backend messages the user can trigger from the UI, mapped to translation
 * keys. The API answers in English; without this the toast would too.
 * Matching is on the exact message, so a backend wording change falls back
 * to the English text instead of showing the wrong translation. Messages that
 * spell a number into the sentence are matched by `MESSAGE_PATTERNS` instead.
 */
const KNOWN_MESSAGES: Record<string, string> = {
  'Remove pocket spending assignments before reducing its allocated deposits': 'goals.pocketSpendingDependsOnDeposit',
  'A pocket requires a linked account': 'goals.pocketErrors.accountRequired',
  'Pockets are not supported on credit card accounts': 'goals.pocketErrors.creditCardUnsupported',
  "Initial allocation exceeds the account's available balance": 'goals.pocketErrors.initialExceedsAvailable',
  'Pocket tracking type cannot be converted after creation': 'goals.pocketErrors.cannotConvertType',
  "A pocket's linked account cannot be changed": 'goals.pocketErrors.accountImmutable',
  'A pocket always uses its account currency': 'goals.pocketErrors.currencyFromAccount',
  "A pocket's current amount is derived from its allocations": 'goals.pocketErrors.currentAmountDerived',
  'Target amount must be greater than zero for pocket goals': 'goals.pocketErrors.targetMustBePositive',
  'Only pocket goals can be adjusted': 'goals.pocketErrors.onlyPocketsAdjustable',
  'Only active pockets can receive new reservations': 'goals.pocketErrors.onlyActiveReserve',
  'Adjustment would make the pocket balance negative': 'goals.pocketErrors.adjustmentNegative',
  "Adjustment exceeds the account's available balance": 'goals.pocketErrors.adjustmentExceedsAvailable',
  'amount must not be zero': 'goals.pocketErrors.adjustmentNonZero',
  'Transaction account changed; retry this operation': 'goals.pocketErrors.transactionAccountChanged',
  'Transaction transfer changed; retry this operation': 'goals.pocketErrors.transactionTransferChanged',
  'Connection links changed; retry this operation': 'accounts.connectionLinksChanged',
  'Linked asset must be a property or vehicle in the same workspace': 'accounts.collateralAssetInvalid',
  'Only loan accounts can be linked to a property': 'accounts.collateralLoanOnly',
  'Pocket allocations can have at most two decimal places': 'goals.allocationMaxDecimals',
  'A pocket can have at most one opening allocation': 'goals.pocketErrors.duplicateOpening',
  'Only transaction pocket allocations can reference a transaction': 'goals.pocketErrors.transactionReferenceOnly',
  'Unsupported pocket allocation source': 'goals.pocketErrors.unsupportedAllocationSource',
  'Invalid pocket allocation amount': 'goals.pocketErrors.invalidAllocationAmount',
  'Invalid pocket allocation entry': 'goals.pocketErrors.invalidAllocationEntry',
  'Duplicate pocket allocation id': 'goals.pocketErrors.duplicateAllocationId',
  'Transaction type must be debit or credit': 'goals.pocketErrors.invalidTransactionType',
  'Transaction not found': 'goals.pocketErrors.transactionNotFound',
  'Only posted transactions can be assigned to pockets': 'goals.pocketErrors.postedOnly',
  'Mortgage principal entries cannot be assigned to pockets': 'goals.pocketErrors.mortgagePrincipal',
  'Pocket assignments require a positive transaction amount': 'goals.pocketErrors.positiveAmountRequired',
  'Ignored transactions cannot be assigned to pockets': 'goals.pocketErrors.ignoredTransaction',
  'Pocket assignments exceed the transaction amount': 'goals.pocketErrors.exceedsTransaction',
  'Pocket and transaction must use the same account': 'goals.pocketErrors.sameAccount',
  'Pocket and transaction must use the same currency': 'goals.pocketErrors.sameCurrency',
  'Pocket withdrawal exceeds its reserved balance': 'goals.pocketErrors.withdrawalExceedsReserved',
  'Pocket assignments no longer match the transaction type': 'goals.pocketErrors.typeMismatch',
  'A transaction can assign each pocket only once': 'goals.pocketErrors.duplicatePocket',
  'Pocket not found': 'goals.pocketErrors.pocketNotFound',
  'Synced opening balances cannot be assigned to pockets': 'goals.pocketErrors.syncedOpeningBalance',
  'Only active pockets can receive transaction deposits': 'goals.pocketErrors.onlyActiveDeposit',
  'Archived pockets cannot be used by a transaction': 'goals.pocketErrors.archivedUnavailable',
  "Pocket assignments exceed the account's available balance": 'goals.pocketErrors.exceedsAvailable',
  'Remove pocket assignments before ignoring this category': 'goals.pocketErrors.removeBeforeIgnoreCategory',
  "Remove this account's pockets before changing it to a credit card": 'goals.pocketErrors.removeBeforeCreditCard',
  'Pocket assignments are not supported for installment series': 'goals.pocketErrors.installmentsUnsupported',
  'These transactions changed since we asked. Check them again.': 'reconciliation.suggestionStale',
  'This charge is still pending at the bank. Accept it once it posts.': 'reconciliation.chargePending',
  'This recurring transaction has already ended. Move its end date to turn it back on.': 'recurring.alreadyEnded',
  'end_date cannot be before start_date': 'recurring.endBeforeStart',
  'This recurring transaction is inactive. Turn it on to generate it.': 'recurring.generateInactive',
  'This recurring transaction has no occurrence left before its end date': 'recurring.generateNothingLeft',
  'This recurring transaction has no account to write to. Pick one to generate it.': 'recurring.generateNoAccount',
  'This recurring transaction is being updated. Try again in a moment.': 'recurring.generateBusy',
  "This recurring transaction's next date has changed. Check it and try again.": 'recurring.generateMoved',
  'name must not be blank': 'categories.nameRequired',
  'Enter a valid http or https endpoint URL': 'agents.connections.baseUrlInvalid',
  'Stopped.': 'agents.chat.stopped',
  'This split suggestion was already answered.': 'assets.splitSuggestion.answered',
  'The answer was interrupted when the server restarted. Ask again to continue.': 'agents.chat.interrupted',
  'The agent is still answering in this conversation': 'agents.chat.stillAnswering',
  'The recording is empty.': 'agents.voice.errors.empty',
  'The recording is too long.': 'agents.voice.errors.tooLong',
  'This audio format is not supported.': 'agents.voice.errors.format',
  'The transcription service could not be reached.': 'agents.voice.errors.service',
  'The transcription service refused the recording.': 'agents.voice.errors.service',
  'The transcription service returned an invalid answer.': 'agents.voice.errors.service',
  'Voice input is not enabled in this workspace': 'agents.voice.errors.off',
  'This connection cannot transcribe audio': 'agents.voice.settings.cannotTranscribe',
  'Only photos (PNG, JPEG, WebP) and PDFs can be attached.': 'agents.attachments.errors.type',
  'Attach up to 3 files at a time.': 'agents.attachments.errors.count',
  'The attached files are too large. Keep them under 10 MB together.': 'agents.attachments.errors.size',
  'A PDF is password protected.': 'agents.attachments.errors.encrypted',
  'An attached file could not be read.': 'agents.attachments.errors.unreadable',
  "This agent's model does not read images. Pick a model that does in the agent's settings, or attach a PDF with text.": 'agents.attachments.errors.vision',
  'Cannot change amount or date on a synchronized transaction': 'transactions.syncedAmountDateError',
  'A category split needs at least two lines': 'categoryLines.errors.tooFewLines',
  'Each category can appear only once in a split': 'categoryLines.errors.duplicateCategory',
  'Each line needs an amount': 'categoryLines.errors.invalidLines',
  'Each line amount must be positive': 'categoryLines.errors.invalidLines',
  'Each line needs a percentage': 'categoryLines.errors.invalidLines',
  'Each line percentage must be positive': 'categoryLines.errors.invalidLines',
  'The lines must add up to the transaction amount': 'categoryLines.errors.amountMismatch',
  'The line percentages must add up to 100': 'categoryLines.errors.percentMismatch',
  'The transaction amount is too small to split this way': 'categoryLines.errors.tooSmall',
  'An ignored category cannot be used in a category split': 'categoryLines.errors.ignoredCategory',
  'A hidden category cannot be used in a category split': 'categoryLines.errors.hiddenCategory',
  'A credit on a credit card cannot have a line in a transfer category': 'categoryLines.errors.cardCreditTransfer',
  'A transfer cannot be split across categories': 'categoryLines.errors.transfer',
  'An ignored transaction cannot be split across categories': 'categoryLines.errors.ignoredTransaction',
  'This transaction cannot be split across categories': 'categoryLines.errors.notSplittable',
  'A card statement charge cannot be split across categories': 'categoryLines.errors.notSplittable',
  'A transaction with no amount cannot be split across categories': 'categoryLines.errors.noAmount',
  'Remove the split among people before splitting across categories': 'categoryLines.errors.hasGroupSplit',
  'Remove the mortgage breakdown before splitting across categories': 'categoryLines.errors.hasMortgage',
  'An installment series cannot be split across categories': 'categoryLines.errors.installments',
  'An installment in this series is split across categories; edit it on its own': 'categoryLines.errors.installmentScope',
  'Choose either a category or a split across categories': 'categoryLines.errors.categoryAndLines',
  'Undo the split across categories before choosing a single category': 'categoryLines.errors.undoFirstCategory',
  'Send the category lines along with the new amount': 'categoryLines.errors.amountNeedsLines',
  'Undo the split across categories before linking it as a transfer': 'categoryLines.errors.undoFirstTransfer',
  'Undo the split across categories before splitting among people': 'categoryLines.errors.undoFirstGroupSplit',
  'Undo the split across categories before adding a mortgage breakdown': 'categoryLines.errors.undoFirstMortgage',
  'A transfer cannot be linked as a reimbursement': 'reimbursements.errors.transfer',
  'A transaction left out of reports cannot be linked as a reimbursement': 'reimbursements.errors.excluded',
  'This transaction cannot be linked as a reimbursement': 'reimbursements.errors.notLinkable',
  'A transaction with no amount cannot be linked as a reimbursement': 'reimbursements.errors.noAmount',
  'A transaction in an ignored or transfer category cannot be linked as a reimbursement': 'reimbursements.errors.category',
  'A transaction split among people cannot be linked as a reimbursement': 'reimbursements.errors.groupSplit',
  'A reimbursement cannot have reimbursements of its own': 'reimbursements.errors.chain',
  'A transaction with reimbursements of its own cannot be a reimbursement': 'reimbursements.errors.chain',
  'A reimbursement must go in the opposite direction': 'reimbursements.errors.direction',
  'A reimbursement cannot be allocated beyond its amount': 'reimbursements.errors.beyondAmount',
  'The amount cannot be less than what is allocated out of it': 'reimbursements.errors.shrink',
  'Unlink the reimbursements before changing the direction': 'reimbursements.errors.unlinkFirstDirection',
  'Unlink the reimbursements before splitting among people': 'reimbursements.errors.unlinkFirstGroupSplit',
  'Unlink the reimbursements before linking it as a transfer': 'reimbursements.errors.unlinkFirstTransfer',
  'A recurring transaction with the same description, frequency and start date already exists':
    'recurring.duplicate',
  'This transaction already belongs to a recurring transaction':
    'recurring.alreadyLinked',
  'This category is used in transactions split across categories. Change those splits first.':
    'categoryLines.errors.categoryInUse',
  'Category group is still referenced by rules and cannot be deleted. Update or remove those rules first.':
    'groups.inUseByRules',
  'Transactions split across categories cannot move into an ignored or hidden category.':
    'categoryLines.errors.destinationInvalid',
  'These budgets are in different currencies and there is no exchange rate for their month to combine them.':
    'categoryLines.errors.mergeNeedsRate',
  'This workspace is suspended, so it can be read and exported but not changed': 'workspaceStatus.error',
  'This account is being closed, so it can be read and exported but not changed': 'accountClosing.error',
  // Budget amount bounds, raised by the schema as a 422 for every create,
  // update and batch call.
  'The budget limit must be at least 0.01': 'budgets.amountTooSmall',
  'The budget limit is too large': 'budgets.amountTooLarge',
  'The budget limit cannot be negative': 'budgets.amountNegative',
  // The bounds of app/core/money.py, on a typed or a derived value.
  'amount must be greater than zero': 'transactions.amountErrors.notPositive',
  'amount must be at least 0.01': 'transactions.amountErrors.tooSmall',
  'amount must be at most 9999999999999.99': 'transactions.amountErrors.tooLarge',
  'amount cannot be null': 'transactions.amountErrors.required',
  'amount_primary must be greater than zero': 'transactions.amountErrors.convertedNegative',
  'amount_primary must be at most 9999999999999.99': 'transactions.amountErrors.convertedTooLarge',
  'fx_rate_used must be greater than zero': 'transactions.amountErrors.rateNotPositive',
  'fx_rate_used must be at most 9999999999.9999999999': 'transactions.amountErrors.rateTooLarge',
  // Linking a transaction to a group settlement, refused by the service.
  'Settlements linked to this transaction would exceed its amount':
    'splitGroups.errorExceedsAmount',
  'Only the receiver can link their incoming transaction':
    'splitGroups.errorOnlyReceiver',
  "Linked transaction must be your own credit in the settlement's currency":
    'splitGroups.errorReceiverCurrency',
  'This credit was created by a settlement; link the one your bank shows':
    'splitGroups.errorReceiverSettlementCredit',
  "The transaction's account is closed": 'splitGroups.errorReceiverClosedAccount',
  'This settlement changed while saving; try again': 'splitGroups.errorSettlementChanged',
  // The chat refusing on a managed instance (ADR 0064): the agent builder,
  // the LLM connections and any agent other than the workspace's assistant.
  'Not available on this instance': 'agents.globalChat.notAvailable',
  'The assistant is not available right now. Try again in a moment.':
    'agents.globalChat.managedUnavailable',
  'Agent reached its tool-call limit.': 'agents.globalChat.toolLimit',
  // The instance has no free database connection right now (issue #600).
  'The instance is at its database connection limit. Try again in a moment.':
    'common.databaseBusy',
  // Fixed answers to an unexpected error, whose own text stays in the server
  // log because it can carry SQL and its parameters (task 645).
  'The goal could not be saved. Try again.': 'goals.saveFailed',
  // The goal routes' own refusals (issue #763).
  'Goal not found': 'goals.notFound',
  'Linked account not found': 'goals.linkedAccountNotFound',
  'Linked asset not found': 'goals.linkedAssetNotFound',
  'Linked wallet not found': 'goals.linkedWalletNotFound',
  'The bank provider could not complete the request. Try again in a moment.':
    'connections.providerFailed',
  'The sync failed. Try again in a moment.': 'connections.syncFailed',
  // A plugin connection whose sync or routine is already running (issue #2037).
  'The connection is busy; try again in a moment': 'accounts.connectionBusy',
  'Something went wrong while answering. Try again.': 'agents.globalChat.unknownError',
  // Debt payoff / goal target validation (issue #1759).
  'Target amount must be greater than zero, or greater than a negative starting balance for debt payoff goals':
    'goals.invalidTargetAmount',
}

/**
 * Messages whose English text spells a number into the sentence. An exact
 * entry would stop translating the day the backend moves the limit, so the
 * pattern matches the whole message with that value as a slot.
 */
const MESSAGE_PATTERNS: ReadonlyArray<{ pattern: RegExp; key: string }> = [
  // The calendar refuses a month far from today (issue #598); the router's
  // window (50 years) is interpolated into the message.
  {
    pattern: /^month must be within \d+ years of today$/,
    key: 'transactions.calendarMonthOutOfRange',
  },
  {
    pattern: /^Backup pocket .+ has no restorable account$/,
    key: 'goals.pocketErrors.backupPocketNoAccount',
  },
  {
    pattern: /^Backup pocket assignment .+ has no restorable transaction$/,
    key: 'goals.pocketErrors.backupAssignmentNoTransaction',
  },
]

function knownKey(message: string): string | undefined {
  return (
    KNOWN_MESSAGES[message] ??
    MESSAGE_PATTERNS.find(({ pattern }) => pattern.test(message))?.key
  )
}

/** Pydantic prefixes a validator's own message with this. */
const PYDANTIC_VALUE_ERROR = 'Value error, '

/**
 * One entry of a 422 validation list, translated when its message is a known
 * one, else null so the caller keeps the raw `field: message` form.
 */
export function translateValidationMessage(msg: string): string | null {
  const text = msg.startsWith(PYDANTIC_VALUE_ERROR) ? msg.slice(PYDANTIC_VALUE_ERROR.length) : msg
  const key = knownKey(text)
  return key && i18n.isInitialized && i18n.exists(key) ? i18n.t(key) : null
}

/**
 * Codes whose message carries values the user has to see (the units an entry
 * sells, the units the holding left). The English `message` spells those
 * numbers into a sentence, so matching its text would only ever translate one
 * pair of numbers: the code picks the sentence and the values fill it in.
 */
const KNOWN_CODES: Record<string, string> = {
  import_undo_oversell: 'import.undoOversell',
  import_undo_too_large: 'import.undoTooLarge',
  user_sole_owner: 'admin.users.soleOwner',
  payee_has_schedules: 'payees.hasSchedules',
  // A holding's payouts and the credits behind them (ADR 0094). `no_rate`
  // carries `from`, `to` and `date`.
  asset_income_not_credit: 'assetIncome.errors.notCredit',
  asset_income_transfer_leg: 'assetIncome.errors.transferLeg',
  asset_income_zero_amount: 'assetIncome.errors.noAmount',
  asset_income_bookkeeping_source: 'assetIncome.errors.bookkeepingSource',
  asset_income_ignored: 'assetIncome.errors.ignored',
  asset_income_reimbursement_linked: 'assetIncome.errors.reimbursementLinked',
  asset_income_holding_twice: 'assetIncome.errors.duplicateHolding',
  asset_income_parts_over_credit: 'assetIncome.errors.partsExceed',
  asset_income_part_missing: 'assetIncome.errors.partMissing',
  asset_income_part_not_positive: 'assetIncome.errors.partNotPositive',
  asset_income_no_rate: 'assetIncome.errors.noRate',
  asset_income_converted_part_same_currency: 'assetIncome.errors.convertedPartSameCurrency',
  asset_income_tax_not_below_gross: 'assetIncome.errors.taxTooHigh',
  asset_income_gross_too_large: 'assetIncome.errors.grossTooLarge',
  asset_income_linked_amount: 'assetIncome.errors.linkedAmount',
  asset_income_linked_date: 'assetIncome.errors.linkedDate',
  asset_income_other_workspace: 'assetIncome.errors.otherWorkspace',
  asset_income_asset_not_found: 'assetIncome.errors.holdingNotFound',
  asset_income_edit_direction: 'assetIncome.errors.unlinkBeforeDirection',
  asset_income_edit_currency: 'assetIncome.errors.unlinkBeforeCurrency',
  asset_income_edit_below_linked: 'assetIncome.errors.amountBelowLinked',
  asset_income_transfer_linked: 'assetIncome.errors.unlinkBeforeTransfer',
  asset_income_payout_linked: 'assetIncome.errors.linkedNotReimbursable',
  // A save from a form opened before the links or the holding's currency
  // changed (409): `currency_changed` carries `currency`.
  asset_income_links_changed: 'assetIncome.errors.linksChanged',
  asset_income_currency_changed: 'assetIncome.errors.currencyChanged',
}

const PAIRED_TRANSFER_POCKET_PREFIX = 'Pocket assignments on the paired transfer are invalid: '
const RESTORE_BACKUP_PREFIX = 'Could not restore backup: '

/** Whether the API message is one the app knows and translates, even when
 *  its English translation reads the same as the message. */
export function isKnownApiMessage(message: string): boolean {
  return (
    Boolean(knownKey(message))
    || message.startsWith(PAIRED_TRANSFER_POCKET_PREFIX)
    || message.startsWith(RESTORE_BACKUP_PREFIX)
  )
}

export function translateApiMessage(message: string): string {
  if (message.startsWith(PAIRED_TRANSFER_POCKET_PREFIX)) {
    const key = 'goals.pocketErrors.pairedTransferInvalid'
    if (i18n.isInitialized && i18n.exists(key)) {
      const reason = translateApiMessage(message.slice(PAIRED_TRANSFER_POCKET_PREFIX.length))
      return i18n.t(key, { reason })
    }
    return message
  }
  if (message.startsWith(RESTORE_BACKUP_PREFIX)) {
    const key = 'backup.restoreFailedWithReason'
    if (i18n.isInitialized && i18n.exists(key)) {
      const reason = translateApiMessage(message.slice(RESTORE_BACKUP_PREFIX.length))
      return i18n.t(key, { reason })
    }
    return message
  }
  const key = knownKey(message)
  return key && i18n.isInitialized && i18n.exists(key) ? i18n.t(key) : message
}

/**
 * The text to show for a `{ code, message }` detail: the translation of its
 * code when there is one, else its message (translated when a known one).
 */
export function translateApiDetail(detail: Record<string, unknown>): string | null {
  const key = typeof detail.code === 'string'
    ? detail.code === 'quota_exceeded' && typeof detail.counter === 'string'
      // A usage limit (ADR 0049): the counter picks the sentence.
      ? quotaMessageKey(detail.counter, false, Number(detail.maximum))
      : KNOWN_CODES[detail.code]
    : undefined
  if (!key || !i18n.isInitialized) return fallbackMessage(detail)
  const values: Record<string, string | number> = {}
  for (const [name, value] of Object.entries(detail)) {
    if (typeof value === 'string' || typeof value === 'number') values[name] = String(value)
  }
  if (detail.code === 'quota_exceeded') {
    values.label = i18n.t(`quota.counters.${String(detail.counter)}`)
    // The limit's sentences have plural forms: a limit of 1 reads in the singular.
    values.count = Number(detail.maximum) || 0
  }
  return i18n.exists(key, values) ? i18n.t(key, values) : fallbackMessage(detail)
}

function fallbackMessage(detail: Record<string, unknown>): string | null {
  const message = detail.message
  return typeof message === 'string' && message.trim() ? translateApiMessage(message) : null
}

