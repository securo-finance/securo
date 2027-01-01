import uuid
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.category import ICON_MAX_LENGTH
from app.schemas.ordering import ListPosition, OrderedIds


class AssetClassBase(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    icon: str = Field("layers", max_length=ICON_MAX_LENGTH)
    color: str = "#0EA5E9"
    target_percentage: Optional[Decimal] = Field(None, ge=0, le=100)
    position: ListPosition = 0

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class AssetClassCreate(AssetClassBase):
    pass


class AssetClassUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    icon: Optional[str] = Field(None, max_length=ICON_MAX_LENGTH)
    color: Optional[str] = None
    target_percentage: Optional[Decimal] = Field(None, ge=0, le=100)
    position: Optional[ListPosition] = None

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class AssetClassReorder(BaseModel):
    class_ids: OrderedIds


class AssetClassRead(AssetClassBase):
    id: uuid.UUID
    user_id: uuid.UUID
    source: str = "manual"
    asset_count: int = 0
    current_value_primary: float = 0.0
    actual_percentage: float = 0.0

    model_config = ConfigDict(from_attributes=True)


class AssetClassAllocationRead(BaseModel):
    classes: list[AssetClassRead] = Field(default_factory=list)
    total_value_primary: float = 0.0
    unclassified_value_primary: float = 0.0
    unclassified_percentage: float = 0.0
