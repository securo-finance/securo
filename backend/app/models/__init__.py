from app.models.user import User
from app.models.access_token import AccessToken
from app.models.passkey import UserPasskey
from app.models.user_quota import UserQuota
from app.models.user_module_limit import UserModuleLimit
from app.models.workspace import Workspace, WorkspaceMember, WorkspaceTaxId
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.bank_connection import BankConnection
from app.models.institution import Institution
from app.models.account import Account
from app.models.account_card import AccountCard
from app.models.account_connection_link import AccountConnectionLink
from app.models.account_reserved_balance import AccountReservedBalance
from app.models.transaction import Transaction
from app.models.rule import Rule
from app.models.workspace_plugin import WorkspacePlugin
from app.models.workspace_invitation import WorkspaceInvitation
from app.models.plugin_connection import PluginConnection, PluginConnectionRoutine
from app.models.plugin_logo import PluginLogo
from app.models.plugin_script import PluginScript
from app.models.ui_layout import UiLayout
from app.models.recurring_transaction import RecurringTransaction
from app.models.recurring_detection import RecurringDetectionState, RecurringDismissal
from app.models.deleted_synced_transaction import DeletedSyncedTransaction
from app.models.budget import Budget
from app.models.import_log import ImportLog
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_class import AssetClass
from app.models.asset_income import AssetIncome
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.custom_benchmark import CustomBenchmark, CustomBenchmarkComponent
from app.models.fx_rate import FxRate
from app.models.transaction_attachment import TransactionAttachment
from app.models.document_extraction import DocumentExtraction, WorkspaceDocumentAiSettings
from app.models.category_suggestion import CategoryFallbackSettings, CategorySuggestion
from app.models.voice_input import WorkspaceVoiceInputSettings
from app.models.notification import Notification, NotificationDelivery, NotificationPreference
from app.models.payee import Payee, PayeeMapping, PayeeTaxId
from app.models.app_settings import AppSetting
from app.models.admin_access_log import AdminAccessLog, AdminAccessLogViewer
from app.models.member_provider_credential import MemberProviderCredential
from app.models.workspace_provider_credential import WorkspaceProviderCredential
from app.models.goal import Goal
from app.models.credit_card_bill import CreditCardBill
from app.models.group import Group, GroupMember
from app.models.transaction_split import TransactionSplit
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.recurring_transaction_category_line import RecurringTransactionCategoryLine
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.group_settlement import GroupSettlement
from app.models.collection import Collection, collection_accounts, collection_asset_groups
from app.models.fiscal_document import (
    FiscalAutomaticRequest,
    FiscalCredential,
    FiscalDocument,
    FiscalIssuerSettings,
    FiscalNumberSeries,
)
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
from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
from app.models.product import Product, ProductPrice
from app.models.reconciliation import (
    ReconciliationEvent,
    ReconciliationRule,
    ReconciliationSuggestion,
)

# Side-effect import: register the before_insert listener that auto-stamps
# workspace_id from user_id on financial entities. Imported last so all
# referenced models are loaded.
from app.core import workspace_autostamp  # noqa: F401, E402

__all__ = [
    "DocumentExtraction",
    "Notification",
    "NotificationDelivery",
    "NotificationPreference",
    "WorkspaceDocumentAiSettings",
    "CategoryFallbackSettings",
    "CategorySuggestion",
    "WorkspaceVoiceInputSettings",
    "AccessToken",
    "User",
    "UserPasskey",
    "UserQuota",
    "UserModuleLimit",
    "Workspace",
    "WorkspaceMember",
    "WorkspaceTaxId",
    "Category",
    "CategoryGroup",
    "BankConnection",
    "Institution",
    "Account",
    "AccountCard",
    "AccountConnectionLink",
    "AccountReservedBalance",
    "Transaction",
    "Rule",
    "WorkspacePlugin",
    "WorkspaceInvitation",
    "PluginConnection",
    "PluginConnectionRoutine",
    "PluginLogo",
    "PluginScript",
    "UiLayout",
    "RecurringTransaction",
    "RecurringDetectionState",
    "RecurringDismissal",
    "DeletedSyncedTransaction",
    "Budget",
    "ImportLog",
    "Asset",
    "AssetGroup",
    "AssetClass",
    "AssetIncome",
    "AssetSplitSuggestion",
    "AssetTransaction",
    "AssetValue",
    "CustomBenchmark",
    "CustomBenchmarkComponent",
    "FxRate",
    "TransactionAttachment",
    "Payee",
    "PayeeMapping",
    "PayeeTaxId",
    "AppSetting",
    "AdminAccessLog",
    "AdminAccessLogViewer",
    "MemberProviderCredential",
    "WorkspaceProviderCredential",
    "Goal",
    "CreditCardBill",
    "Group",
    "GroupMember",
    "TransactionSplit",
    "TransactionCategoryLine",
    "RecurringTransactionCategoryLine",
    "ReimbursementAllocation",
    "GroupSettlement",
    "Collection",
    "FiscalAutomaticRequest",
    "FiscalCredential",
    "FiscalDocument",
    "FiscalIssuerSettings",
    "FiscalNumberSeries",
    "Invoice",
    "InvoiceAllocation",
    "InvoiceLine",
    "InvoiceSettings",
    "InvoiceAttachment",
    "InvoiceDeduction",
    "InvoiceInstallment",
    "InvoiceSchedule",
    "InvoiceScheduleTerm",
    "MortgagePaymentAllocation",
    "Product",
    "ProductPrice",
    "ReconciliationEvent",
    "ReconciliationRule",
    "ReconciliationSuggestion",
    "collection_accounts",
    "collection_asset_groups",
]
