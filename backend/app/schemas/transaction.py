import uuid
from datetime import date as _Date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from app.core.currency import clean_currency_input, normalize_currency_code
from app.core.money import bounded_fx_rate, bounded_money, check_zero_rate
from app.schemas.asset_income import TransactionAssetLink
from app.schemas.category import CategoryRead
from app.schemas.transaction_category_line import (
    TransactionCategoryLineRead,
    TransactionCategoryLinesInput,
)
from app.schemas.transaction_split import (
    TransactionSplitInput,
    TransactionSplitRead,
    TransactionSplitsInput,
)
from app.schemas.goal import GoalAllocationInput, GoalAllocationRead


def _bound_money_field(
    value: Optional[Decimal], info: ValidationInfo
) -> Optional[Decimal]:
    """Bound one money input to what its column holds (ADR 0008).

    The columns round to cents and hold 13 digits, so `0.001` was accepted and
    stored as 0.00 and `1e15` failed at commit with a raw database error
    (issues #270 and #321). `amount_primary` is a converted value and may be
    0.00: 0.01 BRL at 0.2 is 0.002 USD, and the backend itself stores that
    row as 0.00, so refusing it locked the row out of every edit (issue #330).
    """
    if value is None:
        return None
    field = info.field_name or "amount"
    if field == "fx_rate_used":
        return bounded_fx_rate(value, field, allow_zero=True)
    return bounded_money(
        value, field, allow_zero=field in ("amount_primary", "amount_primary_shown")
    )


# What a row may be stored as. Any other value was a 201 that reports ignored
# and refund netting crashed on.
TransactionType = Literal["debit", "credit"]


class TransactionBase(BaseModel):
    description: str
    amount: Decimal
    date: _Date
    type: TransactionType
    external_id: Optional[str] = None
    currency: Optional[str] = None
    fx_rate: Optional[Decimal] = None
    payee_raw: Optional[str] = None  # raw payee string from import (OFX/QIF)

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: Optional[str]) -> Optional[str]:
        return normalize_currency_code(value)


class TransactionCreate(TransactionBase):
    account_id: uuid.UUID
    payee_raw: Optional[str] = Field(default=None, max_length=500)

    # Null (or left out) means the account's currency; an empty code is a
    # 422. Whether the code is supported is checked against the account in
    # the service (#497).
    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        return clean_currency_input(value, allow_null=True)

    category_id: Optional[uuid.UUID] = None
    payee_id: Optional[uuid.UUID] = None
    currency: Optional[str] = None
    notes: Optional[str] = None
    amount_primary: Optional[Decimal] = None
    fx_rate_used: Optional[Decimal] = None
    effective_bill_date: Optional[_Date] = None
    splits: Optional[TransactionSplitsInput] = None
    goal_allocations: Optional[list[GoalAllocationInput]] = None
    # Split the amount across several categories instead of one
    # `category_id`. Mutually exclusive with `category_id` and `splits`.
    category_lines: Optional[TransactionCategoryLinesInput] = None
    # Manual status override. When omitted the transaction is created as
    # "posted" (settled), matching the model default. Pass "pending"
    # (not yet settled) to record an entry that isn't settled yet. Only
    # posted/pending are valid.
    status: Optional[Literal["posted", "pending"]] = None
    # Whether the money has already moved (issue #15). Omitted, a manual entry
    # starts unpaid; the caller may set it, and the dialog does when the user
    # is recording something that already happened.
    is_paid: Optional[bool] = None
    # Manual installment metadata. When present, this transaction is one
    # installment of a manually-created series (created via the regular
    # endpoint, e.g. a single installment, or via the series endpoint
    # which fans out a payload into N rows). All four fields must be set
    # together (validated below).
    installment_number: Optional[int] = Field(default=None, ge=1)
    total_installments: Optional[int] = Field(default=None, ge=1)
    installment_total_amount: Optional[Decimal] = None
    installment_purchase_date: Optional[_Date] = None

    @field_validator("amount", "amount_primary", "fx_rate_used")
    @classmethod
    def check_amount_bounds(
        cls, value: Optional[Decimal], info: ValidationInfo
    ) -> Optional[Decimal]:
        # The create path had no bound at all, so `1e15` was a 500 here while
        # the same value on PATCH was a 422 (issue #321).
        return _bound_money_field(value, info)

    @model_validator(mode="after")
    def check_derived_conversion(self):
        check_zero_rate(self.amount, self.amount_primary, self.fx_rate_used)
        # One of the pair is worked out from `amount` when the other is left
        # out; bound that one too, so it is a 422 here and not a database error.
        if self.amount_primary is not None and self.fx_rate_used is None:
            bounded_fx_rate(self.amount_primary / self.amount, "fx_rate_used", allow_zero=True)
        elif self.fx_rate_used is not None and self.amount_primary is None:
            bounded_money(self.amount * self.fx_rate_used, "amount_primary", allow_zero=True)
        return self

    @model_validator(mode="after")
    def validate_installment_fields(self):
        installment_number = self.installment_number
        total_installments = self.total_installments
        installment_total_amount = self.installment_total_amount
        installment_purchase_date = self.installment_purchase_date
        provided = [
            installment_number is not None,
            total_installments is not None,
            installment_total_amount is not None,
            installment_purchase_date is not None,
        ]
        if any(provided) and not all(provided):
            raise ValueError(
                "installment_number, total_installments, installment_total_amount and "
                "installment_purchase_date must be provided together"
            )
        if (
            installment_number is not None
            and total_installments is not None
            and installment_total_amount is not None
            and installment_purchase_date is not None
        ):
            if installment_number > total_installments:
                raise ValueError(
                    "installment_number must be between 1 and total_installments"
                )
            if installment_total_amount <= 0:
                raise ValueError("installment_total_amount must be positive")
            # The purchase date is the date of the first installment, so a
            # given installment can never predate it.
            if installment_purchase_date > self.date:
                raise ValueError(
                    "installment_purchase_date cannot be after the transaction date"
                )
        return self


class TransactionPaybackPayer(BaseModel):
    member_id: uuid.UUID
    amount: Decimal = Field(gt=0, decimal_places=2)


class TransactionPaybackInput(BaseModel):
    """Group members paying back an incoming transaction, one settlement each."""
    group_id: Optional[uuid.UUID] = None
    to_member_id: Optional[uuid.UUID] = None
    payers: list[TransactionPaybackPayer] = []


class TransactionUpdate(BaseModel):
    description: Optional[str] = None
    amount: Optional[Decimal] = None
    date: Optional[_Date] = None
    type: Optional[TransactionType] = None
    currency: Optional[str] = None
    account_id: Optional[uuid.UUID] = None
    category_id: Optional[uuid.UUID] = None
    payee_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    amount_primary: Optional[Decimal] = None
    fx_rate_used: Optional[Decimal] = None
    # The converted amount the client was shown when it loaded the row (the
    # `amount_primary` it read). A conversion sent back equal to it is an
    # echo and keeps the owner's stamp, even after a rate sync moved the
    # conversion the server would show now (#440). Never stored.
    amount_primary_shown: Optional[Decimal] = None
    is_ignored: Optional[bool] = None
    exclude_from_pnl: Optional[bool] = None
    # Not Optional: the columns are NOT NULL, so an explicit null is a 422, not a
    # 500 at commit. Updates use exclude_unset, so leaving them out changes nothing.
    is_flagged: bool = False
    hide_from_dashboard: bool = False
    # Optional reminder on a flag. Kept only while the row is flagged:
    # unflagging clears both, and either one sent for an unflagged row is
    # ignored. Null clears just that field.
    flag_due_date: Optional[_Date] = None
    flag_note: Optional[str] = Field(default=None, max_length=500)
    # Manual status override (posted=settled, pending=not yet settled). Lets the
    # user mark a manually-entered transaction as settled once it clears,
    # or flip a synced row back to pending before the next sync.
    status: Optional[Literal["posted", "pending"]] = None
    # Paid or not (issue #15). Not Optional, for the same reason as
    # `is_flagged`: the column is NOT NULL, so an explicit null is a 422 here
    # instead of a 500 at commit. Updates use exclude_unset, so leaving it out
    # changes nothing: the sync never sends it, and the user's mark survives a
    # re-sync.
    is_paid: bool = False
    apply_to_transfer_pair: bool = False
    # CC bucketing override (issue #92). Empty string / explicit null clears
    # it back to auto. Only meaningful for credit-card accounts.
    effective_bill_date: Optional[_Date] = None
    # Optional period-attribution correction. This intentionally does not alter
    # bank-date/credit-card-cycle behavior without mutating provider truth.
    reporting_date_override: Optional[_Date] = None
    # When provided, replaces the transaction's splits wholesale. Pass
    # an object with an empty `splits` list to clear them.
    splits: Optional[TransactionSplitsInput] = None
    # Omitted keeps existing assignments; an explicit empty list clears them.
    goal_allocations: Optional[list[GoalAllocationInput]] = None
    # When provided, replaces the settlements this credit pays back, like
    # `splits`; an empty `payers` list removes them.
    payback: Optional[TransactionPaybackInput] = None
    # When provided, replaces the category split wholesale; an empty `lines`
    # list undoes it. Required alongside a new `amount` on a split row.
    category_lines: Optional[TransactionCategoryLinesInput] = None
    # Installment-series scope for edits. "this" (default) only touches the
    # target row; "future" touches it plus all later installments of the
    # same series; "all" touches every row in the series. Ignored when the
    # transaction has no installment fingerprint.
    apply_to: Literal["this", "future", "all"] = "this"

    # The column is NOT NULL: an explicit null or an empty code is a 422,
    # not a 500 later on (#497). Leaving it out changes nothing.
    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: object) -> object:
        return clean_currency_input(value, allow_null=False)

    # These columns are NOT NULL too: an explicit null is a 422 here instead
    # of a 500 at commit. Left out, they change nothing (exclude_unset).
    @field_validator(
        "type",
        "description",
        "date",
        "account_id",
        "is_ignored",
        "exclude_from_pnl",
        "status",
    )
    @classmethod
    def refuse_null(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return value

    @field_validator("amount", "amount_primary", "fx_rate_used", "amount_primary_shown")
    @classmethod
    def check_amount_bounds(
        cls, value: Optional[Decimal], info: ValidationInfo
    ) -> Optional[Decimal]:
        # Sent as null, `amount` reached the NOT NULL column and failed at
        # commit with a 500 (issue #321); left out, it changes nothing.
        if value is None and info.field_name == "amount":
            raise ValueError("amount cannot be null")
        return _bound_money_field(value, info)

    @model_validator(mode="after")
    def check_zero_rate(self):
        # Without `amount`, the service checks against the row's own amount.
        check_zero_rate(self.amount, self.amount_primary, self.fx_rate_used)
        return self


class InstallmentSeriesCreate(BaseModel):
    """Payload for POST /api/transactions/installments — repeats a purchase
    as ``installments`` equal payments."""

    base: TransactionCreate
    installments: int = Field(ge=2, le=360, description="Number of parcels (>= 2)")
    # Status of the first installment.
    first_installment_status: Literal["posted", "pending"] = "posted"
    # Status of installments 2..n. "posted" is only accepted on accounts
    # without a bank connection, where nothing else would ever settle them.
    installments_status: Literal["posted", "pending"] = "pending"
    # Period between installments. Defaults to monthly. Matches the
    # recurring-transaction frequencies so "repeat as installments" offers
    # the same cadence choices as a recurring bill.
    frequency: Literal["monthly", "quarterly", "semiannual", "weekly", "biweekly", "yearly"] = "monthly"

    @model_validator(mode="after")
    def validate_amounts(self):
        if self.base.amount <= 0:
            raise ValueError("amount must be positive")
        return self


class TransactionInvoiceLink(BaseModel):
    """The invoice this transaction settles, when it settles one.

    Present only for workspaces with the invoicing module, and only on
    rows that carry an allocation — a personal workspace never sees this
    field at all, because the query that fills it is not run there.
    """

    invoice_id: uuid.UUID
    number: Optional[int] = None
    series: Optional[str] = None
    #: The name an imported invoice arrived with. Without it the badge for
    #: one has nothing to show, since it carries no number of ours.
    external_number: Optional[str] = None
    amount: Decimal


class TransactionTransferCounterpart(BaseModel):
    """The other leg of a linked transfer, as seen from a list row.

    Filled only by the paginated list, one query per page (issue #810),
    so the badge on a row can name the account the transfer is linked
    to without a per-row request. The dialog keeps using the dedicated
    transfer-pair endpoint, which carries date and amount too.
    """

    account_id: uuid.UUID
    account_name: str


class TransactionSettledBy(BaseModel):
    id: uuid.UUID
    group_id: uuid.UUID
    from_member_id: uuid.UUID
    amount: Decimal

    model_config = ConfigDict(from_attributes=True)


class TransactionRead(TransactionBase):
    # A row stored before writes were checked keeps loading.
    type: str  # ty: ignore[incompatible-attribute-override]
    payee_raw: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("payee_raw", "payee")
    )
    id: uuid.UUID
    user_id: uuid.UUID
    account_id: Optional[uuid.UUID] = None
    category_id: Optional[uuid.UUID] = None
    category: Optional[CategoryRead] = None
    #: Every invoice this transaction settles. A list because one
    #: payment can settle several — a payout net of fees is the
    #: ordinary case, not the exotic one.
    invoice_links: list[TransactionInvoiceLink] = []
    # A stored transaction always has a currency, so the read model narrows
    # the optional input field on purpose.
    currency: str = "USD"  # ty: ignore[incompatible-mutable-override]
    source: str
    status: str = "posted"
    payee: Optional[str] = None
    original_description: Optional[str] = None
    # The category the bank/provider reported for this row, in its own words
    # (often an English label such as "Groceries"). Read-only: rules match
    # against it, and showing it is how the rule editor can be filled with the
    # exact value instead of a guessed translation (#280).
    provider_category: Optional[str] = None
    payee_id: Optional[uuid.UUID] = None
    payee_name: Optional[str] = None
    notes: Optional[str] = None
    transfer_pair_id: Optional[uuid.UUID] = None
    # Other leg of the transfer this row belongs to, when it is one.
    # The paginated list fills it per page (issue #810); other endpoints
    # leave it null.
    transfer_counterpart: Optional[TransactionTransferCounterpart] = None
    # The incoming leg of the transfer, nested in the outgoing row when the
    # list is asked to collapse linked transfers (#2688); null elsewhere.
    transfer_leg: Optional["TransactionRead"] = None
    amount_primary: Optional[float] = None
    fx_rate_used: Optional[float] = None
    fx_fallback: bool = False
    # The owner typed the conversion (ADR 0031). A derived one follows the
    # date and the amount, so the dialog leaves it to the server (#483).
    fx_typed: bool = False
    attachment_count: int = 0
    # Reimbursement links (#1126), filled by the list and the single read.
    # An anchor carries its amount less what its counterparts pay back
    # (negative once paid back more than in full; null without a rate for a
    # counterpart in another currency); a counterpart what is left of it.
    reimbursement_role: Optional[Literal["anchor", "counterpart"]] = None
    reimbursement_net: Optional[float] = None
    reimbursement_unallocated: Optional[float] = None
    # Holdings a credit pays out for (#2457), filled by the transactions
    # routes only when the workspace has the assets module.
    asset_links: Optional[list[TransactionAssetLink]] = None
    installment_number: Optional[int] = None
    total_installments: Optional[int] = None
    installment_total_amount: Optional[float] = None
    installment_purchase_date: Optional[_Date] = None
    installment_series_id: Optional[uuid.UUID] = None
    bill_id: Optional[uuid.UUID] = None
    card_masked_number: Optional[str] = None
    effective_bill_date: Optional[_Date] = None
    reporting_date_override: Optional[_Date] = None
    # The date the list filtered and ordered this row by: the reporting
    # override, a manual bill date or, in accrual mode, a card's bill due
    # date, else `date` (#1386). Set by the list; null elsewhere.
    reporting_date: Optional[_Date] = None
    recurring_transaction_id: Optional[uuid.UUID] = None
    splits: list[TransactionSplitRead] = []
    goal_allocations: list[GoalAllocationRead] = []
    # Set when the amount is split across several categories; `category_id`
    # is then null and the categories live in `category_lines`.
    has_category_lines: bool = False
    category_lines: list[TransactionCategoryLineRead] = []
    # Set by the paginated list when it is filtered by category: the part of
    # a split row that falls in the filtered categories, so a drill-down
    # total adds up to the report it came from. Null on plain rows.
    matched_amount: Optional[Decimal] = None
    matched_amount_primary: Optional[Decimal] = None
    # Set by the list when it is filtered by `income` or `expense`: what
    # reimbursements (ADR 0033) take off the row, or off its matched part, in
    # that total, and what settlements take off a split credit's matched part.
    # Null when they take nothing.
    reimbursed_part: Optional[Decimal] = None
    reimbursed_part_primary: Optional[Decimal] = None
    # The row was paid back more than in full and lists for the excess, its
    # matched part, which counts on the other side: a debit in the income list.
    reimbursement_excess: bool = False
    # Shared-transaction view fields. Set per-request when the viewer
    # is a linked member of one of this transaction's splits but not
    # its owner. The viewer sees their share amount instead of the
    # parent's full amount, with a back-link to the originating group.
    is_shared: bool = False
    viewer_share: Optional[Decimal] = None
    group_id: Optional[uuid.UUID] = None
    # Display name of the parent's owner — derived from the group's
    # is_self member at request time. Helps the UI show who paid
    # instead of a generic "shared" badge.
    parent_owner_name: Optional[str] = None
    # Settlements this credit pays back (it is their receiver transaction).
    settled_by: list["TransactionSettledBy"] = []
    is_ignored: bool = False
    exclude_from_pnl: bool = False
    hide_from_dashboard: bool = False
    is_flagged: bool = False
    is_paid: bool = False
    flag_due_date: Optional[_Date] = None
    flag_note: Optional[str] = None
    #: False until the person has seen this row: set for transactions that
    #: sync or an import creates (issue #636), cleared when they open it or
    #: mark everything as read.
    is_read: bool = True
    # Account balance right after this row, set only when the list asked for
    # it on one non-credit-card account's unfiltered ledger (#1202). The
    # primary-currency value is null when the account is already in it, or
    # when no real rate is available (#1165).
    running_balance: Optional[float] = None
    running_balance_primary: Optional[float] = None

    @model_validator(mode="after")
    def reflect_ignored_category(self):
        if self.category and self.category.is_ignored:
            self.is_ignored = True
        return self

    @classmethod
    def for_viewer(cls, transaction, workspace_id: uuid.UUID) -> "TransactionRead":
        """Serialize a row for the viewing workspace.

        A linked group member may see another user's transaction, but the
        owner's personal Pocket names and reservation amounts remain private
        to the source workspace. A member of that workspace sees them even
        when the row is also shared with them through a split.
        """
        item = cls.model_validate(transaction, from_attributes=True)
        if transaction.workspace_id != workspace_id:
            item.goal_allocations = []
        return item

    model_config = ConfigDict(from_attributes=True)


class BulkCategorizeRequest(BaseModel):
    transaction_ids: list[uuid.UUID]
    category_id: Optional[uuid.UUID] = None


class TransactionBulkDeleteRequest(BaseModel):
    transaction_ids: list[uuid.UUID]


class BulkAddToGroupRequest(BaseModel):
    transaction_ids: list[uuid.UUID]
    group_id: uuid.UUID
    # Bulk supports `equal` and `percent` only — `exact` amounts can't
    # generalize across transactions of different totals.
    share_type: Literal["equal", "percent"] = "equal"
    # Subset of group members to include. Each entry's `share_pct` is
    # required when share_type='percent' (and must sum to 100). For
    # share_type='equal' only `group_member_id` is read.
    member_splits: list[TransactionSplitInput] = Field(default_factory=list)


class TransferCreate(BaseModel):
    # `extra="forbid"` so the removed `fx_rate` field fails loudly instead of
    # being dropped silently: a client still sending a rate would otherwise get
    # a transfer converted at the market rate without any hint that its input
    # was ignored.
    model_config = ConfigDict(extra="forbid")

    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    amount: Decimal
    # Amount that actually landed on the destination account, for
    # cross-currency transfers. Left blank, the destination is converted at the
    # market rate for `date`.
    destination_amount: Optional[Decimal] = Field(default=None, gt=0)
    date: _Date
    description: str
    notes: Optional[str] = None
    from_goal_allocations: list[GoalAllocationInput] = Field(default_factory=list)
    to_goal_allocations: list[GoalAllocationInput] = Field(default_factory=list)


class LinkTransferRequest(BaseModel):
    transaction_ids: list[uuid.UUID]


class CreateCounterpartRequest(BaseModel):
    """Mark a transaction as a transfer by auto-creating its counterpart in
    another account. Used when the counterpart account is manual, so no
    matching transaction exists to link against."""
    to_account_id: uuid.UUID


class BulkTagsRequest(BaseModel):
    transaction_ids: list[uuid.UUID]
    tags: list[str]


class BulkFlagRequest(BaseModel):
    """Flag or unflag several rows at once. A reminder date given with
    `is_flagged=True` is set on every row; unflagging clears the reminders."""

    transaction_ids: list[uuid.UUID] = Field(min_length=1, max_length=1000)
    is_flagged: bool
    flag_due_date: Optional[_Date] = None


class FlaggedSummary(BaseModel):
    """How many flagged rows a workspace has, and how many are past their date."""

    flagged: int
    overdue: int
    due_soon: int


class DescriptionSuggestion(BaseModel):
    """A description typed before, with what was last filed under it."""

    description: str
    category_id: Optional[uuid.UUID] = None
    payee_id: Optional[uuid.UUID] = None


class TransferRead(BaseModel):
    debit: TransactionRead
    credit: TransactionRead
    transfer_pair_id: uuid.UUID


class ImportCategoryLine(BaseModel):
    """One part of a split read back from a CSV export."""

    category_name: str
    amount: Decimal = Field(gt=0, decimal_places=2)


class TransactionImport(TransactionBase):
    """TransactionBase extended with import-only fields not exposed in read responses."""
    category_name: Optional[str] = None
    # Set when a CSV carried a split across categories (`split_group` /
    # `split_index` columns, as the export writes them). The import recreates
    # the parts; a part whose category is missing imports the row unsplit.
    category_lines: Optional[list[ImportCategoryLine]] = None
    suggested_category_id: Optional[uuid.UUID] = None
    suggested_category_name: Optional[str] = None
    excluded: bool = False
    category_id: Optional[uuid.UUID] = None
    force_uncategorized: bool = False
    notes: Optional[str] = None
    # What an earlier version named this row, when it differs: a statement
    # imported before the change is still recognised on a re-import.
    previous_description: Optional[str] = None


class FailedRow(BaseModel):
    line_number: int
    description: str
    raw_value: str
    error_reason: str


class TransactionImportPreview(BaseModel):
    transactions: list[TransactionImport]
    detected_format: str
    # CSV header column names, exposed so the UI can offer column-mapping
    # dropdowns. Empty for non-CSV formats.
    csv_columns: list[str] = []
    # Set when a CSV's columns could not be auto-detected. The preview still
    # succeeds (with no transactions) so the UI can show the mapping dropdowns.
    parse_error: Optional[str] = None
    failed_rows: list[FailedRow] = []


class TransactionImportRequest(BaseModel):
    account_id: uuid.UUID
    transactions: list[TransactionImport]
    filename: str = ""
    detected_format: str = ""
    detect_duplicates: bool = True
    # Set when the rows came from a document read by a model (ADR 0037): the
    # read is marked confirmed, with the rows as the person kept them.
    document_extraction_id: Optional[uuid.UUID] = None
