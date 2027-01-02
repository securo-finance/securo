import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.category import ICON_MAX_LENGTH, CategoryRead, HexColor, Name


class CategoryGroupBase(BaseModel):
    name: str
    icon: str = Field("folder", max_length=ICON_MAX_LENGTH)
    color: str = "#6B7280"
    position: int = 0


class CategoryGroupCreate(CategoryGroupBase):
    name: Name
    color: HexColor = "#6B7280"


class CategoryGroupUpdate(BaseModel):
    # Every column here is NOT NULL, so the types leave out None: an explicit
    # null is a 422 instead of a 500 at commit. Updates use exclude_unset, so
    # the defaults are never written.
    name: Name = ""
    icon: str = Field("folder", max_length=ICON_MAX_LENGTH)
    color: HexColor = "#6B7280"
    position: int = 0
    is_hidden: bool = False


class CategoryGroupRead(CategoryGroupBase):
    id: uuid.UUID
    user_id: uuid.UUID
    is_system: bool
    is_hidden: bool = False
    categories: list[CategoryRead] = []

    model_config = ConfigDict(from_attributes=True)
