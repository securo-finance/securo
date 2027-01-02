import uuid
from datetime import date as _date
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field

IncomeType = Literal[
    "dividend",
    "interest_on_equity",
    "interest",
    "distribution",
    "return_of_capital",
    "other",
]
# What a linked credit's part is: the net (tax withheld before the cash
# arrived) or the gross (the broker posted the tax as a debit of its own).
CashBasis = Literal["net", "gross"]
# A flat rate of tax withheld, in percent as a loan's rate is.
WithholdingRate = Annotated[Decimal, Field(gt=0, lt=100, decimal_places=6)]


class AssetIncomeCreate(BaseModel):
    """A payout entered on the holding, with no credit behind it: for a
    holding whose cash isn't tracked. `amount` is gross, in the asset's
    currency; what reached the account is `amount - tax_withheld`."""

    income_type: IncomeType
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)
    tax_withheld: Decimal = Field(default=Decimal("0"), ge=0, max_digits=15, decimal_places=2)
    date: _date
    ex_date: Optional[_date] = None
    notes: Optional[str] = Field(default=None, max_length=2000)
    # The currency the figures were typed in. When given, the payout is
    # refused if the holding is now in another one.
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)


class AssetIncomeUpdate(BaseModel):
    """Fields to change on a payout. On one backed by a credit, the payment
    date and the part of the credit come from the credit: only the type,
    the tax, the ex-date and the notes change here."""

    income_type: Optional[IncomeType] = None
    amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    tax_withheld: Optional[Decimal] = Field(default=None, ge=0, max_digits=15, decimal_places=2)
    date: Optional[_date] = None
    ex_date: Optional[_date] = None
    notes: Optional[str] = Field(default=None, max_length=2000)


class AssetIncomeRead(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    income_type: IncomeType
    # Gross, tax and net, in `currency`: the payout's own, the holding's when
    # it was recorded.
    amount: Decimal
    tax_withheld: Decimal
    net_amount: Decimal
    currency: str
    # The payment date; a linked payout's is its credit's.
    date: _date
    ex_date: Optional[_date] = None
    notes: Optional[str] = None
    # Whether the money is in: a payout entered on the holding once its date
    # is past, a linked one once its credit is posted, dated by today and not
    # ignored.
    is_received: bool
    cash_basis: CashBasis = "net"
    # The credit behind it, and the part of it this payout accounts for, in
    # the credit's currency. Null for a payout entered on the holding. An
    # access token without the transactions scope gets the credit's id only.
    cash_transaction_id: Optional[uuid.UUID] = None
    cash_amount: Optional[Decimal] = None
    cash_currency: Optional[str] = None
    cash_description: Optional[str] = None


class AssetIncomeList(BaseModel):
    """A holding's payouts, newest first, and what it has received.

    `received_gross` and `received_net` are in `currency`, the holding's
    current one, over the received payouts recorded in it, a return of
    capital left out. Null when there are none.
    """

    asset_id: uuid.UUID
    currency: str
    received_gross: Optional[Decimal] = None
    received_net: Optional[Decimal] = None
    items: list[AssetIncomeRead]


class AssetIncomeFigures(BaseModel):
    """Received income: the gross, the tax withheld from it and the net."""

    gross: Decimal
    tax_withheld: Decimal
    net: Decimal


class AssetIncomeMonth(AssetIncomeFigures):
    """One month's income; `by_type` and `by_holding` split its net."""

    # The month's first day.
    month: _date
    by_type: dict[IncomeType, Decimal]
    by_holding: dict[uuid.UUID, Decimal]


class AssetIncomeByType(AssetIncomeFigures):
    income_type: IncomeType


class AssetIncomeRecorded(BaseModel):
    currency: str
    gross: Decimal
    net: Decimal


class AssetIncomeByHolding(AssetIncomeFigures):
    asset_id: uuid.UUID
    asset_name: str
    ticker: Optional[str] = None
    asset_type: str
    isin: Optional[str] = None
    is_sold: bool
    # The same income before conversion, per currency it was recorded in.
    recorded: list[AssetIncomeRecorded]


class AssetIncomeSummary(AssetIncomeFigures):
    """Income the workspace's holdings paid, by payment date, in `currency`
    (the user's). Received payouts only, a return of capital left out, as in
    `AssetIncomeList`."""

    currency: str
    # Every month from the start of the period to the current one, those with
    # no income included; past 50 years, only those with income. Empty when
    # nothing was received.
    months: list[AssetIncomeMonth]
    by_type: list[AssetIncomeByType]
    by_holding: list[AssetIncomeByHolding]
    # Currencies with no exchange rate: their payouts are in no figure above.
    unconverted_currencies: list[str]


class AssetIncomeLinkInput(BaseModel):
    """One holding a credit pays out for.

    `cash_amount` is the part of the credit, in its currency; left out, it
    is the whole credit (only with a single link). `cash_basis` says whether
    that part is the net or the gross. `converted_part` is the same part in
    the payout's currency as the broker states it, only for a credit in
    another currency; left out, the part is converted at the rate of the
    credit's date. `tax_withheld` is in the payout's currency.
    """

    asset_id: uuid.UUID
    income_type: IncomeType
    cash_amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    tax_withheld: Decimal = Field(default=Decimal("0"), ge=0, max_digits=15, decimal_places=2)
    ex_date: Optional[_date] = None
    cash_basis: CashBasis = "net"
    converted_part: Optional[Decimal] = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    # The currency `tax_withheld` and `converted_part` were typed in. When
    # given, a save is refused if the payout would be recorded in another
    # (a sync changed the holding's currency while the form was open).
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)


class AssetIncomeLinksInput(BaseModel):
    """Every holding a credit pays out for, replacing what it had. An empty
    list unlinks it. `version` is the one the links were read with; when
    given, the save is refused if they changed since."""

    links: list[AssetIncomeLinkInput] = Field(max_length=50)
    version: Optional[str] = Field(default=None, max_length=64)


class CreditsLinkInput(BaseModel):
    """Credits to link to one holding, each for its whole amount and on its
    own date. `cash_basis` and `withholding_rate` apply to every one of them,
    as in a rule's `link_to_asset`; without a rate no tax is recorded."""

    # The most rows a page of the transactions list shows.
    transaction_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    income_type: IncomeType
    cash_basis: CashBasis = "net"
    withholding_rate: Optional[WithholdingRate] = None


class CreditsLinked(BaseModel):
    """How many credits were linked and how many were left as they were.
    `no_rate` names the skipped ones that only lack an exchange rate: their
    amount in the holding's currency can be entered one at a time."""

    updated: int
    skipped: int
    no_rate: list[uuid.UUID]


class AssetIncomeLinkRead(BaseModel):
    income_id: uuid.UUID
    asset_id: uuid.UUID
    asset_name: str
    ticker: Optional[str] = None
    asset_type: str
    isin: Optional[str] = None
    is_archived: bool = False
    # The payout's recorded currency: gross, tax, net and `converted_part`.
    currency: str
    income_type: IncomeType
    cash_basis: CashBasis
    # The part of the credit, in the credit's currency.
    cash_amount: Decimal
    # That part in the payout's currency: the net for basis net, the gross
    # for basis gross.
    converted_part: Decimal
    amount: Decimal
    tax_withheld: Decimal
    net_amount: Decimal
    ex_date: Optional[_date] = None


class TransactionAssetLinksRead(BaseModel):
    """A credit's links to the holdings it pays out for."""

    transaction_id: uuid.UUID
    currency: str
    amount: Decimal
    # The credit less every linked part, in its currency. Negative only after
    # a sync lowered the credit below what is linked.
    unallocated: Decimal
    links: list[AssetIncomeLinkRead]
    # Sent back with a save: a form opened on another version is refused.
    version: str


class TransactionAssetLink(BaseModel):
    """What the transactions list shows of a credit's link: enough for a chip."""

    asset_id: uuid.UUID
    asset_name: str
    ticker: Optional[str] = None
    asset_type: str
    isin: Optional[str] = None
    income_type: IncomeType
