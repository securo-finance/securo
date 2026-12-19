"""The financial months a rule produces, for a client that cannot repeat the rule.

A rule that moves a start off weekends and bank holidays needs the holiday
calendars (ADR 0094), which live on the server, so the browser asks instead of
carrying a list of them. The answer depends only on the rule and the years
asked for, never on a workspace, so it is the same for everyone and a client
can keep it as long as it likes.
"""
from datetime import date
from functools import lru_cache
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from app.core.auth import current_active_user
from app.models.user import User
from app.schemas.recurring_transaction import (
    HolidayCalendarCountry,
    _validate_holiday_calendar,
    holiday_calendar_countries,
)
from app.services import financial_month as fm

router = APIRouter(prefix="/api/financial-months", tags=["financial-months"])

# The `holidays` package generates a country's holidays through 2100 at most; a
# start in a later year would silently count every holiday as a working day.
# The years asked for bound the starts worked out, with the one after the last.
# All of them together are some thirty kilobytes (a year is twelve dates), so a
# client asks once and holds on to it.
FIRST_YEAR, LAST_YEAR = 1900, 2099


class FinancialMonthsRead(BaseModel):
    #: The key of the first financial month; each next one is the next calendar month's key.
    first_key: str
    #: The start of each financial month, oldest first, then the start of the month after
    #: the last. One ends the day before the next starts.
    starts: list[date]


@lru_cache(maxsize=64)
def _window(rule: fm.FinancialMonthRule, first_year: int, last_year: int) -> FinancialMonthsRead:
    first_key, starts = fm.window_starts(rule, first_year, last_year)
    return FinancialMonthsRead(first_key=first_key, starts=starts)


@router.get("", response_model=FinancialMonthsRead)
async def list_financial_months(
    response: Response,
    mode: Literal["fixed_day", "first_working_day", "last_working_day"] = "fixed_day",
    day: Annotated[int, Query(ge=1, le=31)] = 1,
    shift_to_banking_day: bool = False,
    holiday_calendar: Optional[str] = None,
    from_year: Annotated[int, Query(ge=FIRST_YEAR, le=LAST_YEAR)] = 2000,
    to_year: Annotated[int, Query(ge=FIRST_YEAR, le=LAST_YEAR)] = 2040,
    _user: User = Depends(current_active_user),
):
    if to_year < from_year:
        raise HTTPException(status_code=422, detail="to_year is before from_year")
    try:
        calendar_code = _validate_holiday_calendar(holiday_calendar)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    rule = fm.FinancialMonthRule(mode, day, shift_to_banking_day, calendar_code)
    # Holidays change only with a release of the `holidays` package.
    response.headers["Cache-Control"] = "private, max-age=86400"
    return _window(rule, from_year, to_year)


@router.get("/holiday-calendars", response_model=list[HolidayCalendarCountry])
async def list_holiday_calendars(_user: User = Depends(current_active_user)):
    """The calendars a financial month can avoid, whether or not recurring is on."""
    return holiday_calendar_countries()
