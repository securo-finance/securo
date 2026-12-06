import re
import uuid
from typing import Annotated, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

# The icon columns of categories, category groups and goals are String(50).
ICON_MAX_LENGTH = 50
# The name columns of categories, category groups, wallets, collections and
# groups are String(100).
NAME_MAX_LENGTH = 100

_HEX_COLOR = re.compile(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})")


def _hex_color(value: str) -> str:
    match = _HEX_COLOR.fullmatch(value)
    if match is None:
        raise ValueError("color must be #rgb or #rrggbb")
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(d * 2 for d in digits)
    return f"#{digits}"


# A color written by a client: #rgb or #rrggbb, saved as #rrggbb. Only the
# create and update schemas use it, so rows stored before the check still read.
HexColor = Annotated[str, AfterValidator(_hex_color)]


class CategoryBase(BaseModel):
    name: str = Field(max_length=NAME_MAX_LENGTH)
    icon: str = Field("circle-help", max_length=ICON_MAX_LENGTH)
    color: str = "#6B7280"


class CategoryCreate(CategoryBase):
    color: HexColor = "#6B7280"
    group_id: Optional[uuid.UUID] = None
    treat_as_transfer: bool = False
    is_ignored: bool = False


class CategoryUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=NAME_MAX_LENGTH)
    icon: Optional[str] = Field(None, max_length=ICON_MAX_LENGTH)
    color: Optional[HexColor] = None
    group_id: Optional[uuid.UUID] = None
    treat_as_transfer: Optional[bool] = None
    is_ignored: Optional[bool] = None
    is_hidden: Optional[bool] = None


class CategoryRead(CategoryBase):
    id: uuid.UUID
    user_id: uuid.UUID
    group_id: Optional[uuid.UUID] = None
    is_system: bool
    is_hidden: bool = False
    treat_as_transfer: bool = False
    is_ignored: bool = False

    model_config = ConfigDict(from_attributes=True)

class RuleSummary(BaseModel):
    """Just enough of a rule to name it in the hide-category dialog."""

    id: uuid.UUID
    name: str


class CategoryRuleUsage(BaseModel):
    """Active rules that assign a category."""

    rules: list[RuleSummary] = []


class CategoryUsageRead(BaseModel):
    """What still points at a category, for the delete dialog to report."""

    transactions: int = 0
    budgets: int = 0
    recurring_transactions: int = 0
    rules: list[RuleSummary] = []
