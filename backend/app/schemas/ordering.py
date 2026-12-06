import uuid
from typing import Annotated

from pydantic import AfterValidator, Field


def _unique(ids: list[uuid.UUID]) -> list[uuid.UUID]:
    if len(ids) != len(set(ids)):
        raise ValueError("ids must be unique")
    return ids


# The ids of a list in the order someone put them, as a reorder request sends them.
OrderedIds = Annotated[list[uuid.UUID], Field(min_length=1, max_length=1000), AfterValidator(_unique)]

# A row's place in its list, as an Integer column holds it: counted from 1,
# 0 for "not placed yet". A negative one jumped ahead of every row, and one
# past the column's range answered 500 on Postgres instead of 422.
ListPosition = Annotated[int, Field(ge=0, le=2_147_483_647)]
