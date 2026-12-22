import re
import uuid
from typing import Annotated, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

# The icon columns of categories, category groups and goals are String(50).
ICON_MAX_LENGTH = 50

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


# Characters that take no room on screen and that str.strip() keeps: zero
# width space, non-joiner and joiner, word joiner and the byte order mark.
_INVISIBLE = frozenset("\u200b\u200c\u200d\u2060\ufeff")


def _blank(char: str) -> bool:
    return char.isspace() or char in _INVISIBLE


def _name(value: str) -> str:
    # One pass from each end, so a long run of spaces inside a name costs no
    # more than its length (an end-anchored regex retried at every space).
    start, end = 0, len(value)
    while start < end and _blank(value[start]):
        start += 1
    while end > start and _blank(value[end - 1]):
        end -= 1
    if start == end:
        raise ValueError("name must not be blank")
    return value[start:end]


# A category or group name written by a client: saved without the spaces and
# invisible characters at its ends, and refused when nothing is left.
Name = Annotated[str, AfterValidator(_name)]


class CategoryBase(BaseModel):
    name: str
    icon: str = Field("circle-help", max_length=ICON_MAX_LENGTH)
    color: str = "#6B7280"


class CategoryCreate(CategoryBase):
    name: Name
    color: HexColor = "#6B7280"
    group_id: Optional[uuid.UUID] = None
    treat_as_transfer: bool = False
    is_ignored: bool = False
    is_income: bool = False


class CategoryUpdate(BaseModel):
    # Only `group_id` may be cleared. The other columns are NOT NULL, so their
    # types leave out None: an explicit null is a 422 here instead of a 500 at
    # commit. Updates use exclude_unset, so the defaults are never written.
    name: Name = ""
    icon: str = Field("circle-help", max_length=ICON_MAX_LENGTH)
    color: HexColor = "#6B7280"
    group_id: Optional[uuid.UUID] = None
    treat_as_transfer: bool = False
    is_ignored: bool = False
    is_income: bool = False
    is_hidden: bool = False


class CategoryRead(CategoryBase):
    id: uuid.UUID
    user_id: uuid.UUID
    group_id: Optional[uuid.UUID] = None
    is_system: bool
    is_hidden: bool = False
    treat_as_transfer: bool = False
    is_ignored: bool = False
    is_income: bool = False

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
