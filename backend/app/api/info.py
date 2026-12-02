"""Public capability/feature-flag endpoint.

Tells the frontend which optional features are enabled so it can hide
nav items, routes, etc. Lightweight — no auth required.
"""
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import UserManager, get_jwt_strategy, get_user_manager
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.feature_flags import feature_flag
from app.models.user import User
from app.services.document_ai_settings_service import document_ai_available

router = APIRouter(prefix="/api", tags=["info"])


def _app_version() -> str:
    """The version of the backend that is answering.

    Read from the installed package metadata (the version in
    ``pyproject.toml``, which the release workflow bumps) so the answer
    comes from the image itself rather than from a file someone has to
    remember to update on the host.
    """
    try:
        return package_version("securo-backend")
    except PackageNotFoundError:  # source tree without an install
        return "0.0.0-dev"


@router.get("/info")
async def get_app_info():
    settings = get_settings()
    return {
        "version": _app_version(),
        "revision": get_settings().app_revision or None,
        # The operator's page for the account holder's subscription (#2093).
        # Only a hosted instance has one; self-hosted it is never sent.
        "account_management_url": (settings.account_management_url.strip() or None)
        if settings.managed_instance
        else None,
        "features": {
            "agents": feature_flag("AGENTS_ENABLED"),
            "demo": feature_flag("DEMO_MODE"),
            "tesouro_direto": feature_flag("TESOURO_DIRETO_ENABLED"),
            # Read from settings, like the routes that enforce it, so a value
            # set only in backend/.env reaches the frontend too.
            "performance_benchmarks": get_settings().performance_benchmarks_enabled,
            "plugins": feature_flag("PLUGINS_ENABLED"),
            # Document reading rides on the agents module (ADR 0037); each
            # workspace turns it on by picking one of its LLM connections.
            # Off on a managed instance, which offers no connections (ADR 0064).
            "document_ai": document_ai_available(),
            # A hosted instance (ADR 0045): the shell hides what only a
            # self-hoster acts on, such as update checks and server docs.
            "managed": get_settings().managed_instance,
        },
    }


@router.post("/auth/demo-login")
async def demo_login(
    session: AsyncSession = Depends(get_async_session),
    user_manager: UserManager = Depends(get_user_manager),
):
    """Mint a JWT for the seeded demo user.

    Only available when DEMO_MODE is on. Lets the public demo frontend
    skip the login form entirely so first-time visitors land directly on
    the dashboard.
    """
    if not get_settings().demo_mode:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    user = await session.scalar(select(User).where(User.email == "demo@securo.app"))
    if user is None:
        # Seed hasn't run yet — surface a clear error so the operator
        # knows to invoke reset_demo.sh / seed_demo.py.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Demo user not seeded yet",
        )

    strategy = get_jwt_strategy()
    token = await strategy.write_token(user)
    return {"access_token": token, "token_type": "bearer"}
