from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import uuid
import zipfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, Optional

import pyzipper
from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import Date, DateTime, Numeric, delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import Base
from app.core.row_security import bound_to
from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.account_reserved_balance import AccountReservedBalance
from app.models.app_settings import AppSetting
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_class import AssetClass
from app.models.asset_income import AssetIncome
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.budget import Budget
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.collection import Collection, collection_accounts, collection_asset_groups
from app.models.credit_card_bill import CreditCardBill
from app.models.custom_benchmark import CustomBenchmark, CustomBenchmarkComponent
from app.models.fiscal_document import FiscalDocument, FiscalIssuerSettings, FiscalNumberSeries
from app.models.goal import Goal, GoalAllocation
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.import_log import ImportLog
from app.models.invoice import (
    Invoice,
    InvoiceAllocation,
    InvoiceDeduction,
    InvoiceInstallment,
    InvoiceLine,
    InvoiceSettings,
)
from app.models.invoice_attachment import InvoiceAttachment
from app.models.invoice_schedule import InvoiceSchedule, InvoiceScheduleTerm
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.payee import Payee, PayeeMapping, PayeeTaxId
from app.models.product import Product, ProductPrice
from app.models.reconciliation import (
    ReconciliationEvent,
    ReconciliationRule,
    ReconciliationSuggestion,
)
from app.models.recurring_transaction import RecurringTransaction
from app.models.recurring_transaction_category_line import RecurringTransactionCategoryLine
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.transaction_split import TransactionSplit
from app.models.workspace import Workspace, WorkspaceMember, WorkspaceTaxId
from app.providers import get_storage_provider
from app.services import invoice_logo_service, rule_service, workspace_service
from app.services.attachment_service import sanitize_filename
from app.services.category_defaults import (
    CATEGORY_TO_GROUP,
    DEFAULT_CATEGORIES,
    DEFAULT_GROUPS,
)
from app.services.group_service import _visible_predicate
from app.schemas.backup import (
    BackupConfig,
    BackupContent,
    BackupItem,
    BackupPreview,
    BackupRestoreMode,
    BackupRestoreResult,
)

FORMAT_VERSION = "1.7"
# 1.7 adds pocket allocations (`goal_allocations`).
# 1.6 adds fiscal documents, their number series and the issuers' settings.
# 1.5 adds asset classes (`asset_classes`, and `asset_class_id` on assets,
# #2452).
# 1.4 adds the splits a price refresh suggested (`asset_split_suggestions`,
# ADR 0103): a dismissed one must stay dismissed after a restore, or the same
# jump would be offered again.
# 1.3 adds the payouts holdings made (`asset_incomes`, #2457). A release
# restores no format newer than its own: it would skip the tables it does not
# know and report the restore as done.
# 1.2 is the first format whose budgets carry the currency their limit was
# typed in. Until then `budgets.currency` held migration 017's default ('BRL')
# whatever the owner used, and the limit was read as a bare number, so an older
# archive has to be stamped with the owner's display currency on the way in.
BUDGET_CURRENCY_FORMAT_VERSION = "1.2"
BACKUP_PREFIX = "securo-backup"
CONFIG_KEY_PREFIX = "backup:"
CONFIG_KEY_SUFFIX = ":config"
BACKUP_STORAGE_PATH = Path("/app/data/backups")
_COMPRESSION = zipfile.ZIP_DEFLATED
logger = logging.getLogger(__name__)


def build_backup_archive(files: dict[str, object], password: str | None = None) -> bytes:
    """Pack JSON payloads into a plain or AES-256 encrypted ZIP archive."""
    buffer = io.BytesIO()
    if password:
        archive = pyzipper.AESZipFile(
            buffer,
            "w",
            compression=_COMPRESSION,
            encryption=pyzipper.WZ_AES,
        )
        archive.setpassword(password.encode("utf-8"))
    else:
        archive = zipfile.ZipFile(buffer, "w", _COMPRESSION)

    with archive as output:
        for name, payload in files.items():
            output.writestr(name, json.dumps(payload, indent=2, ensure_ascii=False))

    return buffer.getvalue()


@dataclass(frozen=True)
class EntitySpec:
    name: str
    model: type | None = None


@dataclass
class RestoreIdMaps:
    by_table: dict[str, dict[str, str]]
    flat_entities: dict[str, str]
    groupings: dict[tuple[str, str], dict[str, str]]
    opaque_references: dict[tuple[str, str], str]


@dataclass(frozen=True)
class PreservedReference:
    model: type
    row_id: uuid.UUID
    values: dict[str, Any]


RESTORE_ORDER: list[str] = [
    "workspace_tax_ids",
    "category_groups",
    "categories",
    "payees",
    "payee_tax_ids",
    "payee_mappings",
    "asset_groups",
    "asset_classes",
    "assets",
    "accounts",
    "account_reserved_balances",
    "account_cards",
    "collections",
    "collection_accounts",
    "collection_asset_groups",
    "rules",
    "reconciliation_rules",
    "budgets",
    "import_logs",
    "recurring_transactions",
    "recurring_transaction_category_lines",
    "credit_card_bills",
    "groups",
    "group_members",
    "products",
    "product_prices",
    "invoice_settings",
    "invoice_schedules",
    "invoice_schedule_terms",
    "asset_values",
    "asset_transactions",
    "asset_split_suggestions",
    "transactions",
    "transaction_category_lines",
    "mortgage_payment_allocations",
    "reimbursement_allocations",
    "asset_incomes",
    "transaction_splits",
    "group_settlements",
    "transaction_attachments",
    "invoices",
    "fiscal_documents",
    "invoice_lines",
    "invoice_installments",
    "invoice_deductions",
    "invoice_allocations",
    "invoice_attachments",
    "reconciliation_suggestions",
    "reconciliation_events",
    "custom_benchmarks",
    "custom_benchmark_components",
    "goals",
    "goal_allocations",
    "fiscal_issuer_settings",
    "fiscal_number_series",
]

MODEL_SPECS: dict[str, EntitySpec] = {
    "workspace_tax_ids": EntitySpec("workspace_tax_ids", WorkspaceTaxId),
    "category_groups": EntitySpec("category_groups", CategoryGroup),
    "categories": EntitySpec("categories", Category),
    "payees": EntitySpec("payees", Payee),
    "payee_tax_ids": EntitySpec("payee_tax_ids", PayeeTaxId),
    "payee_mappings": EntitySpec("payee_mappings", PayeeMapping),
    "accounts": EntitySpec("accounts", Account),
    "account_reserved_balances": EntitySpec(
        "account_reserved_balances", AccountReservedBalance
    ),
    "account_cards": EntitySpec("account_cards", AccountCard),
    "asset_groups": EntitySpec("asset_groups", AssetGroup),
    "asset_classes": EntitySpec("asset_classes", AssetClass),
    "collections": EntitySpec("collections", Collection),
    "rules": EntitySpec("rules", Rule),
    "reconciliation_rules": EntitySpec("reconciliation_rules", ReconciliationRule),
    "budgets": EntitySpec("budgets", Budget),
    "recurring_transactions": EntitySpec("recurring_transactions", RecurringTransaction),
    "recurring_transaction_category_lines": EntitySpec(
        "recurring_transaction_category_lines", RecurringTransactionCategoryLine
    ),
    "import_logs": EntitySpec("import_logs", ImportLog),
    "credit_card_bills": EntitySpec("credit_card_bills", CreditCardBill),
    "groups": EntitySpec("groups", Group),
    "group_members": EntitySpec("group_members", GroupMember),
    "products": EntitySpec("products", Product),
    "product_prices": EntitySpec("product_prices", ProductPrice),
    "invoice_settings": EntitySpec("invoice_settings", InvoiceSettings),
    "invoice_schedules": EntitySpec("invoice_schedules", InvoiceSchedule),
    "invoice_schedule_terms": EntitySpec("invoice_schedule_terms", InvoiceScheduleTerm),
    "assets": EntitySpec("assets", Asset),
    "asset_values": EntitySpec("asset_values", AssetValue),
    "asset_transactions": EntitySpec("asset_transactions", AssetTransaction),
    "asset_split_suggestions": EntitySpec("asset_split_suggestions", AssetSplitSuggestion),
    "transactions": EntitySpec("transactions", Transaction),
    "transaction_category_lines": EntitySpec(
        "transaction_category_lines", TransactionCategoryLine
    ),
    "mortgage_payment_allocations": EntitySpec(
        "mortgage_payment_allocations", MortgagePaymentAllocation
    ),
    "reimbursement_allocations": EntitySpec(
        "reimbursement_allocations", ReimbursementAllocation
    ),
    "asset_incomes": EntitySpec("asset_incomes", AssetIncome),
    "transaction_splits": EntitySpec("transaction_splits", TransactionSplit),
    "group_settlements": EntitySpec("group_settlements", GroupSettlement),
    "transaction_attachments": EntitySpec("transaction_attachments", TransactionAttachment),
    "invoices": EntitySpec("invoices", Invoice),
    "invoice_lines": EntitySpec("invoice_lines", InvoiceLine),
    "invoice_installments": EntitySpec("invoice_installments", InvoiceInstallment),
    "invoice_deductions": EntitySpec("invoice_deductions", InvoiceDeduction),
    "invoice_allocations": EntitySpec("invoice_allocations", InvoiceAllocation),
    "invoice_attachments": EntitySpec("invoice_attachments", InvoiceAttachment),
    "reconciliation_suggestions": EntitySpec(
        "reconciliation_suggestions", ReconciliationSuggestion
    ),
    "reconciliation_events": EntitySpec("reconciliation_events", ReconciliationEvent),
    "custom_benchmarks": EntitySpec("custom_benchmarks", CustomBenchmark),
    "custom_benchmark_components": EntitySpec(
        "custom_benchmark_components", CustomBenchmarkComponent
    ),
    "goals": EntitySpec("goals", Goal),
    "goal_allocations": EntitySpec("goal_allocations", GoalAllocation),
    "fiscal_issuer_settings": EntitySpec("fiscal_issuer_settings", FiscalIssuerSettings),
    "fiscal_number_series": EntitySpec("fiscal_number_series", FiscalNumberSeries),
    "fiscal_documents": EntitySpec("fiscal_documents", FiscalDocument),
}


def _workspace_models_by_table() -> dict[str, Any]:
    models: dict[str, Any] = {}
    for spec in MODEL_SPECS.values():
        model: Any = spec.model
        if (
            model is not None
            and "id" in model.__table__.columns
            and "workspace_id" in model.__table__.columns
        ):
            models[model.__table__.name] = model
    return models


WORKSPACE_MODELS_BY_TABLE = _workspace_models_by_table()
GROUPING_FIELDS_BY_ENTITY = {
    "transactions": ("transfer_pair_id",),
    "reconciliation_suggestions": ("group_id",),
}
ATTACHMENT_ENTITY_NAMES = {"transaction_attachments", "invoice_attachments"}
# Tables whose rows may carry the same id on purpose: a payee's self-mapping
# is created with the payee's own id (payee_service.create_payee), and a
# merge keeps the merged payee's id on its mapping.
SHARED_ID_TABLES = {frozenset(("payees", "payee_mapping"))}
NON_PORTABLE_REFERENCE_TABLES = {"bank_connections", "institutions"}
POLYMORPHIC_EXPECTATION_TABLES = {
    "invoice": "invoices",
    "recurring": "recurring_transactions",
    "transaction": "transactions",
}

# Configuration is intentionally limited to entities that can be restored without
# requiring provider credentials or bank tokens. Data restores include the
# dependency containers they need to be useful on their own.
CONFIG_NAMES = [
    "workspace_tax_ids",
    "category_groups",
    "categories",
    "payees",
    "payee_tax_ids",
    "payee_mappings",
    "rules",
    "reconciliation_rules",
    "budgets",
    "recurring_transactions",
    "recurring_transaction_category_lines",
    "products",
    "product_prices",
    "invoice_settings",
    "invoice_schedules",
    "invoice_schedule_terms",
    "custom_benchmarks",
    "custom_benchmark_components",
    "goals",
    "fiscal_issuer_settings",
]
DATA_NAMES = [
    "workspace_tax_ids",
    "category_groups",
    "categories",
    "payees",
    "payee_tax_ids",
    "payee_mappings",
    "accounts",
    "account_reserved_balances",
    "account_cards",
    "asset_groups",
    "asset_classes",
    "collections",
    "collection_accounts",
    "collection_asset_groups",
    "budgets",
    "recurring_transactions",
    "recurring_transaction_category_lines",
    "import_logs",
    "credit_card_bills",
    "groups",
    "group_members",
    "products",
    "product_prices",
    "invoice_settings",
    "invoice_schedules",
    "invoice_schedule_terms",
    "assets",
    "asset_values",
    "asset_transactions",
    "asset_split_suggestions",
    "transactions",
    "transaction_category_lines",
    "mortgage_payment_allocations",
    "reimbursement_allocations",
    "asset_incomes",
    "transaction_splits",
    "group_settlements",
    "transaction_attachments",
    "invoices",
    "fiscal_documents",
    "invoice_lines",
    "invoice_installments",
    "invoice_deductions",
    "invoice_allocations",
    "invoice_attachments",
    "reconciliation_suggestions",
    "reconciliation_events",
    "custom_benchmarks",
    "custom_benchmark_components",
    "goals",
    "goal_allocations",
    "fiscal_issuer_settings",
    "fiscal_number_series",
]
BOTH_NAMES = list(dict.fromkeys([*DATA_NAMES, *CONFIG_NAMES]))

# Workspace tables deliberately left out of backups, each with its reason. Every
# other table with a workspace_id must be covered by MODEL_SPECS: an export
# refuses to run otherwise, so a new table holding money can never be skipped
# silently and leave a partial archive behind.
EXCLUDED_WORKSPACE_TABLES: dict[str, str] = {
    "access_tokens": "API access secrets",
    "agents": "AI agent setup of the optional agents module, tied to its provider",
    "agent_conversations": "chat history with AI agents",
    "account_connection_links": "bank-connection feed links; bank connections are not backed up",
    "bank_connections": "provider secrets and bank sessions",
    "workspace_provider_credentials": "provider secrets an instance admin sets for the workspace",
    "document_extractions": "what a model read from an uploaded document; the transactions it became are backed up",
    "workspace_document_ai_settings": "which agents LLM connection reads documents; connections are not backed up either",
    "workspace_voice_input_settings": "which agents LLM connection transcribes voice input; connections are not backed up either",
    "category_fallback_settings": "which agent categorizes what the rules miss; agents are not backed up either",
    "category_suggestions": "what an agent answered for an uncategorized row; the categories it set are on the transactions",
    "plugin_connections": "plugin secrets",
    "fiscal_credentials": "what fiscal document issuers sign with; sent again after a restore",
    "fiscal_automatic_requests": "fiscal documents about to be asked for; restored, they would be issued again",
    "agent_routines": "routines of the optional agents module, tied to its agents",
    "agent_routine_runs": "what routines of the optional agents module ran and reported",
    "agent_memories": "what agents of the optional agents module remember, tied to its agents",
    "agent_mcp_servers": "MCP servers of the optional agents module, with their keys; plugins bring theirs back",
    "workspace_members": "membership is managed per instance",
    "workspace_invitations": "membership is managed per instance; links expire within days",
    "workspace_plugins": "install state tied to the plugin runtime",
    "ui_layouts": "per-user screen layout",
    "notifications": "derived from the workspace's state; recreated by the next evaluation",
    "notification_preferences": "per-user preference",
    "notification_deliveries": "messages already sent, or about to be, about this instance's state",
    "recurring_detection_states": "when the recurring detection last ran; the next run starts it again",
    "recurring_dismissals": "detected recurring patterns a person deleted; at worst one is detected again and deleted once more",
    "deleted_synced_transactions": "provider ids of synced rows a person deleted; bank connections are not backed up, so at worst a new connection's sync brings one back to delete again",
}


def uncovered_workspace_tables() -> set[str]:
    """Workspace tables that are neither backed up nor explicitly excluded."""
    models: list[Any] = [spec.model for spec in MODEL_SPECS.values() if spec.model is not None]
    covered = {model.__table__.name for model in models}
    workspace_tables = {
        table.name for table in Base.metadata.tables.values() if "workspace_id" in table.columns
    }
    return workspace_tables - covered - set(EXCLUDED_WORKSPACE_TABLES)


def _ensure_backup_coverage() -> None:
    uncovered = uncovered_workspace_tables()
    if uncovered:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Backup is unavailable because these workspace tables are not covered yet: "
                + ", ".join(sorted(uncovered))
            ),
        )

NULL_WHEN_UNMAPPED = {
    "connection_id",
    "account_id",
    "asset_id",
    "asset_group_id",
    "bill_id",
    "category_id",
    "corrects_id",
    "credit_note_id",
    "group_member_id",
    "import_id",
    "invoice_id",
    "linked_user_id",
    "payee_id",
    "price_id",
    "product_id",
    "recurring_transaction_id",
    "resolved_by",
    "schedule_id",
    "transaction_id",
    "from_member_id",
    "to_member_id",
    "receiver_transaction_id",
    "target_id",
}


def entity_names_for_content(content: BackupContent | str | None) -> list[str]:
    content = BackupContent(content or BackupContent.both)
    if content == BackupContent.configuration:
        return CONFIG_NAMES.copy()
    if content == BackupContent.data:
        return DATA_NAMES.copy()
    return BOTH_NAMES.copy()


def _config_key(workspace_id: uuid.UUID) -> str:
    return f"{CONFIG_KEY_PREFIX}{workspace_id}{CONFIG_KEY_SUFFIX}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _next_run(last_run_at: datetime | None, schedule: str) -> datetime | None:
    if last_run_at is None:
        return None
    delta = timedelta(days=7 if schedule == "weekly" else 1)
    return last_run_at + delta


def _backup_storage_dir() -> Path:
    dest = BACKUP_STORAGE_PATH
    dest.mkdir(parents=True, exist_ok=True)
    return dest.resolve()


def _safe_backup_id(value: str) -> str:
    backup_id = value.removesuffix(".zip")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", backup_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid backup id")
    return backup_id


def _backup_path(backup_id: str) -> Path:
    backup_id = _safe_backup_id(backup_id)
    base = _backup_storage_dir()
    path = base / f"{backup_id}.zip"
    if base not in path.resolve().parents and path.resolve() != base:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid backup path")
    return path


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.lower()).strip("-")
    return slug[:40] or "workspace"


def _serialize_value(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _serialize_model(obj: Any) -> dict[str, Any]:
    data = {col.key: _serialize_value(getattr(obj, col.key)) for col in obj.__table__.columns}
    # Bank provider links point at non-exported credential-bearing rows. Do not
    # carry those identifiers in backup files; restored records reconnect only
    # through an explicit fresh bank connection.
    if "connection_id" in data:
        data["connection_id"] = None
    # Invoice share tokens grant unauthenticated access to a public invoice.
    # A restore must create a private copy instead of cloning that capability.
    if "share_token" in data:
        data["share_token"] = None
    return data


def _is_uuid_column(column: Any) -> bool:
    if isinstance(column.type, PgUUID):
        return True
    try:
        return column.type.python_type is uuid.UUID
    except (AttributeError, NotImplementedError):
        return False


def _deserialize_column(column: Any, value: Any) -> Any:
    if value is None:
        return None
    if _is_uuid_column(column):
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    if isinstance(column.type, DateTime) and isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    if (
        isinstance(column.type, Date)
        and not isinstance(column.type, DateTime)
        and isinstance(value, str)
    ):
        return date.fromisoformat(value[:10])
    if isinstance(column.type, Numeric) and value is not None:
        return Decimal(str(value))
    return value


def _rewrite_json(value: Any, id_map: dict[str, str]) -> Any:
    if isinstance(value, str):
        return id_map.get(value, value)
    if isinstance(value, list):
        return [_rewrite_json(v, id_map) for v in value]
    if isinstance(value, dict):
        return {k: _rewrite_json(v, id_map) for k, v in value.items()}
    return value


def _invoice_logo_ids(name: str, row: dict[str, Any]) -> list[str]:
    if name == "invoice_settings" and row.get("logo_id"):
        return [str(row["logo_id"])]
    if name == "invoices":
        snapshot = row.get("snapshot") or {}
        issuer = snapshot.get("issuer") if isinstance(snapshot, dict) else None
        if isinstance(issuer, dict) and issuer.get("logo_id"):
            return [str(issuer["logo_id"])]
    return []


def _clear_invoice_logo_reference(name: str, row: dict[str, Any]) -> None:
    if name == "invoice_settings":
        row["logo_id"] = None
        return
    snapshot = row.get("snapshot")
    issuer = snapshot.get("issuer") if isinstance(snapshot, dict) else None
    if isinstance(issuer, dict):
        issuer["logo_id"] = None


async def get_backup_config(session: AsyncSession, workspace_id: uuid.UUID) -> BackupConfig:
    setting = await session.get(AppSetting, _config_key(workspace_id))
    if setting is None:
        return BackupConfig(storage_shared=get_settings().backup_storage_shared)
    try:
        raw = json.loads(setting.value)
    except json.JSONDecodeError:
        raw = {}
    cfg = BackupConfig(**raw)
    cfg.storage_shared = get_settings().backup_storage_shared
    cfg.next_run_at = _next_run(cfg.last_run_at, cfg.schedule)
    return cfg


async def _locked_config(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[BackupConfig, AppSetting | None]:
    """The stored settings as they are now, locked until the next commit.

    The person, a backup that worked and one that failed all write the same
    value whole, so each starts from the last one committed."""
    setting = await session.get(
        AppSetting, _config_key(workspace_id), populate_existing=True, with_for_update=True
    )
    return await get_backup_config(session, workspace_id), setting


async def save_backup_config(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    updates: dict[str, Any],
) -> BackupConfig:
    if updates.get("scheduled_enabled") is True and not get_settings().backup_storage_shared:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Scheduled backups require shared persistent backup storage. "
                "Enable persistence.backups.enabled for Helm deployments."
            ),
        )
    current, setting = await _locked_config(session, workspace_id)
    data = current.model_dump(mode="json", exclude={"storage_shared"})
    data.update(
        {
            key: value
            for key, value in updates.items()
            if value is not None or key == "retention_days"
        }
    )
    cfg = BackupConfig(**data)
    cfg.storage_shared = get_settings().backup_storage_shared
    cfg.next_run_at = _next_run(cfg.last_run_at, cfg.schedule)
    value = cfg.model_dump_json(exclude={"next_run_at", "storage_shared"})
    if setting is None:
        setting = AppSetting(key=_config_key(workspace_id), value=value)
        session.add(setting)
    else:
        setting.value = value
    await session.commit()
    return cfg


async def _reconciliation_rows_in_export(
    session: AsyncSession, name: str, workspace_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Reconciliation rows whose expectation is also part of the export.

    A suggestion or event may outlive the transaction, invoice or recurring
    bill it points at. Exporting the orphan makes the archive un-restorable:
    restore cannot remap a reference to a row the archive does not contain.
    """

    model = MODEL_SPECS[name].model
    assert model is not None
    dynamic_model: Any = model
    result = await session.execute(
        select(dynamic_model).where(dynamic_model.workspace_id == workspace_id)
    )
    rows = [_serialize_model(row) for row in result.scalars().all()]
    exported_ids: dict[str, set[str]] = {}
    for table, target_model in (
        ("transactions", Transaction),
        ("invoices", Invoice),
        ("recurring_transactions", RecurringTransaction),
    ):
        target_result = await session.execute(
            select(target_model.id).where(target_model.workspace_id == workspace_id)
        )
        exported_ids[table] = {str(value) for value in target_result.scalars()}
    def keep(row: dict[str, Any]) -> bool:
        target_table = POLYMORPHIC_EXPECTATION_TABLES.get(str(row.get("expectation_kind")))
        if target_table in exported_ids and str(row.get("expectation_id")) in exported_ids[
            target_table
        ]:
            return True
        # History deliberately survives a deleted target. Restore swaps the
        # reference for a stable opaque id, so only an open suggestion needs a
        # live target to be useful.
        return name == "reconciliation_events" or row.get("status") != "pending"

    return [row for row in rows if keep(row)]


async def _fetch_entity_rows(
    session: AsyncSession, name: str, workspace_id: uuid.UUID
) -> list[dict[str, Any]]:
    if name in {"reconciliation_suggestions", "reconciliation_events"}:
        return await _reconciliation_rows_in_export(session, name, workspace_id)
    if name == "asset_values":
        result = await session.execute(
            select(AssetValue)
            .join(Asset, AssetValue.asset_id == Asset.id)
            .where(Asset.workspace_id == workspace_id)
        )
        return [_serialize_model(row) for row in result.scalars().all()]
    if name == "collection_accounts":
        result = await session.execute(
            select(collection_accounts.c.collection_id, collection_accounts.c.account_id)
            .join(Collection, collection_accounts.c.collection_id == Collection.id)
            .where(Collection.workspace_id == workspace_id)
        )
        return [
            {"collection_id": str(collection_id), "account_id": str(account_id)}
            for collection_id, account_id in result.all()
        ]
    if name == "collection_asset_groups":
        result = await session.execute(
            select(
                collection_asset_groups.c.collection_id, collection_asset_groups.c.asset_group_id
            )
            .join(Collection, collection_asset_groups.c.collection_id == Collection.id)
            .where(Collection.workspace_id == workspace_id)
        )
        return [
            {"collection_id": str(collection_id), "asset_group_id": str(asset_group_id)}
            for collection_id, asset_group_id in result.all()
        ]
    spec = MODEL_SPECS[name]
    model = spec.model
    assert model is not None
    dynamic_model: Any = model
    result = await session.execute(
        select(dynamic_model).where(dynamic_model.workspace_id == workspace_id)
    )
    return [_serialize_model(row) for row in result.scalars().all()]


_TABLES_WITH_LOGOS = frozenset({"invoice_settings", "invoices"})


@asynccontextmanager
async def _one_snapshot(session: AsyncSession) -> AsyncGenerator[None]:
    """Read every table inside the block from the same moment of the database.

    A backup reads one table at a time. In the default isolation (read
    committed) each read sees what was committed when it ran, so a transaction
    saved between two reads could be left out while a row that points at it (a
    reimbursement, a split, an invoice payment) is kept, and the archive would
    not restore (#2578). A repeatable read transaction sees one snapshot for
    all its reads; read only, it takes no locks and blocks no one's edits.

    The isolation can only be chosen before a transaction begins, so the
    caller's transaction is committed first, and the snapshot is closed when
    the block ends; a failure inside leaves the rollback to the caller, as any
    other failed read does. SQLite (the test database) is left as it is.
    """
    if session.get_bind().dialect.name != "postgresql":
        yield
        return
    if session.in_transaction():
        await session.commit()
    await session.connection(
        execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
    )
    yield
    await session.commit()


async def build_backup_zip(
    session: AsyncSession,
    workspace: Workspace,
    *,
    content: BackupContent = BackupContent.both,
    password: str | None = None,
) -> bytes:
    """The workspace's selected content as a restorable ZIP.

    On PostgreSQL every table is read from one snapshot, which commits the
    caller's open transaction first (see `_one_snapshot`).
    """
    _ensure_backup_coverage()
    names = entity_names_for_content(content)
    buf = io.BytesIO()
    entity_counts: dict[str, int] = {}
    warnings: list[str] = []
    storage = get_storage_provider()
    archived_logo_ids: set[str] = set()
    omitted_attachment_ids: dict[str, list[str]] = {}

    archive: Any
    if password:
        archive = pyzipper.AESZipFile(
            buf, "w", compression=_COMPRESSION, encryption=pyzipper.WZ_AES
        )
        archive.setpassword(password.encode("utf-8"))
    else:
        archive = zipfile.ZipFile(buf, "w", _COMPRESSION)

    with archive as zf:
        # Tables whose rows point at stored files wait for the snapshot to close,
        # so downloading the files does not hold it open; the rest are written
        # as they are read, so only one of them is in memory at a time.
        with_files: dict[str, list[dict[str, Any]]] = {}
        async with _one_snapshot(session):
            for name in names:
                rows = await _fetch_entity_rows(session, name, workspace.id)
                if name in ATTACHMENT_ENTITY_NAMES or name in _TABLES_WITH_LOGOS:
                    with_files[name] = rows
                    continue
                entity_counts[name] = len(rows)
                zf.writestr(f"{name}.json", json.dumps(rows, indent=2, ensure_ascii=False))

        for name, rows in with_files.items():
            if name in ATTACHMENT_ENTITY_NAMES:
                rows_with_files = []
                for row in rows:
                    try:
                        stored_data = await storage.download(row["storage_key"])
                    except Exception:
                        warnings.append(
                            f"Attachment skipped because its stored file was unavailable: {row.get('filename')}"
                        )
                        omitted_attachment_ids.setdefault(name, []).append(str(row["id"]))
                        row["storage_key"] = None
                        rows_with_files.append(row)
                        continue
                    attachment_name = sanitize_filename(row.get("filename") or "attachment")
                    prefix = (
                        "attachments"
                        if name == "transaction_attachments"
                        else "invoice_attachments"
                    )
                    backup_path = f"{prefix}/{row['id']}/{attachment_name}"
                    zf.writestr(backup_path, stored_data)
                    row["backup_path"] = backup_path
                    row["storage_key"] = None
                    rows_with_files.append(row)
                rows = rows_with_files

            if name in _TABLES_WITH_LOGOS:
                for row in rows:
                    for logo_id in _invoice_logo_ids(name, row):
                        if logo_id in archived_logo_ids:
                            continue
                        logo_data = await invoice_logo_service.read(
                            workspace.id, uuid.UUID(logo_id)
                        )
                        if logo_data is None:
                            warnings.append(
                                "Invoice logo skipped because its stored file was "
                                f"unavailable: {logo_id}"
                            )
                            continue
                        zf.writestr(f"invoice_logos/{logo_id}.png", logo_data)
                        archived_logo_ids.add(logo_id)
            entity_counts[name] = len(rows)
            zf.writestr(f"{name}.json", json.dumps(rows, indent=2, ensure_ascii=False))

        metadata = {
            "export_date": _now().isoformat(),
            "format_version": FORMAT_VERSION,
            "workspace_id": str(workspace.id),
            "workspace_name": workspace.name,
            "content": content.value,
            "entity_counts": entity_counts,
            "warnings": warnings,
            "omitted_attachment_ids": omitted_attachment_ids,
        }
        zf.writestr("metadata.json", json.dumps(metadata, indent=2, ensure_ascii=False))

    return buf.getvalue()


def _format_version_tuple(value: Any) -> tuple[int, ...]:
    """Split a backup format version into numbers, for comparing two of them.

    An archive whose version cannot be read is treated as the oldest one: it
    cannot be newer than the code reading it, so it gets the same treatment as
    a backup written before the version was recorded.
    """
    numbers: list[int] = []
    for part in str(value or "").split("."):
        try:
            numbers.append(int(part))
        except ValueError:
            return (0,)
    return tuple(numbers) or (0,)


async def _display_currency_of(
    session: AsyncSession,
    user_id: Any,
    cache: dict[str, str],
) -> str:
    """The currency a person sees their money in, cached for one restore."""
    key = str(user_id)
    if key not in cache:
        # The User import lives in the restore path; keep it local so the
        # module's import graph stays free of the auth model.
        from app.models.user import User

        user = await session.get(User, uuid.UUID(key))
        cache[key] = (
            user.primary_currency if user is not None else get_settings().default_currency
        )
    return cache[key]


def _metadata_from_zip(zf: zipfile.ZipFile) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if "metadata.json" not in zf.namelist():
        raise ValueError("metadata.json missing")
    metadata = json.loads(zf.read("metadata.json"))
    if not isinstance(metadata, dict):
        raise ValueError("metadata.json must contain a JSON object")
    metadata_warnings = metadata.get("warnings") or []
    if not isinstance(metadata_warnings, list):
        raise ValueError("metadata warnings must contain a JSON array")
    warnings.extend(str(warning) for warning in metadata_warnings)
    return metadata, warnings


def _attachment_ids_without_files(
    zf: zipfile.ZipFile,
    metadata: dict[str, Any],
    names: list[str],
) -> dict[str, set[str]]:
    raw = metadata.get("omitted_attachment_ids") or {}
    if not isinstance(raw, dict):
        raise ValueError("omitted_attachment_ids must contain a JSON object")
    archive_names = set(zf.namelist())
    missing_by_entity: dict[str, set[str]] = {}
    for name, raw_ids in raw.items():
        if name not in ATTACHMENT_ENTITY_NAMES or not isinstance(raw_ids, list):
            raise ValueError("Invalid omitted attachment metadata")
        for value in raw_ids:
            uuid.UUID(str(value))

    for name in ATTACHMENT_ENTITY_NAMES.intersection(names):
        rows = _read_json_file(zf, name)
        rows_by_id = {str(row.get("id")): row for row in rows if row.get("id") is not None}
        declared = {str(value) for value in raw.get(name, [])}
        if not declared.issubset(rows_by_id):
            raise ValueError(f"Omitted {name} metadata references an unknown row")
        missing = {
            row_id
            for row_id, row in rows_by_id.items()
            if not row.get("backup_path") or row["backup_path"] not in archive_names
        }
        if not declared.issubset(missing):
            raise ValueError(f"Omitted {name} metadata references an available file")
        if missing:
            missing_by_entity[name] = missing
    return missing_by_entity


def _metadata_from_zip_bytes(data: bytes) -> tuple[dict[str, Any], list[str]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return _metadata_from_zip(zf)
    except (RuntimeError, NotImplementedError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This backup is encrypted: enter its password to restore it.",
        ) from exc
    except (zipfile.BadZipFile, OSError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid backup file: {exc}"
        )


def _preview_from_metadata(metadata: dict[str, Any], warnings: list[str]) -> BackupPreview:
    export_date = _parse_dt(metadata.get("export_date"))
    workspace_id = None
    if metadata.get("workspace_id"):
        try:
            workspace_id = uuid.UUID(str(metadata["workspace_id"]))
        except ValueError:
            warnings.append("Backup metadata has an invalid workspace_id")
    content = metadata.get("content") or BackupContent.both.value
    try:
        backup_content = BackupContent(content)
    except ValueError:
        backup_content = BackupContent.both
        warnings.append(f"Unknown backup content '{content}', treating as both")
    entity_counts = metadata.get("entity_counts") or {}
    if not isinstance(entity_counts, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid backup file: entity_counts must contain a JSON object",
        )
    try:
        return BackupPreview(
            valid=True,
            format_version=str(metadata.get("format_version") or "unknown"),
            export_date=export_date,
            workspace_id=workspace_id,
            workspace_name=metadata.get("workspace_name"),
            content=backup_content,
            entity_counts=entity_counts,
            warnings=warnings,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid backup metadata: {exc}",
        ) from exc


def decrypt_backup_bytes(data: bytes, password: str | None) -> bytes:
    """Return a plain ZIP for an archive encrypted with the backup password.

    The export can protect an archive with AES-256 (WinZip AES). Decrypting at
    the edge keeps every reader below working on one plain format. Without a
    password the bytes pass through untouched, so an encrypted archive still
    reaches the reader and is refused there with a clear message.
    """
    if not password:
        return data
    try:
        with pyzipper.AESZipFile(io.BytesIO(data)) as encrypted:
            encrypted.setpassword(password.encode("utf-8"))
            plain = io.BytesIO()
            with zipfile.ZipFile(plain, "w", _COMPRESSION) as output:
                for info in encrypted.infolist():
                    output.writestr(info.filename, encrypted.read(info.filename))
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The password does not open this backup.",
        ) from exc
    except (zipfile.BadZipFile, pyzipper.BadZipFile, OSError, NotImplementedError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid backup file: {exc}"
        ) from exc
    return plain.getvalue()


def preview_backup_bytes(data: bytes) -> BackupPreview:
    metadata, warnings = _metadata_from_zip_bytes(data)
    return _preview_from_metadata(metadata, warnings)


def _item_from_path(path: Path) -> BackupItem | None:
    try:
        with zipfile.ZipFile(path) as zf:
            metadata, warnings = _metadata_from_zip(zf)
        preview = _preview_from_metadata(metadata, warnings)
        stat = path.stat()
    except Exception:
        return None
    return BackupItem(
        id=path.stem,
        filename=path.name,
        size_bytes=stat.st_size,
        created_at=preview.export_date or datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
        workspace_id=preview.workspace_id,
        workspace_name=preview.workspace_name,
        content=preview.content,
        entity_counts=preview.entity_counts,
    )


async def list_stored_backups(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> list[BackupItem]:
    dest = _backup_storage_dir()

    def scan() -> list[BackupItem]:
        items = []
        for path in dest.glob(f"{BACKUP_PREFIX}-*.zip"):
            item = _item_from_path(path)
            if item and item.workspace_id == workspace_id:
                items.append(item)
        return sorted(items, key=lambda item: item.created_at, reverse=True)

    return await asyncio.to_thread(scan)


async def _apply_retention(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    config: BackupConfig,
) -> None:
    items = await list_stored_backups(session, workspace_id)
    to_delete: set[str] = set()
    if config.retention_count and len(items) > config.retention_count:
        to_delete.update(item.id for item in items[config.retention_count :])
    if config.retention_days:
        cutoff = _now() - timedelta(days=config.retention_days)
        to_delete.update(item.id for item in items if item.created_at < cutoff)

    def delete_expired() -> None:
        for backup_id in to_delete:
            try:
                _backup_path(backup_id).unlink(missing_ok=True)
            except OSError:
                pass

    await asyncio.to_thread(delete_expired)


async def create_stored_backup(
    session: AsyncSession,
    workspace: Workspace,
    *,
    content: BackupContent | None = None,
    update_schedule: bool = True,
) -> BackupItem:
    config = await get_backup_config(session, workspace.id)
    selected_content = content or config.content
    data = await build_backup_zip(session, workspace, content=selected_content)
    timestamp = _now().strftime("%Y%m%dT%H%M%SZ")
    backup_id = f"{BACKUP_PREFIX}-{_slug(workspace.name)}-{timestamp}-{uuid.uuid4().hex[:8]}"
    path = _backup_path(backup_id)
    await asyncio.to_thread(path.write_bytes, data)

    if update_schedule:
        # Read again: building the archive takes a while, and the settings may have changed.
        config, setting = await _locked_config(session, workspace.id)
        config.last_run_at = _now()
        config.last_failure_at = None
        if setting is None:
            setting = AppSetting(
                key=_config_key(workspace.id),
                value=config.model_dump_json(exclude={"next_run_at", "storage_shared"}),
            )
            session.add(setting)
        else:
            setting.value = config.model_dump_json(exclude={"next_run_at", "storage_shared"})
        await session.commit()
    await _apply_retention(session, workspace.id, config)
    item = await asyncio.to_thread(_item_from_path, path)
    if item is None:
        raise HTTPException(status_code=500, detail="Backup was created but could not be read")
    return item


async def get_stored_backup_bytes(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    backup_id: str,
) -> tuple[str, bytes]:
    path = _backup_path(backup_id)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup not found")
    data = await asyncio.to_thread(path.read_bytes)
    preview = await asyncio.to_thread(preview_backup_bytes, data)
    if preview.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup not found")
    return path.name, data


async def preview_stored_backup(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    backup_id: str,
) -> BackupPreview:
    path = _backup_path(backup_id)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup not found")

    def preview_path() -> BackupPreview:
        with zipfile.ZipFile(path) as zf:
            metadata, warnings = _metadata_from_zip(zf)
        return _preview_from_metadata(metadata, warnings)

    try:
        preview = await asyncio.to_thread(preview_path)
    except (zipfile.BadZipFile, OSError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid backup file: {exc}",
        ) from exc
    if preview.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup not found")
    return preview


def _read_json_file(
    zf: zipfile.ZipFile, name: str, *, parse_float: Any = None
) -> list[dict[str, Any]]:
    filename = f"{name}.json"
    if filename not in zf.namelist():
        return []
    raw = json.loads(zf.read(filename), parse_float=parse_float)
    if not isinstance(raw, list):
        raise ValueError(f"{filename} must contain a JSON array")
    return [row for row in raw if isinstance(row, dict)]


def _archive_entity_names(zf: zipfile.ZipFile, selected_names: list[str]) -> list[str]:
    """Return only selected entities represented by files in this archive."""
    members = set(zf.namelist())
    return [name for name in selected_names if f"{name}.json" in members]


def _build_id_map(
    zf: zipfile.ZipFile,
    names: list[str],
    *,
    remap: bool,
) -> RestoreIdMaps:
    by_table: dict[str, dict[str, str]] = {}
    flat_entities: dict[str, str] = {}
    entity_tables: dict[str, str] = {}
    groupings: dict[tuple[str, str], dict[str, str]] = {}
    for name in names:
        if name in ("collection_accounts", "collection_asset_groups"):
            continue
        model: Any = MODEL_SPECS[name].model
        assert model is not None
        table_name = model.__table__.name
        table_map = by_table.setdefault(table_name, {})
        for row in _read_json_file(zf, name):
            old_id = row.get("id")
            if old_id:
                source_id = str(old_id)
                previous_table = entity_tables.get(source_id)
                if previous_table is not None and previous_table != table_name:
                    if frozenset((previous_table, table_name)) not in SHARED_ID_TABLES:
                        raise ValueError(
                            f"Entity id {source_id} is reused by {previous_table} and {table_name}"
                        )
                    # The row deliberately shares its id with the other table's
                    # row, so it keeps sharing the restored one.
                    mapped_id = table_map.setdefault(source_id, flat_entities[source_id])
                else:
                    mapped_id = table_map.setdefault(
                        source_id,
                        str(uuid.uuid4()) if remap else source_id,
                    )
                entity_tables[source_id] = table_name
                flat_entities[source_id] = mapped_id
            for field in GROUPING_FIELDS_BY_ENTITY.get(name, ()):
                grouping_id = row.get(field)
                if grouping_id:
                    source_id = str(grouping_id)
                    grouping_map = groupings.setdefault((table_name, field), {})
                    grouping_map.setdefault(
                        source_id,
                        str(uuid.uuid4()) if remap else source_id,
                    )
    return RestoreIdMaps(
        by_table=by_table,
        flat_entities=flat_entities,
        groupings=groupings,
        opaque_references={},
    )


async def _current_workspace_reference_scope(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    target_user_id: uuid.UUID,
) -> tuple[dict[str, set[str]], set[str]]:
    owned_ids: dict[str, set[str]] = {}
    for table_name, model in WORKSPACE_MODELS_BY_TABLE.items():
        dynamic_model: Any = model
        result = await session.execute(
            select(dynamic_model.id).where(dynamic_model.workspace_id == workspace_id)
        )
        owned_ids[table_name] = {str(value) for value in result.scalars()}

    member_result = await session.execute(
        select(WorkspaceMember.user_id).where(WorkspaceMember.workspace_id == workspace_id)
    )
    workspace_user_ids = {str(value) for value in member_result.scalars()}
    workspace_user_ids.add(str(target_user_id))
    return owned_ids, workspace_user_ids


def _rewrite_workspace_reference(
    model: Any,
    column: Any,
    value: Any,
    *,
    target_table: str,
    id_maps: RestoreIdMaps,
    owned_reference_ids: dict[str, set[str]],
) -> Any:
    source_id = str(value)
    table_map = id_maps.by_table.get(target_table, {})
    if source_id in table_map:
        return table_map[source_id]
    if source_id in owned_reference_ids.get(target_table, set()):
        return source_id
    if column.nullable:
        return None
    raise ValueError(
        f"{model.__table__.name}.{column.key} references a record outside the target workspace"
    )


async def _split_reference_scope(
    session: AsyncSession,
    rows: list[dict[str, Any]],
    *,
    id_maps: RestoreIdMaps,
    owned_reference_ids: dict[str, set[str]],
    target_user_id: uuid.UUID,
    target_workspace_id: uuid.UUID,
) -> dict[str, set[str]]:
    """The reference scope for split rows, with the shared groups added.

    A split may name a member of a group that lives in another workspace
    (#1305): the archive does not carry that group, but the split is the
    owner's real share. When the restore puts the transaction back in the
    workspace it came from, the split stays restorable while the restoring
    user can still split into that group, by the rule `split_service`
    applies when the split is made. Any other restore makes a copy, and the
    caller drops these splits instead (#344). Only the splits see these ids;
    every other table keeps the target workspace's own scope.
    """
    known = set(id_maps.by_table.get("group_members", {})) | owned_reference_ids.get(
        "group_members", set()
    )
    outside = {
        str(row["group_member_id"])
        for row in rows
        if row.get("group_member_id") and str(row["group_member_id"]) not in known
    }
    if not outside:
        return owned_reference_ids
    linked_group_ids = select(GroupMember.group_id).where(
        GroupMember.linked_user_id == target_user_id
    )
    result = await session.execute(
        select(GroupMember.id)
        .join(Group, GroupMember.group_id == Group.id)
        .where(
            GroupMember.id.in_([uuid.UUID(member_id) for member_id in outside]),
            _visible_predicate(target_workspace_id, target_user_id),
            or_(Group.user_id == target_user_id, Group.id.in_(linked_group_ids)),
        )
    )
    shared = {str(member_id) for member_id in result.scalars()}
    return {
        **owned_reference_ids,
        "group_members": owned_reference_ids.get("group_members", set()) | shared,
    }


def _rewrite_polymorphic_reference(
    model: Any,
    column: Any,
    row: dict[str, Any],
    value: Any,
    *,
    id_maps: RestoreIdMaps,
    owned_reference_ids: dict[str, set[str]],
) -> Any:
    target_table = POLYMORPHIC_EXPECTATION_TABLES.get(str(row.get("expectation_kind")))
    if target_table is None:
        raise ValueError(
            f"Unsupported reconciliation expectation kind: {row.get('expectation_kind')}"
        )

    source_id = str(value)
    table_map = id_maps.by_table.get(target_table, {})
    if source_id in table_map:
        return table_map[source_id]
    if source_id in owned_reference_ids.get(target_table, set()):
        return source_id

    # Reconciliation history deliberately survives deletion of its expectation.
    # A pending suggestion cannot be acted on without one, so it is expired. Every
    # row receives a stable opaque replacement instead of retaining a UUID that
    # could resolve to another workspace's row.
    if model is ReconciliationSuggestion and row.get("status") == "pending":
        # A pending match whose target is not part of the export can no longer
        # be acted on. Expire it and keep a stable opaque reference instead of
        # failing the whole restore: older backups carry these orphans because
        # the target transaction, invoice or recurring bill was deleted.
        row["status"] = "expired"
    opaque_key = (target_table, source_id)
    return id_maps.opaque_references.setdefault(opaque_key, str(uuid.uuid4()))


def _mostly_credit_categories(
    transactions: list[dict[str, Any]], lines: list[dict[str, Any]]
) -> set[str]:
    """The archive's categories that migrations 169 and 170 mark as income:
    those whose transactions are all credits, and those whose credits add up
    to more than their debits. A split row counts through its lines. The sums
    read what the totals count, in the primary currency, as migration 170."""
    seen: dict[str, set[str]] = {"credit": set(), "debit": set()}
    net: dict[str, Decimal] = {}

    def decimal(value: Any) -> Optional[Decimal]:
        return None if value is None else Decimal(str(value))

    def counted(row: dict[str, Any]) -> bool:
        return not (
            row.get("transfer_pair_id")
            or row.get("is_ignored")
            or row.get("exclude_from_pnl")
            or (row.get("source") == "settlement" and row.get("type") == "debit")
        )

    def count(category_id: Any, row: dict[str, Any], amount: Optional[Decimal]) -> None:
        category = str(category_id)
        seen.setdefault(str(row.get("type")), set()).add(category)
        if not counted(row):
            return
        sign = {"credit": 1, "debit": -1}.get(str(row.get("type")), 0)
        net[category] = net.get(category, Decimal(0)) + sign * abs(amount or Decimal(0))

    def in_primary(row: dict[str, Any], amount: Optional[Decimal]) -> Optional[Decimal]:
        """`amount`'s part of the row in the primary currency, when it has one."""
        primary, whole = decimal(row.get("amount_primary")), decimal(row.get("amount"))
        if primary is None or not whole or amount is None:
            return amount
        return amount * primary / whole

    rows = {str(row.get("id")): row for row in transactions}
    for row in transactions:
        if row.get("category_id") and not row.get("has_category_lines"):
            count(row["category_id"], row, in_primary(row, decimal(row.get("amount"))))
    for line in lines:
        row = rows.get(str(line.get("transaction_id")), {})
        count(line.get("category_id"), row, in_primary(row, decimal(line.get("amount"))))
    return (seen["credit"] - seen["debit"]) | {category for category, total in net.items() if total > 0}


async def _legacy_is_income(session: AsyncSession, category: dict[str, Any]) -> bool:
    """Whether migration 169 would have marked this category as income: the
    default salary category, or any category in the default income group.
    `_mostly_credit_categories` answers the rest of its rule."""
    # The exact names the migration matched, not the looser default matching.
    salary = {
        name
        for key, data in DEFAULT_CATEGORIES.items()
        if CATEGORY_TO_GROUP[key] == "income"
        for name in data["names"].values()
    }
    if category.get("name") in salary:
        return True
    if category.get("group_id") is None:
        return False
    group_name = await session.scalar(
        select(CategoryGroup.name).where(CategoryGroup.id == category["group_id"])
    )
    return group_name in set(DEFAULT_GROUPS["income"]["names"].values())


def _legacy_account_amount(data: dict[str, Any]) -> tuple[Optional[Decimal], Optional[str]]:
    """The account amount and its source for a row from before ADR 0027.

    Mirrors migration 124: the bank's charge when the stored payload still has
    it, else `amount_primary`, which is what the balances read back then.
    """
    raw = data.get("raw_data")
    charged = raw.get("amountInAccountCurrency") if isinstance(raw, dict) else None
    if isinstance(charged, (int, float, Decimal)) and not isinstance(charged, bool):
        return abs(Decimal(str(charged))).quantize(Decimal("0.01")), "bank"
    primary = data.get("amount_primary")
    if primary is None:
        return None, None
    if data.get("fx_rate_used") == 1:
        return primary, None
    if data.get("source") == "sync":
        return primary, "bank"
    return primary, "user"


def _normalize_restored_agorot(model: Any, data: dict[str, Any], converted_assets: set[uuid.UUID]) -> None:
    """Apply migration 164 to archived ILA holdings and their own child rows."""
    fields: tuple[str, ...]
    if model is Asset and data.get("currency") == "ILA":
        if data.get("id") is not None:
            converted_assets.add(data["id"])
        data.update(currency="ILS", legacy_agorot_imports=True, purchase_price_primary=None)
        fields = ("last_price", "purchase_price", "sell_price", "average_price", "realized_gain")
        if data.get("growth_type") == "absolute":
            fields += ("growth_rate",)
    elif model is AssetValue and data.get("asset_id") in converted_assets:
        fields = ("amount", "price", "gross_amount")
    elif model is AssetTransaction and data.get("asset_id") in converted_assets:
        if data.get("source_currency") is None:
            data.update(source_currency="ILA", source_price=data.get("price"))
        fields = ("price", "fee")
    else:
        return
    for field in fields:
        if data.get(field) is not None:
            data[field] *= Decimal("0.01")


def _prepare_model_data(
    model: Any,
    row: dict[str, Any],
    *,
    id_maps: RestoreIdMaps,
    target_workspace_id: uuid.UUID,
    target_user_id: uuid.UUID,
    remap: bool,
    owned_reference_ids: dict[str, set[str]],
    workspace_user_ids: set[str],
) -> dict[str, Any]:
    columns = {col.key: col for col in model.__table__.columns}
    table_name = model.__table__.name
    table_map = id_maps.by_table.get(table_name, {})
    data: dict[str, Any] = {}
    for key, value in row.items():
        if key == "backup_path" or key not in columns:
            continue
        column = columns[key]
        rewritten = _rewrite_json(value, id_maps.flat_entities)
        if key == "id" and value is not None:
            rewritten = table_map.get(str(value), str(value))
        elif key == "workspace_id" and "workspace_id" in columns:
            rewritten = str(target_workspace_id)
        elif key in {
            "user_id",
            "created_by",
            "uploaded_by",
            "verified_by",
            "resolved_by",
        }:
            # Existing-workspace restores retain valid member attribution. New
            # workspaces intentionally collapse authorship to their sole owner.
            if value is None:
                rewritten = None
            elif str(value) in workspace_user_ids:
                rewritten = value
            else:
                rewritten = str(target_user_id)
        elif model is AssetGroup and key == "external_id" and remap:
            # Provider wallet identities are user-scoped. A restored copy has
            # no live provider connection and must not collide with the source.
            rewritten = None
        elif value is not None and (table_name, key) in id_maps.groupings:
            rewritten = id_maps.groupings[(table_name, key)][str(value)]
        elif key == "connection_id" and "connection_id" in columns:
            rewritten = None
        elif key == "automatic" and model is FiscalIssuerSettings:
            # Real documents start being issued by themselves only when a
            # person says so in this workspace.
            rewritten = False
        elif key == "import_log_id" and model is RecurringTransaction:
            # The restored import log, which comes first in RESTORE_ORDER, or
            # the target workspace's own log when a configuration-only restore
            # leaves the logs in place, so undoing it still takes back the
            # detected records only it supports (ADR 0077); none otherwise.
            rewritten = (
                _rewrite_workspace_reference(
                    model,
                    column,
                    value,
                    target_table="import_logs",
                    id_maps=id_maps,
                    owned_reference_ids=owned_reference_ids,
                )
                if value is not None
                else None
            )
        elif key == "share_token":
            rewritten = None
        elif key == "logo_id":
            # Logo IDs are storage object identifiers, not entity primary keys.
            rewritten = value
        elif (
            key == "expectation_id"
            and model in {ReconciliationSuggestion, ReconciliationEvent}
            and value is not None
        ):
            rewritten = _rewrite_polymorphic_reference(
                model,
                column,
                row,
                value,
                id_maps=id_maps,
                owned_reference_ids=owned_reference_ids,
            )
        elif value is not None and column.foreign_keys:
            target_tables = {foreign_key.column.table.name for foreign_key in column.foreign_keys}
            if len(target_tables) != 1:
                raise ValueError(f"Ambiguous reference target for {model.__table__.name}.{key}")
            target_table = target_tables.pop()
            if target_table == "users":
                source_id = str(value)
                if source_id in workspace_user_ids:
                    rewritten = source_id
                elif column.nullable:
                    rewritten = None
                else:
                    raise ValueError(
                        f"{model.__table__.name}.{key} references a user outside the target workspace"
                    )
            elif target_table in NON_PORTABLE_REFERENCE_TABLES:
                if not column.nullable:
                    raise ValueError(f"{model.__table__.name}.{key} cannot be restored")
                rewritten = None
            elif target_table in WORKSPACE_MODELS_BY_TABLE:
                rewritten = _rewrite_workspace_reference(
                    model,
                    column,
                    value,
                    target_table=target_table,
                    id_maps=id_maps,
                    owned_reference_ids=owned_reference_ids,
                )
        elif (
            key in NULL_WHEN_UNMAPPED
            and value is not None
            and remap
            and str(value) not in id_maps.flat_entities
        ):
            rewritten = None
        data[key] = _deserialize_column(column, rewritten)

    if model is ReconciliationSuggestion and row.get("status") is not None:
        # _rewrite_polymorphic_reference expires a pending suggestion whose target
        # is missing, and that runs when the loop above reaches expectation_id.
        # The archive decides whether status was already read by then, so take it
        # from the row once more, after every column has been visited.
        data["status"] = _deserialize_column(columns["status"], row["status"])
    if model is AssetTransaction:
        # Pre-migration backups contain the same six-decimal ledger as the DB.
        data.setdefault("legacy_quantity_precision", True)
    if model is Transaction and "amount_account" not in row:
        # A backup from before ADR 0027 has no account-currency amount; it is
        # filled the way migration 124 fills it. Same-currency rows never read
        # the column, so they can carry the copy harmlessly.
        data["amount_account"], data["amount_account_source"] = _legacy_account_amount(data)
    if model is ImportLog and "ofx_utc_dates" not in row:
        # A backup from before migration 125 was written by the old OFX
        # parser, so its OFX imports are marked the way the migration marks them.
        data["ofx_utc_dates"] = str(data.get("format") or "").lower() == "ofx"
    if "workspace_id" in columns:
        data["workspace_id"] = target_workspace_id
    if "user_id" in columns:
        user_column = columns["user_id"]
        if "user_id" not in data or (data["user_id"] is None and not user_column.nullable):
            data["user_id"] = target_user_id
    if "connection_id" in columns:
        data["connection_id"] = None
    return data


async def _clear_workspace_entities(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    names: list[str],
    id_maps: RestoreIdMaps,
    attachment_ids_without_files: dict[str, set[str]],
) -> tuple[
    list[str],
    list[PreservedReference],
    dict[tuple[str, str], str],
    list[tuple[Any, list[dict[str, Any]]]],
    int,
]:
    name_set = set(names)
    archived_ids = set(id_maps.flat_entities)
    stale_storage_keys: list[str] = []
    preserved_references: list[PreservedReference] = []
    preserved_attachment_keys: dict[tuple[str, str], str] = {}
    preserved_rows: list[tuple[Any, list[dict[str, Any]]]] = []
    attachment_models: list[tuple[str, Any]] = []
    if "transaction_attachments" in name_set:
        attachment_models.append(("transaction_attachments", TransactionAttachment))
    if "invoice_attachments" in name_set:
        attachment_models.append(("invoice_attachments", InvoiceAttachment))
    for attachment_name, attachment_model in attachment_models:
        result = await session.execute(
            select(attachment_model.id, attachment_model.storage_key).where(
                attachment_model.workspace_id == workspace_id
            )
        )
        preserved_ids = attachment_ids_without_files.get(attachment_name, set())
        for attachment_id, storage_key in result.all():
            source_id = str(attachment_id)
            if source_id in preserved_ids:
                preserved_attachment_keys[(attachment_name, source_id)] = storage_key
            else:
                stale_storage_keys.append(storage_key)

    # Configuration-only restores replace referenced rows while leaving data
    # entities in place. Preserve links to rows carried by the archive, clear
    # the FKs for deletion, then restore the links after reinsertion.
    transaction_fields: set[str] = set()
    if "transactions" not in name_set:
        if "categories" in name_set:
            transaction_fields.add("category_id")
        if "payees" in name_set:
            transaction_fields.add("payee_id")
        if "recurring_transactions" in name_set:
            transaction_fields.add("recurring_transaction_id")
        if "credit_card_bills" in name_set:
            transaction_fields.add("bill_id")
    if transaction_fields:
        result = await session.execute(
            select(Transaction).where(Transaction.workspace_id == workspace_id)
        )
        for transaction in result.scalars():
            values = {
                field: value
                for field in transaction_fields
                if (value := getattr(transaction, field)) is not None and str(value) in archived_ids
            }
            if values:
                preserved_references.append(PreservedReference(Transaction, transaction.id, values))

    preserve_invoice_payee = "payees" in name_set and "invoices" not in name_set
    preserve_invoice_schedule = "invoice_schedules" in name_set and "invoices" not in name_set
    if preserve_invoice_payee or preserve_invoice_schedule:
        result = await session.execute(select(Invoice).where(Invoice.workspace_id == workspace_id))
        for invoice in result.scalars():
            values: dict[str, Any] = {}
            if (
                preserve_invoice_payee
                and invoice.payee_id is not None
                and str(invoice.payee_id) in archived_ids
            ):
                values["payee_id"] = invoice.payee_id
            if (
                preserve_invoice_schedule
                and invoice.schedule_id is not None
                and str(invoice.schedule_id) in archived_ids
            ):
                values.update(
                    schedule_id=invoice.schedule_id,
                    sequence=invoice.sequence,
                    period_start=invoice.period_start,
                    period_end=invoice.period_end,
                )
            if values:
                preserved_references.append(PreservedReference(Invoice, invoice.id, values))

    if "payees" in name_set and "invoice_schedules" not in name_set:
        result = await session.execute(
            select(InvoiceSchedule).where(InvoiceSchedule.workspace_id == workspace_id)
        )
        for schedule in result.scalars():
            if schedule.payee_id is not None and str(schedule.payee_id) in archived_ids:
                preserved_references.append(
                    PreservedReference(
                        InvoiceSchedule,
                        schedule.id,
                        {"payee_id": schedule.payee_id},
                    )
                )

    # An archive from before 1.6 brings the invoices back and says nothing of
    # their fiscal documents: those stay, each with its invoice and its files.
    if "invoices" in name_set and "fiscal_documents" not in name_set:
        result = await session.execute(
            select(FiscalDocument).where(
                FiscalDocument.workspace_id == workspace_id,
                FiscalDocument.invoice_id.is_not(None),
            )
        )
        kept = [each for each in result.scalars() if str(each.invoice_id) in archived_ids]
        preserved_references.extend(
            PreservedReference(FiscalDocument, each.id, {"invoice_id": each.invoice_id})
            for each in kept
        )
        owners = {(each.issuer, str(each.request_id)) for each in kept}
        result = await session.execute(
            select(InvoiceAttachment).where(
                InvoiceAttachment.workspace_id == workspace_id,
                InvoiceAttachment.source.is_not(None),
                InvoiceAttachment.external_id.is_not(None),
            )
        )
        files = [
            {column.key: getattr(file, column.key) for column in InvoiceAttachment.__table__.columns}
            # The archive says which file is the invoice.
            | {"is_primary": False}
            for file in result.scalars()
            if (file.source, (file.external_id or "").partition(":")[0]) in owners
            and str(file.id) not in archived_ids
        ]
        if files:
            preserved_rows.append((InvoiceAttachment, files))
            in_storage = {file["storage_key"] for file in files}
            stale_storage_keys = [key for key in stale_storage_keys if key not in in_storage]
            await session.execute(
                delete(InvoiceAttachment).where(
                    InvoiceAttachment.id.in_([file["id"] for file in files])
                )
            )
        await session.execute(
            update(FiscalDocument)
            .where(FiscalDocument.workspace_id == workspace_id)
            .values(invoice_id=None)
        )

    product_fields: set[str] = set()
    if "invoice_lines" not in name_set:
        if "products" in name_set:
            product_fields.add("product_id")
        if "product_prices" in name_set:
            product_fields.add("price_id")
    if product_fields:
        result = await session.execute(
            select(InvoiceLine).where(InvoiceLine.workspace_id == workspace_id)
        )
        for line in result.scalars():
            values = {
                field: value
                for field in product_fields
                if (value := getattr(line, field)) is not None and str(value) in archived_ids
            }
            if values:
                preserved_references.append(PreservedReference(InvoiceLine, line.id, values))

    if "asset_classes" in name_set and "assets" not in name_set:
        in_a_class = (Asset.workspace_id == workspace_id, Asset.asset_class_id.is_not(None))
        result = await session.execute(
            select(Asset.id, Asset.asset_class_id, Asset.asset_class_source).where(*in_a_class)
        )
        for asset_id, class_id, class_source in result.all():
            if str(class_id) in archived_ids:
                preserved_references.append(
                    PreservedReference(
                        Asset,
                        asset_id,
                        {"asset_class_id": class_id, "asset_class_source": class_source},
                    )
                )
        # The source goes too: left behind, it would read as someone having
        # chosen "no class" for an asset whose class is not in the archive.
        await session.execute(
            update(Asset).where(*in_a_class).values(asset_class_id=None, asset_class_source=None)
        )

    if "categories" in name_set and "transactions" not in name_set:
        await session.execute(
            update(Transaction)
            .where(Transaction.workspace_id == workspace_id)
            .values(category_id=None)
        )
    if "payees" in name_set and "transactions" not in name_set:
        await session.execute(
            update(Transaction)
            .where(Transaction.workspace_id == workspace_id)
            .values(payee_id=None)
        )
    if "payees" in name_set and "invoices" not in name_set:
        await session.execute(
            update(Invoice).where(Invoice.workspace_id == workspace_id).values(payee_id=None)
        )
    if "invoice_schedules" in name_set and "invoices" not in name_set:
        await session.execute(
            update(Invoice)
            .where(Invoice.workspace_id == workspace_id, Invoice.schedule_id.is_not(None))
            .values(schedule_id=None, sequence=None, period_start=None, period_end=None)
        )
    if "payees" in name_set and "invoice_schedules" not in name_set:
        await session.execute(
            update(InvoiceSchedule)
            .where(InvoiceSchedule.workspace_id == workspace_id)
            .values(payee_id=None)
        )
    if "recurring_transactions" in name_set and "transactions" not in name_set:
        await session.execute(
            update(Transaction)
            .where(Transaction.workspace_id == workspace_id)
            .values(recurring_transaction_id=None)
        )
    if "credit_card_bills" in name_set and "transactions" not in name_set:
        await session.execute(
            update(Transaction).where(Transaction.workspace_id == workspace_id).values(bill_id=None)
        )

    # Category lines must point at a category, so a configuration-only restore
    # that replaces categories but keeps the split transactions (or recurring
    # bills) lifts their lines out first and puts them back afterwards. A line
    # whose category is not in the archive would be left dangling: refuse the
    # restore instead, which rolls everything back.
    if "categories" in name_set:
        line_owners = (
            (TransactionCategoryLine, "transactions"),
            (RecurringTransactionCategoryLine, "recurring_transactions"),
        )
        for line_model, owner_name in line_owners:
            if owner_name in name_set:
                continue
            result = await session.execute(
                select(line_model).where(line_model.workspace_id == workspace_id)
            )
            rows = []
            for line in result.scalars():
                if str(line.category_id) not in archived_ids:
                    raise ValueError(
                        "A split uses a category that is not in this backup; "
                        "restore data and configuration together instead"
                    )
                rows.append(
                    {column.key: getattr(line, column.key) for column in line_model.__table__.columns}
                )
            if rows:
                preserved_rows.append((line_model, rows))
                await session.execute(
                    delete(line_model).where(line_model.workspace_id == workspace_id)
                )

    collection_ids = select(Collection.id).where(Collection.workspace_id == workspace_id)
    if "collection_accounts" in name_set or "collections" in name_set:
        await session.execute(
            delete(collection_accounts).where(
                collection_accounts.c.collection_id.in_(collection_ids)
            )
        )
    if "collection_asset_groups" in name_set or "collections" in name_set:
        await session.execute(
            delete(collection_asset_groups).where(
                collection_asset_groups.c.collection_id.in_(collection_ids)
            )
        )

    # A Pocket's ledger belongs to its account: a restore that replaces the
    # accounts replaces every Pocket with them, even from an archive made
    # before Pockets existed or one that omits goals.json. Unselected
    # non-Pocket goals remain intact. One that keeps the accounts keeps the Pockets.
    pockets_follow_accounts = "accounts" in name_set
    deleted_pockets = 0
    if pockets_follow_accounts:
        deleted_pockets = (
            await session.scalar(
                select(func.count())
                .select_from(Goal)
                .where(
                    Goal.workspace_id == workspace_id,
                    Goal.tracking_type == "pocket",
                )
            )
            or 0
        )
        await session.execute(
            delete(GoalAllocation).where(GoalAllocation.workspace_id == workspace_id)
        )
        await session.execute(
            delete(Goal).where(
                Goal.workspace_id == workspace_id,
                Goal.tracking_type == "pocket",
            )
        )

    delete_order = [
        "goal_allocations",
        "fiscal_documents",
        "fiscal_number_series",
        "fiscal_issuer_settings",
        "reconciliation_events",
        "reconciliation_suggestions",
        "invoice_attachments",
        "invoice_allocations",
        "invoice_deductions",
        "invoice_installments",
        "invoice_lines",
        "transaction_attachments",
        "group_settlements",
        "transaction_splits",
        "asset_incomes",
        "reimbursement_allocations",
        "mortgage_payment_allocations",
        "transaction_category_lines",
        "transactions",
        "invoices",
        "invoice_schedule_terms",
        "invoice_schedules",
        "product_prices",
        "products",
        "credit_card_bills",
        "import_logs",
        "asset_split_suggestions",
        "asset_transactions",
        "asset_values",
        "custom_benchmark_components",
        "custom_benchmarks",
        "goals",
        "assets",
        "asset_classes",
        "collections",
        "budgets",
        "recurring_transaction_category_lines",
        "recurring_transactions",
        "reconciliation_rules",
        "rules",
        "payee_tax_ids",
        "payee_mappings",
        "payees",
        "categories",
        "category_groups",
        "account_reserved_balances",
        "account_cards",
        "accounts",
        "group_members",
        "groups",
        "asset_groups",
        "invoice_settings",
        "workspace_tax_ids",
    ]
    for name in delete_order:
        if name not in name_set:
            continue
        if name == "asset_values":
            asset_ids = select(Asset.id).where(Asset.workspace_id == workspace_id)
            await session.execute(delete(AssetValue).where(AssetValue.asset_id.in_(asset_ids)))
            continue
        if name == "goals" and not pockets_follow_accounts:
            await session.execute(
                delete(Goal).where(
                    Goal.workspace_id == workspace_id, Goal.tracking_type != "pocket"
                )
            )
            continue
        model = MODEL_SPECS[name].model
        assert model is not None
        dynamic_model: Any = model
        await session.execute(
            delete(dynamic_model).where(dynamic_model.workspace_id == workspace_id)
        )
    return (
        list(dict.fromkeys(stale_storage_keys)),
        preserved_references,
        preserved_attachment_keys,
        preserved_rows,
        deleted_pockets,
    )


def _validate_goal_allocation_row(row: dict[str, Any]) -> None:
    """Validate raw GoalAllocation fields before DB flush can round or constraint-fail."""
    if row.get("goal_id") is None:
        raise ValueError("Pocket not found")
    raw_source = row.get("source")
    if raw_source not in ("opening", "adjustment", "transaction"):
        raise ValueError("Unsupported pocket allocation source")
    raw_tx_id = row.get("transaction_id")
    if raw_source in ("opening", "adjustment") and raw_tx_id is not None:
        raise ValueError("Only transaction pocket allocations can reference a transaction")
    if raw_source == "transaction" and raw_tx_id is None:
        raise ValueError(
            f"Backup pocket assignment {row.get('id')} has no restorable transaction"
        )
    raw_amount = row.get("amount")
    if raw_amount is None or isinstance(raw_amount, bool):
        raise ValueError("amount cannot be null")
    try:
        dec_amount = Decimal(str(raw_amount))
    except DecimalException as exc:
        raise ValueError("Invalid pocket allocation amount") from exc
    if not dec_amount.is_finite():
        raise ValueError("Invalid pocket allocation amount")
    if dec_amount == 0:
        raise ValueError("amount must not be zero")
    if dec_amount.copy_abs() > Decimal("9999999999999.99"):
        raise ValueError("amount must be at most 9999999999999.99")
    try:
        quantized = dec_amount.quantize(Decimal("0.01"))
    except DecimalException as exc:
        raise ValueError("Invalid pocket allocation amount") from exc
    if dec_amount != quantized:
        raise ValueError("Pocket allocations can have at most two decimal places")
    if raw_source == "opening" and dec_amount < 0:
        raise ValueError("Adjustment would make the pocket balance negative")


async def _validate_restored_pocket_ledger(
    session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    """Enforce the same Pocket and allocation invariants as live writes."""
    pocket_goals = list(
        (
            await session.scalars(
                select(Goal).where(
                    Goal.workspace_id == workspace_id,
                    Goal.tracking_type == "pocket",
                )
            )
        ).all()
    )
    allocations = list(
        (
            await session.scalars(
                select(GoalAllocation).where(GoalAllocation.workspace_id == workspace_id)
            )
        ).all()
    )
    if not pocket_goals and not allocations:
        return

    # Use workspace-scoped subqueries instead of large IN (...) bind lists so
    # large workspaces never hit asyncpg's 32,767-parameter limit.
    alloc_goal_ids_subq = select(GoalAllocation.goal_id).where(
        GoalAllocation.workspace_id == workspace_id
    )
    alloc_tx_ids_subq = select(GoalAllocation.transaction_id).where(
        GoalAllocation.workspace_id == workspace_id,
        GoalAllocation.transaction_id.is_not(None),
    )

    goals_by_id = {
        goal.id: goal
        for goal in (
            await session.scalars(
                select(Goal).where(
                    Goal.workspace_id == workspace_id,
                    or_(Goal.tracking_type == "pocket", Goal.id.in_(alloc_goal_ids_subq)),
                )
            )
        ).all()
    }

    has_tx_allocs = any(alloc.transaction_id is not None for alloc in allocations)
    txs_by_id = (
        {
            tx.id: tx
            for tx in (
                await session.scalars(
                    select(Transaction).where(
                        Transaction.workspace_id == workspace_id,
                        Transaction.id.in_(alloc_tx_ids_subq),
                    )
                )
            ).all()
        }
        if has_tx_allocs
        else {}
    )

    pocket_account_ids_subq = select(Goal.account_id).where(
        Goal.workspace_id == workspace_id,
        Goal.tracking_type == "pocket",
        Goal.account_id.is_not(None),
    )
    tx_account_ids_subq = select(Transaction.account_id).where(
        Transaction.workspace_id == workspace_id,
        Transaction.id.in_(alloc_tx_ids_subq),
    )
    account_filter = (
        or_(Account.id.in_(pocket_account_ids_subq), Account.id.in_(tx_account_ids_subq))
        if has_tx_allocs
        else Account.id.in_(pocket_account_ids_subq)
    )
    accounts_by_id = {
        acc.id: acc
        for acc in (
            await session.scalars(
                select(Account).where(Account.workspace_id == workspace_id, account_filter)
            )
        ).all()
    }

    for goal in pocket_goals:
        if goal.account_id is None or goal.account_id not in accounts_by_id:
            raise ValueError("A pocket requires a linked account")
        account = accounts_by_id[goal.account_id]
        if account.type == "credit_card":
            raise ValueError("Pockets are not supported on credit card accounts")
        if goal.currency != account.currency:
            raise ValueError("A pocket always uses its account currency")
        if Decimal(str(goal.target_amount)) <= 0:
            raise ValueError("Target amount must be greater than zero for pocket goals")

    pocket_totals: dict[uuid.UUID, Decimal] = {}
    tx_allocs: dict[uuid.UUID, list[GoalAllocation]] = {}
    seen_tx_goal: set[tuple[uuid.UUID, uuid.UUID]] = set()
    seen_opening_goals: set[uuid.UUID] = set()
    for alloc in allocations:
        goal = goals_by_id.get(alloc.goal_id)
        if goal is None or goal.tracking_type != "pocket":
            raise ValueError("Only pocket goals can be adjusted")
        amount = Decimal(str(alloc.amount))
        if amount == 0:
            raise ValueError("amount must not be zero")
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("Pocket allocations can have at most two decimal places")
        if alloc.source == "opening":
            if alloc.transaction_id is not None:
                raise ValueError("Only transaction pocket allocations can reference a transaction")
            if amount < 0:
                raise ValueError("Adjustment would make the pocket balance negative")
            if alloc.goal_id in seen_opening_goals:
                raise ValueError("A pocket can have at most one opening allocation")
            seen_opening_goals.add(alloc.goal_id)
        elif alloc.source == "adjustment":
            if alloc.transaction_id is not None:
                raise ValueError("Only transaction pocket allocations can reference a transaction")
        elif alloc.source == "transaction":
            if alloc.transaction_id is None:
                raise ValueError("Transaction not found")
            pair = (alloc.goal_id, alloc.transaction_id)
            if pair in seen_tx_goal:
                raise ValueError("A transaction can assign each pocket only once")
            seen_tx_goal.add(pair)
            tx_allocs.setdefault(alloc.transaction_id, []).append(alloc)
        else:
            raise ValueError("Unsupported pocket allocation source")
        pocket_totals[alloc.goal_id] = pocket_totals.get(alloc.goal_id, Decimal("0")) + amount

    for total in pocket_totals.values():
        if total < 0:
            raise ValueError("Adjustment would make the pocket balance negative")

    if not tx_allocs:
        return

    ignored_cat_subq = select(Category.id).where(
        Category.workspace_id == workspace_id,
        Category.is_ignored.is_(True),
    )
    ignored_category_ids = set((await session.scalars(ignored_cat_subq)).all())
    split_ignored_tx_ids: set[uuid.UUID] = set()
    if ignored_category_ids:
        split_ignored_tx_ids = set(
            (
                await session.scalars(
                    select(TransactionCategoryLine.transaction_id).where(
                        TransactionCategoryLine.workspace_id == workspace_id,
                        TransactionCategoryLine.transaction_id.in_(alloc_tx_ids_subq),
                        TransactionCategoryLine.category_id.in_(ignored_cat_subq),
                    )
                )
            ).all()
        )

    for tx_id, rows in tx_allocs.items():
        tx = txs_by_id.get(tx_id)
        if tx is None:
            raise ValueError("Transaction not found")
        if (
            (tx.category_id is not None and tx.category_id in ignored_category_ids)
            or tx_id in split_ignored_tx_ids
        ):
            raise ValueError("Remove pocket assignments before ignoring this category")
        if tx.status != "posted":
            raise ValueError("Only posted transactions can be assigned to pockets")
        if tx.source == MORTGAGE_PRINCIPAL_SOURCE:
            raise ValueError("Mortgage principal entries cannot be assigned to pockets")
        tx_amount = Decimal(str(tx.amount))
        if tx_amount <= 0:
            raise ValueError("Pocket assignments require a positive transaction amount")
        if tx.is_ignored:
            raise ValueError("Ignored transactions cannot be assigned to pockets")
        if tx.type not in ("debit", "credit"):
            raise ValueError("Transaction type must be debit or credit")
        assigned_total = sum((abs(Decimal(str(row.amount))) for row in rows), Decimal("0"))
        if assigned_total > abs(tx_amount):
            raise ValueError("Pocket assignments exceed the transaction amount")
        account = accounts_by_id.get(tx.account_id)
        if account is None:
            raise ValueError("Pocket and transaction must use the same account")
        for row in rows:
            goal = goals_by_id[row.goal_id]
            if goal.account_id != tx.account_id:
                raise ValueError("Pocket and transaction must use the same account")
            if goal.currency != tx.currency or goal.currency != account.currency:
                raise ValueError("Pocket and transaction must use the same currency")
            if (Decimal(str(row.amount)) > 0) != (tx.type == "credit"):
                raise ValueError("Pocket assignments no longer match the transaction type")


async def _restore_preserved_rows(
    session: AsyncSession,
    preserved_rows: list[tuple[Any, list[dict[str, Any]]]],
) -> None:
    await session.flush()
    for model, rows in preserved_rows:
        await session.execute(insert(model), rows)


async def _restore_preserved_references(
    session: AsyncSession,
    references: list[PreservedReference],
) -> None:
    grouped: dict[type, list[dict[str, Any]]] = {}
    for reference in references:
        grouped.setdefault(reference.model, []).append({"id": reference.row_id, **reference.values})
    for model, rows in grouped.items():
        await session.execute(update(model), rows)


async def _insert_associations(
    session: AsyncSession,
    table_name: str,
    rows: list[dict[str, Any]],
    id_maps: RestoreIdMaps,
    owned_reference_ids: dict[str, set[str]],
) -> int:
    table = collection_accounts if table_name == "collection_accounts" else collection_asset_groups
    target_tables = {
        "collection_id": "collections",
        "account_id": "accounts",
        "asset_group_id": "asset_groups",
    }
    prepared = []
    for row in rows:
        mapped: dict[str, str] = {}
        for key, value in row.items():
            if value is None:
                continue
            source_id = str(value)
            target_table = target_tables.get(key)
            if target_table is None:
                continue
            table_map = id_maps.by_table.get(target_table, {})
            if source_id in table_map:
                mapped[key] = table_map[source_id]
            elif source_id in owned_reference_ids.get(target_table, set()):
                mapped[key] = source_id
            else:
                raise ValueError(
                    f"{table_name}.{key} references a record outside the target workspace"
                )
        if set(mapped) == set(row):
            prepared.append({key: uuid.UUID(value) for key, value in mapped.items()})
    if prepared:
        await session.execute(insert(table), prepared)
    return len(prepared)


async def _undo_restore_storage_changes(
    storage: Any,
    changes: list[tuple[str, bytes | None, str]],
) -> None:
    """Restore overwritten files and remove new files after a DB rollback."""
    for key, previous_data, content_type in reversed(changes):
        try:
            if previous_data is None:
                await storage.delete(key)
            else:
                await storage.upload(key, previous_data, content_type)
        except Exception:
            # Preserve the original restore failure. Storage cleanup is best-effort
            # because there is no transaction spanning SQL and the file provider.
            logger.exception("Could not roll back restored storage object %s", key)


def _deduplicate_collapsed_user_scope(
    model: Any,
    data: dict[str, Any],
    seen: dict[str, set[tuple[Any, ...]]],
) -> bool:
    """Keep a single-owner new workspace valid without inviting source users."""
    if model is Group:
        label_field = "name"
        key_fields = ("name",)
        max_length = 100
    elif model is RecurringTransaction:
        label_field = "description"
        key_fields = ("description", "frequency", "start_date")
        max_length = 500
    else:
        return False

    table_name = model.__table__.name
    table_keys = seen.setdefault(table_name, set())
    original_label = str(data[label_field])

    def unique_key() -> tuple[Any, ...]:
        return tuple(data[field] for field in key_fields)

    key = unique_key()
    if key not in table_keys:
        table_keys.add(key)
        return False

    index = 2
    while key in table_keys:
        suffix = f" (restored {index})"
        data[label_field] = original_label[: max_length - len(suffix)] + suffix
        key = unique_key()
        index += 1
    table_keys.add(key)
    return True


async def restore_backup_bytes(
    session: AsyncSession,
    *,
    data: bytes,
    target_user_id: uuid.UUID,
    current_workspace: Workspace,
    content: BackupContent,
    mode: BackupRestoreMode,
    confirmation: str | None = None,
) -> BackupRestoreResult:
    if mode == BackupRestoreMode.current_workspace and confirmation != "RESTORE":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Type RESTORE to confirm destructive restore",
        )

    preview = preview_backup_bytes(data)
    selected_names = entity_names_for_content(content)
    warnings = list(preview.warnings)
    restored_counts: dict[str, int] = {}

    # Workspace creation needs the User object; import here to avoid pulling the
    # auth model into module import paths that only need backup metadata helpers.
    from app.models.user import User

    storage = get_storage_provider()
    storage_changes: list[tuple[str, bytes | None, str]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            metadata, _ = _metadata_from_zip(zf)
            if _format_version_tuple(metadata.get("format_version")) > _format_version_tuple(
                FORMAT_VERSION
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"This backup was made by a newer Securo (format "
                        f"{metadata.get('format_version')}); update Securo to restore it."
                    ),
                )
            legacy_budget_currency = _format_version_tuple(
                metadata.get("format_version")
            ) < _format_version_tuple(BUDGET_CURRENCY_FORMAT_VERSION)
            names = _archive_entity_names(zf, selected_names)
            missing_names = [name for name in selected_names if name not in names]
            if missing_names:
                warnings.append(
                    "Skipped entities that are not present in this backup: "
                    + ", ".join(missing_names)
                )
            # Pocket allocations travel strictly with their accounts: a partial
            # archive without accounts.json must neither clear live allocations
            # nor insert orphaned ledger entries.
            if "goal_allocations" in names and "accounts" not in names:
                skipped_allocs = _read_json_file(
                    zf, "goal_allocations", parse_float=Decimal
                )
                names = [name for name in names if name != "goal_allocations"]
                if skipped_allocs:
                    warnings.append(
                        f"Skipped {len(skipped_allocs)} pocket allocation(s): pocket "
                        "allocations are restored only together with their accounts."
                    )
            remap = mode == BackupRestoreMode.new_workspace
            current_income_flags: dict[str, bool] = {}
            # Parse every selected entity file before a current-workspace restore
            # starts deleting rows. This also validates that each payload is a list.
            id_map = _build_id_map(zf, names, remap=remap)
            attachment_ids_without_files = _attachment_ids_without_files(zf, metadata, names)
            stale_storage_keys: list[str] = []
            preserved_references: list[PreservedReference] = []
            preserved_attachment_keys: dict[tuple[str, str], str] = {}
            preserved_rows: list[tuple[Any, list[dict[str, Any]]]] = []
            if mode == BackupRestoreMode.new_workspace:
                user = await session.get(User, target_user_id)
                if user is None:
                    raise HTTPException(status_code=404, detail="User not found")
                workspace_name = preview.workspace_name or current_workspace.name
                target_workspace = await workspace_service.create_workspace(
                    session,
                    name=f"{workspace_name} (restored)",
                    creator=user,
                    kind=current_workspace.kind,
                    default_currency=current_workspace.default_currency,
                    locale=current_workspace.locale,
                    icon=current_workspace.icon,
                    color=current_workspace.color,
                    self_membership=True,
                    seed_defaults=False,
                )
                owned_reference_ids: dict[str, set[str]] = {}
                workspace_user_ids = {str(target_user_id)}
            else:
                target_workspace = current_workspace
                # A backup from before migration 169 with no transactions in it
                # says nothing of the credits the workspace keeps: the flag its
                # categories have now does.
                if "transactions.json" not in zf.namelist():
                    current_income_flags = {
                        str(category_id): is_income
                        for category_id, is_income in await session.execute(
                            select(Category.id, Category.is_income).where(
                                Category.workspace_id == target_workspace.id
                            )
                        )
                    }
                owned_reference_ids, workspace_user_ids = await _current_workspace_reference_scope(
                    session,
                    target_workspace.id,
                    target_user_id,
                )
                (
                    stale_storage_keys,
                    preserved_references,
                    preserved_attachment_keys,
                    preserved_rows,
                    deleted_pockets,
                ) = await _clear_workspace_entities(
                    session,
                    target_workspace.id,
                    names,
                    id_map,
                    attachment_ids_without_files,
                )
                if deleted_pockets > 0 and (
                    "goals" not in names or "goal_allocations" not in names
                ):
                    warnings.append(
                        f"Deleted {deleted_pockets} existing pocket(s) because this "
                        "backup replaced accounts without pocket history."
                    )

            uploaded_logo_ids: set[str] = set()
            converted_agorot_assets: set[uuid.UUID] = set()
            currency_cache: dict[str, str] = {}
            collapsed_scope_keys: dict[str, set[tuple[Any, ...]]] = {}
            renamed_user_scoped_entities: set[str] = set()
            for name in RESTORE_ORDER:
                if name not in names:
                    continue
                # Write each entity before the next one. Some foreign keys (an account's
                # secured asset, for one) have no ORM relationship, so a single flush is
                # free to insert the referencing rows first and Postgres rejects them.
                await session.flush()
                rows = _read_json_file(
                    zf, name, parse_float=Decimal if name == "goal_allocations" else None
                )
                if not rows:
                    restored_counts[name] = 0
                    continue
                if name in ("collection_accounts", "collection_asset_groups"):
                    restored_counts[name] = await _insert_associations(
                        session,
                        name,
                        rows,
                        id_map,
                        owned_reference_ids,
                    )
                    continue
                model = MODEL_SPECS[name].model
                assert model is not None

                if name in {"invoice_settings", "invoices"}:
                    for row in rows:
                        for logo_id in _invoice_logo_ids(name, row):
                            if logo_id in uploaded_logo_ids:
                                continue
                            backup_path = f"invoice_logos/{logo_id}.png"
                            if backup_path not in zf.namelist():
                                if mode == BackupRestoreMode.current_workspace:
                                    existing_key = invoice_logo_service.storage_key(
                                        target_workspace.id, uuid.UUID(logo_id)
                                    )
                                    try:
                                        await storage.download(existing_key)
                                    except FileNotFoundError:
                                        pass
                                    else:
                                        uploaded_logo_ids.add(logo_id)
                                        continue
                                warnings.append(
                                    "Invoice logo skipped because backup data is "
                                    f"missing: {logo_id}"
                                )
                                _clear_invoice_logo_reference(name, row)
                                continue
                            logo_key = invoice_logo_service.storage_key(
                                target_workspace.id, uuid.UUID(logo_id)
                            )
                            previous_logo = None
                            if mode == BackupRestoreMode.current_workspace:
                                try:
                                    previous_logo = await storage.download(logo_key)
                                except FileNotFoundError:
                                    pass
                            storage_changes.append((logo_key, previous_logo, "image/png"))
                            await storage.upload(logo_key, zf.read(backup_path), "image/png")
                            uploaded_logo_ids.add(logo_id)

                if name in ATTACHMENT_ENTITY_NAMES:
                    count = 0
                    for row in rows:
                        backup_path = row.get("backup_path")
                        if not backup_path or backup_path not in zf.namelist():
                            source_id = str(row.get("id"))
                            preserved_key = preserved_attachment_keys.get((name, source_id))
                            if preserved_key is not None:
                                prepared = _prepare_model_data(
                                    model,
                                    row,
                                    id_maps=id_map,
                                    target_workspace_id=target_workspace.id,
                                    target_user_id=target_user_id,
                                    remap=remap,
                                    owned_reference_ids=owned_reference_ids,
                                    workspace_user_ids=workspace_user_ids,
                                )
                                prepared["storage_key"] = preserved_key
                                session.add(model(**prepared))
                                count += 1
                                warnings.append(
                                    "Attachment metadata preserved although its stored file was "
                                    f"unavailable: {row.get('filename')}"
                                )
                                continue
                            warnings.append(
                                "Attachment skipped because backup data is missing: "
                                f"{row.get('filename')}"
                            )
                            continue
                        attachment_data = zf.read(backup_path)
                        prepared = _prepare_model_data(
                            model,
                            row,
                            id_maps=id_map,
                            target_workspace_id=target_workspace.id,
                            target_user_id=target_user_id,
                            remap=remap,
                            owned_reference_ids=owned_reference_ids,
                            workspace_user_ids=workspace_user_ids,
                        )
                        filename = sanitize_filename(prepared.get("filename") or "attachment")
                        if name == "transaction_attachments":
                            parent_id = prepared["transaction_id"]
                            storage_key = (
                                f"{target_workspace.id}/{parent_id}/{uuid.uuid4().hex}_{filename}"
                            )
                        else:
                            parent_id = prepared["invoice_id"]
                            storage_key = (
                                f"{target_workspace.id}/invoices/{parent_id}/"
                                f"{uuid.uuid4().hex}_{filename}"
                            )
                        content_type = prepared.get("content_type") or "application/octet-stream"
                        storage_changes.append((storage_key, None, content_type))
                        stored = await storage.upload(
                            storage_key,
                            attachment_data,
                            content_type,
                        )
                        prepared["filename"] = filename
                        prepared["storage_key"] = stored.storage_key
                        prepared["content_type"] = stored.content_type
                        prepared["size"] = stored.size
                        session.add(model(**prepared))
                        count += 1
                    restored_counts[name] = count
                    continue

                if name == "invoices":
                    corrections: list[tuple[Invoice, uuid.UUID]] = []
                    for row in rows:
                        prepared = _prepare_model_data(
                            model,
                            row,
                            id_maps=id_map,
                            target_workspace_id=target_workspace.id,
                            target_user_id=target_user_id,
                            remap=remap,
                            owned_reference_ids=owned_reference_ids,
                            workspace_user_ids=workspace_user_ids,
                        )
                        corrects_id = prepared.pop("corrects_id", None)
                        invoice = Invoice(**prepared)
                        session.add(invoice)
                        if corrects_id is not None:
                            corrections.append((invoice, corrects_id))
                    await session.flush()
                    for invoice, corrects_id in corrections:
                        invoice.corrects_id = corrects_id
                    await session.flush()
                    restored_counts[name] = len(rows)
                    continue

                count = 0
                reference_scope = owned_reference_ids
                # A split into a group of another workspace is a share in that
                # group's balance, and every linked member reads it in their
                # reports. Only a restore that puts the transaction back where
                # it came from, under its own id, may bring it back: anywhere
                # else the transaction is a copy, and its split would add the
                # same expense to the group a second time (#344).
                returns_to_source = not remap and preview.workspace_id == target_workspace.id
                if name == "transaction_splits" and returns_to_source:
                    reference_scope = await _split_reference_scope(
                        session,
                        rows,
                        id_maps=id_map,
                        owned_reference_ids=owned_reference_ids,
                        target_user_id=target_user_id,
                        target_workspace_id=target_workspace.id,
                    )
                if name == "transaction_splits":
                    resolvable = set(id_map.by_table.get("group_members", {})) | reference_scope.get(
                        "group_members", set()
                    )
                    # A transaction's shares add up to its amount, so they are
                    # kept or dropped together: keeping the 40.00 of a 40/60
                    # split would leave a distribution split_service refuses.
                    broken = {
                        str(row.get("transaction_id"))
                        for row in rows
                        if str(row.get("group_member_id")) not in resolvable
                    }
                    if broken and returns_to_source:
                        warnings.append(
                            f"Skipped the splits of {len(broken)} transaction(s) with members "
                            "of a group that is no longer available to you; those "
                            "transactions are restored without them."
                        )
                    elif broken:
                        warnings.append(
                            f"Skipped the splits of {len(broken)} transaction(s) into a group "
                            "of another workspace: the restored copy would count them in "
                            "that group a second time. The original transactions keep "
                            "them, and the copies are restored without them."
                        )
                    rows = [row for row in rows if str(row.get("transaction_id")) not in broken]
                if name == "goals" and "accounts" not in names:
                    pocket_rows = [row for row in rows if row.get("tracking_type") == "pocket"]
                    if pocket_rows:
                        warnings.append(
                            f"Skipped {len(pocket_rows)} pocket(s): a pocket is restored "
                            "only together with its account."
                        )
                        rows = [row for row in rows if row.get("tracking_type") != "pocket"]
                mostly_credits: set[str] = set()
                if model is Category and any("is_income" not in row for row in rows):
                    # Read even when this restore leaves them out: they still say
                    # what the category's credits are.
                    mostly_credits = _mostly_credit_categories(*(
                        _read_json_file(zf, entity)
                        for entity in ("transactions", "transaction_category_lines")
                    ))
                seen_tx_goal: set[tuple[uuid.UUID, uuid.UUID]] = set()
                for row in rows:
                    if model is GoalAllocation:
                        _validate_goal_allocation_row(row)
                    prepared = _prepare_model_data(
                        model,
                        row,
                        id_maps=id_map,
                        target_workspace_id=target_workspace.id,
                        target_user_id=target_user_id,
                        remap=remap,
                        owned_reference_ids=reference_scope,
                        workspace_user_ids=workspace_user_ids,
                    )
                    if model in (Asset, AssetValue, AssetTransaction):
                        _normalize_restored_agorot(model, prepared, converted_agorot_assets)
                    if model is Budget and legacy_budget_currency:
                        # An older archive carries the stale column default
                        # whatever its owner used, and the limit was read as a
                        # bare number in the viewer's currency. Give the row
                        # its owner's display currency, the same rule migration
                        # 125 applied, instead of restoring a limit labeled in
                        # a currency nobody typed it in.
                        prepared["currency"] = await _display_currency_of(
                            session,
                            prepared.get("user_id"),
                            currency_cache,
                        )
                    if model is Goal and prepared.get("tracking_type") == "pocket":
                        if prepared.get("account_id") is None:
                            raise ValueError(
                                f"Backup pocket {row.get('id')} has no restorable account"
                            )
                    if model is GoalAllocation:
                        if prepared.get("goal_id") is None:
                            raise ValueError("Pocket not found")
                        if prepared.get("source") == "transaction":
                            if prepared.get("transaction_id") is None:
                                raise ValueError(
                                    f"Backup pocket assignment {row.get('id')} has no "
                                    "restorable transaction"
                                )
                            pair = (prepared["goal_id"], prepared["transaction_id"])
                            if pair in seen_tx_goal:
                                raise ValueError(
                                    "A transaction can assign each pocket only once"
                                )
                            seen_tx_goal.add(pair)
                    if model is Category and "is_income" not in row:
                        # A backup from before migration 169: marked the way
                        # the migration marks the categories it finds.
                        source_id = str(row.get("id"))
                        prepared["is_income"] = (
                            current_income_flags[source_id]
                            if source_id in current_income_flags
                            else source_id in mostly_credits
                            or await _legacy_is_income(session, prepared)
                        )
                    if model is Rule:
                        await rule_service.validate_rule_definition(
                            session,
                            target_workspace.id,
                            prepared.get("conditions") or [],
                            prepared.get("actions") or [],
                        )
                    if remap and _deduplicate_collapsed_user_scope(
                        model, prepared, collapsed_scope_keys
                    ):
                        if name not in renamed_user_scoped_entities:
                            warnings.append(
                                f"Renamed duplicate {name.replace('_', ' ')} because the restored "
                                "workspace has a single owner."
                            )
                            renamed_user_scoped_entities.add(name)
                    session.add(model(**prepared))
                    count += 1
                restored_counts[name] = count

            await _restore_preserved_references(session, preserved_references)
            await _restore_preserved_rows(session, preserved_rows)
            if (
                "accounts" in names
                or "goals" in names
                or "goal_allocations" in names
                or "transactions" in names
                or "categories" in names
                or "transaction_category_lines" in names
                or "recurring_transaction_category_lines" in names
            ):
                # Revalidate Pocket ledger invariants and split-category
                # eligibility before committing restored or rebound rows.
                await session.flush()
                await _validate_restored_pocket_ledger(session, target_workspace.id)
                if (
                    "categories" in names
                    or "transaction_category_lines" in names
                    or "recurring_transaction_category_lines" in names
                ):
                    restricted_category_ids = select(Category.id).where(
                        Category.workspace_id == target_workspace.id,
                        or_(Category.is_ignored.is_(True), Category.is_hidden.is_(True)),
                    )
                    for line_model in (
                        TransactionCategoryLine,
                        RecurringTransactionCategoryLine,
                    ):
                        split_restricted = await session.scalar(
                            select(line_model.id)
                            .where(
                                line_model.workspace_id == target_workspace.id,
                                line_model.category_id.in_(restricted_category_ids),
                            )
                            .limit(1)
                        )
                        if split_restricted is not None:
                            raise ValueError(
                                "This category is used in transactions split across "
                                "categories. Change those splits first."
                            )
            await session.refresh(target_workspace)
            response = BackupRestoreResult(
                workspace_id=target_workspace.id,
                workspace_name=target_workspace.name,
                mode=mode,
                content=content,
                restored_counts=restored_counts,
                warnings=warnings,
            )
            await session.commit()
            storage_changes.clear()
            for key in stale_storage_keys:
                try:
                    await storage.delete(key)
                except Exception:
                    response.warnings.append(
                        f"Old attachment file could not be deleted after restore: {key}"
                    )
            return response
    except HTTPException:
        try:
            await session.rollback()
        finally:
            await _undo_restore_storage_changes(storage, storage_changes)
        raise
    except Exception as exc:
        try:
            await session.rollback()
        finally:
            await _undo_restore_storage_changes(storage, storage_changes)
        raise HTTPException(status_code=400, detail=f"Could not restore backup: {exc}")


async def _record_scheduled_failure(
    session: AsyncSession, workspace_id: uuid.UUID, started_at: datetime
) -> None:
    """Keep that a scheduled backup failed, until one works (ADR 0041)."""
    try:
        config, setting = await _locked_config(session, workspace_id)
        # Either a backup worked meanwhile, or only the clean-up after this one failed.
        if setting is None or (config.last_run_at is not None and config.last_run_at >= started_at):
            await session.rollback()
            return
        config.last_failure_at = _now()
        setting.value = config.model_dump_json(exclude={"next_run_at", "storage_shared"})
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Could not record the failed backup of workspace %s", workspace_id)


async def run_scheduled_backups(session: AsyncSession) -> dict[str, Any]:
    if not get_settings().backup_storage_shared:
        return {"created": 0, "skipped": 0, "errors": []}
    result = await session.execute(
        select(AppSetting).where(AppSetting.key.like(f"{CONFIG_KEY_PREFIX}%{CONFIG_KEY_SUFFIX}"))
    )
    setting_keys = [setting.key for setting in result.scalars().all()]
    now = _now()
    created = 0
    skipped = 0
    errors: list[str] = []
    for setting_key in setting_keys:
        workspace_id: uuid.UUID | None = None
        started_at = _now()
        try:
            workspace_id = uuid.UUID(
                setting_key.removeprefix(CONFIG_KEY_PREFIX).removesuffix(CONFIG_KEY_SUFFIX)
            )
            if bound_to(session) not in (None, workspace_id):
                continue
            cfg = await get_backup_config(session, workspace_id)
            if not cfg.scheduled_enabled:
                skipped += 1
                continue
            due_at = _next_run(cfg.last_run_at, cfg.schedule)
            if due_at and due_at > now:
                skipped += 1
                continue
            workspace = await session.get(Workspace, workspace_id)
            if workspace is None or workspace.is_archived:
                skipped += 1
                continue
            await create_stored_backup(
                session, workspace, content=cfg.content, update_schedule=True
            )
            created += 1
        except Exception as exc:
            await session.rollback()
            errors.append(str(exc))
            if workspace_id is not None:
                await _record_scheduled_failure(session, workspace_id, started_at)
    return {"created": created, "skipped": skipped, "errors": errors}
