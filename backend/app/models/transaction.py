import uuid
from datetime import date as _date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Optional, cast

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, JSON, Numeric, SmallInteger, String, event, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.account import Account
    from app.models.category import Category
    from app.models.credit_card_bill import CreditCardBill
    from app.models.import_log import ImportLog
    from app.models.payee import Payee
    from app.models.recurring_transaction import RecurringTransaction
    from app.models.transaction_attachment import TransactionAttachment
    from app.models.transaction_split import TransactionSplit
    from app.models.transaction_category_line import TransactionCategoryLine


#: Key a synced row carries in `raw_data` once the user edited its category,
#: payee, or description. The bank sync reads it before expiring a hold it
#: dropped or settling a hold onto an existing posted row: the edit is the
#: user's work even when the value later went back to the one the sync gave.
USER_EDITED_KEY = "securo_user_edited"

#: Key a synced row carries in `raw_data` once the user specifically edited or
#: cleared its `category_id`, so hold-to-posted reconciliation preserves an
#: explicit category choice or clear without blocking category transfer after
#: a description-only or payee-only edit.
USER_EDITED_CATEGORY_KEY = "securo_user_edited_category"

#: Key a synced row carries in `raw_data` once the user specifically edited or
#: cleared its `payee_id`, so hold-to-posted reconciliation preserves an explicit
#: payee clear without blocking payee transfer after an unrelated edit.
USER_EDITED_PAYEE_KEY = "securo_user_edited_payee"

#: Key a synced row carries in `raw_data` once the user specifically edited its
#: `description`, so hold-to-posted reconciliation still distinguishes a
#: description-only edit from a legacy category edit even if the provider later
#: reports the exact same text.
USER_EDITED_DESCRIPTION_KEY = "securo_user_edited_description"

#: Key a pending row the sync stored carries in `raw_data`: the category the
#: sync or an automatic fallback gave it, recorded when assigned. A different
#: category on the row was put there afterwards by the user.
SYNC_CATEGORY_KEY = "securo_sync_category"

#: Key a synced row carries in `raw_data` once its payee was taken off it:
#: by an edit, or by deleting the payee. A synced row with no payee name and
#: no link looks the same whether an older parser read its payload without a
#: name or someone removed the payee a rule or a person gave it; the sync
#: links the name a newer parser reads only where this key is missing
#: (ADR 0088).
PAYEE_REMOVED_KEY = "securo_payee_removed"


def mark_payee_removed(row: "Transaction") -> None:
    """Record on a synced row that its payee was taken off (`PAYEE_REMOVED_KEY`)."""
    if row.source != "sync":
        return
    raw = row.raw_data if isinstance(row.raw_data, dict) else {}
    row.raw_data = {**raw, PAYEE_REMOVED_KEY: True}

#: Key a stored row carries in `raw_data`: the statement rows it stands for,
#: each as {"external_id", "date", "description"}. A row a sync adopted from
#: an import keeps there the FITID the sync replaced, and a synced row an
#: imported statement row was skipped against records that row, so a later
#: import tells that entry from another with the same amount and day.
STATEMENT_ROWS_KEY = "securo_statement_rows"


def statement_rows_of(raw_data: object) -> list[dict]:
    """The statement rows a stored row stands for (see STATEMENT_ROWS_KEY)."""
    if not isinstance(raw_data, dict):
        return []
    rows = raw_data.get(STATEMENT_ROWS_KEY)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def with_statement_row(
    raw_data: object,
    external_id: str,
    on: _date,
    description: Optional[str],
    import_id: Optional[uuid.UUID] = None,
    payee: Optional[str] = None,
) -> dict:
    """`raw_data` with one more statement row recorded, as a new dict.

    `import_id`, for a row adopted from an import, is the import it came
    from: an import whose OFX dates were read in UTC may have stored the row
    a day off its statement date, and still matches it there. `payee` is the
    statement row's counterparty when it named one: a bank may reuse a FITID
    and memo for entries to different people.
    """
    base = dict(raw_data) if isinstance(raw_data, dict) else {}
    row = {"external_id": external_id, "date": on.isoformat(), "description": description}
    if import_id is not None:
        row["import_id"] = str(import_id)
    if payee:
        row["payee"] = payee
    rows = statement_rows_of(base)
    base[STATEMENT_ROWS_KEY] = rows if row in rows else [*rows, row]
    return base


#: What a provider can say a credit on a card is (`card_credit_kind`).
CARD_REFUND = "refund"
CARD_PAYMENT = "payment"

#: Sources whose rows are money that already moved: a bank statement, a
#: statement file the user imported, a group settle-up (which records money
#: already handed over) and an account's opening balance (the money the account
#: already had). Everything else — a row the user types, a transfer they record,
#: the placeholder a recurring bill generates for a date still ahead — starts
#: unpaid. The user's own mark always wins over this: a sync updating a row it
#: already tracks leaves `is_paid` alone. A manual row or recurring placeholder
#: the statement takes over is the exception: the bank (or the file) just
#: confirmed the money moved, so it turns paid there, once, and the user's later
#: mark wins again from then on.
SETTLED_TRANSACTION_SOURCES = frozenset({"sync", "import", "settlement", "opening_balance"})


def default_is_paid(context) -> bool:
    """The opening value of `is_paid` for a row being inserted (issue #15)."""
    source = context.get_current_parameters().get("source")
    return source in SETTLED_TRANSACTION_SOURCES


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        # Declared here so autogenerate keeps migration 120's composite index.
        Index("ix_transactions_account_card_masked_number", "account_id", "card_masked_number"),
        # Migration 124: the flagged views and their counts read only flagged rows.
        Index(
            "ix_transactions_flagged",
            "workspace_id",
            "flag_due_date",
            postgresql_where=text("is_flagged"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"), nullable=False)
    category_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("categories.id"), nullable=True)
    external_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # Provider's transaction ID
    # BankConnection ID of the feed that owns `external_id` (not a FK so
    # deleting an outgoing primary feed preserves cross-feed identity isolation).
    source_connection_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    description: Mapped[str] = mapped_column(String(500))
    original_description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    description_is_rule_managed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(precision=15, scale=2))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    date: Mapped[_date] = mapped_column(Date)
    # Effective date for cash-flow reporting. For regular accounts this equals
    # `date`. For credit card transactions it's the due date of the bill that
    # the transaction belongs to — so accrual-mode aggregations count the
    # purchase when it hits the user's cash, not when it was made.
    effective_date: Mapped[_date] = mapped_column(Date, index=True)
    # Optional user correction for report-period attribution. The provider
    # `date` remains immutable bank truth; this field only affects reporting
    # bucketing and is deliberately ignored by sync, balances, matching, and FX.
    reporting_date_override: Mapped[Optional[_date]] = mapped_column(Date, nullable=True)
    type: Mapped[str] = mapped_column(String(10))  # debit, credit
    source: Mapped[str] = mapped_column(String(20))  # sync, ofx, csv, manual
    status: Mapped[str] = mapped_column(String(10), default="posted")  # posted, pending
    payee: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    payee_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("payees.id", ondelete="SET NULL"), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    raw_data: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    import_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("import_logs.id"), nullable=True)
    transfer_pair_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    # True on both legs of a cross-currency transfer whose destination amount
    # the user typed in, instead of letting it be converted at the market rate.
    # Both amounts are then observed facts, so editing one leg must not
    # re-derive the other from an FX rate.
    transfer_amount_explicit: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    amount_primary: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=2), nullable=True)
    fx_rate_used: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=20, scale=10), nullable=True)
    # The row's value in its account's currency, for a row in another currency
    # than its account (ADR 0027). Balances and bills read it; NULL on a row
    # already in the account's currency, and on one not converted yet.
    amount_account: Mapped[Optional[Decimal]] = mapped_column(Numeric(precision=15, scale=2), nullable=True)
    # Where `amount_account` came from: "bank" (the provider's charge), "user"
    # (typed in the transaction dialog), or NULL when derived from a rate.
    # Only a derived value is worked out again when nothing about the row
    # changed (ADR 0027).
    amount_account_source: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    # The converted amount the user typed for a foreign row, and the display
    # currency it was typed in (ADR 0031). `amount_primary` follows the
    # display currency; this does not, so switching back restores it.
    amount_primary_typed: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(precision=15, scale=2), nullable=True
    )
    amount_primary_typed_currency: Mapped[Optional[str]] = mapped_column(
        String(3), nullable=True
    )

    @property
    def fx_typed(self) -> bool:
        """Whether the conversion is one the user typed, not one from a rate."""
        return self.amount_primary_typed is not None
    # Installment (parcelamento) metadata. Populated from provider data when available.
    # `installment_number` is 1-indexed (e.g. 3 for "3/12"). Storing alongside the
    # raw tx row so the door stays open to a plan view or manual entry later
    # without another migration.
    installment_number: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    total_installments: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    installment_total_amount: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(precision=15, scale=2), nullable=True
    )
    installment_purchase_date: Mapped[Optional[_date]] = mapped_column(Date, nullable=True)
    # Stable identity for rows created by the manual installment-series
    # endpoint. Provider-synced installment rows leave this null because their
    # metadata is only a deduplication fingerprint, not a series identifier.
    installment_series_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    # User-set manual override for which bill cycle this tx belongs to. Null
    # by default; only meaningful for credit-card accounts. When set, beats
    # both Pluggy's billId and the cycle-math fallback (issue #92, the
    # LucasFidelis cycle_override request).
    effective_bill_date: Mapped[Optional[_date]] = mapped_column(Date, nullable=True)
    # FK to the bill this transaction belongs to (issue #92). Set during sync
    # for providers that expose a bills feed; null otherwise — in which case
    # the read path falls back to locally-computed cycle math via
    # apply_effective_date. ON DELETE SET NULL: if a bill row is removed
    # (re-sync, deletion), the transaction stays put and just unlinks.
    bill_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("credit_card_bills.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Last four characters of the physical/virtual card that made this charge.
    # A credit-card account can represent multiple additional or virtual cards,
    # so this belongs to the transaction rather than Account.masked_number.
    # Never store the complete card number here.
    card_masked_number: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    # CARD_REFUND or CARD_PAYMENT when the provider says what a credit on a
    # card is (ADR 0083). NULL when it doesn't, and on typed or file-imported
    # rows: there the bill reads the transfer pair and the category.
    card_credit_kind: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # Ignore the row everywhere monetary totals are calculated, including the
    # account balance. The row remains stored and can still be shown in ledger
    # views unless the caller explicitly hides ignored transactions.
    is_ignored: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Review state, not ledger state (issue #636). A transaction that arrives
    # from outside (sync or import) starts unread, so the list can mark it as
    # new until the person opens it or marks everything as read. Rows the
    # person or the app creates are already known and start read; no total,
    # balance or report reads this column.
    is_read: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Keep the row in the ledger and current balance, but leave it out of P&L
    # reports. This differs from is_ignored, which also removes the row from
    # balance calculations. Balance adjustments use this distinction so the
    # reconciled balance stays exact without looking like income or spending.
    exclude_from_pnl: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    # Display only (issue #2056): keep the row out of the dashboard's list of
    # the month's transactions. It still counts in every balance, total,
    # report and drill-down, and the transactions page still lists it. For a
    # row that repeats often enough to be noise, like a daily yield credit.
    hide_from_dashboard: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    # A marker the user sets to come back to a row later (issue #56), with an
    # optional reminder date and note. Only the flagged views read them; no
    # total, balance or report does. Both are cleared with the flag.
    is_flagged: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    # Whether the money has already moved (issue #15). A statement row starts
    # paid and a row the user types starts unpaid; either can be flipped in
    # the UI, and the sync never writes over the user's mark. No total,
    # balance or report reads it.
    is_paid: Mapped[bool] = mapped_column(
        Boolean, default=default_is_paid, server_default="false"
    )
    flag_due_date: Mapped[Optional[_date]] = mapped_column(Date, nullable=True)
    flag_note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # True while the amount is split across several categories, kept in
    # `category_lines`. `category_id` is null for those rows, which every
    # other path reads as "uncategorized"; this flag is how rules, sync and
    # bulk edits tell the two apart without a subquery. Written only by
    # category_line_service.
    has_category_lines: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    # Link to the recurring bill this transaction fulfills (issue #116). Set when
    # a synced/imported/manual charge is matched to a recurring bill, or stamped
    # onto the placeholder generate_pending materializes. ON DELETE SET NULL: if
    # the recurring bill is removed, the transaction stays put and just unlinks.
    recurring_transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("recurring_transactions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    @property
    def provider_category(self) -> Optional[str]:
        """The label the provider sent, as the text the rule engine compares.

        `raw_data` is the payload as the bank or plugin sent it, so the key can
        hold anything: a numeric MCC code, a list, an object. The response
        schema requires a string, and a value it cannot carry used to take the
        whole month's list down with a validation error (issue #353).
        `provider_category_text` decides what counts as a label, and the rule
        engine's suggestions use the same function so that what is offered is
        exactly what a rule can match.
        """
        if not isinstance(self.raw_data, dict):
            return None
        return provider_category_text(self.raw_data.get("category"))

    account: Mapped["Account"] = relationship(back_populates="transactions")
    category: Mapped[Optional["Category"]] = relationship()
    bill: Mapped[Optional["CreditCardBill"]] = relationship()
    payee_entity: Mapped[Optional["Payee"]] = relationship(back_populates="transactions")
    recurring_transaction: Mapped[Optional["RecurringTransaction"]] = relationship(
        back_populates="transactions"
    )
    import_log: Mapped[Optional["ImportLog"]] = relationship(back_populates="transactions")
    attachments: Mapped[list["TransactionAttachment"]] = relationship(
        back_populates="transaction", cascade="all, delete-orphan"
    )
    splits: Mapped[list["TransactionSplit"]] = relationship(
        back_populates="transaction", cascade="all, delete-orphan"
    )
    # Loaded with every transaction: an unsplit row costs one empty IN query,
    # and any response that serializes a row needs its lines.
    category_lines: Mapped[list["TransactionCategoryLine"]] = relationship(
        back_populates="transaction",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="TransactionCategoryLine.position",
        lazy="selectin",
    )

    # Populated dynamically by the service (not DB columns).
    is_shared: bool = False
    viewer_share = cast(Optional[Decimal], None)
    group_id = cast(Optional[uuid.UUID], None)
    parent_owner_name = cast(Optional[str], None)
    attachment_count: int = 0
    payee_name = cast(Optional[str], None)
    running_balance = cast(Optional[float], None)
    running_balance_primary = cast(Optional[float], None)
    matched_amount = cast(Optional[Decimal], None)
    matched_amount_primary = cast(Optional[Decimal], None)
    # Filled by `reimbursement_netting.tag_reimbursed_parts` (see TransactionRead).
    reimbursed_part = cast(Optional[Decimal], None)
    reimbursed_part_primary = cast(Optional[Decimal], None)
    reimbursement_excess: bool = False
    reporting_date = cast(Optional[_date], None)
    # Filled by `reimbursement_service.annotate` (see TransactionRead).
    reimbursement_role = cast(Optional[str], None)
    reimbursement_net = cast(Optional[Decimal], None)
    reimbursement_unallocated = cast(Optional[Decimal], None)


def provider_category_text(value: object) -> Optional[str]:
    """The provider's category as the text a rule compares against.

    A value the rule engine is meant to match becomes a string: a real label
    as sent, and a numeric code (an MCC such as 5411) as its text form, which
    is what `_match_condition` has always compared. `bool` is left out on
    purpose: it is a subclass of `int` in Python, and `True` is not a code.
    A list, an object, `None` and blank text are no label at all, so neither
    the engine nor the editor offers them.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value
    return None


# Safety net: `effective_date` is NOT NULL. For non-CC transactions it always
# equals `date`, so if a call site (or test) forgets to set it, fall back
# silently. CC-aware service code still calls `apply_effective_date` explicitly
# so that cycle-based due dates are stored when the account has the metadata.
@event.listens_for(Transaction, "before_insert")
def _default_effective_date(mapper, connection, target):
    if target.effective_date is None:
        target.effective_date = target.date


@event.listens_for(Transaction, "before_update")
def _default_effective_date_on_update(mapper, connection, target):
    if target.effective_date is None:
        target.effective_date = target.date
