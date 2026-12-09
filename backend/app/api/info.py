"""Public capability/feature-flag endpoint.

Tells the frontend which optional features are enabled so it can hide
nav items, routes, etc. Lightweight — no auth required.
"""
from fastapi import APIRouter

from app.core.config import get_settings
from app.core.feature_flags import feature_flag
from app.services.category_fallback_service import available as category_fallback_available
from app.services.category_fallback_service import configurable as category_fallback_configurable
from app.services.document_ai_settings_service import document_ai_available

router = APIRouter(prefix="/api", tags=["info"])


@router.get("/info")
async def get_app_info():
    settings = get_settings()
    return {
        # The operator's page for the account holder's subscription (#2093).
        # Only a hosted instance has one; self-hosted it is never sent.
        "account_management_url": (settings.account_management_url.strip() or None)
        if settings.managed_instance
        else None,
        "features": {
            "agents": feature_flag("AGENTS_ENABLED"),
            "tesouro_direto": feature_flag("TESOURO_DIRETO_ENABLED"),
            # Read from settings, like the routes that enforce it, so a value
            # set only in backend/.env reaches the frontend too.
            "performance_benchmarks": get_settings().performance_benchmarks_enabled,
            "plugins": feature_flag("PLUGINS_ENABLED"),
            # Filling in a holding's values before it was added (ADR 0080).
            "price_history_backfill": get_settings().price_history_backfill_enabled,
            # Document reading rides on the agents module (ADR 0037); each
            # workspace turns it on by picking one of its LLM connections.
            # Off on a managed instance, which offers no connections (ADR 0064).
            "document_ai": document_ai_available(),
            # Voice input in the chat (ADR 0066) has the same availability:
            # it transcribes with a workspace's own LLM connection, picked in
            # the workspace settings.
            "voice_input": document_ai_available(),
            # An agent for what the categorization rules leave uncategorized
            # (ADR 0076). Its suggestions wait in the rules page's waiting
            # list; the agent and mode are picked on the rules page, except on
            # a managed instance, where the operator sets them.
            "category_fallback": category_fallback_available(),
            "category_fallback_settings": category_fallback_configurable(),
            # A hosted instance (ADR 0045): the shell hides what only a
            # self-hoster acts on, such as update checks and server docs.
            "managed": get_settings().managed_instance,
        },
    }
