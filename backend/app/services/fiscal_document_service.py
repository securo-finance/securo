"""Setting up an issuer for a workspace, and filing what it issues (ADR 0103).

Imported only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). Nothing here knows
a country: what an issuer asks for is in its spec, and what it accepts is its
own `check_credentials`.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.fiscal_documents import vault
from app.fiscal_documents.certificate import check_opening_time
from app.fiscal_documents.contract import (
    Account,
    ConfigField,
    CredentialInfo,
    Environment,
    FieldKind,
    FileFormat,
    FiscalIssuer,
    InvalidCredential,
    IssuedFile,
    MissingField,
)
from app.fiscal_documents.registry import issuers_for
from app.models.fiscal_document import FiscalCredential, FiscalDocument, FiscalIssuerSettings
from app.models.invoice_attachment import InvoiceAttachment
from app.models.workspace import Workspace, WorkspaceTaxId
from app.services import invoice_attachment_service

MAX_TEXT = 255
_PERCENTAGE = re.compile(r"(100(\.0{1,2})?|[0-9]{1,2}(\.[0-9]{1,2})?)")


class InvalidConfig(ValueError):
    """A setting the issuer didn't ask for, or can't take. Names no value."""

    def __init__(self, field: str, message: str):
        self.field = field
        super().__init__(message)


def issuer_of(workspace: Workspace, key: str) -> FiscalIssuer:
    """The issuer, if it is one this workspace may use."""
    for issuer in issuers_for(workspace.tax_jurisdiction):
        if issuer.spec.key == key:
            return issuer
    raise LookupError("Issuer not found")


async def settings_for(
    session: AsyncSession, workspace_id: uuid.UUID, issuer: str
) -> FiscalIssuerSettings | None:
    return await session.scalar(
        select(FiscalIssuerSettings).where(
            FiscalIssuerSettings.workspace_id == workspace_id,
            FiscalIssuerSettings.issuer == issuer,
        )
    )


async def active_settings(
    session: AsyncSession, workspace: Workspace
) -> tuple[FiscalIssuer, FiscalIssuerSettings] | None:
    """Who issues for this workspace now, and how it was set up."""
    rows = await session.scalars(
        select(FiscalIssuerSettings)
        .where(
            FiscalIssuerSettings.workspace_id == workspace.id,
            FiscalIssuerSettings.is_active.is_(True),
        )
        .order_by(FiscalIssuerSettings.document_type)
    )
    for row in rows:
        try:
            return issuer_of(workspace, row.issuer), row
        except LookupError:
            continue
    return None


async def credentials_for(
    session: AsyncSession, workspace_id: uuid.UUID, issuer: str
) -> list[FiscalCredential]:
    result = await session.scalars(
        select(FiscalCredential)
        .where(FiscalCredential.workspace_id == workspace_id, FiscalCredential.issuer == issuer)
        .order_by(FiscalCredential.key)
    )
    return list(result)


async def _one_at_a_time(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Two tabs saving the same setup wait for each other."""
    await session.execute(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
    )


def _checked(field: ConfigField, value: Any) -> Any:
    if field.kind is FieldKind.BOOLEAN:
        if not isinstance(value, bool):
            raise InvalidConfig(field.key, "This is a yes or no setting")
        return value
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise InvalidConfig(field.key, f"This is a text of up to {MAX_TEXT} characters")
    value = value.strip()
    if value and field.kind is FieldKind.SELECT and value not in field.choices:
        raise InvalidConfig(field.key, "This is not one of the choices")
    if value and field.kind is FieldKind.PERCENTAGE and not _PERCENTAGE.fullmatch(value):
        raise InvalidConfig(field.key, "This is a percentage from 0 to 100")
    return value


async def save_settings(
    session: AsyncSession,
    workspace: Workspace,
    issuer: FiscalIssuer,
    environment: Environment,
    config: Mapping[str, Any],
) -> FiscalIssuerSettings:
    """Save them, complete or not, and use this issuer for its document from now on."""
    spec = issuer.spec
    if environment not in spec.environments:
        raise InvalidConfig("environment", "This issuer doesn't have this environment")
    # A sealed field sent here would be saved in clear.
    fields = {field.key: field for field in spec.config_fields if not field.is_sealed}
    if unknown := set(config) - set(fields):
        raise InvalidConfig(min(unknown), "This issuer doesn't have this setting")
    values = {key: _checked(fields[key], value) for key, value in config.items()}

    await _one_at_a_time(session, workspace.id)
    await session.execute(
        update(FiscalIssuerSettings)
        .where(
            FiscalIssuerSettings.workspace_id == workspace.id,
            FiscalIssuerSettings.document_type == spec.document_type,
            FiscalIssuerSettings.issuer != spec.key,
        )
        .values(is_active=False)
    )
    row = await settings_for(session, workspace.id, spec.key)
    if row is None:
        row = FiscalIssuerSettings(workspace_id=workspace.id, issuer=spec.key)
        session.add(row)
    row.document_type = spec.document_type
    row.environment = environment.value
    row.config = values
    row.is_active = True
    await session.commit()
    await session.refresh(row)
    return row


def _sealed_fields(issuer: FiscalIssuer) -> dict[str, ConfigField]:
    return {field.key: field for field in issuer.spec.config_fields if field.is_sealed}


def _opened(field: ConfigField, sealed: str) -> bytes | str:
    try:
        value = vault.unseal(sealed)
    except vault.SealBroken:
        raise InvalidCredential(
            "What was saved can't be read any more. Send it again.",
            reason="unreadable",
            field=field.key,
        ) from None
    return value if field.kind is FieldKind.CERTIFICATE else value.decode("utf-8")


async def _delete_credentials(session: AsyncSession, workspace_id: uuid.UUID, issuer: str) -> None:
    await session.execute(
        delete(FiscalCredential).where(
            FiscalCredential.workspace_id == workspace_id, FiscalCredential.issuer == issuer
        )
    )


async def _tax_ids(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, str]:
    rows = await session.execute(
        select(WorkspaceTaxId.kind, WorkspaceTaxId.value).where(
            WorkspaceTaxId.workspace_id == workspace_id
        )
    )
    return {kind: value for kind, value in rows}


async def check(
    session: AsyncSession,
    workspace: Workspace,
    issuer: FiscalIssuer,
    environment: Environment | None = None,
) -> tuple[Environment, tuple[MissingField, ...]]:
    """Ask the issuer whether the workspace is ready, in an environment or the saved one."""
    if environment is not None and environment not in issuer.spec.environments:
        raise InvalidConfig("environment", "This issuer doesn't have this environment")
    account = await account_for(session, workspace.id, issuer, environment)
    tax_ids = await _tax_ids(session, workspace.id)
    # The answer may take a while, and nothing here needs the connection.
    await session.commit()
    return account.environment, await issuer.check(account, tax_ids)


async def save_credentials(
    session: AsyncSession,
    workspace: Workspace,
    issuer: FiscalIssuer,
    values: Mapping[str, bytes | str],
) -> list[FiscalCredential]:
    """Check what the issuer signs with, all of it together, and only then save it.

    It replaces what was there as a whole: a certificate goes with its own
    password, never with the one before.
    """
    fields = _sealed_fields(issuer)
    if unknown := set(values) - set(fields):
        raise InvalidConfig(min(unknown), "This issuer doesn't ask for this")
    for key, field in fields.items():
        value = values.get(key)
        if value is None:
            if field.required:
                raise InvalidCredential("This is missing.", reason="missing", field=key)
        elif isinstance(value, bytes) is not (field.kind is FieldKind.CERTIFICATE):
            raise InvalidConfig(key, "Send a certificate as a file and the rest as text")

    tax_ids = await _tax_ids(session, workspace.id)
    await session.commit()  # hold no connection while a file is tried
    words = [value for value in values.values() if isinstance(value, str)]
    for key, value in values.items():
        if isinstance(value, bytes):
            try:
                await check_opening_time(value, words)
            except InvalidCredential as error:
                error.field = key
                raise
    found = issuer.check_credentials(values, tax_ids)

    await _one_at_a_time(session, workspace.id)
    await _delete_credentials(session, workspace.id, issuer.spec.key)
    for key, value in values.items():
        shown = found.get(key, CredentialInfo())
        session.add(
            FiscalCredential(
                workspace_id=workspace.id,
                issuer=issuer.spec.key,
                key=key,
                sealed=vault.seal(value if isinstance(value, bytes) else value.encode("utf-8")),
                holder=shown.holder,
                tax_id=shown.tax_id,
                valid_until=shown.valid_until,
            )
        )
    await session.commit()
    return await credentials_for(session, workspace.id, issuer.spec.key)


async def remove_credentials(
    session: AsyncSession, workspace: Workspace, issuer: FiscalIssuer
) -> None:
    await _delete_credentials(session, workspace.id, issuer.spec.key)
    await session.commit()


async def account_for(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    issuer: FiscalIssuer,
    environment: Environment | None = None,
) -> Account:
    """What a call to the issuer takes, opened now and kept nowhere.

    `environment` is the document's own when there is one: a document issued
    in test is consulted in test, wherever the workspace is by then.
    """
    settings = await settings_for(session, workspace_id, issuer.spec.key)
    if environment is None:
        environment = (
            Environment(settings.environment) if settings else issuer.spec.first_environment
        )
    fields = _sealed_fields(issuer)
    return Account(
        environment=environment,
        config=dict(settings.config) if settings else {},
        sealed={
            row.key: _opened(fields[row.key], row.sealed)
            for row in await credentials_for(session, workspace_id, issuer.spec.key)
            if row.key in fields
        },
    )


async def file_documents(
    session: AsyncSession, document: FiscalDocument, files: Iterable[IssuedFile]
) -> list[InvoiceAttachment]:
    """Put what the issuer handed over in the invoice's folder. Safe to repeat.

    Once a document is cancelled, the printable form filed when it stood gives
    way to the one that says so.
    """
    if document.invoice_id is None:
        return []
    filed = []
    for file in files:
        external_id = f"{document.request_id}:{file.format.value}"
        if document.status == "cancelled" and file.format is FileFormat.PDF:
            before = await invoice_attachment_service.find_by_external_id(
                session, document.workspace_id, document.issuer, external_id
            )
            if before is not None:
                filed.append(
                    await invoice_attachment_service.replace_content(session, before, file.content)
                )
                continue
        filed.append(
            await invoice_attachment_service.upload(
                session,
                document.workspace_id,
                None,
                document.invoice_id,
                file.filename,
                file.content,
                kind="fiscal",
                source=document.issuer,
                external_id=external_id,
                document_number=document.document_number,
                issued_at=document.issued_at.date() if document.issued_at else None,
                is_primary=False,
                within_limit=False,
            )
        )
    return filed
