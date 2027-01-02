"""The module each MCP tool belongs to (ADR 0005, ADR 0054).

A tool listed here is refused in a workspace that does not have its module,
as the module's HTTP routes answer 404 there. Tools left out serve modules
every workspace keeps (transactions, accounts, categories, reports) or read
across modules, and are not gated.
"""
from __future__ import annotations

from app.services.module_service import ModuleId

TOOL_MODULES: dict[str, ModuleId] = {
    # Budgets
    "get_budget_vs_actual": ModuleId.BUDGETS,
    "list_budgets": ModuleId.BUDGETS,
    "propose_create_budget": ModuleId.BUDGETS,
    "propose_update_budget": ModuleId.BUDGETS,
    "propose_delete_budget": ModuleId.BUDGETS,
    # Recurring
    "list_recurring_transactions": ModuleId.RECURRING,
    "get_recurring_subscriptions": ModuleId.RECURRING,
    "propose_create_recurring_transaction": ModuleId.RECURRING,
    "propose_update_recurring_transaction": ModuleId.RECURRING,
    "propose_cancel_recurring_transaction": ModuleId.RECURRING,
    # Goals
    "list_goals": ModuleId.GOALS,
    "propose_create_goal": ModuleId.GOALS,
    "propose_update_goal": ModuleId.GOALS,
    # Payees
    "list_payees": ModuleId.PAYEES,
    "propose_create_payee": ModuleId.PAYEES,
    "propose_update_payee": ModuleId.PAYEES,
    "propose_merge_payees": ModuleId.PAYEES,
    # Rules
    "list_rules": ModuleId.RULES,
    "preview_rule": ModuleId.RULES,
    "propose_create_rule": ModuleId.RULES,
    "propose_update_rule": ModuleId.RULES,
    "propose_delete_rule": ModuleId.RULES,
    "propose_create_payee_rule": ModuleId.RULES,
    # Shared expense groups
    "list_groups": ModuleId.SPLIT_GROUPS,
    "get_group_balances": ModuleId.SPLIT_GROUPS,
    "list_group_settlements": ModuleId.SPLIT_GROUPS,
    # Assets
    "list_assets": ModuleId.ASSETS,
    "list_asset_transactions": ModuleId.ASSETS,
    "get_portfolio_performance": ModuleId.ASSETS,
}
