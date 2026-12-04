"""The operator's side of a managed instance (ADR 0049, ADR 0054).

Outside the customer's admin on purpose: on a hosted instance the customer's
administrator is a superuser (ADR 0045), and the per-account limits are the
operator's. Guarded by OPERATOR_TOKEN alone; unset, these routes answer 404 as
if they did not exist. The account lookup also needs MANAGED_INSTANCE on.
"""
import hmac
import re
import uuid
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import UserManager, get_user_manager
from app.core.auth_policy import local_auth_enabled
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.rate_limit import RateLimiter, client_ip
from app.models.user import User
from app.models.workspace import WorkspaceKind, WorkspaceStatus
from app.schemas.invoice import IssuerTaxIdInput
from app.services import (
    account_closing_service,
    admin_service,
    email_service,
    module_limit_service,
    notification_service,
    operator_account_service,
    quota_service,
    user_removal_service,
)
from app.services.module_service import ModuleId
from app.services import account_suspension_service

router = APIRouter(prefix="/api/operator", tags=["operator"])

FirstAccessDelivery = operator_account_service.FirstAccessDelivery


def _require_email() -> None:
    """A link to send by email needs email on (ADR 0044)."""
    if not get_settings().email_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "email_disabled",
                "message": "Email is off on this instance: ask for the first-access link in the response.",
            },
        )


def _require_local_auth() -> None:
    """A first password is no way in where sign-in is OIDC only."""
    if not local_auth_enabled():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "local_auth_disabled",
                "message": "Local sign-in is off on this instance: there is no first password to set.",
            },
        )


def operator_only(request: Request) -> None:
    expected = get_settings().operator_token.get_secret_value()
    if not expected:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Operator token required")


def managed_only() -> None:
    """Off a managed instance the account routes do not exist (ADR 0004)."""
    if not get_settings().managed_instance:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


Limit = Optional[int]

# The columns are 32-bit integers; past this the database refuses with a 500.
_INT32_MAX = 2_147_483_647


class QuotaValues(BaseModel):
    """A null counter is unbounded."""

    max_personal_workspaces: Limit = Field(default=None, ge=0, le=_INT32_MAX)
    max_business_workspaces: Limit = Field(default=None, ge=0, le=_INT32_MAX)
    max_bank_connections: Limit = Field(default=None, ge=0, le=_INT32_MAX)
    max_members_per_workspace: Limit = Field(default=None, ge=0, le=_INT32_MAX)
    max_assistant_messages_per_month: Limit = Field(default=None, ge=0, le=_INT32_MAX)


LimitsSource = quota_service.Source


class QuotaRead(QuotaValues):
    """The limits that hold for the account, and where they come from."""

    user_id: uuid.UUID
    source: LimitsSource
    #: After this moment an excess has an effect (ADR 0055); null, never.
    excess_effective_at: Optional[datetime] = None


class QuotaDefaultsWrite(QuotaValues):
    """The defaults to set; at least one counter, explicit null for unbounded.

    Every account without a row of its own follows them, so `{}` or a typo'd
    key must not quietly set "a default with no limit". Clearing them is the
    DELETE route.
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _names_a_counter(self) -> "QuotaDefaultsWrite":
        if not self.model_fields_set:
            raise ValueError("name at least one limit; use null for no limit, or DELETE to clear the defaults")
        return self


class QuotaDefaultsRead(QuotaValues):
    """Null on every counter with `is_set` false: no default, accounts without a row are unbounded."""

    is_set: bool


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ].+)?")


class ExcessDate(BaseModel):
    """When the account's excess starts to matter; an explicit null clears it.

    Only an ISO 8601 date or date-time string is taken. Left to pydantic, a
    number or a string of digits reads as seconds since 1970, so `20261203`
    became a moment in 1970 and paused sync at once. The key is required and
    nothing else is accepted, so `{}` or a typo cannot clear the date either.
    """

    model_config = ConfigDict(extra="forbid")

    effective_at: Optional[datetime]

    @field_validator("effective_at", mode="before")
    @classmethod
    def _iso_only(cls, value: object) -> object:
        if value is None or isinstance(value, datetime):
            return value
        if isinstance(value, str) and _ISO_DATE.fullmatch(value.strip()):
            return value
        raise ValueError("must be an ISO 8601 date, like 2026-12-03 or 2026-12-03T00:00:00Z")

    @field_validator("effective_at")
    @classmethod
    def _in_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        # Stored in UTC; an offset that moves the moment past year 9999 or before year 1 can't be.
        if value is None:
            return None
        try:
            return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        except OverflowError:
            raise ValueError("must fall between years 1 and 9999 once read in UTC") from None


async def _read(session: AsyncSession, user_id: uuid.UUID) -> QuotaRead:
    """The limits that hold for the account, with their source and the excess date of its own row."""
    limits, source = await quota_service.effective_limits(session, user_id)
    quota = await quota_service.get_quota(session, user_id)
    moment = quota.excess_effective_at if quota else None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return QuotaRead(user_id=user_id, source=source, excess_effective_at=moment, **limits)


class CounterFitRead(BaseModel):
    counter: str
    current: int
    target: Limit
    excess: int


class FitCheckRead(BaseModel):
    allowed: bool
    counters: list[CounterFitRead]
    source: LimitsSource


async def _user(session: AsyncSession, user_id: uuid.UUID) -> User:
    """The account, or 404; a deleted person's closed shell (ADR 0047) is no account."""
    user = await session.get(User, user_id)
    if user is None or user_removal_service.is_removed(user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


@router.get("/quotas/{user_id}", response_model=QuotaRead, dependencies=[Depends(operator_only)])
async def read_quota(user_id: uuid.UUID, session: AsyncSession = Depends(get_async_session)):
    await _user(session, user_id)
    return await _read(session, user_id)


@router.put("/quotas/{user_id}", response_model=QuotaRead, dependencies=[Depends(operator_only)])
async def write_quota(
    user_id: uuid.UUID, body: QuotaValues, session: AsyncSession = Depends(get_async_session)
):
    await _user(session, user_id)
    await quota_service.set_quota(session, user_id, body.model_dump())
    await notification_service.quota_changed(session, user_id)
    await session.commit()
    return await _read(session, user_id)


@router.put(
    "/quotas/{user_id}/excess-date", response_model=QuotaRead, dependencies=[Depends(operator_only)]
)
async def write_excess_date(
    user_id: uuid.UUID, body: ExcessDate, session: AsyncSession = Depends(get_async_session)
):
    """Set when an excess starts to have an effect, and tell the account now (ADR 0055)."""
    await _user(session, user_id)
    await quota_service.set_excess_date(session, user_id, body.effective_at)
    await notification_service.quota_changed(session, user_id)
    await session.commit()
    return await _read(session, user_id)


def _defaults_read(defaults: Optional[dict]) -> QuotaDefaultsRead:
    return QuotaDefaultsRead(is_set=defaults is not None, **(defaults or {}))


@router.get("/quota-defaults", response_model=QuotaDefaultsRead, dependencies=[Depends(operator_only)])
async def read_quota_defaults(session: AsyncSession = Depends(get_async_session)):
    return _defaults_read(await quota_service.get_defaults(session))


@router.put("/quota-defaults", response_model=QuotaDefaultsRead, dependencies=[Depends(operator_only)])
async def write_quota_defaults(body: QuotaDefaultsWrite,session: AsyncSession = Depends(get_async_session)):
    """The limits every account without a row of its own is held to. Rewrites no account."""
    defaults = await quota_service.set_defaults(session, body.model_dump())
    await session.commit()
    return _defaults_read(defaults)


@router.delete(
    "/quota-defaults", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(operator_only)]
)
async def clear_quota_defaults(session: AsyncSession = Depends(get_async_session)):
    """No default: accounts without a row are unbounded again."""
    await quota_service.set_defaults(session, None)
    await session.commit()


@router.post(
    "/quotas/{user_id}/fit-check",
    response_model=FitCheckRead,
    dependencies=[Depends(operator_only)],
)
async def fit_check(
    user_id: uuid.UUID, body: QuotaValues, session: AsyncSession = Depends(get_async_session)
):
    """Whether the account already fits the target limits. Writes nothing."""
    await _user(session, user_id)
    result = await quota_service.check_fit(session, user_id, body.model_dump())
    return FitCheckRead(
        allowed=result.allowed,
        counters=[CounterFitRead(**vars(f)) for f in result.counters],
        source=result.source,
    )


class ModuleLimitValues(BaseModel):
    """Null is every module; a list is the only modules the account's workspaces get.

    `modules` has no default and unknown fields are refused: a body of `{}` or
    a misspelt key would otherwise read as null and lift every limit. An
    explicit `{"modules": null}` is the only way to clear the list.
    """

    model_config = ConfigDict(extra="forbid")

    modules: Optional[list[ModuleId]]


class ModuleLimitRead(BaseModel):
    user_id: uuid.UUID
    modules: Optional[list[ModuleId]] = None


@router.get(
    "/modules/{user_id}", response_model=ModuleLimitRead, dependencies=[Depends(operator_only)]
)
async def read_module_limit(user_id: uuid.UUID, session: AsyncSession = Depends(get_async_session)):
    await _user(session, user_id)
    modules = await module_limit_service.get_limit(session, user_id)
    return ModuleLimitRead(user_id=user_id, modules=modules)


@router.put(
    "/modules/{user_id}", response_model=ModuleLimitRead, dependencies=[Depends(operator_only)]
)
async def write_module_limit(
    user_id: uuid.UUID, body: ModuleLimitValues, session: AsyncSession = Depends(get_async_session)
):
    """Set the account's list, copied onto every workspace it created. Rows are never touched."""
    await _user(session, user_id)
    modules = await module_limit_service.set_limit(session, user_id, body.modules)
    await session.commit()
    return ModuleLimitRead(user_id=user_id, modules=modules)


# --- Opening an account (#1965) -------------------------------------------------


class OpenWorkspace(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: WorkspaceKind
    default_currency: str = Field(min_length=3, max_length=3)
    #: The language of the seeded categories and rules; the account's when left out.
    locale: Optional[str] = Field(default=None, max_length=10)
    legal_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    tax_jurisdiction: Optional[str] = Field(default=None, max_length=10)
    tax_ids: list[IssuerTaxIdInput] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def _legal_fields_belong_to_a_business(self) -> "OpenWorkspace":
        if self.kind != "business" and (self.legal_name or self.tax_jurisdiction or self.tax_ids):
            raise ValueError("legal_name, tax_jurisdiction and tax_ids are for a business workspace")
        return self


class OpenAccount(BaseModel):
    email: EmailStr
    #: The operator's own name for the account. Unique: a retry with the same
    #: reference answers the account it already opened.
    external_reference: str = Field(min_length=1, max_length=255)
    language: str = Field(default="en", min_length=2, max_length=10)
    #: How the person is called in the app (the greeting, the first-run
    #: conversation). Left out, the conversation asks for it.
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    workspaces: list[OpenWorkspace] = Field(min_length=1, max_length=20)
    #: Left out, the account gets no limits of its own and follows the
    #: instance's defaults.
    quotas: Optional[QuotaValues] = None
    #: How the person gets the link to set their password: by email (needs
    #: EMAIL_ENABLED), or in this response for an instance that delivers it
    #: some other way.
    first_access: FirstAccessDelivery = "email"


class OpenedWorkspaceRead(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    default_currency: str
    locale: Optional[str] = None


class OpenedAccountRead(BaseModel):
    user_id: uuid.UUID
    email: str
    external_reference: str
    #: False when this reference had already opened the account: nothing changed.
    created: bool
    workspaces: list[OpenedWorkspaceRead]
    quotas: QuotaValues
    #: Only with `first_access: "response"` and while no password is set.
    first_access_link: Optional[str] = None


@router.post(
    "/accounts",
    response_model=OpenedAccountRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(managed_only), Depends(operator_only)],
)
async def open_account(
    body: OpenAccount,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_async_session),
    user_manager: UserManager = Depends(get_user_manager),
):
    """Open an account with its workspaces and limits in one transaction.

    The account has no password anyone knows until the person sets one, with
    the first-access link sent to its address or handed back in the response
    (#1967). An email that already has an account is refused (`email_taken`),
    never merged.
    """
    # Refused before anything is written: an account nobody can enter helps
    # no one.
    _require_local_auth()
    if body.first_access == "email":
        _require_email()
    try:
        opened = await operator_account_service.open_account(
            session,
            email=str(body.email),
            external_reference=body.external_reference,
            language=body.language,
            name=body.name,
            workspaces=[
                operator_account_service.WorkspaceRequest(
                    name=w.name,
                    kind=w.kind,
                    default_currency=w.default_currency.upper(),
                    locale=w.locale,
                    legal_name=w.legal_name,
                    tax_jurisdiction=w.tax_jurisdiction,
                    tax_ids=[t.model_dump() for t in w.tax_ids],
                )
                for w in body.workspaces
            ],
            quotas=body.quotas.model_dump() if body.quotas is not None else None,
            ip=client_ip(request),
        )
    except operator_account_service.OpenAccountError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if not opened.created:
        response.status_code = status.HTTP_200_OK
    # A retry answers the account it already opened and sends nothing again;
    # the resend route is there for that.
    access = operator_account_service.first_access(
        user_manager,
        opened.user,
        body.first_access,
        send=opened.created,
        templates=await admin_service.get_first_access_templates(session),
    )
    if access.message:
        background_tasks.add_task(email_service.deliver, access.message)
    # The limits that hold for the account: its own row, else the defaults, else unbounded.
    limits, _source = await quota_service.effective_limits(session, opened.user.id)
    return OpenedAccountRead(
        user_id=opened.user.id,
        email=opened.user.email,
        external_reference=opened.user.external_reference or body.external_reference,
        created=opened.created,
        workspaces=[OpenedWorkspaceRead.model_validate(w, from_attributes=True) for w in opened.workspaces],
        quotas=QuotaValues(**limits),
        first_access_link=access.link,
    )


# --- The first access (#1967) ---------------------------------------------------


class FirstAccessLinkRequest(BaseModel):
    delivery: FirstAccessDelivery = "email"


class FirstAccessLinkRead(BaseModel):
    #: Only when the link was asked for in the response.
    link: Optional[str] = None


first_access_rate_limit = RateLimiter(
    max_requests=10, window_seconds=3600, scope="operator_first_access", unavailable_status=503
)


@router.post(
    "/accounts/{user_id}/first-access-link",
    response_model=FirstAccessLinkRead,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(managed_only), Depends(operator_only), Depends(first_access_rate_limit)],
)
async def resend_first_access_link(
    user_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    body: FirstAccessLinkRequest = Body(default_factory=FirstAccessLinkRequest),
    session: AsyncSession = Depends(get_async_session),
    user_manager: UserManager = Depends(get_user_manager),
):
    """Send the first-access link again, for an account that has not set a password yet.

    By email it answers the same 202 whether or not a message went out. Asked
    in the response, an account that already set its password is refused with
    `password_already_set`: there is no link to hand out.
    """
    user = await _user(session, user_id)
    _require_local_auth()
    if body.delivery == "email":
        _require_email()
    access = operator_account_service.first_access(
        user_manager,
        user,
        body.delivery,
        templates=await admin_service.get_first_access_templates(session),
    )
    if body.delivery == "response" and access.password_set:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "password_already_set", "message": "This account already has a password."},
        )
    if access.message:
        background_tasks.add_task(email_service.deliver, access.message)
    return FirstAccessLinkRead(link=access.link)


# --- Closing an account (#1974, ADR 0059) ---------------------------------------


class ClosingReason(BaseModel):
    """Required at each step, and kept in the record (ADR 0042)."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class ScheduleClosing(ClosingReason):
    #: The day the account closes on; today or later.
    closing_on: date


class WorkspaceToSettle(BaseModel):
    id: uuid.UUID
    name: str


class ClosingRead(BaseModel):
    user_id: uuid.UUID
    closing_on: Optional[date] = None
    #: What would refuse the closing today: other members and no other owner.
    workspaces_to_settle: list[WorkspaceToSettle] = Field(default_factory=list)


class ClosedRead(BaseModel):
    user_id: uuid.UUID
    deleted_workspaces: list[uuid.UUID]
    files_removed: int
    #: Files the storage refused to remove; logged on the server.
    files_failed: int
    backups_removed: int


def _closing_refused(exc: account_closing_service.ClosingError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.workspaces:
        detail["workspaces"] = [{"id": str(w.id), "name": w.name} for w in exc.workspaces]
    return HTTPException(status_code=exc.status_code, detail=detail)


def _settle(workspaces) -> list[WorkspaceToSettle]:
    return [WorkspaceToSettle(id=w.id, name=w.name) for w in workspaces]


@router.put(
    "/accounts/{user_id}/closing",
    response_model=ClosingRead,
    dependencies=[Depends(managed_only), Depends(operator_only)],
)
async def schedule_closing(
    user_id: uuid.UUID,
    body: ScheduleClosing,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
):
    """Schedule, or move, the day the account closes on. Until then it writes nothing."""
    try:
        done = await account_closing_service.schedule(
            session, user_id, body.closing_on, reason=body.reason, ip=client_ip(request)
        )
    except account_closing_service.ClosingError as exc:
        raise _closing_refused(exc) from exc
    return ClosingRead(user_id=user_id, closing_on=done.closing_on, workspaces_to_settle=_settle(done.to_settle))


@router.delete(
    "/accounts/{user_id}/closing",
    response_model=ClosingRead,
    dependencies=[Depends(managed_only), Depends(operator_only)],
)
async def cancel_closing(
    user_id: uuid.UUID,
    body: ClosingReason,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
):
    """Undo the scheduling, until the account is closed: it writes again."""
    try:
        await account_closing_service.cancel(session, user_id, reason=body.reason, ip=client_ip(request))
    except account_closing_service.ClosingError as exc:
        raise _closing_refused(exc) from exc
    return ClosingRead(user_id=user_id)


@router.post(
    "/accounts/{user_id}/close",
    response_model=ClosedRead,
    dependencies=[Depends(managed_only), Depends(operator_only)],
)
async def close_account(
    user_id: uuid.UUID,
    body: ClosingReason,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
):
    """Delete the account as ADR 0047 says, on or after its closing day. Cannot be undone."""
    try:
        closed = await account_closing_service.close(session, user_id, reason=body.reason, ip=client_ip(request))
    except account_closing_service.ClosingError as exc:
        raise _closing_refused(exc) from exc
    return ClosedRead(**vars(closed))


# --- Looking an account up (#1966) ---------------------------------------------


class OwnedWorkspaceRead(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    is_archived: bool
    # Whether the workspace takes writes (ADR 0052); unrelated to is_archived.
    status: WorkspaceStatus
    members: int


class CounterUsageRead(BaseModel):
    counter: str
    current: int
    maximum: Limit


class AccountRead(BaseModel):
    """Who the account is and what it holds in numbers; nothing from its workspaces."""

    id: uuid.UUID
    email: str
    external_reference: Optional[str] = None
    has_password: bool
    is_active: bool
    #: Since when the operator holds the account's writes, or None (ADR 0060).
    suspended_at: Optional[datetime] = None
    workspaces: list[OwnedWorkspaceRead]
    usage: list[CounterUsageRead]


@router.get("/accounts", response_model=AccountRead, dependencies=[Depends(managed_only), Depends(operator_only)])
async def look_up_account(
    user_id: Optional[uuid.UUID] = Query(default=None),
    email: Optional[EmailStr] = Query(default=None),
    external_reference: Optional[str] = Query(default=None, min_length=1, max_length=255),
    session: AsyncSession = Depends(get_async_session),
):
    """One account, by its id, its email or the operator's reference. Exactly one of them."""
    if sum(k is not None for k in (user_id, email, external_reference)) != 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Look the account up by exactly one of user_id, email or external_reference.",
        )
    user = await operator_account_service.find_account(
        session, user_id=user_id, email=email, external_reference=external_reference
    )
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    view = await operator_account_service.describe(session, user)
    return AccountRead(
        id=user.id,
        email=user.email,
        external_reference=user.external_reference,
        has_password=operator_account_service.password_is_set(user),
        is_active=user.is_active,
        suspended_at=user.suspended_at,
        workspaces=[OwnedWorkspaceRead(**vars(w)) for w in view.workspaces],
        usage=[CounterUsageRead(**vars(u)) for u in view.usage],
    )


# --- Suspending an account (#1970) ---------------------------------------------


class SuspensionReason(BaseModel):
    """Required both ways, and kept in the record (ADR 0042)."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class SuspensionRead(BaseModel):
    user_id: uuid.UUID
    #: Since when the account is suspended; None once it is lifted.
    suspended_at: Optional[datetime] = None
    #: Every workspace the account created, archived ones included.
    workspaces: list[uuid.UUID]


async def _set_suspended(
    session: AsyncSession, user_id: uuid.UUID, suspended: bool, body: SuspensionReason, request: Request
) -> SuspensionRead:
    done = await account_suspension_service.set_suspended(
        session, user_id, suspended, reason=body.reason, ip=client_ip(request)
    )
    if done is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return SuspensionRead(**vars(done))


@router.put(
    "/accounts/{user_id}/suspension",
    response_model=SuspensionRead,
    dependencies=[Depends(managed_only), Depends(operator_only)],
)
async def suspend_account(
    user_id: uuid.UUID,
    body: SuspensionReason,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
):
    """Suspend the account: it reads, exports and deletes, and writes nothing, in every workspace it created."""
    return await _set_suspended(session, user_id, True, body, request)


@router.delete(
    "/accounts/{user_id}/suspension",
    response_model=SuspensionRead,
    dependencies=[Depends(managed_only), Depends(operator_only)],
)
async def reactivate_account(
    user_id: uuid.UUID,
    body: SuspensionReason,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
):
    """Lift the operator's suspension. An administrator's suspension of a workspace stays."""
    return await _set_suspended(session, user_id, False, body, request)
