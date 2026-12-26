import uuid
from typing import Annotated

from pydantic import AfterValidator, Field


def _unique(ids: list[uuid.UUID]) -> list[uuid.UUID]:
    if len(ids) != len(set(ids)):
        raise ValueError("ids must be unique")
    return ids


# The ids of a list in the order someone put them, as a reorder request sends them.
OrderedIds = Annotated[list[uuid.UUID], Field(min_length=1, max_length=1000), AfterValidator(_unique)]


# A row's place in its list, as the column stores it: 0 is "not placed yet"
# (listed after the placed ones), 1..n is the order a reorder saved. Negative
# values would jump ahead of every placed row, and the column is a 32-bit
# integer, so a larger number is refused here instead of failing the write.
ListPosition = Annotated[int, Field(ge=0, le=2_147_483_647)]
