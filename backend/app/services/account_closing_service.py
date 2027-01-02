"""The operator closes an account on a managed instance (#1974, ADR 0059).

Two steps, so one mistaken call deletes nothing. Scheduling sets the day the
account closes on: until then it reads and exports and writes nothing.
Closing, on or after that day, deletes what ADR 0047 says a deletion takes,
after ending what reaches outside the instance. Each step carries a reason and
leaves a record in `admin_access_log` (ADR 0042) that outlives the account.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.access_token import AccessToken
from app.models.admin_access_log import AdminAccessLog, AdminAccessLogViewer
from app.models.app_settings import AppSetting
from app.models.bank_connection import BankConnection
from app.models.document_extraction import DocumentExtraction
from app.models.invoice import Invoice, InvoiceSettings
from app.models.invoice_attachment import InvoiceAttachment
from app.models.plugin_connection import PluginConnection
from app.models.transaction_attachment import TransactionAttachment
from app.models.user import User
from app.models.workspace import Workspace
from app.providers import get_storage_provider
from app.services import backup_service, invoice_logo_service, user_removal_service
from app.services.connection_service import DISCONNECTED_STATUS
from app.services.operator_account_service import OPERATOR_ACTOR

logger = logging.getLogger(__name__)

SCHEDULE = "account.closing.schedule"
CANCEL = "account.closing.cancel"
CLOSE = "account.close"


class ClosingError(Exception):
    """A refusal with a stable code the operator's tooling can branch on."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 409,
        workspaces: Optional[list[Workspace]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.workspaces = workspaces or []


@dataclass(frozen=True)
class Scheduled:
    user: User
    closing_on: Optional[date]
    #: What refuses the closing today (ADR 0047): settle these before the day.
    to_settle: list[Workspace] = field(default_factory=list)


@dataclass(frozen=True)
class Closed:
    user_id: uuid.UUID
    deleted_workspaces: list[uuid.UUID]
    files_removed: int
    files_failed: int
    backups_removed: int


async def _locked(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.scalar(
        select(User)
        .where(User.id == user_id, user_removal_service.not_removed())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise ClosingError("user_not_found", "User not found", status_code=404)
    return user


async def _record(
    session: AsyncSession,
    user: User,
    action: str,
    reason: str,
    ip: Optional[str],
    changes: dict[str, Any],
) -> list:
    """The record and who reads it: the person, and the owners and managers of
    their workspaces (ADR 0042), read now, before a close takes the memberships."""
    from app.services.admin_service import _audience_for

    entry = AdminAccessLog(
        id=uuid.uuid4(),
        actor_id=None,
        actor_email=OPERATOR_ACTOR,
        target_user_id=user.id,
        target_email=user.email,
        action=action,
        changes=changes,
        reason=reason,
        ip=ip,
    )
    audience = sorted(await _audience_for(session, user), key=str)
    return [entry, *(AdminAccessLogViewer(entry_id=entry.id, viewer_id=v) for v in audience)]


def _day(value: Optional[date]) -> Optional[str]:
    return value.isoformat() if value else None


async def _tell(session: AsyncSession, user_id: uuid.UUID) -> None:
    """The person's notice of the day, in the same commit as the change."""
    # Imported here: notification_service reaches the connection services too.
    from app.services import notification_service

    await session.flush()
    await notification_service.closing_changed(session, user_id)


async def schedule(
    session: AsyncSession,
    user_id: uuid.UUID,
    closing_on: date,
    *,
    reason: str,
    ip: Optional[str] = None,
) -> Scheduled:
    """Set, or move, the day the account closes on. Commits."""
    if closing_on < app_today():
        raise ClosingError("closing_date_past", "The closing day is already past.", status_code=422)
    user = await _locked(session, user_id)
    previous = user.closing_on
    if previous != closing_on:
        user.closing_on = closing_on
        session.add_all(
            await _record(
                session,
                user,
                SCHEDULE,
                reason,
                ip,
                {"closing_on": {"from": _day(previous), "to": _day(closing_on)}},
            )
        )
    to_settle = await user_removal_service.workspaces_to_settle(session, user.id)
    await _tell(session, user.id)
    await session.commit()
    return Scheduled(user=user, closing_on=closing_on, to_settle=to_settle)


async def cancel(
    session: AsyncSession, user_id: uuid.UUID, *, reason: str, ip: Optional[str] = None
) -> Scheduled:
    """Undo the scheduling: the account writes again. Commits."""
    user = await _locked(session, user_id)
    if user.closing_on is None:
        raise ClosingError("closing_not_scheduled", "This account has no closing scheduled.")
    session.add_all(
        await _record(
            session,
            user,
            CANCEL,
            reason,
            ip,
            {"closing_on": {"from": _day(user.closing_on), "to": None}},
        )
    )
    user.closing_on = None
    await _tell(session, user.id)
    await session.commit()
    return Scheduled(user=user, closing_on=None)


async def end_outside_access(session: AsyncSession, workspace_ids: list[uuid.UUID]) -> None:
    """End what these workspaces reach outside the instance, before their rows go (not committed).

    Bank connections lose their credentials and stop syncing, as a disconnect
    leaves them; plugin connections have the access tokens they act with
    revoked. No bank provider here offers a call that revokes the access at
    the provider, so the consent the person gave there ends when it expires
    or when they withdraw it at the bank (ADR 0059).
    """
    if not workspace_ids:
        return
    await session.execute(
        update(BankConnection)
        .where(BankConnection.workspace_id.in_(workspace_ids))
        .values(credentials=None, status=DISCONNECTED_STATUS)
        .execution_options(synchronize_session=False)
    )
    tokens = select(PluginConnection.access_token_id).where(
        PluginConnection.workspace_id.in_(workspace_ids),
        PluginConnection.access_token_id.is_not(None),
    )
    await session.execute(
        update(AccessToken)
        .where(AccessToken.id.in_(tokens), AccessToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    await session.flush()


async def stored_files(session: AsyncSession, workspace_ids: list[uuid.UUID]) -> list[str]:
    """Every storage key these workspaces' rows point to (ADR 0019)."""
    if not workspace_ids:
        return []
    keys: list[str] = []
    for model in (TransactionAttachment, InvoiceAttachment, DocumentExtraction):
        keys += list(
            await session.scalars(
                select(model.storage_key).where(model.workspace_id.in_(workspace_ids))
            )
        )
    logos = await session.execute(
        select(InvoiceSettings.workspace_id, InvoiceSettings.logo_id).where(
            InvoiceSettings.workspace_id.in_(workspace_ids), InvoiceSettings.logo_id.is_not(None)
        )
    )
    retained = {(w, logo) for w, logo in logos.tuples() if logo is not None}
    # An issued invoice keeps the logo in force that day in its snapshot, and
    # that file stays in storage after the workspace picks another one.
    snapshots = await session.execute(
        select(Invoice.workspace_id, Invoice.snapshot).where(
            Invoice.workspace_id.in_(workspace_ids), Invoice.snapshot.is_not(None)
        )
    )
    for workspace_id, snapshot in snapshots:
        issuer = (snapshot or {}).get("issuer") or {}
        try:
            retained.add((workspace_id, uuid.UUID(str(issuer["logo_id"]))))
        except (KeyError, TypeError, ValueError):
            continue
    keys += sorted(invoice_logo_service.storage_key(w, logo) for w, logo in retained)
    return keys


async def _stored_backups(session: AsyncSession, workspace_ids: list[uuid.UUID]) -> list[Path]:
    paths: list[Path] = []
    for workspace_id in workspace_ids:
        for item in await backup_service.list_stored_backups(session, workspace_id):
            paths.append(backup_service._backup_path(item.id))
    return paths


async def _remove_files(keys: list[str]) -> tuple[int, int]:
    storage = get_storage_provider()
    removed = failed = 0
    for key in keys:
        try:
            await storage.delete(key)
            removed += 1
        except Exception:
            # The rows are gone already: a file left behind is reported, not retried.
            logger.warning("Could not remove a closed account's file %s", key, exc_info=True)
            failed += 1
    return removed, failed


def _remove_backups(paths: list[Path]) -> int:
    removed = 0
    for path in paths:
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            logger.warning(
                "Could not remove a closed account's backup %s", path.name, exc_info=True
            )
    return removed


async def close(
    session: AsyncSession, user_id: uuid.UUID, *, reason: str, ip: Optional[str] = None
) -> Closed:
    """Delete the account as ADR 0047 says, on or after its closing day.

    Refused when nothing is scheduled, before the day, and while a workspace
    has other members and no other owner (all of them named). The record
    goes in the same commit as the deletion. Files and stored backups of the
    deleted workspaces are removed after it: a file the storage refuses then
    is counted in `files_failed` and logged, never brought back as a row.
    """
    await user_removal_service.hold_own_provider_accounts(session, user_id)
    user = await _locked(session, user_id)
    if user.closing_on is None:
        raise ClosingError("closing_not_scheduled", "This account has no closing scheduled.")
    if app_today() < user.closing_on:
        raise ClosingError(
            "closing_not_due", f"This account closes on {user.closing_on.isoformat()}, not before."
        )
    blocked = await user_removal_service.workspaces_to_settle(session, user.id)
    if blocked:
        raise ClosingError(
            "workspaces_to_settle",
            "These workspaces have other members and no other owner: make one of them an owner, "
            "or remove them, before closing this account.",
            workspaces=blocked,
        )
    doomed = await user_removal_service.workspaces_to_delete(session, user.id)
    keys = await stored_files(session, doomed)
    backups = await _stored_backups(session, doomed)
    await end_outside_access(session, doomed)
    if doomed:
        await session.execute(
            delete(AppSetting).where(
                AppSetting.key.in_([backup_service._config_key(w) for w in doomed])
            )
        )
    # The owners and managers of the person's workspaces keep reading it after
    # the deletion takes the memberships (ADR 0042).
    session.add_all(
        await _record(
            session,
            user,
            CLOSE,
            reason,
            ip,
            {
                "closing_on": {"from": _day(user.closing_on), "to": None},
                "external_reference": {"from": user.external_reference, "to": None},
                "workspaces": {"from": [str(w) for w in doomed], "to": None},
            },
        )
    )
    # Commits.
    await user_removal_service.remove_user(session, user)
    removed, failed = await _remove_files(keys)
    return Closed(
        user_id=user_id,
        deleted_workspaces=doomed,
        files_removed=removed,
        files_failed=failed,
        backups_removed=_remove_backups(backups),
    )
