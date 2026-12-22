# backend/app/schemas/rule.py
import datetime
import uuid
from decimal import Decimal
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.asset_income import CashBasis, IncomeType, TransactionAssetLink
from app.schemas.transaction_split import TransactionSplitInput


class RuleCondition(BaseModel):
    field: str = Field(
        description=(
            "Transaction field to match: description, payee, notes, amount, type, "
            "account_id, payee_id, category_id, category_group_id, date, status, "
            "or provider_category."
        )
    )
    op: str = Field(
        description=(
            "Comparison operator: contains, not_contains, equals, not_equals, "
            "starts_with, ends_with, regex, gt, gte, lt, or lte."
        )
    )
    value: Any = Field(description="Value to compare against (string, number, or UUID).")

    @field_validator("value")
    @classmethod
    def value_must_not_be_blank(cls, v: Any) -> Any:
        """Reject blank values — they silently match every transaction.

        A blank value turns `contains`/`starts_with`/`ends_with`/`regex` into a
        tautology, and numeric comparisons fall back to 0, so the rule applies
        its actions to the whole ledger. Explicit `0` and `False` stay valid.
        """
        if v is None or (isinstance(v, str) and not v.strip()):
            raise ValueError("Condition value cannot be blank")
        return v


class RuleConditionGroup(BaseModel):
    """A nested group of conditions joined by its own operator.

    Groups let a rule mix AND and OR — `type is debit AND (contains UBER OR
    contains 99POP)`. They hold leaf conditions only: `conditions` is typed as
    `list[RuleCondition]`, so a nested group fails validation and rule depth
    stays capped at two levels, which is what the engine and editor support.
    """

    op: str = "or"   # and, or
    conditions: list[RuleCondition]

    @field_validator("op")
    @classmethod
    def op_must_be_and_or(cls, v: str) -> str:
        if v not in ("and", "or"):
            raise ValueError("Condition group operator must be 'and' or 'or'")
        return v

    @field_validator("conditions")
    @classmethod
    def group_must_not_be_empty(cls, v: list[RuleCondition]) -> list[RuleCondition]:
        """An empty group never matches, so it can only make a rule confusing."""
        if not v:
            raise ValueError("Condition group cannot be empty")
        return v


# A rule's condition list mixes leaves and one level of groups. The two shapes
# are disjoint — a leaf has no `conditions`, a group has no `field`/`value` — so
# Pydantic's smart union resolves them without a discriminator.
RuleConditionNode = Union[RuleConditionGroup, RuleCondition]


class RuleAction(BaseModel):
    # set_category, set_payee, set_description, append_notes, ignore,
    # add_to_group, link_to_asset
    op: str
    # Entity UUID or text depending on the action; RuleGroupShare for
    # add_to_group, RuleAssetLink for link_to_asset.
    value: Any


class RuleGroupShare(BaseModel):
    """An `add_to_group` value: the bulk "Add to group" choices without the
    transactions. No `member_splits` means every member of the group."""

    group_id: uuid.UUID
    share_type: Literal["equal", "percent"] = "equal"
    member_splits: list[TransactionSplitInput] = []


class RuleAssetLink(BaseModel):
    """A `link_to_asset` value: the holding a matching credit is income from.

    `cash_basis` says what the credit is: what was left after the tax
    withheld ("net"), or the payout before it, when the broker posts the tax
    as its own debit ("gross"). `withholding_rate`, in percent as a loan's
    rate is, works out that tax; without it no tax is recorded.
    """

    model_config = ConfigDict(extra="forbid")

    asset_id: uuid.UUID
    income_type: IncomeType
    cash_basis: CashBasis = "net"
    withholding_rate: Optional[Decimal] = Field(default=None, gt=0, lt=100, decimal_places=6)


class RuleCreate(BaseModel):
    name: str
    conditions_op: str = "and"
    conditions: list[RuleConditionNode]
    actions: list[RuleAction]
    priority: int = 0
    is_active: bool = True
    apply_to_existing: bool = True
    overwrite_existing_categories: bool = False


class RuleUpdate(BaseModel):
    name: Optional[str] = None
    conditions_op: Optional[str] = None
    conditions: Optional[list[RuleConditionNode]] = None
    actions: Optional[list[RuleAction]] = None
    priority: Optional[int] = None
    is_active: Optional[bool] = None
    apply_to_existing: Optional[bool] = None
    overwrite_existing_categories: bool = False


class RuleRead(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    conditions_op: str
    conditions: list[dict]
    actions: list[dict]
    priority: int
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class RuleMutationResponse(RuleRead):
    """A changed rule plus how many existing transactions it just affected."""

    applied_count: int = 0


class RuleCreateResponse(RuleMutationResponse):
    """A created rule response kept for API compatibility."""


class RuleExportItem(BaseModel):
    name: str
    conditions_op: str = "and"
    conditions: list[RuleConditionNode]
    actions: list[RuleAction]
    priority: int = 0
    is_active: bool = True


class RuleExportPayload(BaseModel):
    format: str = "securo-categorization-rules"
    version: int = 1
    rules: list[RuleExportItem]


class RuleImportRequest(BaseModel):
    payload: RuleExportPayload
    overwrite: bool = False


class RuleImportResponse(BaseModel):
    imported: int
    skipped: int
    overwritten: int


class RulePreviewRequest(BaseModel):
    """A draft rule sent from the editor, before it is saved.

    Carries the same save-time flags as `RuleCreate` — the preview answers
    "what happens when I save this?", and saving an inactive rule, or one not
    being applied to existing transactions, changes nothing right now.
    Name and priority play no part: neither decides what a rule matches.
    """

    conditions_op: str = "and"
    conditions: list[RuleConditionNode]
    actions: list[RuleAction] = []
    is_active: bool = True
    apply_to_existing: bool = True
    overwrite_existing_categories: bool = False
    limit: int = Field(default=20, ge=1, le=100)
    # The sample is a window over the matches, newest first. Counts are exact
    # whatever the window is, so the editor pages through a broad rule's
    # matches instead of judging it by the first screenful.
    offset: int = Field(default=0, ge=0)


class RulePreviewLink(TransactionAssetLink):
    """The link a "Link to holding" action would make, with the payout's
    figures in the holding's currency, as floats like the amount beside them."""

    currency: str
    gross: Optional[float] = None
    tax_withheld: Optional[float] = None


class RulePreviewItem(BaseModel):
    """One matched transaction plus the category the draft rule would leave it in."""

    id: uuid.UUID
    date: datetime.date
    description: str
    # float, not Decimal: this is display data for the editor's preview table,
    # and Decimal would serialize as a JSON string the UI has to coerce back.
    amount: float
    currency: str
    type: str
    current_category_id: Optional[uuid.UUID] = None
    current_category_name: Optional[str] = None
    # Split across categories: no category of its own, and rules leave it alone.
    current_has_category_lines: bool = False
    new_category_id: Optional[uuid.UUID] = None
    new_category_name: Optional[str] = None
    # False when the rule matches but leaves the transaction as it is — most
    # often because it already has a category and the draft does not overwrite.
    will_change: bool
    # An "Add to group" action would share it: what the action skips (income,
    # a transfer, a pending, shared or category-split row) stays False.
    will_share: bool = False
    # A "Link to holding" action: the holding it would link the credit to,
    # with the payout's figures in the holding's currency (null when no rate
    # is known yet for a credit in another currency), or why it would not
    # (`link_skip`: already_linked, pending, not_eligible, holding_not_found). Both null when the action does not
    # apply (no such action, or nothing is applied).
    link: Optional[RulePreviewLink] = None
    link_skip: Optional[str] = None


class RulePreviewResponse(BaseModel):
    matched: int
    will_change: int
    will_share: int = 0
    will_link: int = 0
    # False when the draft's own flags mean saving it touches nothing now: an
    # inactive rule, or one not being applied to existing transactions. The
    # matches are still reported, so the conditions can be checked either way.
    will_apply: bool
    # The requested window of the matches — `offset` through `offset + limit`,
    # newest first. Compare `offset + len(sample)` with `matched` to know
    # whether more can be fetched.
    sample: list[RulePreviewItem]
    offset: int = 0


class RulePackRead(BaseModel):
    code: str
    name: str
    names: dict[str, str] = Field(description="The pack's name per locale; `name` is the English one.")
    flag: str
    rule_count: int
    installed: bool
    rules_from_pack: int = Field(description="Rules in this workspace that still come from the pack.")


class RuleRefRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class RulePackRemovalRead(BaseModel):
    """Removing a pack deletes `remove` and leaves `keep`, the rules the user
    edited after installing, as their own."""

    model_config = ConfigDict(from_attributes=True)

    remove: list[RuleRefRead]
    keep: list[RuleRefRead]
    token: str = Field(description="Pass it back to remove the pack; refused if the plan changed since.")
