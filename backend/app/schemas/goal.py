import uuid
from datetime import date as _Date, datetime
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.currency import parse_supported_currency
from app.schemas.category import ICON_MAX_LENGTH


def _require_finite(v: Optional[Decimal]) -> Optional[Decimal]:
    if v is not None and not v.is_finite():
        raise ValueError("amount must be a finite number")
    return v


def _check_goal_currency(value: object) -> object:
    # "XYZ" and "US1" used to be stored as typed and summed 1:1 into the
    # primary currency; "brl" was stored lower-case and never matched BRL.
    if value is None:
        raise ValueError("currency cannot be null")
    return parse_supported_currency(value) if isinstance(value, str) else value


class GoalCreate(BaseModel):
    name: str
    target_amount: Decimal
    current_amount: Decimal = Decimal("0")
    initial_amount: Optional[Decimal] = None
    # `validate_default` so an instance that does not offer USD refuses an
    # omitted currency instead of storing USD.
    currency: str = Field(default="USD", validate_default=True)
    target_date: Optional[_Date] = None
    tracking_type: str = "manual"
    account_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    asset_group_id: Optional[uuid.UUID] = None
    icon: Optional[str] = Field(None, max_length=ICON_MAX_LENGTH)
    color: Optional[str] = None
    metadata_json: Optional[Any] = None

    @field_validator("target_amount", "current_amount", "initial_amount")
    @classmethod
    def validate_finite_amounts(cls, v: Optional[Decimal]) -> Optional[Decimal]:
        return _require_finite(v)

    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        return _check_goal_currency(value)

    @field_validator("tracking_type")
    @classmethod
    def validate_tracking_type(cls, v: str) -> str:
        if v not in ("manual", "account", "asset", "asset_group", "net_worth"):
            raise ValueError("tracking_type must be manual, account, asset, asset_group, or net_worth")
        return v


class GoalUpdate(BaseModel):
    name: Optional[str] = None
    target_amount: Optional[Decimal] = None
    current_amount: Optional[Decimal] = None
    initial_amount: Optional[Decimal] = None
    currency: Optional[str] = None
    target_date: Optional[_Date] = None
    tracking_type: Optional[str] = None
    account_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    asset_group_id: Optional[uuid.UUID] = None
    status: Optional[str] = None
    icon: Optional[str] = Field(None, max_length=ICON_MAX_LENGTH)
    color: Optional[str] = None
    position: Optional[int] = None
    metadata_json: Optional[Any] = None

    @field_validator("target_amount", "current_amount", "initial_amount")
    @classmethod
    def validate_finite_amounts(cls, v: Optional[Decimal]) -> Optional[Decimal]:
        return _require_finite(v)

    # Leaving it out changes nothing; an explicit null is a 422, not a 500
    # on the NOT NULL column.
    @field_validator("currency", mode="before")
    @classmethod
    def check_currency(cls, value: object) -> object:
        return _check_goal_currency(value)

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("active", "completed", "paused", "archived"):
            raise ValueError("status must be active, completed, paused, or archived")
        return v

    @field_validator("tracking_type")
    @classmethod
    def validate_tracking_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("manual", "account", "asset", "asset_group", "net_worth"):
            raise ValueError("tracking_type must be manual, account, asset, asset_group, or net_worth")
        return v


class GoalRead(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    target_amount: Decimal
    current_amount: Decimal
    initial_amount: Decimal = Decimal("0")
    currency: str
    target_amount_primary: Optional[Decimal] = None
    current_amount_primary: Optional[Decimal] = None
    target_date: Optional[_Date] = None
    tracking_type: str
    account_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    asset_group_id: Optional[uuid.UUID] = None
    status: str
    icon: Optional[str] = None
    color: Optional[str] = None
    position: int
    metadata_json: Optional[Any] = None
    created_at: datetime
    updated_at: datetime

    # Computed fields
    percentage: float = 0
    remaining_amount: Decimal = Decimal("0")
    is_debt_payoff: bool = False
    monthly_contribution: Optional[float] = None
    on_track: Optional[str] = None  # ahead, on_track, behind, overdue, achieved

    # Linked account/asset info
    account_name: Optional[str] = None
    asset_name: Optional[str] = None
    asset_group_name: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class GoalSummary(BaseModel):
    id: uuid.UUID
    name: str
    target_amount: Decimal
    current_amount: Decimal
    initial_amount: Decimal = Decimal("0")
    currency: str
    target_date: Optional[_Date] = None
    status: str
    icon: Optional[str] = None
    color: Optional[str] = None
    percentage: float = 0
    remaining_amount: Decimal = Decimal("0")
    is_debt_payoff: bool = False
    monthly_contribution: Optional[float] = None
    on_track: Optional[str] = None
