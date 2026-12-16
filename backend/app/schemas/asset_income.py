import uuid
from datetime import date as _date
from decimal import Decimal
from typing import Literal, Optional, Self

from pydantic import BaseModel, Field, model_validator

IncomeType = Literal["dividend", "interest_on_equity", "interest", "other"]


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

    @model_validator(mode="after")
    def _tax_below_gross(self) -> Self:
        if self.tax_withheld >= self.amount:
            raise ValueError("The tax withheld must be less than the gross amount")
        return self


class AssetIncomeUpdate(BaseModel):
    """Fields to change on a payout. On one backed by a credit, the payment
    date and what reached the account come from the credit: only the type,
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
    # Gross, tax and net, in the asset's currency.
    amount: Decimal
    tax_withheld: Decimal
    net_amount: Decimal
    currency: str
    date: _date
    ex_date: Optional[_date] = None
    notes: Optional[str] = None
    # The credit behind it, and the part of it this payout accounts for, in
    # the credit's currency. Null for a payout entered on the holding.
    cash_transaction_id: Optional[uuid.UUID] = None
    cash_amount: Optional[Decimal] = None
    cash_currency: Optional[str] = None
    cash_description: Optional[str] = None


class AssetIncomeLinkInput(BaseModel):
    """One holding a credit pays out for.

    `cash_amount` is the part of the credit, in its currency; left out, it
    is the whole credit (only with a single link). `tax_withheld` is in the
    asset's currency; the gross is what reached the account plus it.
    """

    asset_id: uuid.UUID
    income_type: IncomeType
    cash_amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=15, decimal_places=2)
    tax_withheld: Decimal = Field(default=Decimal("0"), ge=0, max_digits=15, decimal_places=2)
    ex_date: Optional[_date] = None


class AssetIncomeLinksInput(BaseModel):
    """Every holding a credit pays out for, replacing what it had. An empty
    list unlinks it."""

    links: list[AssetIncomeLinkInput] = Field(max_length=50)


class AssetIncomeLinkRead(BaseModel):
    income_id: uuid.UUID
    asset_id: uuid.UUID
    asset_name: str
    ticker: Optional[str] = None
    asset_currency: str
    income_type: IncomeType
    cash_amount: Decimal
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


class TransactionAssetLink(BaseModel):
    """What the transactions list shows of a credit's link: enough for a chip."""

    asset_id: uuid.UUID
    asset_name: str
    ticker: Optional[str] = None
    income_type: IncomeType
